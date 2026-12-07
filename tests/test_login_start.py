"""guidrive-mount --at-login waits for the keyring and the internet."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from guidrive import mount
from guidrive.config import DEFAULTS
from guidrive.drive import OfflineError


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(mount, "_setup_logging", lambda debug: None)
    monkeypatch.setattr(mount.time, "sleep", lambda s: None)
    monkeypatch.setattr(mount, "is_mounted", lambda p: False)
    monkeypatch.setattr(mount.Config, "load", classmethod(
        lambda cls: cls(dict(DEFAULTS, mount_point=str(tmp_path / "mnt"), tray_icon=False))))
    return tmp_path


def _creds():
    return SimpleNamespace(email="someone@example.com")


def test_waits_for_keyring_and_internet(env, monkeypatch):
    answers = iter([None, None, _creds()])
    monkeypatch.setattr(mount.TokenStore, "__init__", lambda self: None)
    monkeypatch.setattr(mount.TokenStore, "load", lambda self: next(answers))
    import guidrive.drive as drive
    import guidrive.fs as fs
    attempts = []

    def fake_fs(*args, **kwargs):
        attempts.append(1)
        if len(attempts) < 3:
            raise OfflineError("no network")
        return SimpleNamespace(status=SimpleNamespace(listeners=[]))
    ran = []
    monkeypatch.setattr(drive, "DriveClient", lambda creds: object())
    monkeypatch.setattr(fs, "DriveFS", fake_fs)
    monkeypatch.setattr(fs, "run", lambda *a, **k: ran.append(a[1]))
    assert mount.main(["--at-login", str(env / "mnt")]) == 0
    assert len(attempts) == 3 and ran == [str(env / "mnt")]


def test_gives_up_when_never_signed_in(env, monkeypatch):
    monkeypatch.setattr(mount, "LOGIN_KEYRING_WAIT", 0.2)
    monkeypatch.setattr(mount.TokenStore, "__init__", lambda self: None)
    monkeypatch.setattr(mount.TokenStore, "load", lambda self: None)
    assert mount.main(["--at-login", str(env / "mnt")]) == 2


def test_without_at_login_fails_fast_when_offline(env, monkeypatch):
    monkeypatch.setattr(mount.TokenStore, "__init__", lambda self: None)
    monkeypatch.setattr(mount.TokenStore, "load", lambda self: _creds())
    import guidrive.drive as drive
    import guidrive.fs as fs
    monkeypatch.setattr(drive, "DriveClient", lambda creds: object())

    def offline(*a, **k):
        raise OfflineError("no network")
    monkeypatch.setattr(fs, "DriveFS", offline)
    assert mount.main([str(env / "mnt")]) == 4


def test_already_connected_at_login_is_fine(env, monkeypatch):
    monkeypatch.setattr(mount, "is_mounted", lambda p: True)
    assert mount.main(["--at-login", str(env / "mnt")]) == 0


def test_stop_at_logout_is_not_an_error(monkeypatch):
    """libfuse ends with result 8 when a signal (logout, shutdown) stops it."""
    import guidrive.fs as fs

    def stopped_by_signal(*a, **k):
        raise RuntimeError(8)
    monkeypatch.setattr(fs, "FUSE", stopped_by_signal)
    assert fs.run(object(), "/nowhere") == "stopped"

    def other_failure(*a, **k):
        raise RuntimeError(4)
    monkeypatch.setattr(fs, "FUSE", other_failure)
    with pytest.raises(RuntimeError):
        fs.run(object(), "/nowhere")
