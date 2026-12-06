"""Keep-offline folders, starting offline, upload progress and the Trash folder."""

from __future__ import annotations

import json
import os

import pytest

from guidrive import fs as gfs

from .fake_drive import FakeDrive
from .test_fs import _mount, _unmount, _wait


def _ids(drive, parent="root0000"):
    return {name: m["id"] for name, m in drive.children_named(parent).items()}


def _status(mp):
    return json.loads((mp.parent / "status.json").read_text())


# --------------------------------------------------------------------------- keep offline

def _drive_with_projects():
    drive = FakeDrive()
    projects = drive.add_folder("Projects")
    sub = drive.add_folder("Sub", parent=projects)
    a = drive.add_file("a.bin", os.urandom(gfs.CHUNK + 10), parent=projects)
    b = drive.add_file("b.txt", b"bee", parent=sub)
    drive.add_file("Plan", mime="application/vnd.google-apps.document", parent=projects)
    other = drive.add_file("other.txt", b"not pinned")
    return drive, {"a": a, "b": b, "other": other}


def test_pinned_folder_is_downloaded_without_being_opened(tmp_path):
    drive, ids = _drive_with_projects()
    pins = ["Projects"]
    mp, t = _mount(tmp_path, drive, pins_provider=lambda: pins, pin_interval=0.2,
                   google_docs="office")
    try:
        _wait(lambda: any(p["path"] == "Projects" and p["files"] == 3 and p["cached"] == 3
                          for p in _status(mp)["pins"]), timeout=10)
        fetched = {c[0] for c in drive.download_calls}
        assert {ids["a"], ids["b"]} <= fetched
        assert ids["other"] not in fetched
        # Fully cached now: reading needs no further downloads, even offline.
        drive.offline = True
        assert (mp / "Projects" / "Sub" / "b.txt").read_bytes() == b"bee"
        assert len((mp / "Projects" / "a.bin").read_bytes()) == gfs.CHUNK + 10
    finally:
        drive.offline = False
        _unmount(mp, t)


def test_unknown_pin_is_reported(tmp_path):
    drive = FakeDrive()
    mp, t = _mount(tmp_path, drive, pins_provider=lambda: ["Nope"], pin_interval=0.2)
    try:
        _wait(lambda: _status(mp)["pins"] == [
            {"path": "Nope", "files": 0, "cached": 0, "bytes": 0, "error": "Not found"}])
    finally:
        _unmount(mp, t)


def test_pinned_files_survive_cache_eviction(tmp_path):
    drive, ids = _drive_with_projects()
    mp, t = _mount(tmp_path, drive, pins_provider=lambda: ["Projects"], pin_interval=0.2)
    try:
        _wait(lambda: any(p["cached"] == p["files"] == 2 for p in _status(mp)["pins"]), 10)
        ops_cache = next(iter((tmp_path / "cache" / "content").glob(f"{ids['a']}.data")))
        from guidrive.fs import ContentCache
        cache = ContentCache(tmp_path / "cache", max_bytes=1)  # absurdly small limit
        cache.evict(protected={ids["a"], ids["b"]})
        assert ops_cache.exists()
    finally:
        _unmount(mp, t)


def test_starts_offline_from_saved_structure(tmp_path):
    drive, ids = _drive_with_projects()
    mp, t = _mount(tmp_path, drive)
    assert (mp / "Projects" / "Sub" / "b.txt").read_bytes() == b"bee"
    _unmount(mp, t)  # saves the folder structure
    assert (tmp_path / "cache" / "tree.json").exists()

    drive.offline = True
    (tmp_path / "mnt").rmdir()
    mp, t = _mount(tmp_path, drive)
    try:
        assert "Projects" in os.listdir(mp)
        assert (mp / "Projects" / "Sub" / "b.txt").read_bytes() == b"bee"  # from cache
        with pytest.raises(OSError):
            (mp / "other.txt").read_bytes()  # never downloaded
        drive.offline = False
        _wait(lambda: (mp / "other.txt").read_bytes() == b"not pinned", timeout=10)
    finally:
        drive.offline = False
        _unmount(mp, t)


# --------------------------------------------------------------------------- upload progress

def test_upload_progress_is_reported(tmp_path):
    drive = FakeDrive()
    drive.upload_delay = 0.4
    mp, t = _mount(tmp_path, drive)
    try:
        seen = []
        (mp / "big.bin").write_bytes(os.urandom(4_000_000))
        def check():
            st = _status(mp)
            if st["uploading"]:
                seen.append((st["upload_sent"], st["upload_total"]))
            return not st["uploading"] and len(seen) >= 2
        _wait(check, timeout=10)
        assert all(total == 4_000_000 for _, total in seen)
        assert any(0 < sent < total for sent, total in seen)  # partial progress was visible
    finally:
        _unmount(mp, t)


def test_describe_shows_percentages():
    from guidrive.tray import describe
    state, text = describe({"uploading": ["video.mp4"], "upload_sent": 50_000_000,
                            "upload_total": 200_000_000})
    assert state == "sync" and "25%" in text and "200.0 MB" in text
    state, text = describe({"pins": [{"path": "P", "files": 10, "cached": 4, "bytes": 1}]})
    assert text == "Making files available offline: 4 of 10"


# --------------------------------------------------------------------------- trash

def test_trash_folder_restore_and_delete_forever(tmp_path):
    drive = FakeDrive()
    docs = drive.add_folder("Documents")
    old = drive.add_file("old.txt", b"old", parent=docs)
    folder = drive.add_folder("Old folder")
    drive.add_file("inside.txt", b"inside", parent=folder)
    mp, t = _mount(tmp_path, drive)
    try:
        # Deleting normally puts items in the Trash folder.
        (mp / "Documents" / "old.txt").unlink()
        _wait(lambda: "old.txt" in os.listdir(mp / "Trash"))
        assert (mp / "Trash" / "old.txt").read_bytes() == b"old"  # still readable
        with pytest.raises(PermissionError):
            (mp / "Trash" / "old.txt").write_bytes(b"x")

        # Moving it out restores it (to any folder).
        os.rename(mp / "Trash" / "old.txt", mp / "old.txt")
        assert drive.files[old]["trashed"] is False
        assert drive.files[old]["parents"] == ["root0000"]
        assert (mp / "old.txt").read_bytes() == b"old"
        _wait(lambda: "old.txt" not in os.listdir(mp / "Trash"))

        # Moving into Trash trashes; a trashed folder can be browsed.
        os.rename(mp / "Old folder", mp / "Trash" / "Old folder")
        assert drive.files[folder]["trashed"] is True
        _wait(lambda: os.listdir(mp / "Trash" / "Old folder") == ["inside.txt"])

        # Deleting inside the Trash is permanent.
        import shutil
        shutil.rmtree(mp / "Trash" / "Old folder")
        assert folder in drive.deleted and folder not in drive.files
        assert "Old folder" not in os.listdir(mp / "Trash")
    finally:
        _unmount(mp, t)


def test_restore_never_overwrites(tmp_path):
    drive = FakeDrive()
    drive.add_file("same.txt", b"current")
    gone = drive.add_file("same.txt", b"older")
    drive.trash(gone)
    mp, t = _mount(tmp_path, drive)
    try:
        with pytest.raises(FileExistsError):
            os.rename(mp / "Trash" / "same.txt", mp / "same.txt")
        os.rename(mp / "Trash" / "same.txt", mp / "same (restored).txt")
        assert (mp / "same (restored).txt").read_bytes() == b"older"
        assert drive.files[gone]["name"] == "same (restored).txt"
    finally:
        _unmount(mp, t)
