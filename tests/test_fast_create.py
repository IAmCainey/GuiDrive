"""New files are created locally (pre-generated ids) and uploaded in the background."""

from __future__ import annotations

import os
import shutil
import threading
import time

from .fake_drive import FakeDrive
from .test_fs import _mount, _unmount, _wait


def _named(drive, name):
    return [m for m in drive.files.values() if m["name"] == name and not m["trashed"]]


def _slow_uploads(drive, gate: threading.Event):
    """Make uploads of new files wait until `gate` is set."""
    real = drive.upload_new

    def upload_new(*args, **kwargs):
        gate.wait(10)
        return real(*args, **kwargs)
    drive.upload_new = upload_new


def test_copying_many_files_does_not_wait_for_google(tmp_path):
    drive = FakeDrive()
    src = tmp_path / "src"
    (src / "sub").mkdir(parents=True)
    for i in range(15):
        (src / f"f{i}.pdf").write_bytes(os.urandom(50_000))
        (src / "sub" / f"g{i}.txt").write_bytes(b"note %d" % i)
    gate = threading.Event()
    _slow_uploads(drive, gate)
    mp, t = _mount(tmp_path, drive)
    try:
        _wait(lambda: drive.generated)
        start = time.monotonic()
        shutil.copytree(src, mp / "copied")
        took = time.monotonic() - start
        assert took < 3, f"copy waited for uploads ({took:.1f}s)"
        # Readable straight away, before anything reached Drive.
        assert (mp / "copied" / "f3.pdf").read_bytes() == (src / "f3.pdf").read_bytes()
        assert not _named(drive, "f3.pdf")
        gate.set()
        _wait(lambda: len([n for n in drive.create_calls if n.endswith((".pdf", ".txt"))]) == 30)
        for i in range(15):
            (m,) = _named(drive, f"g{i}.txt")
            assert drive.content[m["id"]] == b"note %d" % i
        # Files were created by their upload, not by a separate create call first.
        assert sorted(drive.upload_calls) == sorted(set(drive.upload_calls))
    finally:
        gate.set()
        _unmount(mp, t)


def test_rename_and_delete_before_upload(tmp_path):
    drive = FakeDrive()
    gate = threading.Event()
    _slow_uploads(drive, gate)
    mp, t = _mount(tmp_path, drive)
    try:
        _wait(lambda: drive.generated)
        (mp / "draft.txt").write_bytes(b"keep me")
        os.rename(mp / "draft.txt", mp / "final.txt")
        (mp / "gone.txt").write_bytes(b"delete me")
        (mp / "early.txt").write_bytes(b"x")
        start = time.monotonic()
        os.unlink(mp / "gone.txt")  # its upload may be under way: must not wait for it
        os.rename(mp / "early.txt", mp / "early2.txt")
        os.unlink(mp / "early2.txt")
        assert time.monotonic() - start < 2
        assert sorted(os.listdir(mp)) == ["Shared with me", "Trash", "final.txt"]
        gate.set()
        _wait(lambda: _named(drive, "final.txt")
              and drive.content.get(_named(drive, "final.txt")[0]["id"]) == b"keep me")
        time.sleep(0.5)
        _wait(lambda: not _named(drive, "gone.txt") and not _named(drive, "early.txt")
              and not _named(drive, "early2.txt"))
        assert not _named(drive, "draft.txt")
    finally:
        gate.set()
        _unmount(mp, t)


def test_partial_download_renamed_into_place(tmp_path):
    """Browsers and Dolphin write "name.part" and rename it when done."""
    drive = FakeDrive()
    mp, t = _mount(tmp_path, drive)
    try:
        _wait(lambda: drive.generated)
        (mp / "video.mp4.part").write_bytes(b"movie")
        os.rename(mp / "video.mp4.part", mp / "video.mp4")
        _wait(lambda: _named(drive, "video.mp4")
              and drive.content.get(_named(drive, "video.mp4")[0]["id"]) == b"movie")
        assert "video.mp4.part" not in drive.create_calls
    finally:
        _unmount(mp, t)


