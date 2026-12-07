"""GuiDrive desktop app: sign in to Google and connect Drive as a folder."""

from __future__ import annotations

import json
import logging
import os
import shlex
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib, Gtk  # noqa: E402

from .auth import AuthError, Credentials, LoopbackFlow, TokenStore  # noqa: E402
from .config import (APP_ID, APP_NAME, AUTOSTART_FILE, BUNDLED_CLIENT_ID, CACHE_DIR, HOMEPAGE,
                     ISSUES_URL,  # noqa: E402
                     LOG_FILE, STATE_DIR, STATUS_FILE, VERSION, Config, is_mounted,
                     oauth_client)

log = logging.getLogger(__name__)


def run_in_thread(fn, on_done=None, on_error=None):
    """Run fn() in a worker thread; deliver its result or exception on the GTK main loop."""
    def worker():
        try:
            result = fn()
        except Exception as e:  # noqa: BLE001
            if on_error:
                GLib.idle_add(on_error, e)
            else:
                log.exception("background task failed")
            return
        if on_done:
            GLib.idle_add(on_done, result)
    threading.Thread(target=worker, daemon=True).start()


def human_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1000 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1000
    return f"{n:.1f} TB"


def mount_command() -> list[str]:
    exe = shutil.which("guidrive-mount")
    return [exe] if exe else [sys.executable, "-m", "guidrive.mount"]


DOCS_MODES = [
    ("link", "Links that open in the browser"),
    ("office", "Microsoft Office files (read-only)"),
    ("opendocument", "OpenDocument files (read-only)"),
]


