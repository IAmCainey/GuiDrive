"""Desktop notifications from the mount process (org.freedesktop.Notifications over D-Bus)."""

from __future__ import annotations

import logging
import threading

from .config import APP_ID, APP_NAME

log = logging.getLogger(__name__)
_bus = None
_lock = threading.Lock()


def notify(summary: str, body: str = "", urgency: int = 1) -> None:
    """Show a desktop notification; never raises. urgency: 0 low, 1 normal, 2 critical."""
    global _bus
    try:
        from gi.repository import Gio, GLib
        with _lock:
            if _bus is None:
                _bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        _bus.call(
            "org.freedesktop.Notifications", "/org/freedesktop/Notifications",
            "org.freedesktop.Notifications", "Notify",
            GLib.Variant("(susssasa{sv}i)", (
                APP_NAME, 0, APP_ID, summary, body, [],
                {"urgency": GLib.Variant("y", urgency),
                 "desktop-entry": GLib.Variant("s", APP_ID)},
                -1)),
            None, Gio.DBusCallFlags.NONE, 5000, None, None, None)
    except Exception as e:  # no session bus, no notification daemon, no gi...
        log.debug("notification failed: %s", e)
