"""Tests for shared folders, local temp files, safe-save renames, conflicts, exports, offline."""

from __future__ import annotations

import json
import os

import pytest

from .fake_drive import FakeDrive
from .test_fs import _mount, _unmount, _wait, mounted  # noqa: F401  (fixture)


def _ids(drive, parent="root0000"):
    return {name: m["id"] for name, m in drive.children_named(parent).items()}


def test_shared_with_me_and_shared_drives(tmp_path):
    drive = FakeDrive()
    drive.add_file("from-alice.pdf", b"%PDF", parent="alices-folder", sharedWithMe=True)
    shared_dir = drive.add_folder("Team stuff", parent="alices-folder", sharedWithMe=True)
    drive.add_file("inside.txt", b"inside", parent=shared_dir)
    sd = drive.add_shared_drive("Engineering")
    drive.add_file("spec.md", b"# spec", parent=sd)
    mp, t = _mount(tmp_path, drive)
    try:
        assert sorted(os.listdir(mp / "Shared with me")) == ["Team stuff", "from-alice.pdf"]
        assert (mp / "Shared with me" / "from-alice.pdf").read_bytes() == b"%PDF"
        assert (mp / "Shared with me" / "Team stuff" / "inside.txt").read_bytes() == b"inside"
        assert os.listdir(mp / "Shared drives") == ["Engineering"]
        assert (mp / "Shared drives" / "Engineering" / "spec.md").read_bytes() == b"# spec"
        with pytest.raises(PermissionError):
            (mp / "Shared with me" / "new.txt").write_bytes(b"x")
        (mp / "Shared drives" / "Engineering" / "new.txt").write_bytes(b"x")
        _wait(lambda: drive.content.get(_ids(drive, sd).get("new.txt")) == b"x")
    finally:
        _unmount(mp, t)


def test_shared_drives_folder_appears_when_a_drive_is_added(tmp_path, monkeypatch):
    from guidrive import fs as gfs
    monkeypatch.setattr(gfs.DriveFS, "SHARED_DRIVES_RECHECK", 0)  # no 10-minute wait
    drive = FakeDrive()
    mp, t = _mount(tmp_path, drive, dir_ttl=0.2)
    try:
        assert "Shared drives" not in os.listdir(mp)
        assert not (mp / "Shared drives").exists()
        drive.add_shared_drive("Engineering")
        _wait(lambda: "Shared drives" in os.listdir(mp))
        assert os.listdir(mp / "Shared drives") == ["Engineering"]
    finally:
        _unmount(mp, t)


def test_real_folder_named_like_virtual_one(tmp_path):
    drive = FakeDrive()
    drive.add_folder("Shared with me")
    mp, t = _mount(tmp_path, drive)
    try:
        names = os.listdir(mp)
        assert "Shared with me" in names
        assert any(n.startswith("Shared with me [") for n in names)
    finally:
        _unmount(mp, t)


def test_shared_folders_can_be_hidden(tmp_path):
    mp, t = _mount(tmp_path, FakeDrive(), show_shared=False)
    try:
        assert os.listdir(mp) == ["Trash"]
    finally:
        _unmount(mp, t)


def test_lock_files_stay_local(mounted):  # noqa: F811
    drive, mp, _ = mounted
    lock = mp / ".~lock.hello.txt#"
    lock.write_text("user,host")
    assert lock.read_text() == "user,host"
    assert ".~lock.hello.txt#" in os.listdir(mp)
    lock.unlink()
    assert ".~lock.hello.txt#" not in os.listdir(mp)
    assert not any(n.startswith(".~lock") for n in _ids(drive))
    assert drive.upload_calls == []


def test_save_via_local_temp_keeps_file_id(mounted):  # noqa: F811
    drive, mp, _ = mounted
    before = _ids(drive)
    tmp = mp / ".goutputstream-ABC123"
    tmp.write_bytes(b"saved by gedit")
    os.replace(tmp, mp / "hello.txt")
    _wait(lambda: drive.content[before["hello.txt"]] == b"saved by gedit")
    assert _ids(drive) == before  # same file id, nothing created on Drive
    assert (mp / "hello.txt").read_bytes() == b"saved by gedit"
    assert ".goutputstream-ABC123" not in os.listdir(mp)


def test_save_via_remote_temp_keeps_file_id(mounted):  # noqa: F811
    drive, mp, _ = mounted
    hello = _ids(drive)["hello.txt"]
    tmp = mp / "hello.txt.Xa81"  # e.g. Qt's QSaveFile uses an ordinary-looking name
    tmp.write_bytes(b"saved by kate")
    os.replace(tmp, mp / "hello.txt")
    _wait(lambda: drive.content[hello] == b"saved by kate")
    assert _ids(drive)["hello.txt"] == hello
    assert "hello.txt.Xa81" not in _ids(drive)  # the temp file was trashed


