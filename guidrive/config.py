"""Paths, settings and constants shared by the GUI and the mount process."""

from __future__ import annotations

import json
import os
from pathlib import Path

APP_ID = "io.github.IAmCainey.GuiDrive"
HOMEPAGE = "https://github.com/IAmCainey/GuiDrive"
ISSUES_URL = "https://github.com/IAmCainey/GuiDrive/issues"
# Keyring entries keep the original id so existing sign-ins keep working.
KEYRING_ID = "io.github.guidrive.GuiDrive"
APP_NAME = "GuiDrive"
VERSION = "0.5.2"

# OAuth client that ships with the app (see oauth_client.py). Users can override
# it with their own client from the GUI or with GUIDRIVE_CLIENT_ID / _SECRET.
try:
    from .oauth_client import CLIENT_ID as BUNDLED_CLIENT_ID
    from .oauth_client import CLIENT_SECRET as BUNDLED_CLIENT_SECRET
except ImportError:
    BUNDLED_CLIENT_ID = BUNDLED_CLIENT_SECRET = ""


def _xdg(var: str, fallback: str) -> Path:
    value = os.environ.get(var)
    return Path(value) if value else Path.home() / fallback


CONFIG_DIR = _xdg("XDG_CONFIG_HOME", ".config") / "guidrive"
CACHE_DIR = _xdg("XDG_CACHE_HOME", ".cache") / "guidrive"
STATE_DIR = _xdg("XDG_STATE_HOME", ".local/state") / "guidrive"
CONFIG_FILE = CONFIG_DIR / "config.json"
LOG_FILE = STATE_DIR / "mount.log"
STATUS_FILE = STATE_DIR / "status.json"
AUTOSTART_FILE = _xdg("XDG_CONFIG_HOME", ".config") / "autostart" / "guidrive-mount.desktop"

DEFAULTS: dict = {
    "client_id": "",
    "client_secret": "",
    "mount_point": str(Path.home() / "GoogleDrive"),
    "cache_max_mb": 4096,
    "poll_interval": 30,
    "google_docs": "link",   # "link", "office" or "opendocument"
    "show_shared": True,     # "Shared with me" and "Shared drives" folders
    "tray_icon": True,       # status icon in the system tray
    "show_trash": True,      # "Trash" folder for restoring deleted items
    "offline_folders": [],   # folders (relative to the mount point) kept downloaded
}


class Config(dict):
    """A dict that loads from and saves to CONFIG_FILE."""

    @classmethod
    def load(cls) -> "Config":
        cfg = cls(DEFAULTS)
        try:
            cfg.update(json.loads(CONFIG_FILE.read_text()))
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            pass  # unreadable config: fall back to defaults
        return cfg

    def save(self) -> None:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        tmp = CONFIG_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(self, indent=2))
        os.chmod(tmp, 0o600)
        tmp.replace(CONFIG_FILE)

    @property
    def mount_point(self) -> Path:
        return Path(os.path.expanduser(self["mount_point"]))


def oauth_client(cfg: Config) -> tuple[str, str]:
    """Return (client_id, client_secret): environment, then user config, then bundled."""
    env_id = os.environ.get("GUIDRIVE_CLIENT_ID")
    if env_id:
        return env_id, os.environ.get("GUIDRIVE_CLIENT_SECRET", "")
    if cfg.get("client_id"):
        return cfg["client_id"], cfg.get("client_secret", "")
    return BUNDLED_CLIENT_ID, BUNDLED_CLIENT_SECRET


def is_mounted(path: Path | str) -> bool:
    """True if `path` is a mount point, according to /proc/self/mountinfo."""
    target = os.path.realpath(path)
    try:
        with open("/proc/self/mountinfo", encoding="utf-8", errors="surrogateescape") as f:
            for line in f:
                fields = line.split()
                if len(fields) > 4 and _unescape(fields[4]) == target:
                    return True
    except OSError:
        pass
    return False


def _unescape(s: str) -> str:
    # mountinfo escapes space, tab, newline and backslash as \ooo octal
    out, i = [], 0
    while i < len(s):
        if s[i] == "\\" and i + 4 <= len(s) and s[i + 1 : i + 4].isdigit():
            out.append(chr(int(s[i + 1 : i + 4], 8)))
            i += 4
        else:
            out.append(s[i])
            i += 1
    return "".join(out)
