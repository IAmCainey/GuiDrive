"""`guidrive-mount`: mount Google Drive at a folder (runs in the foreground)."""

from __future__ import annotations

import argparse
import logging
import logging.handlers
import os
import sys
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


def main(argv: list[str] | None = None) -> int:
    cfg = Config.load()
    ap = argparse.ArgumentParser(prog="guidrive-mount", description="Mount Google Drive as a folder.")
    ap.add_argument("mountpoint", nargs="?", default=str(cfg.mount_point),
                    help=f"folder to mount at (default: {cfg.mount_point})")
    ap.add_argument("--debug", action="store_true", help="verbose logging and FUSE debug output")
    ap.add_argument("--no-tray", action="store_true", help="don't show a system tray icon")
    args = ap.parse_args(argv)
    _setup_logging(args.debug)
    log = logging.getLogger("guidrive")

    creds = TokenStore().load()
    if creds is None:
        print("Not signed in. Open GuiDrive and sign in with Google first.", file=sys.stderr)
        return 2

    mountpoint = Path(os.path.expanduser(args.mountpoint))
    if is_mounted(mountpoint):
        print(f"{mountpoint} is already mounted.", file=sys.stderr)
        return 1
    mountpoint.mkdir(parents=True, exist_ok=True)

    # Imported late so `--help` and the sign-in check work without libfuse.
    from .drive import DriveClient
    from .fs import DriveFS, run

    try:
        fs = DriveFS(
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
        run(fs, str(mountpoint), debug=args.debug)
    finally:
        if tray:
            tray.stop()
    log.info("unmounted %s", mountpoint)
    return 0


if __name__ == "__main__":
    sys.exit(main())
