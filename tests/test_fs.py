"""End-to-end tests: mount DriveFS backed by FakeDrive and use it with ordinary file I/O."""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time

import pytest

from guidrive import fs as gfs  # selects libfuse3 before mfusepy loads
from guidrive.config import is_mounted

from .fake_drive import FakeDrive

pytestmark = pytest.mark.skipif(not os.path.exists("/dev/fuse") or not shutil.which("fusermount3"),
                                reason="FUSE not available")


def _mount(tmp_path, drive, **fs_options):
    mp = tmp_path / "mnt"
    mp.mkdir()
    ops = gfs.DriveFS(drive, tmp_path / "cache", poll_interval=0.3,
                      status_path=tmp_path / "status.json", **fs_options)
    t = threading.Thread(target=gfs.run, args=(ops, str(mp)),
                         kwargs={"fsname": "guidrive-test", "subtype": "guidrive-test"}, daemon=True)
    t.start()
    for _ in range(100):
        if is_mounted(mp):
            break
        time.sleep(0.05)
    assert is_mounted(mp), "mount did not come up"
    return mp, t


def _unmount(mp, t):
    subprocess.run(["fusermount3", "-u", "-z", str(mp)], check=False)
    t.join(5)


@pytest.fixture
def mounted(tmp_path):
    drive = FakeDrive()
    docs = drive.add_folder("Documents")
    drive.add_file("hello.txt", b"hello world\n")
    drive.add_file("notes.md", b"# notes\n", parent=docs)
    drive.add_file("Budget", mime="application/vnd.google-apps.spreadsheet",
                   webViewLink="https://docs.google.com/spreadsheets/d/x")
    drive.add_file("dup.txt", b"first")
    drive.add_file("dup.txt", b"second")
    drive.add_file("a/b.txt", b"slash")
    big = os.urandom(3 * gfs.CHUNK + 1234)
    drive.add_file("big.bin", big, mime="application/octet-stream")
    mp, t = _mount(tmp_path, drive)
    yield drive, mp, big
    _unmount(mp, t)


def test_listing_and_names(mounted):
    drive, mp, _ = mounted
    names = set(os.listdir(mp))
    assert {"Documents", "hello.txt", "Budget.gsheet.html", "big.bin",
            "Shared with me"} <= names
    assert "Shared drives" not in names  # hidden: this account has no shared drives
    assert "a／b.txt" in names  # "/" in a Drive name
    dups = {n for n in names if n.startswith("dup")}
    assert "dup.txt" in dups and len(dups) == 2
    assert (mp / "dup.txt").read_bytes() == b"first"  # oldest keeps the plain name
    assert os.listdir(mp / "Documents") == ["notes.md"]
    assert (mp / "Documents").is_dir()


def test_read_small_and_native(mounted):
    _, mp, _ = mounted
    assert (mp / "hello.txt").read_bytes() == b"hello world\n"
    html = (mp / "Budget.gsheet.html").read_text()
    assert "https://docs.google.com/spreadsheets/d/x" in html
    assert not os.access(mp / "Budget.gsheet.html", os.W_OK)


def test_lazy_partial_read(mounted):
    drive, mp, big = mounted
    with open(mp / "big.bin", "rb") as f:
        f.seek(2 * gfs.CHUNK + 10)
        assert f.read(100) == big[2 * gfs.CHUNK + 10: 2 * gfs.CHUNK + 110]
    # Only the chunk containing the bytes read was downloaded.
    assert {c[1] for c in drive.download_calls} == {2 * gfs.CHUNK}
    assert (mp / "big.bin").read_bytes() == big
    assert os.stat(mp / "big.bin").st_size == len(big)


def test_create_write_and_upload(mounted):
    drive, mp, _ = mounted
    (mp / "Documents" / "new.txt").write_bytes(b"fresh content")
    deadline = time.time() + 5
    while time.time() < deadline and "new.txt" not in drive.children_named(
            drive.children_named("root0000")["Documents"]["id"]):
        time.sleep(0.05)
    docs_id = drive.children_named("root0000")["Documents"]["id"]
    meta = drive.children_named(docs_id)["new.txt"]
    for _ in range(100):
        if drive.content.get(meta["id"]) == b"fresh content":
            break
        time.sleep(0.05)
    assert drive.content[meta["id"]] == b"fresh content"
    assert (mp / "Documents" / "new.txt").read_bytes() == b"fresh content"


def test_modify_existing_append_and_truncate(mounted):
    drive, mp, _ = mounted
    fid = drive.children_named("root0000")["hello.txt"]["id"]
    with open(mp / "hello.txt", "ab") as f:
        f.write(b"more\n")
    _wait(lambda: drive.content[fid] == b"hello world\nmore\n")
    os.truncate(mp / "hello.txt", 5)
    _wait(lambda: drive.content[fid] == b"hello")
    assert (mp / "hello.txt").read_bytes() == b"hello"
    with open(mp / "hello.txt", "wb") as f:
        f.write(b"replaced")
    _wait(lambda: drive.content[fid] == b"replaced")


def test_mkdir_rename_delete(mounted):
    drive, mp, _ = mounted
    (mp / "Folder").mkdir()
    (mp / "Folder" / "x.txt").write_bytes(b"x")
    (mp / "Folder" / "x.txt").rename(mp / "Documents" / "y.txt")
    assert (mp / "Documents" / "y.txt").read_bytes() == b"x"
    assert os.listdir(mp / "Folder") == []
    docs_id = drive.children_named("root0000")["Documents"]["id"]
    assert "y.txt" in drive.children_named(docs_id)
    with pytest.raises(OSError):
        (mp / "Documents").rmdir()  # not empty
    (mp / "Folder").rmdir()
    (mp / "Documents" / "y.txt").unlink()
    assert "y.txt" not in os.listdir(mp / "Documents")
    assert "Folder" not in os.listdir(mp)
    assert "y.txt" not in drive.children_named(docs_id)


def test_rename_over_existing(mounted):
    drive, mp, _ = mounted
    (mp / "one.txt").write_bytes(b"1")
    (mp / "two.txt").write_bytes(b"2")
    os.replace(mp / "one.txt", mp / "two.txt")
    assert (mp / "two.txt").read_bytes() == b"1"
    assert "one.txt" not in os.listdir(mp)


def test_rename_native_keeps_title(mounted):
    drive, mp, _ = mounted
    (mp / "Budget.gsheet.html").rename(mp / "Budget 2027.gsheet.html")
    titles = drive.children_named("root0000")
    assert "Budget 2027" in titles


def test_remote_change_is_picked_up(mounted):
    drive, mp, _ = mounted
    assert (mp / "hello.txt").read_bytes() == b"hello world\n"
    drive.remote_edit(drive.children_named("root0000")["hello.txt"]["id"], b"edited elsewhere")
    _wait(lambda: (mp / "hello.txt").read_bytes() == b"edited elsewhere", timeout=5)


def test_statfs(mounted):
    _, mp, _ = mounted
    st = os.statvfs(mp)
    assert st.f_blocks * st.f_frsize == pytest.approx(15 * 10**9, rel=0.01)


def _wait(cond, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if cond():
                return
        except OSError:
            pass
        time.sleep(0.05)
    assert cond()
