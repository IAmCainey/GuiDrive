"""Files left in the Drive folder while disconnected."""

import os

from guidrive.localfiles import copy_into, move_aside

from .test_fs import mounted  # noqa: F401  (fixture)


def test_move_aside_and_unique_names(tmp_path):
    folder = tmp_path / "GoogleDrive"
    folder.mkdir()
    (folder / "a.txt").write_text("a")
    (folder / "sub").mkdir()
    (folder / "sub" / "b.txt").write_text("b")
    aside = move_aside(folder)
    assert aside.name == "GoogleDrive (local files)"
    assert list(folder.iterdir()) == []
    assert (aside / "sub" / "b.txt").read_text() == "b"
    (folder / "c.txt").write_text("c")
    assert move_aside(folder).name == "GoogleDrive (local files) (2)"


def test_copy_into_mounted_drive_renames_clashes(mounted, tmp_path):  # noqa: F811
    drive, mp, _ = mounted
    src = tmp_path / "local"
    (src / "folder").mkdir(parents=True)
    (src / "hello.txt").write_text("from laptop")  # clashes with a Drive file
    (src / "folder" / "inner.txt").write_text("inner")
    assert copy_into(src, mp) == []
    names = os.listdir(mp)
    assert "hello (from this computer).txt" in names
    assert (mp / "hello.txt").read_bytes() == b"hello world\n"  # Drive copy untouched
    assert (mp / "folder" / "inner.txt").read_text() == "inner"
    assert (src / "hello.txt").exists()  # originals are kept
