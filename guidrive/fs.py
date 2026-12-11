"""FUSE filesystem exposing Google Drive as virtual files.

* Directory listings are fetched lazily and kept fresh via the Drive changes feed.
  When offline, the last known listing is served.
* File contents are downloaded on demand in chunks (HTTP range requests) into a
  sparse on-disk cache, so opening a large video only fetches what is read.
* Files opened for writing are fully cached locally and uploaded when the last
  writer closes them. If the file changed on Drive in the meantime, the local
  version is uploaded as a "conflicted copy" instead of overwriting.
* Editor/Office temporary and lock files never leave the computer. Saving by
  "write temp file, rename over original" updates the original Drive file in
  place, so its sharing settings and version history are kept.
* Google Docs/Sheets/Slides appear as `.html` links that open the browser, or,
  optionally, as read-only Office/OpenDocument exports.
* "Shared with me" and "Shared drives" appear as virtual folders at the top level.
* Deleting moves items to the Drive trash.
"""

from __future__ import annotations

import contextlib
import ctypes.util
import errno
import fnmatch
import functools
import itertools
import json
import logging
import mimetypes
import os
import shutil
import stat
import threading
import time
import uuid
from collections import Counter, defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from html import escape
from pathlib import Path

import requests

# Prefer libfuse 3 when both libfuse 2 and 3 are installed (mfusepy picks 2 by default).
if not os.environ.get("FUSE_LIBRARY_PATH") and ctypes.util.find_library("fuse3"):
    os.environ.setdefault("FUSE_LIBRARY_NAME", "fuse3")

from mfusepy import FUSE, FuseOSError, Operations  # noqa: E402

from .auth import AuthError  # noqa: E402
from .drive import (EXPORT_FORMATS, FOLDER_MIME, GOOGLE_APPS_PREFIX, SHORTCUT_MIME,  # noqa: E402
                    UPLOAD_CHUNK, DriveClient, DriveError, NotFound, OfflineError,
                    parse_time_ns)
from .notify import notify  # noqa: E402
from .pending import PendingUploads  # noqa: E402

log = logging.getLogger(__name__)

CHUNK = 8 * 1024 * 1024
NATIVE_EXT = {
    "document": ".gdoc", "spreadsheet": ".gsheet", "presentation": ".gslides",
    "drawing": ".gdraw", "form": ".gform", "site": ".gsite", "map": ".gmap",
    "jam": ".gjam", "script": ".gscript",
}
SLASH_SUBST = "／"  # FULLWIDTH SOLIDUS stands in for "/" in Drive names

SHARED_WITH_ME = "virtual-shared-with-me"
SHARED_DRIVES = "virtual-shared-drives"
TRASH = "virtual-trash"
VIRTUAL_NAMES = {SHARED_WITH_ME: "Shared with me", SHARED_DRIVES: "Shared drives", TRASH: "Trash"}

# Temporary and lock files that stay on this computer and are never uploaded.
LOCAL_ONLY_PATTERNS = (
    ".goutputstream-*",     # GLib/GIO safe-save temp files (GNOME apps)
    ".~lock.*#",            # LibreOffice lock files
    "~$*",                  # Microsoft Office owner files
    "lu*.tmp",              # LibreOffice save temp files
    "*.swp", "*.swo", "*.swx", ".*.sw?",  # Vim swap files
    ".*.kate-swp",          # Kate swap files
    ".~*",                  # various editor temp/lock files
    "*.part", "*.crdownload",  # partial downloads (renamed when complete)
    ".fuse_hidden*",
)


def is_local_only_name(name: str) -> bool:
    return any(fnmatch.fnmatchcase(name, pat) for pat in LOCAL_ONLY_PATTERNS)


class ShuttingDown(Exception):
    """An upload was interrupted because GuiDrive is stopping."""


def is_trash_dir_name(name: str) -> bool:
    """File managers' trash folders at the top of a drive (freedesktop.org trash spec)."""
    return name == ".Trash" or fnmatch.fnmatchcase(name, ".Trash-*")


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat()


# --------------------------------------------------------------------------- nodes

class Node:
    """One Drive item (or local/virtual item) as seen by the filesystem."""

    __slots__ = ("id", "drive_id", "title", "name", "mime", "size", "mtime", "ctime",
                 "md5", "revision", "link", "can_edit", "parent", "children", "listed_at",
                 "writers", "dirty", "local_size", "pending_mtime", "base_revision",
                 "virtual", "local_only", "drive_root", "unlinked", "formats", "export_size",
                 "meta", "in_trash", "unborn", "pending_ops")

    def __init__(self, meta: dict, formats: dict | None = None, *, virtual: bool = False,
                 local_only: bool = False, drive_root: bool = False):
        self.id: str = meta["id"]
        self.drive_id: str = meta["id"]  # differs for folder shortcuts
        self.title: str = meta.get("name", "")
        self.name: str = self.title  # display name, set when listed in a parent
        self.parent: str | None = None
        self.children: dict[str, str] | None = None  # display name -> node id
        self.listed_at = float("-inf")
        self.writers = 0
        self.dirty = False
        self.local_size: int | None = None  # set while content lives in the local cache
        self.pending_mtime: int | None = None
        self.base_revision: str | None = None  # remote revision local edits are based on
        self.virtual = virtual
        self.local_only = local_only
        self.drive_root = drive_root
        self.unlinked = False
        self.formats = formats or {}
        self.export_size: int | None = None
        self.in_trash = False
        # Created on this computer with a pre-generated id; Drive creates it on first upload.
        self.unborn = False
        self.pending_ops = 0  # queued renames/moves not yet applied on Drive
        self.update(meta)

    def update(self, meta: dict) -> None:
        self.meta = meta
        mime = meta.get("mimeType", "")
        if mime == SHORTCUT_MIME:
            details = meta.get("shortcutDetails", {})
            mime = details.get("targetMimeType", mime)
            if mime == FOLDER_MIME:
                self.drive_id = details.get("targetId", self.id)
        self.title = meta.get("name", self.title)
        self.mime = mime
        self.size = int(meta.get("size", 0) or 0)
        self.mtime = parse_time_ns(meta.get("modifiedTime"))
        self.ctime = parse_time_ns(meta.get("createdTime")) or self.mtime
        self.md5 = meta.get("md5Checksum")
        self.revision = meta.get("headRevisionId")
        self.link = meta.get("webViewLink", "")
        self.can_edit = meta.get("capabilities", {}).get("canEdit", True)

    @property
    def is_dir(self) -> bool:
        return self.mime == FOLDER_MIME

    @property
    def is_native(self) -> bool:
        """A Google Docs-type file (no downloadable binary content)."""
        return self.mime.startswith(GOOGLE_APPS_PREFIX) and not self.is_dir

    @property
    def export(self) -> tuple[str, str] | None:
        """(extension, mime type) if this Google Docs file is shown as an export."""
        if not self.is_native:
            return None
        return self.formats.get(self.mime[len(GOOGLE_APPS_PREFIX):])

    @property
    def is_local(self) -> bool:
        return self.local_size is not None

    @property
    def read_only(self) -> bool:
        return self.is_native or not self.can_edit or self.virtual or self.in_trash

    @property
    def version(self) -> str:
        return self.md5 or f"{self.mtime}:{self.size}"

    def base_display_name(self) -> str:
        name = self.title.replace("/", SLASH_SUBST).replace("\0", "") or "untitled"
        if name in (".", ".."):
            name = name.replace(".", "．")
        if self.is_native:
            export = self.export
            if export:
                name += export[0]
            else:
                kind = self.mime[len(GOOGLE_APPS_PREFIX):]
                name += NATIVE_EXT.get(kind, ".glink") + ".html"
        return name

    def display_suffix(self) -> str:
        """The extension GuiDrive appends to Google Docs titles (empty for normal files)."""
        return self.base_display_name()[len(self.title.replace("/", SLASH_SUBST)):] if self.is_native else ""

    def link_bytes(self) -> bytes:
        url = escape(self.link or f"https://drive.google.com/open?id={self.id}", quote=True)
        title = escape(self.title)
        return (
            '<!DOCTYPE html>\n<html><head><meta charset="utf-8">'
            f'<meta http-equiv="refresh" content="0; url={url}"><title>{title}</title></head>'
            f'<body><a href="{url}">Open “{title}” in Google Drive</a></body></html>\n'
        ).encode()

    def current_size(self) -> int:
        if self.is_dir:
            return 4096
        if self.is_native:
            if self.export:
                return self.export_size or 0
            return len(self.link_bytes())
        return self.local_size if self.local_size is not None else self.size


def drive_title(display_name: str) -> str:
    return display_name.replace(SLASH_SUBST, "/")


# --------------------------------------------------------------------------- content cache

