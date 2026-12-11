"""`guidrive-mount`: mount Google Drive at a folder (runs in the foreground)."""

from __future__ import annotations

import argparse
import logging
import logging.handlers
import os
import resource
import sys
import time
from pathlib import Path

from .auth import AuthError, TokenStore
from .config import CACHE_DIR, LOG_FILE, STATE_DIR, STATUS_FILE, Config, is_mounted


def _setup_logging(debug: bool) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    handlers: list[logging.Handler] = [
        logging.handlers.RotatingFileHandler(LOG_FILE, maxBytes=2 << 20, backupCount=2),
    ]
    if sys.stderr and sys.stderr.isatty():
        handlers.append(logging.StreamHandler())
    logging.basicConfig(
        level=logging.DEBUG if debug else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=handlers,
    )
    logging.getLogger("urllib3").setLevel(logging.WARNING)


def _raise_open_file_limit() -> None:
    """The usual soft limit (1024) is low for a filesystem with many programs using it."""
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    want = 65536 if hard == resource.RLIM_INFINITY else min(65536, hard)
    if soft != resource.RLIM_INFINITY and soft < want:
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (want, hard))
        except (OSError, ValueError) as e:
            logging.getLogger("guidrive").warning("could not raise the open-file limit: %s", e)


LOGIN_KEYRING_WAIT = 300  # seconds


def main(argv: list[str] | None = None) -> int:
    cfg = Config.load()
    ap = argparse.ArgumentParser(prog="guidrive-mount", description="Mount Google Drive as a folder.")
    ap.add_argument("mountpoint", nargs="?", default=str(cfg.mount_point),
                    help=f"folder to mount at (default: {cfg.mount_point})")
    ap.add_argument("--debug", action="store_true", help="verbose logging and FUSE debug output")
    ap.add_argument("--no-tray", action="store_true", help="don't show a system tray icon")
    ap.add_argument("--at-login", action="store_true",
                    help="started at login: wait for the keyring and the internet instead "
                         "of giving up")
    args = ap.parse_args(argv)
    _setup_logging(args.debug)
    log = logging.getLogger("guidrive")
    _raise_open_file_limit()

    mountpoint = Path(os.path.expanduser(args.mountpoint))
    if is_mounted(mountpoint):
        if args.at_login:
            return 0  # already connected
        print(f"{mountpoint} is already mounted.", file=sys.stderr)
        return 1

    # At login the keyring may not be running or unlocked yet: keep asking for a while.
    deadline = time.monotonic() + (LOGIN_KEYRING_WAIT if args.at_login else 0)
    creds = TokenStore().load()
    if creds is None and args.at_login:
        log.info("waiting for the keyring to provide the Google sign-in")
    while creds is None and time.monotonic() < deadline:
        time.sleep(3)
        creds = TokenStore().load()
    if creds is None:
        log.error("not signed in (no Google sign-in found in the keyring)")
        print("Not signed in. Open GuiDrive and sign in with Google first.", file=sys.stderr)
        return 2
    mountpoint.mkdir(parents=True, exist_ok=True)

    # Imported late so `--help` and the sign-in check work without libfuse.
    from .drive import DriveClient, OfflineError
    from .fs import DriveFS, run

    def connect() -> DriveFS:
        return DriveFS(
            DriveClient(creds),
            CACHE_DIR,
            cache_max_bytes=int(cfg["cache_max_mb"]) * 2**20,
            poll_interval=float(cfg["poll_interval"]),
            google_docs=str(cfg["google_docs"]),
            show_shared=bool(cfg["show_shared"]),
            show_trash=bool(cfg["show_trash"]),
            status_path=STATUS_FILE,
            # Re-read each time so folders pinned in the app apply without reconnecting.
            pins_provider=lambda: Config.load().get("offline_folders", []),
        )

    try:
        while True:
            try:
                fs = connect()
                break
            except OfflineError:
                # No internet yet and nothing saved to start offline from.
                if not args.at_login:
                    raise
                log.info("no internet connection yet; trying again in 15 s")
                time.sleep(15)
    except AuthError as e:
        log.error("%s", e)
        print(e, file=sys.stderr)
        return 3
    except Exception as e:
        log.exception("could not connect to Google Drive")
        print(f"Could not connect to Google Drive: {e}", file=sys.stderr)
        return 4

    tray = None
    if cfg.get("tray_icon", True) and not args.no_tray:
        from .tray import TrayIcon
        tray = TrayIcon(mountpoint, creds.email)
        fs.status.listeners.append(tray.update)
        tray.start()

    # libfuse installs SIGINT/SIGTERM handlers that unmount cleanly.
    log.info("mounting %s for %s", mountpoint, creds.email or "account")
    try:
        how = run(fs, str(mountpoint), debug=args.debug)
    finally:
        if tray:
            tray.stop()
    if how == "stopped":
        log.info("disconnected %s (stopped by the system, e.g. logout or shutdown)", mountpoint)
    else:
        log.info("unmounted %s", mountpoint)
    return 0


if __name__ == "__main__":
    sys.exit(main())