def test_partial_download_is_uploaded_when_renamed(mounted):  # noqa: F811
    drive, mp, _ = mounted
    (mp / "movie.mp4.part").write_bytes(b"video-bytes")
    assert "movie.mp4.part" not in _ids(drive)
    os.rename(mp / "movie.mp4.part", mp / "movie.mp4")
    _wait(lambda: drive.content.get(_ids(drive).get("movie.mp4")) == b"video-bytes")
    assert (mp / "movie.mp4").read_bytes() == b"video-bytes"


def test_conflict_keeps_both_versions(mounted):  # noqa: F811
    drive, mp, _ = mounted
    hello = _ids(drive)["hello.txt"]
    with open(mp / "hello.txt", "ab") as f:
        f.write(b"local edit\n")
        drive.remote_edit(hello, b"remote edit\n")
    _wait(lambda: any("conflicted copy" in n for n in _ids(drive)))
    copy = next(n for n in _ids(drive) if "conflicted copy" in n)
    assert copy.startswith("hello (conflicted copy ") and copy.endswith(").txt")
    assert drive.content[_ids(drive)[copy]] == b"hello world\nlocal edit\n"
    assert drive.content[hello] == b"remote edit\n"  # the remote change was not overwritten
    _wait(lambda: (mp / "hello.txt").read_bytes() == b"remote edit\n")
    status_path = mp.parent / "status.json"
    _wait(lambda: json.loads(status_path.read_text())["conflicts"][0]["name"] == "hello.txt")


def test_no_conflict_for_own_successive_saves(mounted):  # noqa: F811
    drive, mp, _ = mounted
    for i in range(3):
        (mp / "hello.txt").write_bytes(f"v{i}".encode())
        _wait(lambda: drive.content[_ids(drive)["hello.txt"]] == f"v{i}".encode())
    assert not any("conflicted" in n for n in _ids(drive))


def test_google_docs_as_office_files(tmp_path):
    drive = FakeDrive()
    drive.add_file("Report", mime="application/vnd.google-apps.document")
    mp, t = _mount(tmp_path, drive, google_docs="office")
    try:
        assert "Report.docx" in os.listdir(mp)
        assert (mp / "Report.docx").read_bytes() == b"PK-fake-docx-bytes"
        assert os.stat(mp / "Report.docx").st_size == len(b"PK-fake-docx-bytes")
        assert not os.access(mp / "Report.docx", os.W_OK)
        (mp / "Report.docx").rename(mp / "Final report.docx")
        assert "Final report" in _ids(drive)
    finally:
        _unmount(mp, t)


def test_offline_serves_cached_data(mounted):  # noqa: F811
    drive, mp, big = mounted
    assert (mp / "hello.txt").read_bytes() == b"hello world\n"
    drive.offline = True
    _wait(lambda: not drive.online)  # the change poller notices
    assert "hello.txt" in os.listdir(mp)
    assert (mp / "hello.txt").read_bytes() == b"hello world\n"  # from the cache
    with pytest.raises(OSError):
        (mp / "big.bin").read_bytes()  # never downloaded
    drive.offline = False
    _wait(lambda: (mp / "big.bin").read_bytes() == big)


def test_status_file(mounted):  # noqa: F811
    drive, mp, _ = mounted
    status_path = mp.parent / "status.json"
    (mp / "s.txt").write_bytes(b"s")
    _wait(lambda: status_path.exists())
    status = json.loads(status_path.read_text())
    assert status["online"] is True and status["failed"] == []


def test_file_locking_works(mounted):  # noqa: F811
    """LibreOffice and others take POSIX/flock locks; these must not error."""
    import fcntl
    _, mp, _ = mounted
    with open(mp / "hello.txt", "r+b") as f:
        fcntl.lockf(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.lockf(f, fcntl.LOCK_UN)


def test_no_attribute_shadows_a_fuse_operation(mounted):  # noqa: F811
    from guidrive.fs import DriveFS
    from mfusepy import fuse_operations
    ops = {name for name, *_ in fuse_operations._fields_}
    fs_attrs = {k for k in vars(DriveFS.__new__(DriveFS)).keys()}
    # Instance attributes are only set in __init__; collect them from a real instance instead.
    import gc
    instances = [o for o in gc.get_objects() if isinstance(o, DriveFS)]
    for inst in instances:
        fs_attrs |= set(vars(inst))
    assert not (fs_attrs & ops), fs_attrs & ops
