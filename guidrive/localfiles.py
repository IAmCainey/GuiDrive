"""Handling files saved into the Drive folder while Drive was disconnected."""

from __future__ import annotations

import shutil
from pathlib import Path


def _unique(path: Path, suffix: str = "") -> Path:
    """`path`, or `path` with " (2)", " (3)"... (before any extension) if it exists."""
    if not path.exists() and not path.is_symlink():
        return path
    stem, ext = (path.name, "") if path.is_dir() else (path.stem, path.suffix)
    i = 1
    while True:
        if suffix:
            label = suffix if i == 1 else f"{suffix} {i}"
        else:
            label = str(i + 1)  # "name (2)", "name (3)", ...
        candidate = path.with_name(f"{stem} ({label}){ext}")
        if not candidate.exists() and not candidate.is_symlink():
            return candidate
        i += 1


def move_aside(folder: Path) -> Path:
    """Move everything in `folder` into a new sibling "<name> (local files)" folder."""
    dest = _unique(folder.with_name(f"{folder.name} (local files)"))
    dest.mkdir(parents=True)
    for item in list(folder.iterdir()):
        shutil.move(str(item), str(dest / item.name))
    return dest


def copy_into(src: Path, dst: Path) -> list[str]:
    """Copy each item of `src` into `dst`, renaming on name clashes. Returns failures."""
    failures = []
    for item in sorted(src.iterdir()):
        target = _unique(dst / item.name, "from this computer")
        try:
            if item.is_dir() and not item.is_symlink():
                shutil.copytree(item, target)
            else:
                shutil.copy2(item, target)
        except OSError as e:
            failures.append(f"{item.name}: {e.strerror or e}")
    return failures
