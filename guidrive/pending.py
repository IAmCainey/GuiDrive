"""On-disk record of files that still have to be uploaded.

The content of a new or edited file lives only in the cache until Drive has it. Each such
file gets a small JSON record here, so a logout, crash or power cut never loses track of
it: the next start reads the records and continues uploading.
"""

from __future__ import annotations

import json
import logging
import threading
from pathlib import Path

log = logging.getLogger(__name__)


class PendingUploads:
    def __init__(self, cache_dir: Path):
        self.dir = Path(cache_dir) / "pending"
        self.dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self.ids: set[str] = {p.stem for p in self.dir.glob("*.json")}

    def save(self, file_id: str, record: dict) -> None:
        path = self.dir / f"{file_id}.json"
        with self._lock:
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(record))
            tmp.replace(path)
            self.ids.add(file_id)

    def remove(self, file_id: str) -> None:
        with self._lock:
            if file_id in self.ids:
                (self.dir / f"{file_id}.json").unlink(missing_ok=True)
                self.ids.discard(file_id)

    def load(self) -> dict[str, dict]:
        out = {}
        for file_id in sorted(self.ids):
            try:
                out[file_id] = json.loads((self.dir / f"{file_id}.json").read_text())
            except (OSError, ValueError) as e:
                log.error("unreadable upload record %s: %s", file_id, e)
        return out
