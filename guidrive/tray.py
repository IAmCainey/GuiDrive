"""System tray icon (StatusNotifierItem + dbusmenu over D-Bus).

Works with KDE Plasma, Waybar, other SNI hosts, and GNOME with the AppIndicator
extension. It runs inside the mount process on its own GLib main loop thread and
reflects the filesystem status: up to date, syncing, offline or error.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path

log = logging.getLogger(__name__)

ICON_DIR = Path(__file__).parent / "icons"
ICON_SIZES = (16, 22, 24, 32, 48, 64)

SNI_XML = """
<node>
  <interface name="org.kde.StatusNotifierItem">
    <property name="Category" type="s" access="read"/>
    <property name="Id" type="s" access="read"/>
    <property name="Title" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="WindowId" type="i" access="read"/>
    <property name="IconName" type="s" access="read"/>
    <property name="IconPixmap" type="a(iiay)" access="read"/>
    <property name="OverlayIconName" type="s" access="read"/>
    <property name="AttentionIconName" type="s" access="read"/>
    <property name="AttentionIconPixmap" type="a(iiay)" access="read"/>
    <property name="ToolTip" type="(sa(iiay)ss)" access="read"/>
    <property name="ItemIsMenu" type="b" access="read"/>
    <property name="Menu" type="o" access="read"/>
    <method name="ContextMenu"><arg name="x" type="i" direction="in"/><arg name="y" type="i" direction="in"/></method>
    <method name="Activate"><arg name="x" type="i" direction="in"/><arg name="y" type="i" direction="in"/></method>
    <method name="SecondaryActivate"><arg name="x" type="i" direction="in"/><arg name="y" type="i" direction="in"/></method>
    <method name="Scroll"><arg name="delta" type="i" direction="in"/><arg name="orientation" type="s" direction="in"/></method>
    <signal name="NewTitle"/>
    <signal name="NewIcon"/>
    <signal name="NewAttentionIcon"/>
    <signal name="NewToolTip"/>
    <signal name="NewStatus"><arg name="status" type="s"/></signal>
  </interface>
</node>
"""

MENU_XML = """
<node>
  <interface name="com.canonical.dbusmenu">
    <property name="Version" type="u" access="read"/>
    <property name="TextDirection" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="IconThemePath" type="as" access="read"/>
    <method name="GetLayout">
      <arg type="i" name="parentId" direction="in"/>
      <arg type="i" name="recursionDepth" direction="in"/>
      <arg type="as" name="propertyNames" direction="in"/>
      <arg type="u" name="revision" direction="out"/>
      <arg type="(ia{sv}av)" name="layout" direction="out"/>
    </method>
    <method name="GetGroupProperties">
      <arg type="ai" name="ids" direction="in"/>
      <arg type="as" name="propertyNames" direction="in"/>
      <arg type="a(ia{sv})" name="properties" direction="out"/>
    </method>
    <method name="GetProperty">
      <arg type="i" name="id" direction="in"/>
      <arg type="s" name="name" direction="in"/>
      <arg type="v" name="value" direction="out"/>
    </method>
    <method name="Event">
      <arg type="i" name="id" direction="in"/>
      <arg type="s" name="eventId" direction="in"/>
      <arg type="v" name="data" direction="in"/>
      <arg type="u" name="timestamp" direction="in"/>
    </method>
    <method name="EventGroup">
      <arg type="a(isvu)" name="events" direction="in"/>
      <arg type="ai" name="idErrors" direction="out"/>
    </method>
    <method name="AboutToShow">
      <arg type="i" name="id" direction="in"/>
      <arg type="b" name="needUpdate" direction="out"/>
    </method>
    <method name="AboutToShowGroup">
      <arg type="ai" name="ids" direction="in"/>
      <arg type="ai" name="updatesNeeded" direction="out"/>
      <arg type="ai" name="idErrors" direction="out"/>
    </method>
    <signal name="ItemsPropertiesUpdated">
      <arg type="a(ia{sv})" name="updatedProps"/>
      <arg type="a(ias)" name="removedProps"/>
    </signal>
    <signal name="LayoutUpdated">
      <arg type="u" name="revision"/>
      <arg type="i" name="parent"/>
    </signal>
    <signal name="ItemActivationRequested">
      <arg type="i" name="id"/>
      <arg type="u" name="timestamp"/>
    </signal>
  </interface>
