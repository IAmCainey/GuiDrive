"""A small Google Drive v3 REST client (only what the filesystem needs)."""

from __future__ import annotations

import logging
import os
import random
import threading
import time
from datetime import datetime, timezone

import requests

from .auth import AuthError, Credentials, NetworkError

log = logging.getLogger(__name__)

API = "https://www.googleapis.com/drive/v3"
UPLOAD_API = "https://www.googleapis.com/upload/drive/v3"
FOLDER_MIME = "application/vnd.google-apps.folder"
SHORTCUT_MIME = "application/vnd.google-apps.shortcut"
GOOGLE_APPS_PREFIX = "application/vnd.google-apps."
FILE_FIELDS = ("id,name,mimeType,size,modifiedTime,createdTime,parents,trashed,explicitlyTrashed,"
               "md5Checksum,headRevisionId,webViewLink,capabilities(canEdit),"
               "shortcutDetails(targetId,targetMimeType)")
UPLOAD_CHUNK = 8 * 1024 * 1024  # must be a multiple of 256 KiB; also the progress step


class DriveError(Exception):
    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = status


class NotFound(DriveError):
    pass


class OfflineError(DriveError):
    """Google Drive could not be reached."""


# Export formats for Google Docs types, by "google_docs" setting.
EXPORT_FORMATS = {
    "office": {
        "document": (".docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
        "spreadsheet": (".xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
        "presentation": (".pptx", "application/vnd.openxmlformats-officedocument.presentationml.presentation"),
        "drawing": (".png", "image/png"),
    },
    "opendocument": {
        "document": (".odt", "application/vnd.oasis.opendocument.text"),
        "spreadsheet": (".ods", "application/vnd.oasis.opendocument.spreadsheet"),
        "presentation": (".odp", "application/vnd.oasis.opendocument.presentation"),
        "drawing": (".svg", "image/svg+xml"),
    },
}


def parse_time_ns(value: str | None) -> int:
    if not value:
        return 0
    return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() * 1e9)


def format_time_ns(ns: int) -> str:
    return datetime.fromtimestamp(ns / 1e9, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


class DriveClient:
    def __init__(self, creds: Credentials, timeout: float = 60):
        self.creds = creds
        self.timeout = timeout
        self._local = threading.local()
        self.online = True
        self.last_offline = 0.0

    # -- transport -----------------------------------------------------------

    def _session(self) -> requests.Session:
        s = getattr(self._local, "session", None)
        if s is None:
            s = self._local.session = requests.Session()
            s.headers["User-Agent"] = "GuiDrive/0.5 (+https://github.com/IAmCainey/GuiDrive)"
        return s

    def request(self, method: str, url: str, *, ok=(200,), retries: int = 6,
                headers: dict | None = None, **kwargs) -> requests.Response:
        last_error = "unknown error"
        auth_retried = False
        network_failures = 0
        for attempt in range(retries):
            try:
                h = {"Authorization": f"Bearer {self.creds.token()}"}
                if headers:
                    h.update(headers)
                r = self._session().request(method, url, headers=h, timeout=self.timeout, **kwargs)
            except (requests.ConnectionError, requests.Timeout, NetworkError) as e:
                # Fail fast when offline so file operations don't hang for minutes.
                network_failures += 1
                if network_failures >= 2:
                    self.online = False
                    self.last_offline = time.monotonic()
                    raise OfflineError(f"Google Drive is unreachable: {e}") from e
                time.sleep(1)
                continue
            except requests.RequestException as e:
                last_error = str(e)
                self._backoff(attempt)
                continue
            self.online = True
            if r.status_code in ok:
                return r
            if r.status_code == 401 and not auth_retried:
                auth_retried = True
                self.creds.invalidate()
                continue
            reason = self._reason(r)
            if r.status_code in (429, 500, 502, 503, 504) or (
                    r.status_code == 403 and reason in ("rateLimitExceeded", "userRateLimitExceeded")):
                last_error = f"HTTP {r.status_code} {reason}"
                self._backoff(attempt)
                continue
            message = f"{method} {url.split('?')[0]}: HTTP {r.status_code} {reason}"
            if reason in ("accessNotConfigured", "SERVICE_DISABLED") or "has not been used in project" in r.text:
                raise DriveError(
                    "The Google Drive API is not enabled in your Google Cloud project. Enable it at "
                    "console.cloud.google.com/apis/library/drive.googleapis.com, wait a minute, "
                    "then sign in again.", r.status_code)
            if reason in ("insufficientPermissions", "ACCESS_TOKEN_SCOPE_INSUFFICIENT"):
                raise DriveError("Drive access was not granted. Sign in again and tick the "
                                 "Google Drive permission.", r.status_code)
            if r.status_code == 404:
                raise NotFound(message, 404)
            if r.status_code == 401:
                raise AuthError("Google rejected the access token. Sign in again.")
            raise DriveError(message, r.status_code)
        raise DriveError(f"{method} {url.split('?')[0]} failed after {retries} attempts: {last_error}")

    @staticmethod
    def _reason(r: requests.Response) -> str:
        try:
            err = r.json().get("error", {})
            errors = err.get("errors") or [{}]
            return errors[0].get("reason") or err.get("message", "")
        except (ValueError, AttributeError):
            return ""

    @staticmethod
    def _backoff(attempt: int) -> None:
        time.sleep(min(2 ** attempt, 32) + random.random())

    # -- metadata ------------------------------------------------------------

    def about(self) -> dict:
        return self.request("GET", f"{API}/about", params={
            "fields": "user(displayName,emailAddress,photoLink),storageQuota(limit,usage)"}).json()

    def get(self, file_id: str) -> dict:
        return self.request("GET", f"{API}/files/{file_id}", params={
            "fields": FILE_FIELDS, "supportsAllDrives": "true"}).json()

    def list_children(self, folder_id: str, trashed: bool = False) -> list[dict]:
        state = "true" if trashed else "false"
        return self._list_files(f"'{folder_id}' in parents and trashed = {state}", corpora="allDrives")

    def list_trash(self) -> list[dict]:
        """Items the user put in the trash (not the contents of trashed folders)."""
        items = self._list_files("trashed = true and 'me' in owners", corpora="user")
        return [m for m in items if m.get("explicitlyTrashed", True)]

    def list_shared_with_me(self) -> list[dict]:
        return self._list_files("sharedWithMe = true and trashed = false", corpora="user")

    def list_drives(self) -> list[dict]:
        """Shared drives the user is a member of: [{id, name, ...}]."""
        drives: list[dict] = []
        params: dict = {"pageSize": 100, "fields": "nextPageToken,drives(id,name,createdTime,capabilities(canAddChildren))"}
        while True:
            body = self.request("GET", f"{API}/drives", params=params).json()
            drives.extend(body.get("drives", []))
            if not body.get("nextPageToken"):
                return drives
            params["pageToken"] = body["nextPageToken"]

    def _list_files(self, query: str, corpora: str) -> list[dict]:
        items: list[dict] = []
        params = {
            "q": query,
            "fields": f"nextPageToken,files({FILE_FIELDS})",
            "pageSize": 1000,
            "corpora": corpora,
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
        }
        while True:
            body = self.request("GET", f"{API}/files", params=params).json()
            items.extend(body.get("files", []))
            token = body.get("nextPageToken")
            if not token:
                return items
            params["pageToken"] = token

    def create(self, name: str, parent_id: str, mime_type: str | None = None) -> dict:
        meta: dict = {"name": name, "parents": [parent_id]}
        if mime_type:
            meta["mimeType"] = mime_type
        return self.request("POST", f"{API}/files", json=meta, params={
            "fields": FILE_FIELDS, "supportsAllDrives": "true"}).json()

    def create_folder(self, name: str, parent_id: str) -> dict:
        return self.create(name, parent_id, FOLDER_MIME)

    def update(self, file_id: str, *, name: str | None = None, add_parent: str | None = None,
               remove_parent: str | None = None, modified_ns: int | None = None,
               trashed: bool | None = None) -> dict:
        meta: dict = {}
        if name is not None:
            meta["name"] = name
        if modified_ns is not None:
            meta["modifiedTime"] = format_time_ns(modified_ns)
        if trashed is not None:
            meta["trashed"] = trashed
        params = {"fields": FILE_FIELDS, "supportsAllDrives": "true"}
        if add_parent:
            params["addParents"] = add_parent
        if remove_parent:
            params["removeParents"] = remove_parent
        return self.request("PATCH", f"{API}/files/{file_id}", json=meta, params=params).json()

    def delete(self, file_id: str) -> None:
        """Delete permanently (skipping the trash)."""
        self.request("DELETE", f"{API}/files/{file_id}", ok=(200, 204),
                     params={"supportsAllDrives": "true"})

    def trash(self, file_id: str) -> None:
        self.request("PATCH", f"{API}/files/{file_id}", json={"trashed": True},
                     params={"supportsAllDrives": "true", "fields": "id"})

    # -- content -------------------------------------------------------------

    def download_range(self, file_id: str, start: int, end: int) -> bytes:
        """Return bytes [start, end] (inclusive) of a binary file."""
        r = self.request("GET", f"{API}/files/{file_id}", ok=(200, 206),
                         params={"alt": "media", "supportsAllDrives": "true",
                                 "acknowledgeAbuse": "false"},
                         headers={"Range": f"bytes={start}-{end}"})
        data = r.content
        if r.status_code == 200:  # server ignored the range
            data = data[start:end + 1]
        return data

    def export(self, file_id: str, mime_type: str) -> bytes:
        """Export a Google Docs-type file (Google limits exports to 10 MB)."""
        return self.request("GET", f"{API}/files/{file_id}/export",
                            params={"mimeType": mime_type}).content

    def upload(self, file_id: str, path: str, modified_ns: int | None = None,
               progress=None) -> dict:
        """Replace a file's content with the local file at `path` (resumable upload).

        `progress(sent_bytes, total_bytes)` is called as chunks are acknowledged."""
        meta: dict = {}
        if modified_ns is not None:
            meta["modifiedTime"] = format_time_ns(modified_ns)
        return self._resumable("PATCH", f"{UPLOAD_API}/files/{file_id}", meta, path, progress)

    def upload_new(self, file_id: str, name: str, parent_id: str, mime_type: str, path: str,
                   modified_ns: int | None = None, progress=None) -> dict:
        """Create a file with a pre-generated id (see generate_ids) and upload its content."""
        meta: dict = {"id": file_id, "name": name, "parents": [parent_id], "mimeType": mime_type}
        if modified_ns is not None:
            meta["modifiedTime"] = format_time_ns(modified_ns)
        try:
            return self._resumable("POST", f"{UPLOAD_API}/files", meta, path, progress)
        except DriveError as e:
            if e.status != 409:
                raise
            # Already created by an earlier attempt whose reply was lost: update it instead.
            return self.upload(file_id, path, modified_ns, progress)

    def generate_ids(self, count: int = 100) -> list[str]:
        """File ids to create files with later, so new files need no round trip up front."""
        return self.request("GET", f"{API}/files/generateIds", params={
            "count": count, "space": "drive", "type": "files"}).json()["ids"]

    def _resumable(self, method: str, url: str, meta: dict, path: str, progress) -> dict:
        size = os.path.getsize(path)
        r = self.request(method, url, json=meta, params={
            "uploadType": "resumable", "fields": FILE_FIELDS, "supportsAllDrives": "true"},
            headers={"X-Upload-Content-Length": str(size)})
        session_url = r.headers["Location"]

        if size == 0:
            return self.request("PUT", session_url, ok=(200, 201), data=b"",
                                headers={"Content-Range": "bytes */0"}).json()

        offset = 0
        with open(path, "rb") as f:
            while True:
                f.seek(offset)
                chunk = f.read(UPLOAD_CHUNK)
                end = offset + len(chunk) - 1
                r = self.request("PUT", session_url, ok=(200, 201, 308), data=chunk,
                                 headers={"Content-Range": f"bytes {offset}-{end}/{size}"})
                if r.status_code in (200, 201):
                    if progress:
                        progress(size, size)
                    return r.json()
                # 308: continue from what the server says it has
                rng = r.headers.get("Range")
                offset = int(rng.rsplit("-", 1)[1]) + 1 if rng else 0
                if progress:
                    progress(offset, size)

    # -- change feed ---------------------------------------------------------

    def start_page_token(self) -> str:
        return self.request("GET", f"{API}/changes/startPageToken",
                            params={"supportsAllDrives": "true"}).json()["startPageToken"]

    def changes(self, page_token: str) -> tuple[list[dict], str]:
        out: list[dict] = []
        params = {
            "pageToken": page_token,
            "fields": f"nextPageToken,newStartPageToken,changes(fileId,removed,file({FILE_FIELDS}))",
            "pageSize": 1000,
            "spaces": "drive",
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
        }
        while True:
            body = self.request("GET", f"{API}/changes", params=params).json()
            out.extend(body.get("changes", []))
            if "newStartPageToken" in body:
                return out, body["newStartPageToken"]
            params["pageToken"] = body["nextPageToken"]
