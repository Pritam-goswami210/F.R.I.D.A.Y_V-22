"""Small persistence helpers shared by remote channel adapters."""

from __future__ import annotations

import json
import os
import tempfile
import threading
from pathlib import Path


class PersistentEventDeduper:
    """Remember provider message IDs so webhook/poll retries survive restarts."""

    def __init__(self, path: Path, *, limit: int = 4096) -> None:
        self.path = Path(path)
        self.limit = max(100, int(limit))
        self._lock = threading.RLock()

    def _load(self) -> list[str]:
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
            return [str(item) for item in value.get("events", [])][-self.limit:] if isinstance(value, dict) else []
        except (OSError, ValueError):
            return []

    def mark_first(self, event_id: str) -> bool:
        event_id = str(event_id or "").strip()
        if not event_id:
            return False
        with self._lock:
            events = self._load()
            if event_id in events:
                return False
            events.append(event_id)
            events = events[-self.limit:]
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                fd, temp_name = tempfile.mkstemp(prefix=".channel-events-", dir=str(self.path.parent))
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as handle:
                        json.dump({"events": events}, handle, ensure_ascii=False)
                        handle.flush()
                        os.fsync(handle.fileno())
                    os.replace(temp_name, self.path)
                finally:
                    try:
                        os.unlink(temp_name)
                    except OSError:
                        pass
            except OSError:
                # In-memory processing still remains safe for this process;
                # the adapter will report delivery failures separately.
                pass
            return True