class MainWindow(Adw.ApplicationWindow):
    def __init__(self, app: Adw.Application):
        super().__init__(application=app, title=APP_NAME)
        self.set_default_size(560, 720)
        self.cfg = Config.load()
        self.store = TokenStore()
        self.creds: Credentials | None = None
        self.flow: LoopbackFlow | None = None
        self.auth_url = ""
        self.mount_proc: subprocess.Popen | None = None
        self._syncing_switch = False
        self._busy = False

        self.toasts = Adw.ToastOverlay()
        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE)
        self.toasts.set_child(self.stack)

        header = Adw.HeaderBar()
        menu = Gio.Menu()
        menu.append("About GuiDrive", "app.about")
        menu.append("Quit", "app.quit")
        header.pack_end(Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu,
                                       tooltip_text="Main menu"))
        view = Adw.ToolbarView()
        view.add_top_bar(header)
        view.set_content(self.toasts)
        self.set_content(view)

        self.stack.add_named(self._build_login_page(), "login")
        self.stack.add_named(self._build_waiting_page(), "waiting")
        self.stack.add_named(self._build_account_page(), "account")

        creds = self.store.load()
        if creds:
            self._show_account(creds)
        else:
            self.stack.set_visible_child_name("login")

        GLib.timeout_add_seconds(2, self._poll_mount_state)

    # ------------------------------------------------------------------ pages

    def _build_login_page(self) -> Gtk.Widget:
        page = Adw.StatusPage(
            icon_name="folder-remote-symbolic",
            title=APP_NAME,
            description="Use your Google Drive files from any app, as if they were "
                        "on your computer. Files download only when you open them.",
        )
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=24)
        self.signin_button = Gtk.Button(label="Sign in with Google", halign=Gtk.Align.CENTER,
                                        css_classes=["pill", "suggested-action"])
        self.signin_button.connect("clicked", self._on_sign_in)
        box.append(self.signin_button)

        group = Adw.PreferencesGroup()
        self.client_expander = Adw.ExpanderRow(
            title="Use your own Google API client",
            subtitle="Optional: sign in through your own Google Cloud “Desktop app” client.",
        )
        self.client_id_row = Adw.EntryRow(title="Client ID", text=self.cfg.get("client_id", ""))
        self.client_secret_row = Adw.PasswordEntryRow(title="Client secret",
                                                      text=self.cfg.get("client_secret", ""))
        self.client_expander.add_row(self.client_id_row)
        self.client_expander.add_row(self.client_secret_row)
        if not BUNDLED_CLIENT_ID:
            self.client_expander.set_subtitle(
                "Required for this build. Create a “Desktop app” OAuth client in "
                "Google Cloud Console and paste it here (see README).")
            self.client_expander.set_expanded(True)
        group.add(self.client_expander)
        clamp = Adw.Clamp(maximum_size=460, child=group)
        box.append(clamp)

        if BUNDLED_CLIENT_ID and not self.cfg.get("client_id"):
            # The app has its own client: keep the custom-client fields out of the way.
            clamp.set_visible(False)
            advanced = Gtk.Button(label="Advanced options", halign=Gtk.Align.CENTER,
                                  css_classes=["flat", "dim-label"])

            def reveal(button):
                button.set_visible(False)
                clamp.set_visible(True)
                self.client_expander.set_expanded(True)
            advanced.connect("clicked", reveal)
            box.append(advanced)
        page.set_child(box)
        return page

    def _build_waiting_page(self) -> Gtk.Widget:
        page = Adw.StatusPage(
            title="Continue in your browser",
            description="Choose your Google account and allow access to Google Drive. "
                        "This window updates when you’re done.",
        )
        page.set_paintable(Adw.SpinnerPaintable(widget=page))
        box = Gtk.Box(spacing=12, halign=Gtk.Align.CENTER)
        reopen = Gtk.Button(label="Open Browser Again", css_classes=["pill"])
        reopen.connect("clicked", lambda *_: self._launch_uri(self.auth_url))
        cancel = Gtk.Button(label="Cancel", css_classes=["pill"])
        cancel.connect("clicked", self._on_cancel_sign_in)
        box.append(reopen)
        box.append(cancel)
        page.set_child(box)
        return page

    def _build_account_page(self) -> Gtk.Widget:
        page = Adw.PreferencesPage()

        account = Adw.PreferencesGroup(title="Account")
        self.avatar = Adw.Avatar(size=40, show_initials=True)
        self.account_row = Adw.ActionRow(title="Google account")
        self.account_row.add_prefix(self.avatar)
        account.add(self.account_row)
        self.storage_row = Adw.ActionRow(title="Storage", subtitle="Loading…")
        self.storage_bar = Gtk.LevelBar(valign=Gtk.Align.CENTER, width_request=140)
        self.storage_row.add_suffix(self.storage_bar)
        account.add(self.storage_row)
        page.add(account)

        drive = Adw.PreferencesGroup(title="Drive folder")
        self.mount_row = Adw.SwitchRow(title="Connected",
                                       subtitle="Show Google Drive as a folder on this computer")
        self.mount_row.connect("notify::active", self._on_mount_toggled)
        drive.add(self.mount_row)

        self.location_row = Adw.ActionRow(title="Location", subtitle=str(self.cfg.mount_point))
        self.location_button = Gtk.Button(icon_name="document-open-symbolic", valign=Gtk.Align.CENTER,
                                          tooltip_text="Choose folder", css_classes=["flat"])
        self.location_button.connect("clicked", self._on_choose_location)
        self.location_row.add_suffix(self.location_button)
        drive.add(self.location_row)

        self.autostart_row = Adw.SwitchRow(
            title="Start at login",
            subtitle="Connect Google Drive and show the tray icon when you log in",
            active=AUTOSTART_FILE.exists())
        if AUTOSTART_FILE.exists():
            self._write_autostart()  # keep entries from older versions up to date
        self.autostart_row.connect("notify::active", self._on_autostart_toggled)
        drive.add(self.autostart_row)

        self.open_row = Adw.ButtonRow(title="Open in Files", start_icon_name="folder-open-symbolic")
        self.open_row.connect("activated", lambda *_: self._launch_uri(
            Gio.File.new_for_path(str(self.cfg.mount_point)).get_uri()))
        drive.add(self.open_row)

        self.status_row = Adw.ActionRow(title="Status")
        self.status_icon = Gtk.Image(pixel_size=24)
        self._set_status_icon("idle")
        self.status_row.add_prefix(self.status_icon)
        log_button = Gtk.Button(icon_name="text-x-generic-symbolic", valign=Gtk.Align.CENTER,
                                tooltip_text="Open log file", css_classes=["flat"])
        log_button.connect("clicked", lambda *_: self._launch_uri(
            Gio.File.new_for_path(str(LOG_FILE)).get_uri()))
        self.status_row.add_suffix(log_button)
        self.status_progress = Gtk.ProgressBar(valign=Gtk.Align.CENTER, width_request=120,
                                               visible=False)
        self.status_row.add_suffix(self.status_progress)
        drive.add(self.status_row)
        page.add(drive)

        files = Adw.PreferencesGroup(
            title="Files", description="Changes apply the next time you connect.")
        self.docs_row = Adw.ComboRow(
            title="Google Docs, Sheets and Slides",
            model=Gtk.StringList.new([label for _, label in DOCS_MODES]))
        modes = [key for key, _ in DOCS_MODES]
        current = self.cfg.get("google_docs", "link")
        self.docs_row.set_selected(modes.index(current) if current in modes else 0)
        self.docs_row.connect("notify::selected", self._on_docs_mode_changed)
        files.add(self.docs_row)
        self.shared_row = Adw.SwitchRow(
            title="Show shared files",
            subtitle="Adds a “Shared with me” folder, and “Shared drives” if you have any",
            active=bool(self.cfg.get("show_shared", True)))
        self.shared_row.connect("notify::active", self._on_show_shared_changed)
        files.add(self.shared_row)
        self.tray_row = Adw.SwitchRow(
            title="Show icon in the system tray",
            subtitle="Shows upload and sync status while connected",
            active=bool(self.cfg.get("tray_icon", True)))
        self.tray_row.connect("notify::active", self._on_tray_changed)
        files.add(self.tray_row)
        self.trash_row = Adw.SwitchRow(
            title="Show Trash folder",
            subtitle="Move items out of it to restore them; deleting inside it is permanent",
            active=bool(self.cfg.get("show_trash", True)))
        self.trash_row.connect("notify::active", self._on_show_trash_changed)
        files.add(self.trash_row)
        page.add(files)

        self.offline_group = Adw.PreferencesGroup(
            title="Keep offline",
            description="Folders whose files are always downloaded, so they open "
                        "instantly and work without internet.")
        add_button = Gtk.Button(icon_name="list-add-symbolic", valign=Gtk.Align.CENTER,
                                tooltip_text="Add a folder", css_classes=["flat"])
        add_button.connect("clicked", self._on_add_offline_folder)
        self.offline_group.set_header_suffix(add_button)
        self.offline_rows: dict[str, Adw.ActionRow] = {}
        self.offline_empty_row = Adw.ActionRow(
            title="No folders yet",
            subtitle="Connect, then use + to choose a folder in your Drive")
        self.offline_empty_row.add_css_class("dim-label")
        self.offline_group.add(self.offline_empty_row)
        page.add(self.offline_group)
        self._rebuild_offline_rows()

        cache = Adw.PreferencesGroup(
            title="Offline cache",
            description="Opened files are kept on disk so they open instantly next time.")
        self.cache_row = Adw.ActionRow(title="Cached files", subtitle="…")
        self.cache_button = Gtk.Button(label="Clear", valign=Gtk.Align.CENTER)
        self.cache_button.connect("clicked", self._on_clear_cache)
        self.cache_row.add_suffix(self.cache_button)
        cache.add(self.cache_row)
        self.cache_limit_row = Adw.SpinRow.new_with_range(256, 1024 * 1024, 256)
        self.cache_limit_row.set_title("Cache size limit (MB)")
        self.cache_limit_row.set_value(int(self.cfg["cache_max_mb"]))
        self.cache_limit_row.connect("notify::value", self._on_cache_limit_changed)
        cache.add(self.cache_limit_row)
        page.add(cache)

        signout = Adw.PreferencesGroup()
        signout_row = Adw.ButtonRow(title="Sign Out", css_classes=["destructive-action"])
        signout_row.connect("activated", self._on_sign_out)
        signout.add(signout_row)
        page.add(signout)
        return page

    # ------------------------------------------------------------------ helpers

    def toast(self, text: str) -> None:
        self.toasts.add_toast(Adw.Toast(title=GLib.markup_escape_text(text), timeout=5))

    def _launch_uri(self, uri: str) -> None:
        if uri:
            Gtk.UriLauncher(uri=uri).launch(self, None, None, None)

    def _mounted(self) -> bool:
        return is_mounted(self.cfg.mount_point)

    # ------------------------------------------------------------------ sign in

    def _on_sign_in(self, _button) -> None:
        cid = self.client_id_row.get_text().strip()
        secret = self.client_secret_row.get_text().strip()
        if cid != self.cfg.get("client_id", "") or secret != self.cfg.get("client_secret", ""):
            self.cfg["client_id"], self.cfg["client_secret"] = cid, secret
            self.cfg.save()
        client_id, client_secret = oauth_client(self.cfg)
        if not client_id:
            self.client_expander.set_expanded(True)
            self.toast("Enter a Google OAuth client ID first.")
            return
        try:
            self.flow = LoopbackFlow(client_id, client_secret)
        except (AuthError, OSError) as e:
            self.toast(str(e))
            return
        self.auth_url = self.flow.authorization_url()
        self._launch_uri(self.auth_url)
        self.stack.set_visible_child_name("waiting")
        flow = self.flow
        run_in_thread(lambda: self._finish_sign_in(flow), self._on_signed_in, self._on_sign_in_failed)

    def _finish_sign_in(self, flow: LoopbackFlow) -> Credentials:
        from .drive import DriveClient
        creds = flow.wait(timeout=600)
        about = DriveClient(creds).about()
        user = about.get("user", {})
        creds.email = user.get("emailAddress", "")
        creds.name = user.get("displayName", "")
        self.store.save(creds)
        return creds

    def _on_signed_in(self, creds: Credentials) -> None:
        self.flow = None
        self.present()
        self._show_account(creds)
        self.toast(f"Signed in as {creds.email}")

    def _on_sign_in_failed(self, error: Exception) -> None:
        self.flow = None
        self.stack.set_visible_child_name("login")
        if "cancelled" in str(error).lower():
            return
        # Long messages don't fit in a toast: show them in a dialog.
        dialog = Adw.AlertDialog(heading="Sign-in failed", body=str(error))
        dialog.add_response("ok", "OK")
        dialog.present(self)

    def _on_cancel_sign_in(self, _button) -> None:
        if self.flow:
            self.flow.cancel()

    def _on_sign_out(self, _row) -> None:
        dialog = Adw.AlertDialog(
            heading="Sign out?",
            body="Your Drive folder will be disconnected and cached files removed. "
                 "Files in Google Drive are not affected.")
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("signout", "Sign Out")
        dialog.set_response_appearance("signout", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.connect("response", self._on_sign_out_response)
        dialog.present(self)

    def _on_sign_out_response(self, _dialog, response: str) -> None:
        if response != "signout":
            return
        if self._mounted() and not self._unmount():
            return
        creds = self.creds
        self.creds = None
        self.store.clear()
        AUTOSTART_FILE.unlink(missing_ok=True)
        self._set_switch(self.autostart_row, False)
        from .fs import clear_cache
        clear_cache(CACHE_DIR)
        if creds:
            run_in_thread(creds.revoke)
        self.stack.set_visible_child_name("login")

    # ------------------------------------------------------------------ account

    def _show_account(self, creds: Credentials) -> None:
        self.creds = creds
        self.account_row.set_title(GLib.markup_escape_text(creds.email or "Google account"))
        self.account_row.set_subtitle(GLib.markup_escape_text(creds.name or ""))
        self.avatar.set_text(creds.name or creds.email or "?")
        self.stack.set_visible_child_name("account")
        self._sync_mount_ui()
        self._refresh_cache_size()

        def fetch():
            from .drive import DriveClient
            return DriveClient(creds).about()
        run_in_thread(fetch, self._on_about, self._on_about_failed)

    def _on_about(self, about: dict) -> None:
        quota = about.get("storageQuota", {})
        usage = int(quota.get("usage", 0))
        limit = int(quota.get("limit", 0))
        if limit:
            self.storage_row.set_subtitle(f"{human_size(usage)} of {human_size(limit)} used")
            self.storage_bar.set_value(min(usage / limit, 1.0))
            self.storage_bar.set_visible(True)
        else:
            self.storage_row.set_subtitle(f"{human_size(usage)} used")
            self.storage_bar.set_visible(False)

    def _on_about_failed(self, error: Exception) -> None:
        self.storage_row.set_subtitle("Unavailable")
        if isinstance(error, AuthError):
            self.toast(str(error))

    def _refresh_cache_size(self) -> None:
        def measure():
            total = 0
            for root, _dirs, files in os.walk(CACHE_DIR):
                for f in files:
                    try:
                        total += os.stat(os.path.join(root, f)).st_blocks * 512
                    except OSError:
                        pass
            return total
        run_in_thread(measure, lambda n: self.cache_row.set_subtitle(human_size(n)))

    def _on_clear_cache(self, _button) -> None:
        if self._mounted():
            self.toast("Disconnect the Drive folder before clearing the cache.")
            return
        from .fs import clear_cache
        clear_cache(CACHE_DIR)
        self._refresh_cache_size()
        self.toast("Cache cleared")

    def _on_cache_limit_changed(self, row, _pspec) -> None:
        self.cfg["cache_max_mb"] = int(row.get_value())
        self.cfg.save()

    # ------------------------------------------------------------------ mounting

    def _set_switch(self, row: Adw.SwitchRow, value: bool) -> None:
        self._syncing_switch = True
        row.set_active(value)
        self._syncing_switch = False

    def _sync_mount_ui(self) -> bool:
        mounted = self._mounted()
        if not self._busy:
            self._set_switch(self.mount_row, mounted)
            self.mount_row.set_sensitive(True)
        self.location_button.set_sensitive(not mounted and not self._busy)
        self.open_row.set_sensitive(mounted)
        self.cache_button.set_sensitive(not mounted)
        self.status_row.set_visible(mounted)
        if mounted:
            self._update_status()
        return mounted

    def _update_status(self) -> None:
        from .tray import describe
        try:
            status = json.loads(STATUS_FILE.read_text())
        except (OSError, ValueError):
            status = {}
        state, text = describe(status)
        conflicts = [c for c in status.get("conflicts", [])
                     if time.time() - c.get("time", 0) < 24 * 3600]
        if state == "idle" and conflicts:
            state, text = "conflict", f"Saved a conflicted copy of {conflicts[-1]['name']}"
        self._set_status_icon("idle" if state == "conflict" else state)
        self.status_row.set_subtitle(GLib.markup_escape_text(text))
        sent, total = status.get("upload_sent", 0), status.get("upload_total", 0)
        uploading = bool(status.get("uploading")) and total >= 1_000_000
        self.status_progress.set_visible(uploading)
        if uploading:
            self.status_progress.set_fraction(min(1.0, sent / total))
        self._update_offline_rows(status.get("pins", []))

    def _on_docs_mode_changed(self, row, _pspec) -> None:
        self.cfg["google_docs"] = DOCS_MODES[row.get_selected()][0]
        self.cfg.save()
        self._suggest_reconnect()

    def _on_show_shared_changed(self, row, _pspec) -> None:
        self.cfg["show_shared"] = row.get_active()
        self.cfg.save()
        self._suggest_reconnect()

    def _set_status_icon(self, state: str) -> None:
        """Use the same cloud icons as the tray, so the app and tray always match."""
        if getattr(self, "_status_icon_state", None) == state:
            return
        self._status_icon_state = state
        from gi.repository import Gdk
        from .tray import ICON_DIR
        try:
            texture = Gdk.Texture.new_from_filename(str(ICON_DIR / f"tray-{state}.svg"))
            self.status_icon.set_from_paintable(texture)
        except GLib.Error:
            self.status_icon.set_from_icon_name("folder-remote-symbolic")

    # -- keep offline --------------------------------------------------------

    def _offline_folders(self) -> list[str]:
        return list(self.cfg.get("offline_folders", []))

    def _rebuild_offline_rows(self) -> None:
        for row in self.offline_rows.values():
            self.offline_group.remove(row)
        self.offline_rows = {}
        folders = self._offline_folders()
        self.offline_empty_row.set_visible(not folders)
        for path in folders:
            row = Adw.ActionRow(title=GLib.markup_escape_text(path),
                                subtitle="Waiting for connection")
            row.add_prefix(Gtk.Image(icon_name="folder-symbolic"))
            remove = Gtk.Button(icon_name="user-trash-symbolic", valign=Gtk.Align.CENTER,
                                tooltip_text="Stop keeping offline", css_classes=["flat"])
            remove.connect("clicked", self._on_remove_offline_folder, path)
            row.add_suffix(remove)
            self.offline_group.add(row)
            self.offline_rows[path] = row

    def _update_offline_rows(self, pins: list[dict]) -> None:
        from .tray import human_bytes
        by_path = {p["path"]: p for p in pins}
        for path, row in self.offline_rows.items():
            info = by_path.get(path)
            if not self._mounted():
                text = "Available when connected"
            elif info is None:
                text = "Checking…"
            elif info.get("error"):
                text = "Folder not found" if info["error"] == "Not found" else "Waiting for internet"
            elif info["cached"] < info["files"]:
                text = f"Downloading… {info['cached']} of {info['files']} files"
            else:
                text = (f"Available offline · {info['files']} files · "
                        f"{human_bytes(info.get('bytes', 0))}")
            row.set_subtitle(GLib.markup_escape_text(text))

    def _on_add_offline_folder(self, _button) -> None:
        mp = self.cfg.mount_point
        if not self._mounted():
            self.toast("Connect Google Drive first, then choose a folder in it.")
            return
        dialog = Gtk.FileDialog(title="Choose a folder to keep offline", modal=True)
        dialog.set_initial_folder(Gio.File.new_for_path(str(mp)))
        dialog.select_folder(self, None, self._on_offline_folder_chosen)

    def _on_offline_folder_chosen(self, dialog, result) -> None:
        try:
            folder = dialog.select_folder_finish(result)
        except GLib.Error:
            return
        path = Path(folder.get_path() or "") if folder else None
        mp = self.cfg.mount_point
        try:
            rel = path.resolve().relative_to(mp.resolve()).as_posix() if path else ""
        except ValueError:
            rel = ""
        if not rel or rel == ".":
            self.toast("Choose a folder inside your Google Drive folder (not the whole Drive).")
            return
        if rel.split("/")[0] == "Trash":
            self.toast("Folders in the Trash can’t be kept offline.")
            return
        folders = self._offline_folders()
        if rel in folders:
            return
        self.cfg["offline_folders"] = folders + [rel]
        self.cfg.save()
        self._rebuild_offline_rows()
        self.toast(f"“{rel}” will be kept offline")

    def _on_remove_offline_folder(self, _button, path: str) -> None:
        self.cfg["offline_folders"] = [p for p in self._offline_folders() if p != path]
        self.cfg.save()
        self._rebuild_offline_rows()
        self.toast(f"“{path}” is no longer kept offline. Its files stay cached until space is needed.")

    def _on_show_trash_changed(self, row, _pspec) -> None:
        self.cfg["show_trash"] = row.get_active()
        self.cfg.save()
        self._suggest_reconnect()

    def _on_tray_changed(self, row, _pspec) -> None:
        self.cfg["tray_icon"] = row.get_active()
        self.cfg.save()
        self._suggest_reconnect()

    def _suggest_reconnect(self) -> None:
        if self._mounted():
            self.toast("Disconnect and connect again to apply this change.")

    def _poll_mount_state(self) -> bool:
        if self.stack.get_visible_child_name() == "account":
            self._sync_mount_ui()
        return GLib.SOURCE_CONTINUE

    def _on_mount_toggled(self, row, _pspec) -> None:
        if self._syncing_switch or self._busy:
            return
        if row.get_active():
            self._mount()
        elif not self._unmount():
            self._set_switch(row, True)

    def _mount(self) -> None:
        mp = self.cfg.mount_point
        try:
            mp.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            self.toast(f"Cannot create {mp}: {e.strerror}")
            self._set_switch(self.mount_row, False)
            return
        if any(mp.iterdir()):
            self._set_switch(self.mount_row, False)
            self._ask_about_local_files(mp)
            return
        self._start_mount()

    def _ask_about_local_files(self, mp: Path) -> None:
        items = sorted(p.name for p in mp.iterdir())
        shown = "\n".join(f"• {name}" for name in items[:5])
        if len(items) > 5:
            shown += f"\n…and {len(items) - 5} more"
        dialog = Adw.AlertDialog(
            heading="This folder has files that aren’t in Google Drive",
            body=f"These were saved in {mp.name} while Google Drive was disconnected, "
                 f"so they were never uploaded:\n\n{shown}\n\n"
                 "Connecting would hide them. What should GuiDrive do with them?")
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("aside", "Move to Separate Folder")
        dialog.add_response("upload", "Upload to Drive")
        dialog.set_response_appearance("upload", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("upload")
        dialog.set_close_response("cancel")
        dialog.connect("response", self._on_local_files_response, mp)
        dialog.present(self)

    def _on_local_files_response(self, _dialog, response: str, mp: Path) -> None:
        if response == "cancel":
            return
        from .localfiles import move_aside
        try:
            aside = move_aside(mp)
        except OSError as e:
            self.toast(f"Could not move the files: {e.strerror or e}")
            return
        if response == "aside":
            self.toast(f"Moved them to {aside.name}")
            self._set_switch(self.mount_row, True)
            self._start_mount()
            return
        self._set_switch(self.mount_row, True)
        self._start_mount(after=lambda: self._upload_local_files(aside, mp))

    def _upload_local_files(self, src: Path, mp: Path) -> None:
        from .localfiles import copy_into

        def done(failures: list[str]) -> None:
            if failures:
                dialog = Adw.AlertDialog(
                    heading="Some files couldn’t be uploaded",
                    body="\n".join(failures[:10]) + f"\n\nThey are still in {src}.")
                dialog.add_response("ok", "OK")
                dialog.present(self)
            else:
                self.toast(f"Uploaded to Drive. Originals are kept in “{src.name}” "
                           "until you delete them.")
        run_in_thread(lambda: copy_into(src, mp), done,
                      lambda e: self.toast(f"Upload failed: {e}"))

    def _start_mount(self, after=None) -> None:
        mp = self.cfg.mount_point
        self._after_mount = after
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        logf = open(LOG_FILE, "ab")
        try:
            self.mount_proc = subprocess.Popen(
                [*mount_command(), str(mp)], stdin=subprocess.DEVNULL, stdout=logf,
                stderr=subprocess.STDOUT, start_new_session=True)
        except OSError as e:
            self.toast(f"Could not start the mount helper: {e}")
            self._set_switch(self.mount_row, False)
            return
        finally:
            logf.close()
        self._busy = True
        self.mount_row.set_sensitive(False)
        self.mount_row.set_subtitle("Connecting…")
        started = time.monotonic()
        proc = self.mount_proc

        def check() -> bool:
            if is_mounted(mp):
                self._mount_finished(None)
                return GLib.SOURCE_REMOVE
            code = proc.poll()
            if code is not None:
                self._mount_finished(self._log_tail() or f"Mount helper exited with code {code}")
                return GLib.SOURCE_REMOVE
            if time.monotonic() - started > 60:
                self._mount_finished("Timed out connecting to Google Drive.")
                return GLib.SOURCE_REMOVE
            return GLib.SOURCE_CONTINUE
        GLib.timeout_add(250, check)

    def _mount_finished(self, error: str | None) -> None:
        self._busy = False
        self.mount_row.set_subtitle("Show Google Drive as a folder on this computer")
        after, self._after_mount = getattr(self, "_after_mount", None), None
        if error:
            self.toast(error)
        elif after:
            after()
        self._sync_mount_ui()

    def _unmount(self) -> bool:
        mp = str(self.cfg.mount_point)
        result = subprocess.run(["fusermount3", "-u", mp], capture_output=True, text=True)
        if result.returncode != 0 and self._mounted():
            msg = result.stderr.strip()
            if "busy" in msg.lower():
                self.toast("The Drive folder is in use. Close files and terminals using it, then try again.")
            else:
                self.toast(msg or "Could not disconnect.")
            return False
        self._sync_mount_ui()
        return True

    @staticmethod
    def _log_tail() -> str:
        try:
            lines = LOG_FILE.read_text(errors="replace").strip().splitlines()
        except OSError:
            return ""
        for line in reversed(lines[-20:]):
            if line.strip() and "Traceback" not in line:
                return line.split(": ", 1)[-1][:200]
        return ""

    def _on_choose_location(self, _button) -> None:
        dialog = Gtk.FileDialog(title="Choose an empty folder for Google Drive", modal=True)
        dialog.set_initial_folder(Gio.File.new_for_path(str(Path.home())))
        dialog.select_folder(self, None, self._on_location_chosen)

    def _on_location_chosen(self, dialog, result) -> None:
        try:
            folder = dialog.select_folder_finish(result)
        except GLib.Error:
            return  # dismissed
        path = folder.get_path() if folder else None
        if not path:
            return
        self.cfg["mount_point"] = path
        self.cfg.save()
        self.location_row.set_subtitle(GLib.markup_escape_text(path))
        if self.autostart_row.get_active():
            self._write_autostart()

    def _on_autostart_toggled(self, row, _pspec) -> None:
        if self._syncing_switch:
            return
        if row.get_active():
            self._write_autostart()
        else:
            AUTOSTART_FILE.unlink(missing_ok=True)

    def _write_autostart(self) -> None:
        cmd = " ".join(shlex.quote(a) for a in
                       [*mount_command(), "--at-login", str(self.cfg.mount_point)])
        AUTOSTART_FILE.parent.mkdir(parents=True, exist_ok=True)
        AUTOSTART_FILE.write_text(
            "[Desktop Entry]\n"
            "Type=Application\n"
            f"Name={APP_NAME}\n"
            "Comment=Connect Google Drive and show the tray icon\n"
            f"Exec={cmd}\n"
            f"Icon={APP_ID}\n"
            "NoDisplay=true\n"
            "X-GNOME-Autostart-enabled=true\n"
        )


class GuiDriveApp(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.DEFAULT_FLAGS)

    def do_startup(self):
        Adw.Application.do_startup(self)
        about = Gio.SimpleAction.new("about", None)
        about.connect("activate", self._on_about)
        self.add_action(about)
        quit_action = Gio.SimpleAction.new("quit", None)
        quit_action.connect("activate", lambda *_: self.quit())
        self.add_action(quit_action)
        self.set_accels_for_action("app.quit", ["<Control>q"])

    def do_activate(self):
        win = self.props.active_window or MainWindow(self)
        win.present()

    def _on_about(self, *_):
        Adw.AboutDialog(
            application_name=APP_NAME,
            application_icon=APP_ID,
            version=VERSION,
            comments="Google Drive as a folder on Linux.",
            license_type=Gtk.License.MIT_X11,
            website=HOMEPAGE,
            issue_url=ISSUES_URL,
            developer_name="IAmCainey",
            developers=["IAmCainey https://github.com/IAmCainey"],
            copyright="© 2026 IAmCainey",
        ).present(self.props.active_window)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    return GuiDriveApp().run(sys.argv)


if __name__ == "__main__":
    sys.exit(main())
