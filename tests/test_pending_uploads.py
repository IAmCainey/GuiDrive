"""Files waiting for upload survive a kill, don't exhaust file descriptors, don't spam."""

from __future__ import annotations

import json
import os
import resource
import shutil
import threading
import time

import pytest

from guidrive import fs as gfs
from guidrive.drive import DriveError
from guidrive.pending import PendingUploads

from .fake_drive import FakeDrive
from .test_fs import _mount, _unmount, _wait


def _live(drive, name):
    return [m for m in drive.files.values() if m["name"] == name and not m["trashed"]]


def _content(drive, name):
    (m,) = _live(drive, name)
    return drive.content.get(m["id"])


def _block(drive, gate, *methods):
    real = {m: getattr(drive, m) for m in methods}
    for m in methods:
        setattr(drive, m, lambda *a, _r=real[m], **k: (gate.wait(20), _r(*a, **k))[1])

    def restore():
        for m, r in real.items():
            setattr(drive, m, r)
    return restore


def _killed_copy(tmp_path):
    """The cache exactly as a SIGKILL would leave it, in a new home for a second run."""
    second = tmp_path / "second"
    second.mkdir()
    shutil.copytree(tmp_path / "cache", second / "cache")
    return second


def test_killed_with_uploads_waiting_resumes(tmp_path):
    drive = FakeDrive()
    docs = drive.add_folder("Docs")
    drive.add_file("edit.txt", b"old", parent=docs)
    gate = threading.Event()
    restore = _block(drive, gate, "upload_new", "upload")
    mp, t = _mount(tmp_path, drive)
    try:
        _wait(lambda: drive.generated)
        for i in range(12):
            (mp / "Docs" / f"n{i}.bin").write_bytes(b"data %d" % i)
        os.utime(mp / "Docs" / "n11.bin", (1_600_000_000, 1_600_000_000))
        os.rename(mp / "Docs" / "n10.bin", mp / "Docs" / "renamed.bin")
        os.unlink(mp / "Docs" / "n9.bin")
        (mp / "Docs" / "edit.txt").write_bytes(b"new text")
        _wait(lambda: len(list((tmp_path / "cache" / "pending").glob("*.json"))) == 12)
        second = _killed_copy(tmp_path)
        drive2 = FakeDrive()
        drive2.files = json.loads(json.dumps(drive.files))
        drive2.content = dict(drive.content)
    finally:
        restore()
        gate.set()
        _unmount(mp, t)

    gate2 = threading.Event()
    _block(drive2, gate2, "upload_new", "upload")
    mp, t = _mount(second, drive2, cache_max_bytes=1)
    try:
        # Visible with their content before anything is uploaded.
        names = sorted(os.listdir(mp / "Docs"))
        assert names == sorted([f"n{i}.bin" for i in range(9)] + ["n11.bin", "renamed.bin", "edit.txt"])
        assert (mp / "Docs" / "n3.bin").read_bytes() == b"data 3"
        assert (mp / "Docs" / "edit.txt").read_bytes() == b"new text"
        gate2.set()
        _wait(lambda: not list((second / "cache" / "pending").glob("*.json")), timeout=10)
        for i in range(9):
            assert _content(drive2, f"n{i}.bin") == b"data %d" % i
        assert _content(drive2, "renamed.bin") == b"data 10"
        assert _content(drive2, "edit.txt") == b"new text"
        assert _live(drive2, "n11.bin")[0]["modifiedTime"].startswith("2020-09-13")
        assert all(m["parents"] == [docs] for m in drive2.files.values() if ".bin" in m["name"])
        assert not _live(drive2, "n9.bin")
    finally:
        gate2.set()
        _unmount(mp, t)


def test_many_waiting_files_do_not_stay_open(tmp_path):
    drive = FakeDrive()
    gate = threading.Event()
    _block(drive, gate, "upload_new")
    mp, t = _mount(tmp_path, drive)
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    try:
        _wait(lambda: drive.generated)
        before = len(os.listdir("/proc/self/fd"))
        resource.setrlimit(resource.RLIMIT_NOFILE, (before + 60, hard))
        for i in range(150):
            (mp / f"f{i}.txt").write_bytes(b"%d" % i)
        _wait(lambda: len(os.listdir("/proc/self/fd")) < before + 30)
        assert (mp / "f77.txt").read_bytes() == b"77"
        gate.set()
        _wait(lambda: len(drive.upload_calls) == 150, timeout=15)
        assert all(_content(drive, f"f{i}.txt") == b"%d" % i for i in range(150))
    finally:
        gate.set()
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
        _unmount(mp, t)


def test_cleanup_never_deletes_waiting_files(tmp_path):
    cache = tmp_path / "cache"
    c = gfs.ContentCache(cache, max_bytes=1)
    for name in ("wait", "done"):
        (c.dir / f"{name}.data").write_bytes(b"x" * 10_000)
    PendingUploads(cache).save("wait", {"account": "", "title": "w"})
    c.evict(protected=PendingUploads(cache).ids)
    assert (c.dir / "wait.data").exists() and not (c.dir / "done.data").exists()
    (c.dir / "done.data").write_bytes(b"x")
    gfs.clear_cache(cache)
    assert (c.dir / "wait.data").exists() and not (c.dir / "done.data").exists()