</node>
"""

SNI_PATH = "/StatusNotifierItem"
MENU_PATH = "/MenuBar"

MENU_STATUS, MENU_OPEN, MENU_SETTINGS, MENU_DISCONNECT = 1, 2, 3, 4


def human_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1000:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1000
    return f"{n:.1f} TB"


def pin_progress(status: dict) -> tuple[int, int]:
    """(files ready, files total) across all "keep offline" folders."""
    pins = [p for p in status.get("pins", []) if not p.get("error")]
    return sum(p["cached"] for p in pins), sum(p["files"] for p in pins)


def describe(status: dict) -> tuple[str, str]:
    """(state, human-readable text) for a filesystem status snapshot."""
    failed = status.get("failed", [])
    uploading = status.get("uploading", [])
    downloading = status.get("downloading", [])
    if failed:
        what = failed[0]["name"] if len(failed) == 1 else f"{len(failed)} files"
        return "error", f"Couldn’t upload {what}, retrying"
    if not status.get("online", True):
        return "offline", "Offline: showing cached files"
    queued = status.get("upload_queued", 0)
    if uploading or queued:
        n = len(uploading) + queued
        what = uploading[0] if n == 1 and uploading else f"{n} files"
        sent, total = status.get("upload_sent", 0), status.get("upload_total", 0)
        if n == 1 and total >= 1_000_000:  # progress for one file bigger than ~1 MB
            pct = min(100, int(sent * 100 / total))
            return "sync", f"Uploading {what}: {pct}% ({human_bytes(sent)} of {human_bytes(total)})"
        return "sync", f"Uploading {what}…"
    changes = status.get("pending_changes", 0)
    if changes:
        what = "1 change" if changes == 1 else f"{changes} changes"
        return "sync", f"Saving {what} to Google Drive…"
    ready, total = pin_progress(status)
    if ready < total:
        return "sync", f"Making files available offline: {ready} of {total}"
    if downloading:
        what = downloading[0] if len(downloading) == 1 else f"{len(downloading)} files"
        return "sync", f"Downloading {what}…"
    return "idle", "Up to date"


def _load_pixmaps(state: str) -> list[tuple[int, int, bytes]]:
    """Render the state's SVG to ARGB32 (network byte order) pixmaps for each size."""
    import gi
    gi.require_version("GdkPixbuf", "2.0")
    from gi.repository import GdkPixbuf

    out = []
    for size in ICON_SIZES:
        pb = GdkPixbuf.Pixbuf.new_from_file_at_size(str(ICON_DIR / f"tray-{state}.svg"), size, size)
        if not pb.get_has_alpha():
            pb = pb.add_alpha(False, 0, 0, 0)
        w, h, stride = pb.get_width(), pb.get_height(), pb.get_rowstride()
        pixels = pb.get_pixels()
        rgba = b"".join(pixels[y * stride: y * stride + w * 4] for y in range(h))
        argb = bytearray(len(rgba))
        argb[0::4] = rgba[3::4]
        argb[1::4] = rgba[0::4]
        argb[2::4] = rgba[1::4]
        argb[3::4] = rgba[2::4]
        out.append((w, h, bytes(argb)))
    return out


def _pixmap_variant(pixmaps: list[tuple[int, int, bytes]]):
    """Build an a(iiay) GVariant efficiently (element-wise construction is very slow)."""
    from gi.repository import GLib
    items = [GLib.Variant.new_tuple(
        GLib.Variant("i", w), GLib.Variant("i", h),
        GLib.Variant.new_from_bytes(GLib.VariantType.new("ay"), GLib.Bytes.new(data), True))
        for w, h, data in pixmaps]
    return GLib.Variant.new_array(GLib.VariantType.new("(iiay)"), items)


