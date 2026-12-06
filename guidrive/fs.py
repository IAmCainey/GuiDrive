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
                    DriveClient, DriveError, NotFound, OfflineError, parse_time_ns)
from .notify import notify  # noqa: E402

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
VIRTUAL_NAMES = {SHARED_WITH_ME: "Shared with me", SHARED_DRIVES: "Shared drives"}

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


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat()


# --------------------------------------------------------------------------- nodes

class Node:
    """One Drive item (or local/virtual item) as seen by the filesystem."""

    __slots__ = ("id", "drive_id", "title", "name", "mime", "size", "mtime", "ctime",
                 "md5", "revision", "link", "can_edit", "parent", "children", "listed_at",
                 "writers", "dirty", "local_size", "pending_mtime", "base_revision",
                 "virtual", "local_only", "drive_root", "unlinked", "formats", "export_size")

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
        self.update(meta)

    def update(self, meta: dict) -> None:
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
        return self.is_native or not self.can_edit or self.virtual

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

    def __init__(self, directory: Path, file_id: str, version: str, size: int):
        self.file_id = file_id
        self.data_path = directory / f"{file_id}.data"
        self.meta_path = directory / f"{file_id}.json"
        self.lock = threading.Lock()
        self.inflight: dict[int, threading.Event] = {}
        self.version = version
        self.size = size
        self.have: set[int] = set()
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
                os.pwrite(self.fd, data, start)
                with self.lock:
                    self.have.add(idx)
                    self._save_meta()
            finally:
                with self.lock:
                    self.inflight.pop(idx, None)
                event.set()
            return

    def read(self, offset: int, size: int) -> bytes:
        return os.pread(self.fd, size, offset)

    def write(self, data: bytes, offset: int) -> None:
        os.pwrite(self.fd, data, offset)
        with self.lock:
            self.size = max(self.size, offset + len(data))
            self.have = set(range(self.chunk_count()))

    def truncate(self, length: int) -> None:
        os.ftruncate(self.fd, length)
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

    def close(self) -> None:
        try:
            os.close(self.fd)
        except OSError:
            pass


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
                entry.close()
            entry = self._entries[file_id] = CacheEntry(self.dir, file_id, version, size)
            return entry

    def peek(self, file_id: str) -> CacheEntry | None:
        with self._lock:
            return self._entries.get(file_id)

    def rekey(self, old_id: str, new_id: str) -> None:
        with self._lock:
            entry = self._entries.pop(old_id, None)
            if entry is None:
                return
            new_data = self.dir / f"{new_id}.data"
            new_meta = self.dir / f"{new_id}.json"
            os.replace(entry.data_path, new_data)  # the open fd follows the inode
            entry.meta_path.unlink(missing_ok=True)
            entry.file_id, entry.data_path, entry.meta_path = new_id, new_data, new_meta
            entry._save_meta()
            self._entries[new_id] = entry

    def drop(self, file_id: str) -> None:
        with self._lock:
            entry = self._entries.pop(file_id, None)
        if entry:
            entry.close()
        for suffix in (".data", ".json"):
            (self.dir / f"{file_id}{suffix}").unlink(missing_ok=True)

    def evict(self, protected: set[str]) -> None:
        """Delete least-recently-opened cached files until under the size limit."""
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
            self.drop(file_id)
            total -= used
        log.info("cache evicted down to %.1f MiB", total / 2**20)


# --------------------------------------------------------------------------- status

