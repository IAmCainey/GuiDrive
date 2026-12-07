"""File managers' trash (.Trash-1000 at the top of the drive) maps to Google Drive's trash."""

from __future__ import annotations

import os

from .fake_drive import FakeDrive
from .test_fs import _mount, _unmount, _wait

TRASH = ".Trash-1000"


def _meta(drive, name):
    return [m for m in drive.files.values() if m["name"] == name]


def _kio_trash(mp, rel):
    """What Dolphin/KIO does for "Move to Trash" on another filesystem."""
    top = mp / TRASH
    for d in (top, top / "files", top / "info"):
        if not d.exists():
            os.mkdir(d, 0o700)
    name = os.path.basename(rel)
    (top / "info" / f"{name}.trashinfo").write_text(
        f"[Trash Info]\nPath={rel}\nDeletionDate=2026-12-07T12:00:00\n")
    os.rename(mp / rel, top / "files" / name)


def test_move_to_trash_and_restore(tmp_path):
    drive = FakeDrive()
    docs = drive.add_folder("Docs")
    drive.add_file("old.txt", b"bye", parent=docs)
    mp, t = _mount(tmp_path, drive, dir_ttl=0.2)
    try:
        _kio_trash(mp, "Docs/old.txt")
        assert os.listdir(mp / "Docs") == []
        assert (mp / TRASH / "files" / "old.txt").read_bytes() == b"bye"
        assert os.stat(mp / TRASH).st_mode & 0o777 == 0o700
        _wait(lambda: _meta(drive, "old.txt")[0]["trashed"])
        # The trash folder never reaches Drive; nothing is uploaded for it.
        assert not _meta(drive, TRASH) and not _meta(drive, "old.txt.trashinfo")
        assert "old.txt" in os.listdir(mp / "Trash")  # GuiDrive's view of Drive's trash
        # Restore from the file manager's trash.
        os.rename(mp / TRASH / "files" / "old.txt", mp / "Docs" / "old.txt")
        os.unlink(mp / TRASH / "info" / "old.txt.trashinfo")
        _wait(lambda: not _meta(drive, "old.txt")[0]["trashed"])
        assert _meta(drive, "old.txt")[0]["parents"] == [docs]
        assert (mp / "Docs" / "old.txt").read_bytes() == b"bye"
        assert os.listdir(mp / TRASH / "files") == []
    finally:
        _unmount(mp, t)


def test_emptying_the_trash_keeps_files_in_drive_trash(tmp_path):
    drive = FakeDrive()
    folder = drive.add_folder("Project")
    drive.add_file("a.txt", b"a", parent=folder)
    drive.add_file("b.txt", b"b")
    mp, t = _mount(tmp_path, drive, dir_ttl=0.2)
    try:
        _kio_trash(mp, "Project")
        _kio_trash(mp, "b.txt")
        _wait(lambda: _meta(drive, "Project")[0]["trashed"] and _meta(drive, "b.txt")[0]["trashed"])
        _wait(lambda: os.listdir(mp / TRASH / "files" / "Project") == ["a.txt"])
        # "Empty Trash": delete everything inside .Trash-1000/files and info.
        os.unlink(mp / TRASH / "files" / "Project" / "a.txt")
        os.rmdir(mp / TRASH / "files" / "Project")
        os.unlink(mp / TRASH / "files" / "b.txt")
        for f in os.listdir(mp / TRASH / "info"):
            os.unlink(mp / TRASH / "info" / f)
        assert os.listdir(mp / TRASH / "files") == []
        assert drive.deleted == []  # never permanently deleted
        assert all(m["trashed"] for n in ("Project", "a.txt", "b.txt") for m in _meta(drive, n))
    finally:
        _unmount(mp, t)


def test_old_uploaded_trash_folder_moves_to_drive_trash(tmp_path):
    drive = FakeDrive()
    old = drive.add_folder(TRASH)
    files = drive.add_folder("files", parent=old)
    drive.add_file("gone.pdf", b"%PDF", parent=files)
    mp, t = _mount(tmp_path, drive, dir_ttl=0.2)
    try:
        assert TRASH not in os.listdir(mp)
        _wait(lambda: drive.files[old]["trashed"])
        assert drive.deleted == []
        drive.add_file("new.txt", b"n")
        _wait(lambda: "new.txt" in os.listdir(mp))
        _kio_trash(mp, "new.txt")  # a fresh, local-only trash folder is used now
        _wait(lambda: _meta(drive, "new.txt")[0]["trashed"])
        assert [m for m in _meta(drive, TRASH) if not m["trashed"]] == []
    finally:
        _unmount(mp, t)