class TrayIcon:
    def __init__(self, mountpoint: Path, account: str = ""):
        self.mountpoint = mountpoint
        self.account = account
        self.state = "idle"
        self.text = "Up to date"
        self.revision = 1
        self._pixmaps: dict[str, list] = {}
        self._conn = None
        self._context = None
        self._loop = None
        self._bus_name = f"org.kde.StatusNotifierItem-{os.getpid()}-1"

    # -- lifecycle -----------------------------------------------------------

    def start(self) -> None:
        threading.Thread(target=self._run, name="tray", daemon=True).start()

    def stop(self) -> None:
        if self._loop is not None:
            self._call_soon(self._loop.quit)

    def _run(self) -> None:
        try:
            from gi.repository import Gio, GLib
            for state in ("idle", "sync", "offline", "error"):
                self._pixmaps[state] = _pixmap_variant(_load_pixmaps(state))
            self._context = GLib.MainContext.new()
            self._context.push_thread_default()
            self._loop = GLib.MainLoop.new(self._context, False)
            self._conn = Gio.bus_get_sync(Gio.BusType.SESSION, None)

            sni = Gio.DBusNodeInfo.new_for_xml(SNI_XML).interfaces[0]
            menu = Gio.DBusNodeInfo.new_for_xml(MENU_XML).interfaces[0]
            self._conn.register_object(SNI_PATH, sni, self._sni_call, self._sni_get, None)
            self._conn.register_object(MENU_PATH, menu, self._menu_call, self._menu_get, None)
            Gio.bus_own_name_on_connection(self._conn, self._bus_name,
                                           Gio.BusNameOwnerFlags.NONE, None, None)
            Gio.bus_watch_name_on_connection(
                self._conn, "org.kde.StatusNotifierWatcher", Gio.BusNameWatcherFlags.NONE,
                self._on_watcher_appeared, self._on_watcher_vanished)
            self._loop.run()
        except Exception as e:  # never take the mount down because of the tray
            log.warning("tray icon unavailable: %s", e)

    def _call_soon(self, fn, *args) -> None:
        from gi.repository import GLib
        if self._context is None:
            return
        source = GLib.idle_source_new()
        source.set_callback(lambda *_: (fn(*args), False)[1])
        source.attach(self._context)

    def _on_watcher_appeared(self, conn, name, owner) -> None:
        from gi.repository import GLib
        conn.call("org.kde.StatusNotifierWatcher", "/StatusNotifierWatcher",
                  "org.kde.StatusNotifierWatcher", "RegisterStatusNotifierItem",
                  GLib.Variant("(s)", (self._bus_name,)), None, 0, -1, None, None, None)
        log.info("tray icon registered with %s", owner)

    def _on_watcher_vanished(self, conn, name) -> None:
        log.info("no system tray available (StatusNotifierWatcher not running)")

    # -- status updates (any thread) -----------------------------------------

    def update(self, status: dict) -> None:
        state, text = describe(status)
        if (state, text) != (self.state, self.text):
            self._call_soon(self._apply, state, text)

    def _apply(self, state: str, text: str) -> None:
        changed_icon = state != self.state
        self.state, self.text = state, text
        if self._conn is None:
            return
        if changed_icon:
            self._emit(SNI_PATH, "org.kde.StatusNotifierItem", "NewIcon")
            self._emit(SNI_PATH, "org.kde.StatusNotifierItem", "NewStatus",
                       ("(s)", (self._sni_status(),)))
        self._emit(SNI_PATH, "org.kde.StatusNotifierItem", "NewToolTip")
        self.revision += 1
        self._emit(MENU_PATH, "com.canonical.dbusmenu", "LayoutUpdated",
                   ("(ui)", (self.revision, 0)))

    def _emit(self, path: str, iface: str, signal: str, args: tuple | None = None) -> None:
        from gi.repository import GLib
        try:
            self._conn.emit_signal(None, path, iface, signal,
                                   GLib.Variant(*args) if args else None)
        except Exception as e:
            log.debug("tray signal %s failed: %s", signal, e)

    # -- StatusNotifierItem --------------------------------------------------

    def _sni_status(self) -> str:
        return "NeedsAttention" if self.state == "error" else "Active"

    def _tooltip(self):
        from gi.repository import GLib
        body = self.text + (f"\n{self.account}" if self.account else "")
        return GLib.Variant("(sa(iiay)ss)", ("", [], "GuiDrive", body))

    def _sni_get(self, conn, sender, path, iface, prop):
        from gi.repository import GLib
        if prop in ("IconPixmap", "AttentionIconPixmap"):
            return self._pixmaps[self.state]
        if prop == "ToolTip":
            return self._tooltip()
        simple = {
            "Category": ("s", "ApplicationStatus"),
            "Id": ("s", "guidrive"),
            "Title": ("s", "GuiDrive"),
            "Status": ("s", self._sni_status()),
            "WindowId": ("i", 0),
            "IconName": ("s", ""),
            "OverlayIconName": ("s", ""),
            "AttentionIconName": ("s", ""),
            "ItemIsMenu": ("b", False),
            "Menu": ("o", MENU_PATH),
        }.get(prop)
        return GLib.Variant(*simple) if simple else None

    def _sni_call(self, conn, sender, path, iface, method, params, invocation):
        if method == "Activate":
            self._open_folder()
        elif method == "SecondaryActivate":
            self._open_settings()
        invocation.return_value(None)

    # -- dbusmenu ------------------------------------------------------------

    def _items(self) -> list[tuple[int, dict]]:
        from gi.repository import GLib
        s, b = (lambda v: GLib.Variant("s", v)), (lambda v: GLib.Variant("b", v))
        return [
            (MENU_STATUS, {"label": s(self.text), "enabled": b(False)}),
            (100, {"type": s("separator")}),
            (MENU_OPEN, {"label": s("Open Google Drive Folder")}),
            (MENU_SETTINGS, {"label": s("GuiDrive Settings…")}),
            (101, {"type": s("separator")}),
            (MENU_DISCONNECT, {"label": s("Disconnect")}),
        ]

    def _layout(self):
        from gi.repository import GLib
        children = [GLib.Variant("(ia{sv}av)", (item_id, props, []))
                    for item_id, props in self._items()]
        root = (0, {"children-display": GLib.Variant("s", "submenu")}, children)
        return GLib.Variant("(u(ia{sv}av))", (self.revision, root))

    def _menu_get(self, conn, sender, path, iface, prop):
        from gi.repository import GLib
        return {
            "Version": GLib.Variant("u", 3),
            "TextDirection": GLib.Variant("s", "ltr"),
            "Status": GLib.Variant("s", "normal"),
            "IconThemePath": GLib.Variant("as", []),
        }.get(prop)

    def _menu_call(self, conn, sender, path, iface, method, params, invocation):
        from gi.repository import GLib
        args = params.unpack()
        if method == "GetLayout":
            invocation.return_value(self._layout())
        elif method == "GetGroupProperties":
            ids = set(args[0])
            props = [(i, p) for i, p in self._items() if not ids or i in ids]
            invocation.return_value(GLib.Variant("(a(ia{sv}))", (props,)))
        elif method == "GetProperty":
            item = dict(self._items()).get(args[0], {})
            invocation.return_value(GLib.Variant("(v)", (item.get(args[1], GLib.Variant("s", "")),)))
        elif method == "Event":
            if args[1] == "clicked":
                self._on_menu_item(args[0])
            invocation.return_value(None)
        elif method == "EventGroup":
            for item_id, event_id, _data, _ts in args[0]:
                if event_id == "clicked":
                    self._on_menu_item(item_id)
            invocation.return_value(GLib.Variant("(ai)", ([],)))
        elif method == "AboutToShow":
            invocation.return_value(GLib.Variant("(b)", (False,)))
        elif method == "AboutToShowGroup":
            invocation.return_value(GLib.Variant("(aiai)", ([], [])))
        else:
            invocation.return_dbus_error("org.freedesktop.DBus.Error.UnknownMethod", method)

    def _on_menu_item(self, item_id: int) -> None:
        if item_id == MENU_OPEN:
            self._open_folder()
        elif item_id == MENU_SETTINGS:
            self._open_settings()
        elif item_id == MENU_DISCONNECT:
            self._disconnect()

    # -- actions -------------------------------------------------------------

    @staticmethod
    def _spawn(cmd: list[str]) -> None:
        try:
            subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
        except OSError as e:
            log.warning("could not run %s: %s", cmd[0], e)

    def _open_folder(self) -> None:
        self._spawn(["xdg-open", str(self.mountpoint)])

    def _open_settings(self) -> None:
        exe = shutil.which("guidrive")
        self._spawn([exe] if exe else [sys.executable, "-m", "guidrive"])

    def _disconnect(self) -> None:
        def run():
            r = subprocess.run(["fusermount3", "-u", str(self.mountpoint)],
                               capture_output=True, text=True)
            if r.returncode != 0:
                from .notify import notify
                notify("Can’t disconnect Google Drive",
                       "Files in the Drive folder are still in use. Close them and try again.")
        threading.Thread(target=run, daemon=True).start()