class Status:
    """Shared state the GUI shows; written to a JSON file by the mount process."""

    def __init__(self, path: Path | None, client: DriveClient):
        self.path = path
        self.client = client
        self.lock = threading.Lock()
        self.uploading: dict[str, str] = {}      # node id -> title
        self.failed: dict[str, tuple[str, str]] = {}  # node id -> (title, error)
        self.conflicts: deque[dict] = deque(maxlen=20)
        self.downloading: Counter[str] = Counter()  # title -> active chunk downloads
        self.listeners: list = []  # called with each changed snapshot
        self._last_written = None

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
                "uploading": sorted(self.uploading.values()),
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
                 show_shared: bool = True, status_path: Path | None = None):
        self.client = client
        self.poll_interval = poll_interval
        self.dir_ttl = dir_ttl
        self.formats = EXPORT_FORMATS.get(google_docs, {})
        self.show_shared = show_shared
        self.tree_lock = threading.RLock()
        self.nodes: dict[str, Node] = {}
        self.handles: dict[int, Handle] = {}
        self._fh = itertools.count(1)
        self._list_locks: dict[str, threading.Lock] = defaultdict(threading.Lock)
        self._export_locks: dict[str, threading.Lock] = defaultdict(threading.Lock)
        self._upload_lock: dict[str, threading.Lock] = defaultdict(threading.Lock)
        self.cache = ContentCache(cache_dir, cache_max_bytes)
        self.status = Status(status_path, client)
        self.uid, self.gid = os.getuid(), os.getgid()
        self._prefetch = ThreadPoolExecutor(max_workers=4, thread_name_prefix="prefetch")
        self._stop = threading.Event()
        self._quota: tuple[float, dict] = (0.0, {})

        root = self._new_node(client.get("root"))
        root.name = ""
        self.root_id = root.id
        self.nodes[root.id] = root
        now = _now_iso()
        for vid, vname in VIRTUAL_NAMES.items():
            v = Node({"id": vid, "name": vname, "mimeType": FOLDER_MIME, "modifiedTime": now},
                     virtual=True)
            self.nodes[vid] = v
        self._change_token = client.start_page_token()

    def _new_node(self, meta: dict, **kwargs) -> Node:
        return Node(meta, self.formats, **kwargs)

    # -- lifecycle -----------------------------------------------------------

    def init(self, path):
        threading.Thread(target=self._poll_changes, name="changes", daemon=True).start()
        threading.Thread(target=self._status_loop, name="status", daemon=True).start()

    def destroy(self, path):
        self._stop.set()
        self._prefetch.shutdown(wait=False, cancel_futures=True)
        # Last-chance upload of anything still dirty.
        for node in list(self.nodes.values()):
            if node.dirty and not node.local_only:
                try:
                    self._upload(node)
                except Exception as e:
                    log.error("could not upload %s on unmount: %s", node.title, e)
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
        if self._fresh(d):
            return
        with self._list_locks[d.id]:
            if self._fresh(d):
                return
            try:
                fresh = self._fetch_children(d)
            except OfflineError:
                if d.children is not None:
                    return  # serve the stale listing
                raise
            with self.tree_lock:
                # Keep local items Drive does not list (temp files, eventual consistency).
                seen = {n.id for n in fresh}
                for cid in (d.children or {}).values():
                    child = self.nodes.get(cid)
                    if child and cid not in seen and not child.virtual and (
                            child.local_only or child.dirty or child.writers):
                        fresh.append(child)
                d.children = self._assign_names(fresh, d.id)
                if d.id == self.root_id and self.show_shared:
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
        else:
            items = self.client.list_children(d.drive_id)
        out: list[Node] = []
        with self.tree_lock:
            for meta in items:
                node = self.nodes.get(meta["id"])
                if node is None:
                    node = self.nodes[meta["id"]] = self._new_node(
                        meta, drive_root=d.id == SHARED_DRIVES)
                elif not (node.is_local or node.writers or node.dirty):
                    old_version = node.version
                    node.update(meta)
                    if node.version != old_version and not node.is_dir:
                        self.cache.drop(node.id)
                        node.export_size = None
                out.append(node)
        return out

    def _add_virtual_dirs(self, root: Node) -> None:
        for vid, vname in VIRTUAL_NAMES.items():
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
        if self._open_handles(node):
            node.unlinked = True
            return
        self.cache.drop(node.id)
        if node.local_only:
            with self.tree_lock:
                self.nodes.pop(node.id, None)

    def _remove(self, node: Node) -> None:
        if not node.local_only:
            self.client.trash(node.id)
        self._forget(node)

    def _writable_parent(self, parent: Node) -> None:
        if parent.virtual:
            raise FuseOSError(errno.EACCES)

    # -- content helpers -----------------------------------------------------

    def _entry(self, node: Node) -> CacheEntry:
        if node.is_local:
            entry = self.cache.peek(node.id)
            if entry is not None:
                return entry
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
            with self.status.lock:
                self.status.uploading[node.id] = node.title
            try:
                if base and self._has_conflict(node, base):
                    self._save_conflicted_copy(node, entry)
                    return
                meta = self.client.upload(node.id, str(entry.data_path), modified_ns=mtime)
            except Exception:
                with self.tree_lock:
                    node.dirty = True
                raise
            finally:
                with self.status.lock:
                    self.status.uploading.pop(node.id, None)
            with self.tree_lock:
                node.update(meta)
                node.base_revision = node.revision
                if not node.dirty:
                    node.pending_mtime = None
                    entry.mark_version(node.version, node.size)
                    if not node.writers:
                        node.local_size = None
            log.info("uploaded %s (%d bytes)", node.title, node.size)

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

    def _upload_with_retry(self, node: Node, attempt: int = 0) -> None:
        try:
            self._upload(node)
        except Exception as e:
            delay = min(30 * 2 ** attempt, 900)
            log.error("upload of %s failed (%s); retrying in %ds", node.title, e, delay)
            with self.status.lock:
                first = node.id not in self.status.failed
                self.status.failed[node.id] = (node.title, str(e))
            if first:
                notify(f"Couldn’t upload “{node.title}”",
                       "GuiDrive will keep retrying. Your changes are safe on this computer.")
            if not self._stop.is_set():
                t = threading.Timer(delay, self._upload_with_retry, (node, attempt + 1))
                t.daemon = True
                t.start()
        else:
            with self.status.lock:
                self.status.failed.pop(node.id, None)

    def _upload_in_background(self, node: Node) -> None:
        threading.Thread(target=self._upload_with_retry, args=(node,), daemon=True).start()

    # -- stat ----------------------------------------------------------------

    def _stat(self, node: Node) -> dict:
        if node.is_dir:
            mode = stat.S_IFDIR | (0o555 if node.virtual else 0o755)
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
                busy = node.dirty or node.writers or node.is_local
                if not removed and meta and not busy:
                    old_version = node.version
                    node.update(meta)
                    if node.version != old_version and not node.is_dir:
                        self.cache.drop(node.id)
                        node.export_size = None
            if not any(p in self.nodes for p in stale):
                stale.add(SHARED_WITH_ME)  # not in our tree: probably shared with us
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
            self._make_local(node, truncate=bool(flags & os.O_TRUNC))
            with self.tree_lock:
                if flags & os.O_TRUNC:
                    node.dirty = True
                node.writers += 1
        elif node.export:
            self._ensure_export(node)
            fi.direct_io = 1  # size is only known after exporting
        fh = next(self._fh)
        with self.tree_lock:
            self.handles[fh] = Handle(node.id, writable)
        fi.fh = fh
        return 0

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
            self._upload_with_retry(node)
        protected = {n.id for n in self.nodes.values() if n.writers or n.dirty or n.is_local}
        self.cache.evict(protected)
        return 0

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
        if is_local_only_name(name):
            node = self._new_node({"id": f"local-{uuid.uuid4().hex}", "name": drive_title(name),
                                   "mimeType": mime, "modifiedTime": _now_iso()},
                                  local_only=True)
        else:
            node = self._new_node(self.client.create(drive_title(name), parent.drive_id, mime))
            node.base_revision = node.revision
        self._attach(parent, name, node)
        entry = self.cache.get(node.id, node.version, 0)
        entry.truncate(0)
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
        entry = self._make_local(node, truncate=(length == 0))
        entry.truncate(length)
        with self.tree_lock:
            node.local_size = length
            node.dirty = True
            open_for_write = node.writers > 0
        if not open_for_write:
            self._upload(node)
        return 0

    @_translate_errors
    def mkdir(self, path, mode):
        parent, name = self._resolve_parent(path)
        self._writable_parent(parent)
        if self._lookup(parent, name) is not None:
            raise FuseOSError(errno.EEXIST)
        node = self._new_node(self.client.create_folder(drive_title(name), parent.drive_id))
        node.children = {}
        node.listed_at = time.monotonic()
        self._attach(parent, name, node)
        return 0

    @_translate_errors
    def unlink(self, path):
        node = self._resolve(path)
        if node.is_dir:
            raise FuseOSError(errno.EISDIR)
        self._remove(node)
        return 0

    @_translate_errors
    def rmdir(self, path):
        node = self._resolve(path)
        if not node.is_dir:
            raise FuseOSError(errno.ENOTDIR)
        if node.id == self.root_id or node.virtual or node.drive_root:
            raise FuseOSError(errno.EACCES if node.id != self.root_id else errno.EBUSY)
        self._ensure_listed(node)
        if node.children:
            raise FuseOSError(errno.ENOTEMPTY)
        self.client.trash(node.id)
        self._detach(node)
        return 0

    @_translate_errors
    def rename(self, old, new):
        node = self._resolve(old)
        if node.id == self.root_id:
            raise FuseOSError(errno.EBUSY)
        if node.virtual or node.drive_root:
            raise FuseOSError(errno.EACCES)
        new_parent, new_name = self._resolve_parent(new)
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
        to_local_name = is_local_only_name(new_name)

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

        if node.local_only:
            if to_local_name:
                self._detach(node)
                node.title = drive_title(new_name)
                self._attach(new_parent, new_name, node)
            else:
                self._promote(node, new_parent, new_name)
            return 0

        title = drive_title(new_name)
        suffix = node.display_suffix()
        if suffix and title.endswith(suffix):
            title = title[: -len(suffix)]
        meta = self.client.update(
            node.id,
            name=title if title != node.title else None,
            add_parent=new_parent.drive_id if moving else None,
            remove_parent=old_parent.drive_id if moving and old_parent else None,
        )
        self._detach(node)
        with self.tree_lock:
            if not (node.dirty or node.writers):
                node.update(meta)
            else:
                node.title = meta.get("name", title)
        self._attach(new_parent, new_name, node)
        return 0

    def _replace_content(self, src: Node, dst: Node) -> None:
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
        meta = self.client.create(drive_title(name), parent.drive_id, node.mime)
        self._detach(node)
        old_id = node.id
        with self.tree_lock:
            self.nodes.pop(old_id, None)
            node.id = node.drive_id = meta["id"]
            node.local_only = False
            node.update(meta)
            node.base_revision = node.revision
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
            busy = node.dirty or node.writers
            if busy:
                node.pending_mtime = mtime
        if not busy:
            meta = self.client.update(node.id, modified_ns=mtime)
            with self.tree_lock:
                node.update(meta)
        return 0

    # chmod/chown are accepted and ignored so that `cp -a`, rsync etc. work.
    def chmod(self, path, mode):
        return 0

    def chown(self, path, uid, gid):
        return 0


def run(ops: DriveFS, mountpoint: str, debug: bool = False, **options) -> None:
    """Mount `ops` at `mountpoint` and serve requests until unmounted (blocks)."""
    opts = {"fsname": "guidrive", "subtype": "guidrive", "default_permissions": True,
            "noatime": True}
    opts.update(options)
    FUSE(ops, mountpoint, raw_fi=True, foreground=True, nothreads=False, debug=debug, **opts)


def clear_cache(cache_dir: Path) -> None:
    shutil.rmtree(cache_dir / "content", ignore_errors=True)
    shutil.rmtree(cache_dir / "exports", ignore_errors=True)