def test_cleanup_spares_files_copied_in_while_it_runs(tmp_path, monkeypatch):
    """0.5.2 blanked the start of (or emptied) files that arrived during a clean-up."""
    drive = FakeDrive()
    gate, cleaning, go = threading.Event(), threading.Event(), threading.Event()
    _block(drive, gate, "upload_new")
    real = gfs.ContentCache.evict

    def slow_evict(self, protected, *a, **k):  # `protected` is already decided here
        if not cleaning.is_set():
            cleaning.set()
            go.wait(10)
            self._last_evict = 0.0  # not skipped for running too soon after another
        return real(self, protected, *a, **k)
    mp, t = _mount(tmp_path, drive, cache_max_bytes=1)
    try:
        _wait(lambda: drive.generated)
        monkeypatch.setattr(gfs.ContentCache, "evict", slow_evict)
        trigger = threading.Thread(target=lambda: (mp / "trigger.txt").write_bytes(b"t"))
        trigger.start()
        assert cleaning.wait(10)
        (mp / "small.txt").write_bytes(b"small")       # finished during the clean-up
        with open(mp / "big.bin", "wb", buffering=0) as f:  # still being copied
            f.write(b"A" * 100_000)
            go.set()
            trigger.join(10)
            time.sleep(0.3)
            f.write(b"B" * 100_000)
        gate.set()
        _wait(lambda: len(drive.upload_calls) == 3, timeout=10)
        assert _content(drive, "small.txt") == b"small"
        assert _content(drive, "big.bin") == b"A" * 100_000 + b"B" * 100_000
    finally:
        go.set()
        gate.set()
        _unmount(mp, t)


def test_other_accounts_files_are_kept_but_not_uploaded(tmp_path):
    cache = tmp_path / "cache"
    c = gfs.ContentCache(cache, max_bytes=1 << 30)
    (c.dir / "abc.data").write_bytes(b"secret")
    PendingUploads(cache).save("abc", {"account": "someone@else", "title": "x.txt"})
    fs = gfs.DriveFS(FakeDrive(), cache)
    assert fs._resume == [] and (c.dir / "abc.data").exists() and "abc" in fs._protected_ids()


def test_offline_waits_quietly(tmp_path, monkeypatch):
    notices = []
    monkeypatch.setattr(gfs, "notify", lambda *a, **k: notices.append(a))
    monkeypatch.setattr(gfs.DriveFS, "OFFLINE_RETRY", 0.2)
    drive = FakeDrive()
    mp, t = _mount(tmp_path, drive)
    try:
        _wait(lambda: drive.generated)
        os.listdir(mp)
        drive.offline = True
        for i in range(20):
            (mp / f"o{i}.txt").write_bytes(b"%d" % i)
        time.sleep(1)
        assert json.loads((tmp_path / "status.json").read_text())["failed"] == []
        drive.offline = False
        _wait(lambda: len(drive.upload_calls) == 20, timeout=10)
        assert notices == []
    finally:
        drive.offline = False
        _unmount(mp, t)


def test_failures_give_one_notice(tmp_path, monkeypatch):
    notices = []
    monkeypatch.setattr(gfs, "notify", lambda *a, **k: notices.append(a))
    drive = FakeDrive()

    def refuse(*a, **k):
        raise DriveError("HTTP 403 storageQuotaExceeded", 403)
    real, drive.upload_new = drive.upload_new, refuse
    mp, t = _mount(tmp_path, drive)
    try:
        _wait(lambda: drive.generated)
        for i in range(20):
            (mp / f"q{i}.txt").write_bytes(b"x")
        _wait(lambda: len(json.loads((tmp_path / "status.json").read_text())["failed"]) == 20)
        assert len(notices) == 1
        assert len(list((tmp_path / "cache" / "pending").glob("*.json"))) == 20
    finally:
        drive.upload_new = real
        _unmount(mp, t)


def test_folder_deleted_on_drive_meanwhile(tmp_path):
    drive = FakeDrive()
    gone = drive.add_folder("Gone")
    gate = threading.Event()
    real = drive.upload_new

    def upload_new(fid, name, parent, *a, **k):
        gate.wait(10)
        if drive.files[parent]["trashed"]:
            from guidrive.drive import NotFound
            raise NotFound("parent", 404)
        return real(fid, name, parent, *a, **k)
    drive.upload_new = upload_new
    mp, t = _mount(tmp_path, drive)
    try:
        _wait(lambda: drive.generated)
        (mp / "Gone" / "keep.txt").write_bytes(b"keep")
        drive.trash(gone)
        gate.set()
        _wait(lambda: _live(drive, "keep.txt") and _content(drive, "keep.txt") == b"keep")
        assert _live(drive, "keep.txt")[0]["parents"] == ["root0000"]
    finally:
        gate.set()
        _unmount(mp, t)


def test_missing_data_is_never_uploaded_as_empty(tmp_path):
    c = gfs.ContentCache(tmp_path / "cache", max_bytes=1 << 30)
    with pytest.raises(FileNotFoundError):
        c.reopen_local("nothing", "v")


def test_closing_never_breaks_a_running_write(tmp_path):
    """Closing idle files while others read and write them must never hit a wrong file."""
    c = gfs.ContentCache(tmp_path / "cache", max_bytes=1 << 30)
    (c.dir / "a.data").write_bytes(b"")
    stop = threading.Event()
    errors = []

    def closer():
        while not stop.is_set():
            c.forget("a")
            os.close(os.open(os.devnull, os.O_RDONLY))  # reuse descriptor numbers
    threads = [threading.Thread(target=closer) for _ in range(3)]
    for th in threads:
        th.start()
    entry = c.reopen_local("a", "v")
    try:
        for i in range(3000):
            entry.write(b"%04d" % i, i * 4)
            if entry.read(i * 4, 4) != b"%04d" % i:
                errors.append(i)
    finally:
        stop.set()
        for th in threads:
            th.join()
    assert not errors
    assert (c.dir / "a.data").read_bytes() == b"".join(b"%04d" % i for i in range(3000))