def test_modification_time_set_after_copy_is_kept(tmp_path):
    drive = FakeDrive()
    mp, t = _mount(tmp_path, drive)
    try:
        _wait(lambda: drive.generated)
        (mp / "old.txt").write_bytes(b"x")
        os.utime(mp / "old.txt", (1_600_000_000, 1_600_000_000))  # like cp -p / Dolphin
        _wait(lambda: _named(drive, "old.txt")
              and _named(drive, "old.txt")[0]["modifiedTime"].startswith("2020-09-13"))
        assert int(os.stat(mp / "old.txt").st_mtime) == 1_600_000_000
    finally:
        _unmount(mp, t)


def test_falls_back_when_ids_are_unavailable(tmp_path):
    drive = FakeDrive()
    drive.generate_ids_enabled = False
    sd = drive.add_shared_drive("Team")
    mp, t = _mount(tmp_path, drive)
    try:
        (mp / "plain.txt").write_bytes(b"a")
        _wait(lambda: _named(drive, "plain.txt") and drive.content.get(_named(drive, "plain.txt")[0]["id"]) == b"a")
    finally:
        _unmount(mp, t)
    drive2 = FakeDrive()
    sd = drive2.add_shared_drive("Team")
    (tmp_path / "2").mkdir()
    mp, t = _mount(tmp_path / "2", drive2)
    try:
        _wait(lambda: drive2.generated)
        (mp / "Shared drives" / "Team" / "team.txt").write_bytes(b"b")
        _wait(lambda: _named(drive2, "team.txt"))
        (m,) = _named(drive2, "team.txt")
        assert m["id"].startswith("n") and m["parents"] == [sd]  # normal create in shared drives
        _wait(lambda: drive2.content.get(m["id"]) == b"b")
    finally:
        _unmount(mp, t)


def _slow_updates(drive, gate: threading.Event):
    real = drive.update

    def update(*args, **kwargs):
        gate.wait(10)
        return real(*args, **kwargs)
    drive.update = update


def test_moving_files_does_not_wait_for_google(tmp_path):
    drive = FakeDrive()
    src = drive.add_folder("Inbox")
    dst = drive.add_folder("Notes")
    for i in range(10):
        drive.add_file(f"n{i}.md", b"note %d" % i, parent=src)
    gate = threading.Event()
    _slow_updates(drive, gate)
    mp, t = _mount(tmp_path, drive, dir_ttl=0.2)
    try:
        names = sorted(os.listdir(mp / "Inbox"))
        start = time.monotonic()
        for n in names:
            os.rename(mp / "Inbox" / n, mp / "Notes" / n)
        os.rename(mp / "Notes" / "n0.md", mp / "Notes" / "renamed.md")
        assert time.monotonic() - start < 2, "moves waited for Google"
        # Listings keep showing the local result, even after they are refreshed from Drive.
        time.sleep(0.5)
        assert os.listdir(mp / "Inbox") == []
        assert sorted(os.listdir(mp / "Notes")) == sorted(["renamed.md"] + names[1:])
        assert (mp / "Notes" / "renamed.md").read_bytes() == b"note 0"
        gate.set()
        _wait(lambda: all(m["parents"] == [dst] for m in drive.files.values()
                          if m["name"].endswith(".md")))
        _wait(lambda: _named(drive, "renamed.md"))
        time.sleep(0.5)
        assert sorted(os.listdir(mp / "Notes")) == sorted(["renamed.md"] + names[1:])
    finally:
        gate.set()
        _unmount(mp, t)


def test_refused_move_is_undone(tmp_path):
    from guidrive.drive import DriveError
    drive = FakeDrive()
    a = drive.add_folder("A")
    drive.add_folder("B")
    drive.add_file("x.txt", b"x", parent=a)

    def refuse(*args, **kwargs):
        raise DriveError("update: HTTP 403 forbidden", 403)
    drive.update = refuse
    mp, t = _mount(tmp_path, drive, dir_ttl=0.2)
    try:
        os.rename(mp / "A" / "x.txt", mp / "B" / "x.txt")
        _wait(lambda: os.listdir(mp / "A") == ["x.txt"] and os.listdir(mp / "B") == [])
    finally:
        _unmount(mp, t)