class CacheEntry:
    """A sparse local copy of one file's content, filled chunk by chunk."""

    def __init__(self, directory: Path, file_id: str, version: str, size: int,
                 adopt: bool = False):
        self.file_id = file_id
        self.data_path = directory / f"{file_id}.data"
        self.meta_path = directory / f"{file_id}.json"
        self.lock = threading.Lock()
        self.inflight: dict[int, threading.Event] = {}
        self.version = version
        self.size = size
        self.have: set[int] = set()
        self.fd: int | None = None
        self._fd_lock = threading.Lock()
        self._fd_users = 0
        self._closing = False
        self._discarded = False
        if adopt:
            # Local content not uploaded yet: the file is the truth, never reset it.
            self.fd = os.open(self.data_path, os.O_RDWR)
            self.size = os.fstat(self.fd).st_size
            self.have = set(range(self.chunk_count()))
            return
        try:
            meta = json.loads(self.meta_path.read_text())
            if meta.get("version") == version and meta.get("size") == size and self.data_path.exists():
                self.have = set(meta.get("chunks", []))
        except (OSError, ValueError):
            pass
        if not self.have:
            self._reset_file(size)
        self.fd = os.open(self.data_path, os.O_RDWR)
        try:
            os.utime(self.data_path)  # LRU marker for eviction
        except OSError:
            pass

    def _reset_file(self, size: int) -> None:
        with open(self.data_path, "wb") as f:
            f.truncate(size)
        self.have = set()
        self._save_meta()

    def _save_meta(self) -> None:
        tmp = self.meta_path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"version": self.version, "size": self.size,
                                   "chunks": sorted(self.have)}))
        tmp.replace(self.meta_path)

    def chunk_count(self) -> int:
        return (self.size + CHUNK - 1) // CHUNK

    def ensure(self, start: int, end: int, fetch) -> None:
        """Make bytes [start, end) available locally, downloading missing chunks."""
        if end <= start:
            return
        for idx in range(start // CHUNK, (min(end, self.size) - 1) // CHUNK + 1):
            self._ensure_chunk(idx, fetch)

    def ensure_all(self, fetch) -> None:
        self.ensure(0, self.size, fetch)

    def _ensure_chunk(self, idx: int, fetch) -> None:
        while True:
            with self.lock:
                if idx in self.have:
                    return
                event = self.inflight.get(idx)
                if event is None:
                    event = self.inflight[idx] = threading.Event()
                    mine = True
                else:
                    mine = False
            if not mine:
                event.wait()
                continue  # re-check: the other download may have failed
            try:
                start = idx * CHUNK
                end = min(self.size, start + CHUNK) - 1
                data = fetch(start, end)
                if len(data) != end - start + 1:
                    raise DriveError(f"short read for {self.file_id}: got {len(data)} bytes, "
                                     f"expected {end - start + 1}")
                with self._using_fd() as fd:
                    os.pwrite(fd, data, start)
                with self.lock:
                    self.have.add(idx)
                    self._save_meta()
            finally:
                with self.lock:
                    self.inflight.pop(idx, None)
                event.set()
            return

    def read(self, offset: int, size: int) -> bytes:
        with self._using_fd() as fd:
            return os.pread(fd, size, offset)

    def write(self, data: bytes, offset: int) -> None:
        with self._using_fd() as fd:
            os.pwrite(fd, data, offset)
        with self.lock:
            self.size = max(self.size, offset + len(data))
            self.have = set(range(self.chunk_count()))

    def truncate(self, length: int) -> None:
        with self._using_fd() as fd:
            os.ftruncate(fd, length)
        with self.lock:
            self.size = length
            self.have = set(range(self.chunk_count()))

    def copy_from(self, other: "CacheEntry") -> None:
        """Replace this entry's content with `other`'s (which must be complete)."""
        self.truncate(0)
        offset = 0
        while offset < other.size:
            data = other.read(offset, min(CHUNK, other.size - offset))
            if not data:
                break
            self.write(data, offset)
            offset += len(data)

    def mark_version(self, version: str, size: int) -> None:
        """Content was uploaded: the local copy is now that remote version."""
        with self.lock:
            self.version = version
            self.size = size
            self.have = set(range(self.chunk_count()))
            self._save_meta()

    @contextlib.contextmanager
    def _using_fd(self):
        """The open descriptor; close() waits for its last user, so a descriptor number
        can never be closed (and reused for another file) in the middle of a read or write."""
        with self._fd_lock:
            if self._discarded:
                raise OSError(errno.ESTALE, "cached file was replaced", str(self.data_path))
            if self.fd is None:
                self.fd = os.open(self.data_path, os.O_RDWR)
            self._closing = False
            self._fd_users += 1
            fd = self.fd
        try:
            yield fd
        finally:
            with self._fd_lock:
                self._fd_users -= 1
                self._close_if_unused()

    def _close_if_unused(self) -> None:
        if self._closing and not self._fd_users and self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def close(self, discard: bool = False) -> None:
        """Release the descriptor; it reopens on the next use unless `discard` is set."""
        with self._fd_lock:
            self._closing = True
            self._discarded = self._discarded or discard
            self._close_if_unused()


class ContentCache:
    def __init__(self, root: Path, max_bytes: int):
        self.dir = root / "content"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.export_dir = root / "exports"
        self.export_dir.mkdir(parents=True, exist_ok=True)
        self.max_bytes = max_bytes
        self._entries: dict[str, CacheEntry] = {}
        self._lock = threading.Lock()
        self._last_evict = 0.0
        # Local-only files from a previous session are gone with it.
        for p in self.dir.glob("local-*"):
            p.unlink(missing_ok=True)

    def get(self, file_id: str, version: str, size: int) -> CacheEntry:
        with self._lock:
            entry = self._entries.get(file_id)
            if entry is not None and entry.version == version:
                return entry
            if entry is not None:
                entry.close(discard=True)
            entry = self._entries[file_id] = CacheEntry(self.dir, file_id, version, size)
            return entry

    def reopen_local(self, file_id: str, version: str) -> CacheEntry:
        """Reopen content that only exists here; raises FileNotFoundError if it is gone."""
        with self._lock:
            entry = self._entries.get(file_id)
            if entry is None:
                entry = self._entries[file_id] = CacheEntry(self.dir, file_id, version, 0,
                                                            adopt=True)
            return entry

    def forget(self, file_id: str) -> None:
        """Close an entry's file descriptor; its data stays cached on disk."""
        with self._lock:
            entry = self._entries.get(file_id)
            if entry is None or entry.inflight:
                return
            del self._entries[file_id]
        entry.close()

    def is_complete(self, file_id: str, version: str, size: int) -> bool:
        """True if the file's content is fully cached for this version (no fd needed)."""
        entry = self.peek(file_id)
        if entry is not None and entry.version == version:
            return len(entry.have) >= entry.chunk_count()
        try:
            meta = json.loads((self.dir / f"{file_id}.json").read_text())
        except (OSError, ValueError):
            return False
        chunks = (size + CHUNK - 1) // CHUNK
        return (meta.get("version") == version and meta.get("size") == size
                and len(meta.get("chunks", [])) >= chunks)

    def peek(self, file_id: str) -> CacheEntry | None:
        with self._lock:
            return self._entries.get(file_id)

    def rekey(self, old_id: str, new_id: str) -> None:
        with self._lock:
            entry = self._entries.pop(old_id, None)
            new_data = self.dir / f"{new_id}.data"
            new_meta = self.dir / f"{new_id}.json"
            if entry is None:  # not open at the moment: only rename the files
                for src, dst in ((self.dir / f"{old_id}.data", new_data),
                                 (self.dir / f"{old_id}.json", new_meta)):
                    if src.exists():
                        os.replace(src, dst)
                return
            os.replace(entry.data_path, new_data)  # the open fd follows the inode
            entry.meta_path.unlink(missing_ok=True)
            entry.file_id, entry.data_path, entry.meta_path = new_id, new_data, new_meta
            entry._save_meta()
            self._entries[new_id] = entry

    def drop(self, file_id: str) -> None:
        with self._lock:
            entry = self._entries.pop(file_id, None)
        if entry:
            entry.close(discard=True)
        for suffix in (".data", ".json"):
            (self.dir / f"{file_id}{suffix}").unlink(missing_ok=True)

    def evict(self, protected: set[str], drop=None) -> None:
        """Delete least-recently-opened cached files until under the size limit.

        `protected` may be out of date by the time a file's turn comes, so `drop(file_id)`
        has the last word: it deletes the file and returns True, or refuses."""
        if drop is None:
            def drop(file_id: str) -> bool:
                self.drop(file_id)
                return True
        now = time.monotonic()
        if now - self._last_evict < 30:
            return
        self._last_evict = now
        files = []
        total = 0
        for p in self.dir.glob("*.data"):
            try:
                st = p.stat()
            except OSError:
                continue
            used = st.st_blocks * 512
            total += used
            files.append((st.st_mtime, used, p.stem))
        if total <= self.max_bytes:
            return
        for _, used, file_id in sorted(files):
            if total <= self.max_bytes * 0.8:
                break
            if file_id in protected or file_id.startswith("local-"):
                continue
            if drop(file_id):
                total -= used
        log.info("cache evicted down to %.1f MiB", total / 2**20)


# --------------------------------------------------------------------------- status

class Status:
    """Shared state the GUI shows; written to a JSON file by the mount process."""

    def __init__(self, path: Path | None, client: DriveClient):
        self.path = path
        self.client = client
        self.lock = threading.Lock()
        self.uploading: dict[str, list] = {}     # node id -> [title, sent, total]
        self.queued: set[str] = set()            # node ids waiting for an upload slot
        self.pending_changes = 0                 # renames/moves waiting to reach Drive
        self.pins: dict[str, dict] = {}          # pinned path -> progress report
        self.failed: dict[str, tuple[str, str]] = {}  # node id -> (title, error)
        self.conflicts: deque[dict] = deque(maxlen=20)
        self.downloading: Counter[str] = Counter()  # title -> active chunk downloads
        self.listeners: list = []  # called with each changed snapshot
        self._last_written = None

    def set_upload(self, node_id: str, title: str, sent: int = 0, total: int = 0) -> None:
        with self.lock:
            self.uploading[node_id] = [title, sent, total]

    def end_upload(self, node_id: str) -> None:
        with self.lock:
            self.uploading.pop(node_id, None)

    def set_pins(self, pins: dict[str, dict]) -> None:
        with self.lock:
            self.pins = {k: dict(v) for k, v in pins.items()}

    def begin_download(self, title: str) -> None:
        with self.lock:
            self.downloading[title] += 1

    def end_download(self, title: str) -> None:
        with self.lock:
            self.downloading[title] -= 1
            if self.downloading[title] <= 0:
                del self.downloading[title]

    def snapshot(self) -> dict:
        with self.lock:
            return {
                "pid": os.getpid(),
                "online": self.client.online,
                "uploading": sorted(u[0] for u in self.uploading.values()),
                "upload_sent": sum(u[1] for u in self.uploading.values()),
                "upload_total": sum(u[2] for u in self.uploading.values()),
                "upload_queued": len(self.queued - self.uploading.keys()),
                "pending_changes": self.pending_changes,
                "pins": [dict(v, path=k) for k, v in sorted(self.pins.items())],
                "failed": [{"name": n, "error": e} for n, e in self.failed.values()],
                "conflicts": list(self.conflicts),
                "downloading": sorted(self.downloading),
            }

    def write(self) -> None:
        snap = self.snapshot()
        if snap == self._last_written:
            return
        self._last_written = snap
        for listener in self.listeners:
            try:
                listener(snap)
            except Exception as e:
                log.debug("status listener failed: %s", e)
        if self.path is None:
            return
        snap = dict(snap, updated=time.time())
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(snap))
            tmp.replace(self.path)
        except OSError as e:
            log.debug("could not write status: %s", e)

    def clear_file(self) -> None:
        if self.path is not None:
            self.path.unlink(missing_ok=True)


