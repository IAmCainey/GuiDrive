"""Tray icon helpers (no D-Bus needed)."""

from guidrive.tray import ICON_SIZES, _load_pixmaps, describe


def test_describe_priorities():
    assert describe({}) == ("idle", "Up to date")
    assert describe({"downloading": ["a.mp4"]})[0] == "sync"
    assert describe({"uploading": ["a", "b"]}) == ("sync", "Uploading 2 files…")
    assert describe({"online": False, "uploading": ["a"]})[0] == "offline"
    assert describe({"online": False, "failed": [{"name": "x", "error": "e"}]})[0] == "error"


def test_icons_render_for_every_state():
    for state in ("idle", "sync", "offline", "error"):
        pixmaps = _load_pixmaps(state)
        assert [(w, h) for w, h, _ in pixmaps] == [(s, s) for s in ICON_SIZES]
        for w, h, data in pixmaps:
            assert len(data) == w * h * 4
            assert any(data[0::4])  # not fully transparent
