"""In-memory stand-in for DriveClient, for testing the filesystem without Google."""

from __future__ import annotations

import hashlib
import itertools
import threading
import time
from datetime import datetime, timezone

from guidrive.drive import FOLDER_MIME, DriveError, NotFound, OfflineError, format_time_ns


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


class FakeDrive:
    def __init__(self):
        self.lock = threading.Lock()
        self.files: dict[str, dict] = {}
        self.content: dict[str, bytes] = {}
        self.ids = itertools.count(1)
        self.download_calls: list[tuple[str, int, int]] = []
        self.upload_calls: list[str] = []
        self.change_log: list[dict] = []
        self.drives: dict[str, dict] = {}
        self.deleted: list[str] = []
        self.upload_delay = 0.0
        self.create_calls: list[str] = []
        self.generate_ids_enabled = True
        self.generated = 0  # ids handed out by generate_ids
        self.online = True
        self.last_offline = 0.0
        self.offline = False
        self.exports = {"application/vnd.google-apps.document": b"PK-fake-docx-bytes"}
        self._add({"id": "root0000", "name": "My Drive", "mimeType": FOLDER_MIME, "parents": []})

    # -- helpers for tests ---------------------------------------------------

    def _add(self, meta: dict, data: bytes | None = None) -> dict:
        meta.setdefault("createdTime", _now())
        meta.setdefault("modifiedTime", meta["createdTime"])
        meta.setdefault("capabilities", {"canEdit": True})
        meta.setdefault("trashed", False)
        self.files[meta["id"]] = meta
        if data is not None:
            self._set_content(meta["id"], data)
        return meta

    def _set_content(self, fid: str, data: bytes) -> None:
        self.content[fid] = data
        self.files[fid]["size"] = str(len(data))
        self.files[fid]["md5Checksum"] = hashlib.md5(data).hexdigest()
        self.files[fid]["headRevisionId"] = f"rev{next(self.ids)}"

    def add_file(self, name, data=b"", parent="root0000", mime="text/plain", **extra) -> str:
        fid = f"f{next(self.ids):07d}"
        self._add({"id": fid, "name": name, "mimeType": mime, "parents": [parent], **extra}, data)
        return fid

    def add_folder(self, name, parent="root0000", **extra) -> str:
        fid = f"d{next(self.ids):07d}"
        self._add({"id": fid, "name": name, "mimeType": FOLDER_MIME, "parents": [parent], **extra})
        return fid

    def add_shared_drive(self, name) -> str:
        did = f"sd{next(self.ids):06d}"
        self.drives[did] = {"id": did, "name": name, "createdTime": _now()}
        return did

    def remote_edit(self, fid: str, data: bytes) -> None:
        """Simulate a change made from another device."""
        with self.lock:
            self._set_content(fid, data)
            self.files[fid]["modifiedTime"] = _now()
            self.change_log.append({"fileId": fid, "removed": False, "file": dict(self.files[fid])})

    def children_named(self, parent: str) -> dict[str, dict]:
        return {m["name"]: m for m in self.files.values()
                if parent in m.get("parents", []) and not m["trashed"]}

    def _net(self):
        if self.offline:
            self.online = False
            self.last_offline = time.monotonic()
            raise OfflineError("fake offline")
        self.online = True

    # -- DriveClient interface -----------------------------------------------

    def about(self):
        return {"user": {"emailAddress": "test@example.com", "displayName": "Test"},
                "storageQuota": {"limit": str(15 * 10**9), "usage": str(10**9)}}

    def get(self, fid):
        self._net()
        if fid == "root":
            fid = "root0000"
        with self.lock:
            if fid not in self.files:
                raise NotFound(fid, 404)
            return dict(self.files[fid])

    def list_children(self, folder_id, trashed=False):
        self._net()
        with self.lock:
            return [dict(m) for m in self.files.values()
                    if folder_id in m.get("parents", []) and m["trashed"] == trashed]

    def list_trash(self):
        self._net()
        with self.lock:
            return [dict(m) for m in self.files.values()
                    if m["trashed"] and m.get("explicitlyTrashed")]

    def _descendants(self, fid):
        for m in list(self.files.values()):
            if fid in m.get("parents", []):
                yield m
                yield from self._descendants(m["id"])

    def list_shared_with_me(self):
        with self.lock:
            return [dict(m) for m in self.files.values() if m.get("sharedWithMe") and not m["trashed"]]

    def list_drives(self):
        return list(self.drives.values())

    def export(self, fid, mime):
        return self.exports[self.files[fid]["mimeType"]]

    def generate_ids(self, count=100):
        self._net()
        if not self.generate_ids_enabled:
            raise DriveError("generateIds: HTTP 403 forbidden", 403)
        with self.lock:
            self.generated += count
            return [f"g{next(self.ids):07d}" for _ in range(count)]

    def upload_new(self, fid, name, parent_id, mime_type, path, modified_ns=None, progress=None):
        self._net()
        with self.lock:
            if fid in self.files:
                raise DriveError("already exists", 409)
            self.create_calls.append(name)
            self._add({"id": fid, "name": name, "parents": [parent_id], "mimeType": mime_type})
        return self.upload(fid, path, modified_ns, progress)

    def create(self, name, parent_id, mime_type=None):
        with self.lock:
            self.create_calls.append(name)
            fid = f"n{next(self.ids):07d}"
            return dict(self._add({"id": fid, "name": name, "parents": [parent_id],
                                   "mimeType": mime_type or "application/octet-stream"}))

    def create_folder(self, name, parent_id):
        return self.create(name, parent_id, FOLDER_MIME)

    def update(self, fid, *, name=None, add_parent=None, remove_parent=None, modified_ns=None,
               trashed=None):
        with self.lock:
            m = self.files[fid]
            if trashed is False:
                m["trashed"] = m["explicitlyTrashed"] = False
                for d in self._descendants(fid):
                    if not d.get("explicitlyTrashed"):
                        d["trashed"] = False
            if name is not None:
                m["name"] = name
            if remove_parent:
                for p in remove_parent.split(","):
                    m["parents"].remove(p)
            if add_parent:
                m["parents"].append(add_parent)
            if modified_ns is not None:
                m["modifiedTime"] = format_time_ns(modified_ns)
            return dict(m)

    def trash(self, fid):
        with self.lock:
            self.files[fid]["trashed"] = self.files[fid]["explicitlyTrashed"] = True
            for d in self._descendants(fid):
                d["trashed"] = True

    def delete(self, fid):
        with self.lock:
            for d in list(self._descendants(fid)):
                self.files.pop(d["id"], None)
            self.files.pop(fid, None)
            self.content.pop(fid, None)
            self.deleted.append(fid)

    def download_range(self, fid, start, end):
        self._net()
        with self.lock:
            self.download_calls.append((fid, start, end))
            return self.content[fid][start:end + 1]

    def upload(self, fid, path, modified_ns=None, progress=None):
        with open(path, "rb") as f:
            data = f.read()
        if progress:
            step = max(1, len(data) // 4)
            for sent in range(0, len(data), step):
                progress(sent, len(data))
                time.sleep(self.upload_delay)
            progress(len(data), len(data))
        with self.lock:
            self.upload_calls.append(fid)
            self._set_content(fid, data)
            self.files[fid]["modifiedTime"] = (format_time_ns(modified_ns) if modified_ns
                                               else _now())
            return dict(self.files[fid])

    def start_page_token(self):
        return "0"

    def changes(self, token):
        self._net()
        with self.lock:
            i = int(token)
            return list(self.change_log[i:]), str(len(self.change_log))