# --------------------------------------------------------------------------- filesystem

def _translate_errors(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except FuseOSError:
            raise
        except NotFound:
            raise FuseOSError(errno.ENOENT)
        except OfflineError as e:
            log.warning("%s: %s", fn.__name__, e)
            raise FuseOSError(errno.ENETDOWN)
        except AuthError as e:
            log.error("%s: %s", fn.__name__, e)
            raise FuseOSError(errno.EACCES)
        except DriveError as e:
            log.error("%s%r: %s", fn.__name__, args[1:2], e)
            if e.status == 403:
                raise FuseOSError(errno.EACCES)
            raise FuseOSError(errno.EIO)
        except requests.RequestException as e:
            log.error("%s: network error: %s", fn.__name__, e)
            raise FuseOSError(errno.EIO)
        except OSError:
            raise
        except Exception:
            log.exception("unexpected error in %s", fn.__name__)
            raise FuseOSError(errno.EIO)
    return wrapper


def _fh(fi) -> int | None:
    """File handle number from a raw fuse_file_info (or an int, or None)."""
    if fi is None or isinstance(fi, int):
        return fi
    return fi.fh


class Handle:
    __slots__ = ("node_id", "writable", "last_end")

    def __init__(self, node_id: str, writable: bool):
        self.node_id = node_id
        self.writable = writable
        self.last_end = -1


class DriveFS(Operations):
    use_ns = True

    def __init__(self, client: DriveClient, cache_dir: Path, cache_max_bytes: int = 4 << 30,
                 poll_interval: float = 30, dir_ttl: float = 600, google_docs: str = "link",
                 show_shared: bool = True, status_path: Path | None = None,
                 show_trash: bool = True, pins_provider=None, pin_interval: float = 60):
        self.client = client
        self.poll_interval = poll_interval
        self.dir_ttl = dir_ttl
        self.formats = EXPORT_FORMATS.get(google_docs, {})
        self.show_shared = show_shared
        self.virtual_ids = ([SHARED_WITH_ME, SHARED_DRIVES] if show_shared else []) + (
            [TRASH] if show_trash else [])
        # "Shared drives" is only shown when the account has at least one.
        self._has_shared_drives = True
        self._drives_checked_at = float("-inf")
        self.pins_provider = pins_provider or (lambda: [])
        self.pin_interval = pin_interval
        self.pinned_ids: set[str] = set()
        self._pin_done: dict[str, str] = {}  # node id -> version known to be fully cached
        self._pin_wake = threading.Event()
        self.tree_path = Path(cache_dir) / "tree.json"
        self.tree_lock = threading.RLock()
        self.nodes: dict[str, Node] = {}
        self.handles: dict[int, Handle] = {}
        self._fh = itertools.count(1)
        self._list_locks: dict[str, threading.Lock] = defaultdict(threading.Lock)
        self._export_locks: dict[str, threading.Lock] = defaultdict(threading.Lock)
        self._upload_lock: dict[str, threading.Lock] = defaultdict(threading.Lock)
        self.cache = ContentCache(cache_dir, cache_max_bytes)
        self.pending = PendingUploads(cache_dir)
        self._recovered: dict[str, set[str]] = defaultdict(set)  # folder id -> file ids
        self._last_failure_notice = float("-inf")
        self._in_use: Counter[str] = Counter()  # files being worked on without a handle
        self.status = Status(status_path, client)
        self.uid, self.gid = os.getuid(), os.getgid()
        self._prefetch = ThreadPoolExecutor(max_workers=4, thread_name_prefix="prefetch")
        # Uploads run here, not in FUSE threads, so copying many files never waits on them.
        self._uploads = ThreadPoolExecutor(max_workers=self.UPLOAD_WORKERS,
                                           thread_name_prefix="upload")
        # Renames and moves reach Drive in order, one at a time, after they happen locally.
        self._meta_ops = ThreadPoolExecutor(max_workers=1, thread_name_prefix="changes-out")
        self._retired_trash_dirs: set[str] = set()  # Drive folders named .Trash-*, trashed
        self._id_pool: list[str] = []  # pre-generated Drive file ids for new files
        self._id_lock = threading.Lock()
        self._id_wake = threading.Event()
        self._stop = threading.Event()
        self._quota: tuple[float, dict] = (0.0, {})

        now = _now_iso()
        for vid, vname in VIRTUAL_NAMES.items():
            v = Node({"id": vid, "name": vname, "mimeType": FOLDER_MIME, "modifiedTime": now},
                     virtual=True)
            self.nodes[vid] = v
        self._change_token: str | None
        try:
            root = self._new_node(client.get("root"))
            self._change_token = client.start_page_token()
        except OfflineError:
            # Start from the saved folder structure so cached files work without internet.
            if not self._load_tree():
                raise
            log.warning("starting offline from the saved folder structure")
            self._change_token = None
        else:
            root.name = ""
            self.root_id = root.id
            self.nodes[root.id] = root
        self._resume: list[Node] = self._recover_pending()

    # -- uploads that outlive this process -----------------------------------

    def _account(self) -> str:
        return getattr(getattr(self.client, "creds", None), "email", "") or ""

    def _record_pending(self, node: Node) -> None:
        """Write down that `node` still has to be uploaded (see pending.py)."""
        with self.tree_lock:
            if node.local_only or node.unlinked:
                return
            parent = self.nodes.get(node.parent or "")
            self.pending.save(node.id, {
                "account": self._account(), "unborn": node.unborn, "title": node.title,
                "name": node.name, "mime": node.mime, "meta": node.meta,
                "mtime": node.pending_mtime, "base_revision": node.base_revision,
                "parent": parent and {"id": parent.id, "drive_id": parent.drive_id,
                                      "meta": parent.meta},
            })

    def _recover_pending(self) -> list[Node]:
        """Rebuild files an earlier run did not finish uploading. Needs no network."""
        out = []
        for fid, rec in self.pending.load().items():
            if rec.get("account", "") != self._account():
                log.warning("keeping %s for the account it belongs to", rec.get("title"))
                continue
            data = self.cache.dir / f"{fid}.data"
            if not data.exists():
                log.error("cannot resume upload of %s: its data is gone", rec.get("title"))
                self.pending.remove(fid)
                continue
            if rec["unborn"]:
                node = self._new_unborn(fid, rec["title"], rec["mime"])
            else:
                node = self._new_node(rec["meta"])
                node.title = rec["title"]
                node.dirty = True
            node.name = rec["name"]
            node.base_revision = rec["base_revision"]
            node.pending_mtime = rec["mtime"]
            node.local_size = data.stat().st_size
            p = rec.get("parent")
            if p and p["id"] not in self.nodes and p["meta"]:
                folder = self.nodes[p["id"]] = self._new_node(p["meta"])
                folder.drive_id = p["drive_id"]
            node.parent = p["id"] if p and p["id"] in self.nodes else self.root_id
            self.nodes[fid] = node
            self._recovered[node.parent].add(fid)
            out.append(node)
        if out:
            log.info("resuming %d uploads left from an earlier run", len(out))
        return out

    def _new_node(self, meta: dict, **kwargs) -> Node:
        return Node(meta, self.formats, **kwargs)

    # -- lifecycle -----------------------------------------------------------

    def init(self, path):
        threading.Thread(target=self._poll_changes, name="changes", daemon=True).start()
        threading.Thread(target=self._status_loop, name="status", daemon=True).start()
        threading.Thread(target=self._pin_loop, name="pins", daemon=True).start()
        threading.Thread(target=self._tree_save_loop, name="tree-save", daemon=True).start()
        threading.Thread(target=self._id_loop, name="file-ids", daemon=True).start()
        for node in self._resume:
            self._upload_in_background(node)
        self._resume = []

    def destroy(self, path):
        self._stop.set()
        self._prefetch.shutdown(wait=False, cancel_futures=True)
        self._uploads.shutdown(wait=False, cancel_futures=True)
        self._id_wake.set()
        self._meta_ops.shutdown(wait=True)  # apply queued renames/moves before leaving
        # Finish a few small uploads. The session may kill us within seconds, so the rest
        # stays recorded on disk and continues at the next start.
        deadline = time.monotonic() + self.SHUTDOWN_UPLOAD_TIME
        waiting = [n for n in list(self.nodes.values()) if n.dirty and not n.local_only]
        for node in waiting:
            try:
                self._record_pending(node)
            except OSError as e:
                log.error("could not record %s for later upload: %s", node.title, e)
        for node in waiting:
            if time.monotonic() > deadline or not self.client.online:
                break
            if (node.local_size or 0) > UPLOAD_CHUNK or self._upload_lock[node.id].locked():
                continue
            try:
                self._upload(node)
            except Exception as e:
                log.warning("%s will be uploaded next time: %s", node.title, e)
        left = len(self.pending.ids)
        if left:
            log.info("%d uploads will continue at the next start", left)
        self._save_tree()
        self.status.clear_file()

    def _status_loop(self) -> None:
        while not self._stop.wait(0.5):
            self.status.write()

    # -- tree helpers --------------------------------------------------------

    def _fresh(self, d: Node) -> bool:
        if d.children is None:
            return False
        if time.monotonic() - d.listed_at < self.dir_ttl:
            return True
        # Offline: keep serving the last listing instead of failing.
        return not self.client.online and time.monotonic() - self.client.last_offline < 30

    def _ensure_listed(self, d: Node) -> None:
        if d.local_only:  # exists only on this computer: nothing to fetch
            with self.tree_lock:
                if d.children is None:
                    d.children = {}
                d.listed_at = float("inf")
            return
        if self._fresh(d):
            return
        with self._list_locks[d.id]:
            if self._fresh(d):
                return
            try:
                fresh = self._fetch_children(d)
                if d.id == self.root_id:
                    self._check_shared_drives()
            except OfflineError:
                if d.children is not None:
                    return  # serve the stale listing
                raise
            with self.tree_lock:
                # Keep local items Drive does not list (temp files, eventual consistency).
                seen = {n.id for n in fresh}
                kept = set((d.children or {}).values()) | self._recovered.pop(d.id, set())
                for cid in kept:
                    child = self.nodes.get(cid)
                    if child and child.parent not in (None, d.id):
                        continue  # moved elsewhere meanwhile
                    if child and cid not in seen and not child.virtual and (
                            child.local_only or child.dirty or child.writers or child.unborn
                            or child.pending_ops):
                        fresh.append(child)
                d.children = self._assign_names(fresh, d.id)
                if d.id == self.root_id:
                    self._retire_trash_dirs(d)
                    self._add_virtual_dirs(d)
                d.listed_at = time.monotonic()

    def _fetch_children(self, d: Node) -> list[Node]:
        if d.id == SHARED_DRIVES:
            items = [{"id": dr["id"], "name": dr["name"], "mimeType": FOLDER_MIME,
                      "createdTime": dr.get("createdTime"), "modifiedTime": dr.get("createdTime"),
                      "capabilities": {"canEdit": True}}
                     for dr in self.client.list_drives()]
        elif d.id == SHARED_WITH_ME:
            items = self.client.list_shared_with_me()
        elif d.id == TRASH:
            items = self.client.list_trash()
        else:
            items = self.client.list_children(d.drive_id, trashed=d.in_trash)
        in_trash = d.id == TRASH or d.in_trash
        out: list[Node] = []
        with self.tree_lock:
            for meta in items:
                node = self.nodes.get(meta["id"])
                if node is not None and node.pending_ops:
                    # Renamed or moved here, not on Drive yet: keep where it is locally.
                    if node.parent == d.id:
                        out.append(node)
                    continue
                if node is None:
                    node = self.nodes[meta["id"]] = self._new_node(
                        meta, drive_root=d.id == SHARED_DRIVES)
                elif not (node.is_local or node.writers or node.dirty):
                    old_version = node.version
                    node.update(meta)
                    if node.version != old_version and not node.is_dir:
                        self.cache.drop(node.id)
                        node.export_size = None
                if node.in_trash != in_trash:
                    node.in_trash = in_trash
                    if node.is_dir:
                        node.children = None  # contents differ inside/outside the trash
                out.append(node)
        return out

    SHARED_DRIVES_RECHECK = 600  # seconds

    def _check_shared_drives(self) -> None:
        """Refresh whether the account has any shared drives (at most every 10 minutes)."""
        if SHARED_DRIVES not in self.virtual_ids:
            return
        if time.monotonic() - self._drives_checked_at < self.SHARED_DRIVES_RECHECK:
            return
        try:
            has = bool(self.client.list_drives())
        except OfflineError:
            return
        except Exception as e:  # keep the folder rather than hide it on an API error
            log.warning("could not list shared drives: %s", e)
            return
        self._drives_checked_at = time.monotonic()
        if has != self._has_shared_drives:
            self._has_shared_drives = has
            self._mark_stale(SHARED_DRIVES)

    def _retire_trash_dirs(self, root: Node) -> None:
        """Older versions uploaded file managers' trash folders: move them to Drive's trash.

        From now on such folders exist only on this computer, and moving a file into
        one puts the file in Google Drive's trash."""
        for name, cid in list(root.children.items()):
            node = self.nodes.get(cid)
            if node is None or not is_trash_dir_name(name) or node.local_only or not node.is_dir:
                continue
            del root.children[name]
            if cid in self._retired_trash_dirs:
                continue
            self._retired_trash_dirs.add(cid)
            node.parent = None
            log.info("moving the old %s folder to Google Drive's trash", name)
            self._queue_drive_change(node, lambda n=node: self._trash_op(n), [TRASH],
                                     "move to the trash")

    def _add_virtual_dirs(self, root: Node) -> None:
        for vid in self.virtual_ids:
            if vid == SHARED_DRIVES and not self._has_shared_drives:
                continue
            vname = VIRTUAL_NAMES[vid]
            clash = root.children.pop(vname, None)
            if clash:  # a real folder with the same name gets a suffix
                real = self.nodes[clash]
                real.name = f"{vname} [{clash[:8]}]"
                root.children[real.name] = clash
            v = self.nodes[vid]
            v.name, v.parent = vname, root.id
            root.children[vname] = vid

    @staticmethod
    def _assign_names(nodes: list[Node], parent_id: str) -> dict[str, str]:
        """Give each child a unique display name; duplicates get an id suffix."""
        groups: dict[str, list[Node]] = defaultdict(list)
        for n in nodes:
            groups[n.base_display_name()].append(n)
        out: dict[str, str] = {}
        for base, members in groups.items():
            members.sort(key=lambda n: (n.local_only, n.ctime, n.id))
            for i, n in enumerate(members):
                if i == 0:
                    name = base
                else:
                    stem, ext = os.path.splitext(base)
                    if n.is_dir or (n.is_native and not n.export):
                        stem, ext = base, ""
                    name = f"{stem} [{n.id[:8]}]{ext}"
                n.name = name
                n.parent = parent_id
                out[name] = n.id
        return out

    def _resolve(self, path: str) -> Node:
        node = self.nodes[self.root_id]
        for part in path.split("/"):
            if not part:
                continue
            if not node.is_dir:
                raise FuseOSError(errno.ENOTDIR)
            self._ensure_listed(node)
            with self.tree_lock:
                cid = node.children.get(part) if node.children is not None else None
            if cid is None:
                raise FuseOSError(errno.ENOENT)
            node = self.nodes[cid]
        return node

    def _resolve_parent(self, path: str) -> tuple[Node, str]:
        parent_path, _, name = path.rstrip("/").rpartition("/")
        parent = self._resolve(parent_path or "/")
        if not parent.is_dir:
            raise FuseOSError(errno.ENOTDIR)
        self._ensure_listed(parent)
        if len(name.encode()) > 255:
            raise FuseOSError(errno.ENAMETOOLONG)
        return parent, name

    def _lookup(self, parent: Node, name: str) -> Node | None:
        with self.tree_lock:
            cid = (parent.children or {}).get(name)
            return self.nodes.get(cid) if cid else None

    def _attach(self, parent: Node, name: str, node: Node) -> None:
        with self.tree_lock:
            self.nodes[node.id] = node
            node.name = name
            node.parent = parent.id
            if parent.children is not None:
                parent.children[name] = node.id

    def _detach(self, node: Node) -> None:
        with self.tree_lock:
            parent = self.nodes.get(node.parent or "")
            if parent and parent.children and parent.children.get(node.name) == node.id:
                del parent.children[node.name]

    def _open_handles(self, node: Node) -> int:
        with self.tree_lock:
            return sum(1 for h in self.handles.values() if h.node_id == node.id)

    def _forget(self, node: Node) -> None:
        """Remove a deleted node; keep its data while it is still open (POSIX semantics)."""
        self._detach(node)
        self.pending.remove(node.id)
        if self._open_handles(node):
            node.unlinked = True
            return
        self.cache.drop(node.id)
        if node.local_only or node.unborn:
            with self.tree_lock:
                self.nodes.pop(node.id, None)

    def _remove(self, node: Node) -> None:
        """Delete: to the Drive trash normally, permanently when already in the trash."""
        if not node.local_only and not node.unborn and self._under_local_dir(node):
            # Emptying the file manager's trash: it stays in Google Drive's trash (which
            # empties itself after 30 days), so nothing is lost by accident.
            self._forget(node)
            return
        with self.tree_lock:
            unborn = node.unborn
            if unborn:
                node.dirty = False  # a queued upload then does nothing
        if unborn:
            if self._upload_lock[node.id].locked():
                # Being created on Drive right now: keep the data for that upload,
                # which trashes the file when it finishes.
                self._detach(node)
                node.unlinked = True
                self.pending.remove(node.id)
            else:  # never reached Drive: nothing to do there
                self._forget(node)
            return
        if node.in_trash:
            self.client.delete(node.id)
        elif not node.local_only:
            self.client.trash(node.id)
            self._mark_stale(TRASH)
        self._forget(node)

    def _mark_stale(self, node_id: str) -> None:
        node = self.nodes.get(node_id)
        if node is not None:
            node.listed_at = float("-inf")

    # -- new files without a round trip ---------------------------------------

    UPLOAD_WORKERS = 4
    ID_POOL_LOW, ID_BATCH = 50, 200

    def _id_loop(self) -> None:
        """Keep a pool of pre-generated file ids so creating a file needs no network."""
        while not self._stop.is_set():
            with self._id_lock:
                need = len(self._id_pool) < self.ID_POOL_LOW
            wait = 60
            if need:
                try:
                    ids = self.client.generate_ids(self.ID_BATCH)
                    with self._id_lock:
                        self._id_pool.extend(ids)
                except OfflineError:
                    wait = 30
                except Exception as e:  # files are then created the slower way
                    log.warning("could not pre-generate file ids: %s", e)
                    wait = 600
            self._id_wake.wait(wait)
            self._id_wake.clear()

    def _take_id(self, parent: Node) -> str | None:
        if self._in_shared_drive(parent):
            return None  # keep shared drives on the simple, always-supported path
        with self._id_lock:
            fid = self._id_pool.pop() if self._id_pool else None
            low = len(self._id_pool) < self.ID_POOL_LOW
        if low:
            self._id_wake.set()
        return fid

    def _in_shared_drive(self, node: Node | None) -> bool:
        while node is not None:
            if node.drive_root or node.id == SHARED_DRIVES:
                return True
            node = self.nodes.get(node.parent) if node.parent else None
        return False

    def _new_unborn(self, fid: str, title: str, mime: str) -> Node:
        now = _now_iso()
        node = self._new_node({"id": fid, "name": title, "mimeType": mime, "size": "0",
                               "modifiedTime": now, "createdTime": now,
                               "capabilities": {"canEdit": True}})
        node.unborn = True
        node.dirty = True
        node.meta = None  # nothing from Drive yet (also keeps it out of tree.json)
        return node

    def _under_local_dir(self, node: Node | None) -> bool:
        """True inside a folder that exists only on this computer (e.g. .Trash-1000)."""
        while node is not None:
            if node.local_only and node.is_dir:
                return True
            node = self.nodes.get(node.parent) if node.parent else None
        return False

    def _resolve_here(self, path: str) -> Node:
        """Resolve `path` and make sure the node records that folder as its parent.

        A trashed item can appear in both the file manager's trash and the Trash folder."""
        node = self._resolve(path)
        parent_path, _, name = path.rstrip("/").rpartition("/")
        if node.id != self.root_id:
            parent = self._resolve(parent_path or "/")
            with self.tree_lock:
                if node.parent != parent.id and (parent.children or {}).get(name) == node.id:
                    node.parent, node.name = parent.id, name
        return node

    def _writable_parent(self, parent: Node) -> None:
        if parent.virtual or parent.in_trash:
            raise FuseOSError(errno.EACCES)

    # -- content helpers -----------------------------------------------------

    def _entry(self, node: Node) -> CacheEntry:
        if node.is_local:
            return self.cache.reopen_local(node.id, node.version)
        return self.cache.get(node.id, node.version, node.size)

    def _fetcher(self, node: Node):
        def fetch(start: int, end: int) -> bytes:
            self.status.begin_download(node.title)
            try:
                return self.client.download_range(node.id, start, end)
            finally:
                self.status.end_download(node.title)
        return fetch

    def _make_local(self, node: Node, truncate: bool = False) -> CacheEntry:
        """Bring the whole file into the local cache so it can be modified."""
        entry = self._entry(node)
        if not node.is_local:
            with self.tree_lock:
                node.base_revision = node.revision
        if truncate:
            entry.truncate(0)
        elif not node.is_local:
            entry.ensure_all(self._fetcher(node))
        with self.tree_lock:
            node.local_size = entry.size
        return entry

    def _export_path(self, node: Node) -> Path:
        return self.cache.export_dir / f"{node.id}{node.export[0]}"

    def _known_export_size(self, node: Node) -> int | None:
        if node.export_size is None:
            try:
                meta = json.loads(self._export_path(node).with_suffix(".json").read_text())
                if meta.get("version") == node.version:
                    node.export_size = int(meta["size"])
            except (OSError, ValueError, KeyError):
                pass
        return node.export_size

    def _ensure_export(self, node: Node) -> Path:
        path = self._export_path(node)
        with self._export_locks[node.id]:
            if self._known_export_size(node) is not None and path.exists():
                return path
            data = self.client.export(node.id, node.export[1])
            path.write_bytes(data)
            path.with_suffix(".json").write_text(json.dumps({"version": node.version,
                                                             "size": len(data)}))
            node.export_size = len(data)
            return path

    # -- uploads -------------------------------------------------------------

    def _upload(self, node: Node) -> None:
        if node.local_only:
            return
        with self._upload_lock[node.id]:
            if not node.dirty:
                return
            entry = self._entry(node)
            with self.tree_lock:
                node.dirty = False  # writes during the upload set it again
                mtime = node.pending_mtime
                base = node.base_revision
                parent = self.nodes.get(node.parent or "")
                unborn, title = node.unborn, node.title
            if unborn and (node.unlinked or parent is None):
                return  # deleted before it ever reached Drive
            total = entry.size
            self.status.set_upload(node.id, node.title, 0, total)
            try:
                if base and self._has_conflict(node, base):
                    self._save_conflicted_copy(node, entry)
                    return

                def progress(sent: int, size: int) -> None:
                    self.status.set_upload(node.id, title, sent, size)
                    if sent < size and self._stop.is_set():
                        raise ShuttingDown("continues at the next start")
                if unborn:
                    meta = self.client.upload_new(node.id, title, parent.drive_id, node.mime,
                                                  str(entry.data_path), modified_ns=mtime,
                                                  progress=progress)
                else:
                    meta = self.client.upload(node.id, str(entry.data_path), modified_ns=mtime,
                                              progress=progress)
            except Exception:
                with self.tree_lock:
                    node.dirty = True
                raise
            finally:
                self.status.end_upload(node.id)
            with self.tree_lock:
                entry = self.cache.peek(node.id) or entry  # may have been reopened meanwhile
                node.unborn = False
                wanted_title = node.title  # may have been renamed during the upload
                node.update(meta)
                if unborn:
                    node.title = wanted_title
                node.base_revision = node.revision
                late_mtime = node.pending_mtime if node.pending_mtime != mtime else None
                if not node.dirty:
                    node.pending_mtime = None
                    entry.mark_version(node.version, node.size)
                    if not node.writers:
                        node.local_size = None
                    self.pending.remove(node.id)
            log.info("uploaded %s (%d bytes)", node.title, node.size)
            if unborn:
                self._after_first_upload(node, title, parent)
            if late_mtime and not node.dirty:
                # The modification time was set while uploading (e.g. by a copy tool).
                meta = self.client.update(node.id, modified_ns=late_mtime)
                with self.tree_lock:
                    if not (node.dirty or node.writers):
                        node.update(meta)

    def _has_conflict(self, node: Node, base_revision: str) -> bool:
        remote = self.client.get(node.id)
        current = remote.get("headRevisionId")
        return bool(current) and current != base_revision

    def _save_conflicted_copy(self, node: Node, entry: CacheEntry) -> None:
        """The file changed on Drive while we edited it: keep both versions."""
        stem, ext = os.path.splitext(node.title)
        title = f"{stem} (conflicted copy {datetime.now():%Y-%m-%d %H%M}){ext}"
        remote = self.client.get(node.id)
        parent_drive_id = (remote.get("parents") or ["root"])[0]
        copy = self.client.create(title, parent_drive_id, node.mime)
        self.client.upload(copy["id"], str(entry.data_path))
        log.warning("conflict on %s: local changes saved as %s", node.title, title)
        with self.tree_lock:
            node.update(remote)
            node.base_revision = node.revision
            node.pending_mtime = None
            if not node.dirty:
                self.pending.remove(node.id)
            if not node.writers:
                node.local_size = None
                self.cache.drop(node.id)
            parent = self.nodes.get(node.parent or "")
            if parent is not None:
                parent.listed_at = float("-inf")
        with self.status.lock:
            self.status.conflicts.append({"name": node.title, "copy": title, "time": time.time()})
        notify(f"“{node.title}” was changed elsewhere",
               f"Your version was saved as “{title}” so nothing is lost.")

    def _after_first_upload(self, node: Node, sent_title: str, sent_parent: Node) -> None:
        """Apply deletes and renames made while a new file was being created on Drive."""
        with self.tree_lock:
            deleted = node.unlinked or self.nodes.get(node.id) is not node
            parent = self.nodes.get(node.parent or "")
            title = node.title
        if deleted:
            self.client.trash(node.id)
            self._mark_stale(TRASH)
            if not self._open_handles(node):
                self.cache.drop(node.id)
                with self.tree_lock:
                    if self.nodes.get(node.id) is node:
                        self.nodes.pop(node.id)
            return
        moved = parent is not None and parent.id != sent_parent.id
        if title != sent_title or moved:
            meta = self.client.update(
                node.id, name=title if title != sent_title else None,
                add_parent=parent.drive_id if moved else None,
                remove_parent=sent_parent.drive_id if moved else None)
            with self.tree_lock:
                if not (node.dirty or node.writers):
                    node.update(meta)

    SHUTDOWN_UPLOAD_TIME = 5  # seconds
    OFFLINE_RETRY = 15
    FAILURE_NOTICE_INTERVAL = 600

    def _upload_with_retry(self, node: Node, attempt: int = 0) -> None:
        while not self._stop.is_set():
            try:
                self._upload(node)
            except OfflineError:
                # Not this file's fault: wait for the connection instead of reporting
                # (and rescheduling) every waiting file.
                self._stop.wait(self.OFFLINE_RETRY)
                continue
            except ShuttingDown:
                return
            except Exception as e:
                if isinstance(e, NotFound) and self._rescue_from_deleted_folder(node):
                    continue
                self._upload_failed(node, e, attempt)
            else:
                with self.status.lock:
                    self.status.failed.pop(node.id, None)
            finally:
                self._close_if_idle(node)
            return

    def _upload_failed(self, node: Node, e: Exception, attempt: int) -> None:
        if self._stop.is_set():
            return
        delay = min(30 * 2 ** attempt, 900)
        log.error("upload of %s failed (%s); retrying in %ds", node.title, e, delay)
        now = time.monotonic()
        with self.status.lock:
            self.status.failed[node.id] = (node.title, str(e))
            count = len(self.status.failed)
            tell = now - self._last_failure_notice > self.FAILURE_NOTICE_INTERVAL
            if tell:
                self._last_failure_notice = now
        if tell:  # one notice for a whole batch, not one per file
            what = f"“{node.title}”" if count == 1 else f"{count} files"
            notify(f"Couldn’t upload {what}",
                   "GuiDrive will keep retrying. Your changes are safe on this computer.")
        t = threading.Timer(delay, self._upload_in_background, (node, attempt + 1))
        t.daemon = True
        t.start()

    def _rescue_from_deleted_folder(self, node: Node) -> bool:
        """A new file's folder was deleted on Drive: upload it to the top folder instead."""
        parent = self.nodes.get(node.parent or "")
        if not node.unborn or parent is None or parent.id == self.root_id:
            return False
        try:
            if not self.client.get(parent.drive_id).get("trashed"):
                return False
        except NotFound:
            pass
        except Exception:
            return False
        root = self.nodes[self.root_id]
        log.warning("folder of %s no longer exists; uploading it to the top folder", node.title)
        self._detach(node)
        name = node.name
        if self._lookup(root, name) is not None:
            name = f"{node.id[:8]} {name}"
        self._attach(root, name, node)
        self._recovered[root.id].add(node.id)
        self._record_pending(node)
        return True

    @contextlib.contextmanager
    def _using(self, *nodes: Node):
        """Keep these files' cache entries in place while working on them."""
        ids = [n.id for n in nodes]
        with self.tree_lock:
            self._in_use.update(ids)
        try:
            yield
        finally:
            with self.tree_lock:
                self._in_use.subtract(ids)
                for i in ids:
                    if self._in_use[i] <= 0:
                        del self._in_use[i]

    def _close_if_idle(self, node: Node) -> None:
        """Close the cache file of a file nobody has open; it is reopened when needed.

        Thousands of files can be waiting for upload, so they must not stay open."""
        with self.tree_lock:
            if not node.writers and not self._in_use[node.id] and not any(h.node_id == node.id for h in self.handles.values()):
                self.cache.forget(node.id)

    def _upload_in_background(self, node: Node, attempt: int = 0) -> None:
        if node.dirty:
            try:
                self._record_pending(node)
            except OSError as e:
                log.error("could not record %s as waiting for upload: %s", node.title, e)
        with self.status.lock:
            if node.id in self.status.queued:
                return  # already waiting; it uploads the latest content anyway
            self.status.queued.add(node.id)

        def run() -> None:
            with self.status.lock:
                self.status.queued.discard(node.id)
            self._upload_with_retry(node, attempt)
        try:
            self._uploads.submit(run)
        except RuntimeError:  # shutting down: recorded, continues at the next start
            pass

    # -- stat ----------------------------------------------------------------

    def _stat(self, node: Node) -> dict:
        if node.is_dir:
            mode = stat.S_IFDIR | (0o555 if node.virtual and node.id != TRASH
                                   else 0o700 if node.local_only else 0o755)
        elif node.read_only:
            mode = stat.S_IFREG | 0o444
        else:
            mode = stat.S_IFREG | 0o644
        if node.export:
            self._known_export_size(node)
        size = node.current_size()
        mtime = node.pending_mtime or node.mtime
        return {
            "st_mode": mode,
            "st_nlink": 2 if node.is_dir else 1,
            "st_size": size,
            "st_blocks": (size + 511) // 512,
            "st_uid": self.uid,
            "st_gid": self.gid,
            "st_mtime": mtime,
            "st_atime": mtime,
            "st_ctime": node.ctime,
        }

    # -- change feed ---------------------------------------------------------

    def _poll_changes(self) -> None:
        while not self._stop.wait(self.poll_interval):
            if self._change_token is None:  # started offline: catch up once reconnected
                try:
                    self._change_token = self.client.start_page_token()
                except Exception:
                    continue
                self._reconnected_after_offline_start()
                continue
            try:
                changes, self._change_token = self.client.changes(self._change_token)
            except Exception as e:
                log.warning("change poll failed: %s", e)
                continue
            for change in changes:
                self._apply_change(change)

    def _apply_change(self, change: dict) -> None:
        file_id = change.get("fileId")
        meta = change.get("file") or {}
        removed = change.get("removed") or meta.get("trashed", False)
        with self.tree_lock:
            stale = set(meta.get("parents", []))
            node = self.nodes.get(file_id)
            if node is not None:
                if node.parent:
                    stale.add(node.parent)
                busy = node.dirty or node.writers or node.is_local or node.pending_ops
                if not removed and meta and not busy:
                    old_version = node.version
                    node.update(meta)
                    if node.version != old_version and not node.is_dir:
                        self.cache.drop(node.id)
                        node.export_size = None
            if not any(p in self.nodes for p in stale):
                stale.add(SHARED_WITH_ME)  # not in our tree: probably shared with us
            if removed or (node is not None and node.in_trash):
                stale.add(TRASH)
            for pid in stale:
                parent = self.nodes.get(pid)
                if parent is not None and parent.is_dir:
                    parent.listed_at = float("-inf")

    # -- read-side operations ------------------------------------------------

    @_translate_errors
    def getattr(self, path, fh=None):
        fh = _fh(fh)
        if fh is not None and fh in self.handles:
            return self._stat(self.nodes[self.handles[fh].node_id])
        return self._stat(self._resolve(path))

    @_translate_errors
    def readdir(self, path, fh):
        node = self._resolve(path)
        if not node.is_dir:
            raise FuseOSError(errno.ENOTDIR)
        self._ensure_listed(node)
        with self.tree_lock:
            names = list(node.children or {})
        return [".", "..", *names]

    @_translate_errors
    def statfs(self, path):
        stamp, quota = self._quota
        if time.monotonic() - stamp > 60:
            try:
                quota = self.client.about().get("storageQuota", {})
                self._quota = (time.monotonic(), quota)
            except Exception as e:
                log.warning("quota lookup failed: %s", e)
        bsize = 4096
        usage = int(quota.get("usage", 0))
        limit = int(quota.get("limit", 0)) or max(usage, 0) + (1 << 50)  # unlimited plans
        free = max(limit - usage, 0)
        return {
            "f_bsize": bsize, "f_frsize": bsize,
            "f_blocks": limit // bsize, "f_bfree": free // bsize, "f_bavail": free // bsize,
            "f_files": 1 << 30, "f_ffree": 1 << 30, "f_favail": 1 << 30,
            "f_namemax": 255,
        }

    @_translate_errors
    def open(self, path, fi):
        node = self._resolve(path)
        if node.is_dir:
            raise FuseOSError(errno.EISDIR)
        flags = fi.flags
        writable = (flags & os.O_ACCMODE) in (os.O_WRONLY, os.O_RDWR)
        if writable:
            if node.read_only:
                raise FuseOSError(errno.EACCES)
            with self._using(node):
                self._make_local(node, truncate=bool(flags & os.O_TRUNC))
                with self.tree_lock:
                    if flags & os.O_TRUNC:
                        node.dirty = True
                    node.writers += 1
                    fi.fh = self._new_handle(node, True)
            return 0
        elif node.export:
            self._ensure_export(node)
            fi.direct_io = 1  # size is only known after exporting
        fi.fh = self._new_handle(node, writable)
        return 0

    def _new_handle(self, node: Node, writable: bool) -> int:
        fh = next(self._fh)
        with self.tree_lock:
            self.handles[fh] = Handle(node.id, writable)
        return fh

    @_translate_errors
    def read(self, path, size, offset, fi):
        handle = self.handles.get(_fh(fi))
        if handle is None:
            raise FuseOSError(errno.EBADF)
        node = self.nodes[handle.node_id]
        if node.is_native:
            if node.export:
                with open(self._ensure_export(node), "rb") as f:
                    f.seek(offset)
                    return f.read(size)
            return node.link_bytes()[offset:offset + size]
        total = node.current_size()
        if offset >= total:
            return b""
        end = min(total, offset + size)
        entry = self._entry(node)
        if not node.is_local:
            entry.ensure(offset, end, self._fetcher(node))
            sequential = handle.last_end == offset
            next_chunk = (end // CHUNK + 1) * CHUNK
            if sequential and next_chunk < total:
                self._prefetch.submit(self._prefetch_chunk, entry, node, next_chunk)
        handle.last_end = end
        return entry.read(offset, end - offset)

    def _prefetch_chunk(self, entry: CacheEntry, node: Node, offset: int) -> None:
        try:
            entry.ensure(offset, offset + 1, self._fetcher(node))
        except Exception as e:
            log.debug("prefetch failed: %s", e)

    @_translate_errors
    def release(self, path, fi):
        with self.tree_lock:
            handle = self.handles.pop(_fh(fi), None)
        if handle is None:
            return 0
        node = self.nodes.get(handle.node_id)
        if node is None:
            return 0
        upload = False
        with self.tree_lock:
            if handle.writable:
                node.writers -= 1
                upload = node.writers == 0 and node.dirty and not node.unlinked
                if (node.writers == 0 and not node.dirty and not node.local_only
                        and not self._upload_lock[node.id].locked()):
                    # Opened for writing but never modified: the cache is still
                    # identical to the remote version, so serve it as such.
                    node.local_size = None
        if node.unlinked and not self._open_handles(node):
            self._forget(node)
            return 0
        if upload:
            self._upload_in_background(node)
        self._close_if_idle(node)
        self.cache.evict(self._protected_ids(), self._drop_if_unused)
        return 0

    def _protected_ids(self) -> set[str]:
        with self.tree_lock:
            busy = {n.id for n in self.nodes.values() if n.writers or n.dirty or n.is_local}
        return busy | self.pinned_ids | set(self.pending.ids)

    def _drop_if_unused(self, file_id: str) -> bool:
        """Delete a cached file unless it is in use or Drive doesn't have it yet.

        Files keep arriving while the cache is cleaned up. Checking and deleting under
        tree_lock means a file created meanwhile is either seen here or created after."""
        with self.tree_lock:
            node = self.nodes.get(file_id)
            if node is not None and (node.writers or node.dirty or node.is_local
                                     or self._in_use[file_id] or self._open_handles(node)):
                return False
            if file_id in self.pinned_ids or file_id in self.pending.ids:
                return False
            self.cache.drop(file_id)
            return True

    @_translate_errors
    def fsync(self, path, datasync, fi):
        handle = self.handles.get(_fh(fi))
        if handle and handle.writable:
            self._upload(self.nodes[handle.node_id])
        return 0

    # -- write-side operations -----------------------------------------------

    @_translate_errors
    def create(self, path, mode, fi):
        parent, name = self._resolve_parent(path)
        self._writable_parent(parent)
        if self._lookup(parent, name) is not None:
            raise FuseOSError(errno.EEXIST)
        mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
        if is_local_only_name(name) or self._under_local_dir(parent):
            node = self._new_node({"id": f"local-{uuid.uuid4().hex}", "name": drive_title(name),
                                   "mimeType": mime, "modifiedTime": _now_iso()},
                                  local_only=True)
        elif (fid := self._take_id(parent)) is not None:
            node = self._new_unborn(fid, drive_title(name), mime)
        else:
            node = self._new_node(self.client.create(drive_title(name), parent.drive_id, mime))
            node.base_revision = node.revision
        with self._using(node):
            entry = self.cache.get(node.id, node.version, 0)
            entry.truncate(0)
            self._attach(parent, name, node)
            with self.tree_lock:
                node.local_size = 0
                node.writers += 1
                fh = next(self._fh)
                self.handles[fh] = Handle(node.id, True)
        fi.fh = fh
        return 0

    @_translate_errors
    def write(self, path, data, offset, fi):
        handle = self.handles.get(_fh(fi))
        if handle is None or not handle.writable:
            raise FuseOSError(errno.EBADF)
        node = self.nodes[handle.node_id]
        entry = self._entry(node)
        entry.write(bytes(data), offset)
        with self.tree_lock:
            node.local_size = entry.size
            node.dirty = True
            if node.local_only:
                node.mtime = time.time_ns()
        return len(data)

    @_translate_errors
    def truncate(self, path, length, fh=None):
        fh = _fh(fh)
        if fh is not None and fh in self.handles:
            node = self.nodes[self.handles[fh].node_id]
        else:
            node = self._resolve(path)
        if node.is_dir:
            raise FuseOSError(errno.EISDIR)
        if node.read_only:
            raise FuseOSError(errno.EACCES)
        with self._using(node):
            entry = self._make_local(node, truncate=(length == 0))
            entry.truncate(length)
            with self.tree_lock:
                node.local_size = length
                node.dirty = True
                open_for_write = node.writers > 0
        if not open_for_write:
            self._upload_in_background(node)
        return 0

    @_translate_errors
    def mkdir(self, path, mode):
        parent, name = self._resolve_parent(path)
        self._writable_parent(parent)
        if self._lookup(parent, name) is not None:
            raise FuseOSError(errno.EEXIST)
        if self._under_local_dir(parent) or (parent.id == self.root_id
                                             and is_trash_dir_name(name)):
            # The file manager's trash folder (and anything in it): this computer only.
            node = self._new_node({"id": f"local-{uuid.uuid4().hex}", "name": name,
                                   "mimeType": FOLDER_MIME, "modifiedTime": _now_iso()},
                                  local_only=True)
            node.children = {}
            node.listed_at = float("inf")
            self._attach(parent, name, node)
            return 0
        node = self._new_node(self.client.create_folder(drive_title(name), parent.drive_id))
        node.children = {}
        node.listed_at = time.monotonic()
        self._attach(parent, name, node)
        return 0

    @_translate_errors
    def unlink(self, path):
        node = self._resolve_here(path)
        if node.is_dir:
            raise FuseOSError(errno.EISDIR)
        self._remove(node)
        return 0

    @_translate_errors
    def rmdir(self, path):
        node = self._resolve_here(path)
        if not node.is_dir:
            raise FuseOSError(errno.ENOTDIR)
        if node.id == self.root_id or node.virtual or node.drive_root:
            raise FuseOSError(errno.EACCES if node.id != self.root_id else errno.EBUSY)
        if node.local_only or not self._under_local_dir(node):
            self._ensure_listed(node)
            if node.children:
                raise FuseOSError(errno.ENOTEMPTY)
        self._remove(node)
        return 0

    @_translate_errors
    def rename(self, old, new):
        node = self._resolve_here(old)
        if node.id == self.root_id:
            raise FuseOSError(errno.EBUSY)
        if node.virtual or node.drive_root:
            raise FuseOSError(errno.EACCES)
        new_parent, new_name = self._resolve_parent(new)
        if node.in_trash or new_parent.id == TRASH or new_parent.in_trash:
            return self._rename_trash(node, new_parent, new_name)
        moving = node.parent != new_parent.id
        if new_parent.virtual and moving:
            raise FuseOSError(errno.EACCES)
        old_parent = self.nodes.get(node.parent) if node.parent else None
        if moving and old_parent is not None and old_parent.virtual:
            raise FuseOSError(errno.EACCES)  # can't move out of "Shared with me" here
        # Refuse to move a folder into itself.
        p = new_parent
        while p is not None:
            if p.id == node.id:
                raise FuseOSError(errno.EINVAL)
            p = self.nodes.get(p.parent) if p.parent else None

        existing = self._lookup(new_parent, new_name)
        if existing is not None and existing.id == node.id:
            return 0
        to_local_name = is_local_only_name(new_name) or self._under_local_dir(new_parent)

        if existing is not None:
            if existing.is_dir and not node.is_dir:
                raise FuseOSError(errno.EISDIR)
            if node.is_dir and not existing.is_dir:
                raise FuseOSError(errno.ENOTDIR)
            if (not node.is_dir and not node.is_native and not existing.read_only
                    and not existing.local_only and not to_local_name):
                # "Save by rename" (write temp file, rename over original): put the new
                # content into the existing Drive file so it keeps its id, sharing and
                # version history.
                self._replace_content(node, existing)
                return 0
            if existing.is_dir:
                self._ensure_listed(existing)
                if existing.children:
                    raise FuseOSError(errno.ENOTEMPTY)
            self._remove(existing)

        if node.unborn and not (to_local_name and self._upload_lock[node.id].locked()):
            # Not on Drive yet: the upload uses the new name (or fixes it up afterwards).
            self._detach(node)
            with self.tree_lock:
                node.title = drive_title(new_name)
                if to_local_name and node.unborn:  # e.g. renamed to "x.part": keep it local
                    node.unborn, node.local_only = False, True
                    self.pending.remove(node.id)
            self._attach(new_parent, new_name, node)
            if node.id in self.pending.ids:
                self._record_pending(node)
            return 0

        if node.local_only:
            if to_local_name:
                self._detach(node)
                node.title = drive_title(new_name)
                self._attach(new_parent, new_name, node)
            else:
                self._promote(node, new_parent, new_name)
            return 0

        if self._under_local_dir(new_parent):
            # Moved into the file manager's trash (.Trash-1000): Google Drive's trash.
            if node.virtual or node.drive_root:
                raise FuseOSError(errno.EACCES)
            self._detach(node)
            with self.tree_lock:
                node.in_trash = True
                if node.is_dir:
                    node.children = None
            self._attach(new_parent, new_name, node)
            stale = [p.id for p in (old_parent,) if p is not None] + [TRASH]
            self._queue_drive_change(node, lambda: self._trash_op(node), stale,
                                     "move to the trash")
            return 0

        title = drive_title(new_name)
        suffix = node.display_suffix()
        if suffix and title.endswith(suffix):
            title = title[: -len(suffix)]
        change = {"name": title if title != node.title else None,
                  "add_parent": new_parent.drive_id if moving else None,
                  "remove_parent": old_parent.drive_id if moving and old_parent else None}
        if not node.can_edit:
            # Might be refused: ask Drive first so the error reaches the program.
            meta = self.client.update(node.id, **change)
            self._detach(node)
            with self.tree_lock:
                if not (node.dirty or node.writers):
                    node.update(meta)
                else:
                    node.title = meta.get("name", title)
            self._attach(new_parent, new_name, node)
            return 0
        # Done locally now; Drive is updated in the background, in order.
        self._detach(node)
        with self.tree_lock:
            node.title = title
        self._attach(new_parent, new_name, node)
        stale = [p.id for p in (old_parent, new_parent) if p is not None]
        self._queue_drive_change(node, lambda: self.client.update(node.id, **change), stale,
                                 "move or rename")
        return 0

    def _trash_op(self, node: Node) -> dict:
        with self._upload_lock[node.id]:  # a new file must reach Drive before it is trashed
            self.client.trash(node.id)
        return {}

    def _queue_drive_change(self, node: Node, op, stale: list[str], what: str) -> None:
        """Run `op` (which changes `node` on Drive) in the background, after earlier ones."""
        with self.tree_lock:
            node.pending_ops += 1
            self.status.pending_changes += 1
        try:
            self._meta_ops.submit(self._apply_drive_change, node, op, stale, what)
        except RuntimeError:  # shutting down
            self._apply_drive_change(node, op, stale, what)

    def _apply_drive_change(self, node: Node, op, stale: list[str], what: str) -> None:
        attempt = 0
        meta = None
        try:
            while True:
                try:
                    meta = op()
                    break
                except OfflineError:
                    if self._stop.wait(15):
                        log.error("unmounted while offline; not moved on Drive: %s", node.title)
                        return
                except Exception as e:
                    if isinstance(e, DriveError) and e.status and 400 <= e.status < 500 \
                            and e.status != 429:
                        log.error("could not %s %s: %s", what, node.title, e)
                        notify(f"Couldn’t {what} “{node.title}”",
                               "Google Drive refused the change.")
                        meta = None
                        break
                    attempt += 1
                    if attempt > 5 or self._stop.wait(min(60, 2 ** attempt)):
                        log.error("could not %s %s: %s", what, node.title, e)
                        meta = None
                        break
            with self.tree_lock:
                if meta and node.pending_ops == 1 and not (
                        node.dirty or node.writers or node.is_local):
                    node.update(meta)
        finally:
            with self.tree_lock:
                node.pending_ops -= 1
                self.status.pending_changes -= 1
                if meta is None and node.pending_ops == 0:
                    for pid in stale:  # show Drive's actual state again
                        self._mark_stale(pid)

    def _rename_trash(self, node: Node, new_parent: Node, new_name: str) -> int:
        """Moves into the Trash folder trash an item; moves out of it restore the item."""
        if self._under_local_dir(new_parent):  # rearranging the file manager's trash
            self._detach(node)
            self._attach(new_parent, new_name, node)
            return 0
        if node.pending_ops:  # e.g. still being moved to the trash: finish that first
            self._meta_ops.submit(lambda: None).result()
        if new_parent.id == TRASH and not node.in_trash:
            if node.virtual or node.drive_root:
                raise FuseOSError(errno.EACCES)
            self._remove(node)
            return 0
        if new_parent.id == TRASH or new_parent.in_trash or new_parent.virtual:
            raise FuseOSError(errno.EACCES)  # no renaming or moving within the trash
        if self._lookup(new_parent, new_name) is not None:
            raise FuseOSError(errno.EEXIST)  # never overwrite anything when restoring
        title = drive_title(new_name)
        suffix = node.display_suffix()
        if suffix and title.endswith(suffix):
            title = title[: -len(suffix)]
        old_parents = list(node.meta.get("parents") or [])
        moving = new_parent.drive_id not in old_parents
        meta = self.client.update(
            node.id, trashed=False,
            name=title if title != node.title else None,
            add_parent=new_parent.drive_id if moving else None,
            remove_parent=",".join(old_parents) if moving and old_parents else None)
        self._detach(node)
        with self.tree_lock:
            node.update(meta)
            node.in_trash = False
            if node.is_dir:
                node.children = None
        self._attach(new_parent, new_name, node)
        self._mark_stale(TRASH)
        return 0

    def _replace_content(self, src: Node, dst: Node) -> None:
        with self._using(src, dst):
            self._replace_content_locked(src, dst)

    def _replace_content_locked(self, src: Node, dst: Node) -> None:
        src_entry = self._make_local(src)
        dst_entry = self._make_local(dst, truncate=True)
        dst_entry.copy_from(src_entry)
        with self.tree_lock:
            dst.local_size = dst_entry.size
            dst.dirty = True
            if src.pending_mtime:
                dst.pending_mtime = src.pending_mtime
            # Descriptors still open on the source now refer to the destination.
            for h in self.handles.values():
                if h.node_id == src.id:
                    h.node_id = dst.id
                    if h.writable:
                        src.writers -= 1
                        dst.writers += 1
            src.dirty = False
            dst_busy = dst.writers > 0
        self._remove(src)
        if not dst_busy:
            self._upload_in_background(dst)

    def _promote(self, node: Node, parent: Node, name: str) -> None:
        """A local-only file was renamed to a normal name: create it on Drive."""
        self._writable_parent(parent)
        fid = self._take_id(parent)
        meta = None if fid else self.client.create(drive_title(name), parent.drive_id, node.mime)
        self._detach(node)
        old_id = node.id
        with self.tree_lock:
            self.nodes.pop(old_id, None)
            node.id = node.drive_id = fid or meta["id"]
            node.local_only = False
            if meta is not None:
                node.update(meta)
                node.base_revision = node.revision
            else:  # created on Drive by its first upload
                node.unborn = True
                node.title = drive_title(name)
                node.meta = None
            node.dirty = True
            self.nodes[node.id] = node
            for h in self.handles.values():
                if h.node_id == old_id:
                    h.node_id = node.id
            busy = node.writers > 0
        self.cache.rekey(old_id, node.id)
        self._attach(parent, name, node)
        if not busy:
            self._upload_in_background(node)

    @_translate_errors
    def utimens(self, path, times=None):
        node = self._resolve(path)
        if node.read_only or node.id == self.root_id:
            return 0
        mtime = times[1] if times else time.time_ns()
        if node.local_only:
            node.mtime = mtime
            return 0
        with self.tree_lock:
            busy = (node.dirty or node.writers or node.unborn
                    or self._upload_lock[node.id].locked())
            if busy:
                node.pending_mtime = mtime
                if node.id in self.pending.ids:
                    self._record_pending(node)
        if not busy:
            meta = self.client.update(node.id, modified_ns=mtime)
            with self.tree_lock:
                node.update(meta)
        return 0

    # -- keep offline (pinned folders) -----------------------------------------

    def _pin_loop(self) -> None:
        last = None
        while not self._stop.is_set():
            paths = self._pin_paths()
            if paths != last or self._pin_wake.is_set():
                self._pin_wake.clear()
            last = paths
            try:
                self._sync_pins(paths)
            except Exception:
                log.exception("offline sync failed")
            # Sleep, but wake early when the list of pinned folders changes.
            deadline = time.monotonic() + self.pin_interval
            while time.monotonic() < deadline and not self._stop.is_set():
                if self._pin_wake.wait(min(3, self.pin_interval)) or self._pin_paths() != paths:
                    break

    def _pin_paths(self) -> list[str]:
        try:
            return sorted({p.strip("/") for p in self.pins_provider() if p.strip("/")})
        except Exception:
            return []

    def _walk_files(self, node: Node, seen: set[str]):
        if node.id in seen or node.local_only:
            return
        seen.add(node.id)
        if not node.is_dir:
            yield node
            return
        self._ensure_listed(node)
        with self.tree_lock:
            children = [self.nodes[c] for c in (node.children or {}).values() if c in self.nodes]
        for child in children:
            if not child.virtual:
                yield from self._walk_files(child, seen)

    def _sync_pins(self, paths: list[str]) -> None:
        report: dict[str, dict] = {}
        pinned: set[str] = set()
        jobs: list[tuple[str, Node]] = []
        for path in paths:
            try:
                root = self._resolve("/" + path)
                files = [f for f in self._walk_files(root, set())
                         if not f.is_native or f.export]
            except (FuseOSError, OfflineError, DriveError) as e:
                report[path] = {"files": 0, "cached": 0, "bytes": 0,
                                "error": "Not found" if isinstance(e, FuseOSError) else "Offline"}
                continue
            cached = 0
            for f in files:
                pinned.add(f.id)
                if self._pin_cached(f):
                    cached += 1
                else:
                    jobs.append((path, f))
            report[path] = {"files": len(files), "cached": cached,
                            "bytes": sum(f.current_size() for f in files)}
        self.pinned_ids = pinned
        self.status.set_pins(report)
        for path, f in jobs:
            if self._stop.is_set() or self._pin_paths() != paths:
                return
            try:
                self._download_for_offline(f)
            except OfflineError:
                return  # try again when back online
            except Exception as e:
                log.warning("could not make %s available offline: %s", f.title, e)
                continue
            report[path]["cached"] += 1
            self.status.set_pins(report)

    def _pin_cached(self, node: Node) -> bool:
        if node.is_local or self._pin_done.get(node.id) == node.version:
            return True
        if node.is_native:
            ok = self._known_export_size(node) is not None and self._export_path(node).exists()
        else:
            ok = self.cache.is_complete(node.id, node.version, node.size)
        if ok:
            self._pin_done[node.id] = node.version
        return ok

    def _download_for_offline(self, node: Node) -> None:
        if node.is_native:
            self._ensure_export(node)
        else:
            with self._using(node):
                self._entry(node).ensure_all(self._fetcher(node))
            self._close_if_idle(node)
        self._pin_done[node.id] = node.version

    # -- saved folder structure (for starting offline) -------------------------

    def _tree_save_loop(self) -> None:
        while not self._stop.wait(300):
            self._save_tree()

    def _save_tree(self) -> None:
        if self._change_token is None and not self.client.online:
            return  # never overwrite a good snapshot with one loaded from it
        with self.tree_lock:
            nodes = [{
                "meta": n.meta, "drive_id": n.drive_id, "name": n.name, "parent": n.parent,
                "children": n.children, "virtual": n.virtual, "drive_root": n.drive_root,
                "in_trash": n.in_trash,
            } for n in self.nodes.values()
                if not n.local_only and not n.unborn and n.meta is not None]
            data = {"version": 1, "root_id": self.root_id, "nodes": nodes}
        try:
            tmp = self.tree_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data))
            tmp.replace(self.tree_path)
        except OSError as e:
            log.warning("could not save folder structure: %s", e)

    def _load_tree(self) -> bool:
        try:
            data = json.loads(self.tree_path.read_text())
        except (OSError, ValueError):
            return False
        if data.get("version") != 1:
            return False
        for item in data["nodes"]:
            if item["virtual"]:
                node = self.nodes.get(item["meta"]["id"])
                if node is None:
                    continue
            else:
                node = self._new_node(item["meta"], drive_root=item["drive_root"])
                self.nodes[node.id] = node
            node.drive_id = item["drive_id"]
            node.name = item["name"]
            node.parent = item["parent"]
            node.children = item["children"]
            node.in_trash = item["in_trash"]
        self.root_id = data["root_id"]
        self.nodes[self.root_id].name = ""
        # Listings are stale (refreshed when online) but usable while offline.
        self.client.online = False
        self.client.last_offline = time.monotonic()
        return True

    def _reconnected_after_offline_start(self) -> None:
        log.info("back online: refreshing folder listings")
        with self.tree_lock:
            for node in self.nodes.values():
                if node.is_dir:
                    node.listed_at = float("-inf")

    # chmod/chown are accepted and ignored so that `cp -a`, rsync etc. work.
    def chmod(self, path, mode):
        return 0

    def chown(self, path, uid, gid):
        return 0


FUSE_LOOP_ENDED_BY_SIGNAL = 8  # fuse_main()'s result when a signal stops it


def run(ops: DriveFS, mountpoint: str, debug: bool = False, **options) -> str:
    """Mount `ops` at `mountpoint` and serve requests until unmounted (blocks).

    Returns "unmounted", or "stopped" when a signal ended it (logout, shutdown,
    `systemctl stop`). Either way libfuse has unmounted the folder and run destroy()
    (which uploads anything still pending) before this returns."""
    opts = {"fsname": "guidrive", "subtype": "guidrive", "default_permissions": True,
            "noatime": True}
    opts.update(options)
    try:
        FUSE(ops, mountpoint, raw_fi=True, foreground=True, nothreads=False, debug=debug, **opts)
    except RuntimeError as e:
        if e.args == (FUSE_LOOP_ENDED_BY_SIGNAL,):
            return "stopped"
        raise
    return "unmounted"


def clear_cache(cache_dir: Path) -> None:
    waiting = PendingUploads(cache_dir).ids  # not on Drive yet: never delete these
    content = cache_dir / "content"
    if content.is_dir():
        for p in content.iterdir():
            if p.stem not in waiting:
                p.unlink(missing_ok=True)
    shutil.rmtree(cache_dir / "exports", ignore_errors=True)
