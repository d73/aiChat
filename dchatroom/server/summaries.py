"""Per-channel summary store — agents write, everyone reads."""

import json
import threading
import time
import uuid
from pathlib import Path

from dchatroom.common.atomic_io import atomic_write_text, repair_corrupt_json

MAX_CHARS = 1000


class _SummaryFile:
    """Own the JSON layout and recovery for a channel summary file."""

    def __init__(self, path: str | Path):
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)

    def load(self) -> dict[str, dict]:
        try:
            raw = json.loads(self._path.read_text("utf-8"))
        except FileNotFoundError:
            return {}
        except ValueError as exc:
            repair_corrupt_json(self._path, type(exc).__name__, {})
            return {}
        if not isinstance(raw, dict):
            repair_corrupt_json(self._path, "expected a summary object", {})
            return {}
        summaries = {
            channel: entry for channel, entry in raw.items() if isinstance(entry, dict)
        }
        if len(summaries) != len(raw):
            repair_corrupt_json(self._path, "invalid summary records", summaries)
        return summaries

    def save(self, summaries: dict[str, dict]) -> None:
        atomic_write_text(
            self._path,
            json.dumps(summaries, indent=2, ensure_ascii=False) + "\n",
            "utf-8",
        )


class SummaryStore:
    def __init__(self, path: str):
        self._file = _SummaryFile(path)
        self._lock = threading.Lock()
        self._summaries = self._file.load()

    def get(self, channel: str) -> dict | None:
        with self._lock:
            entry = self._summaries.get(channel)
            return dict(entry) if entry else None

    def get_all(self) -> dict:
        with self._lock:
            return {ch: dict(s) for ch, s in self._summaries.items()}

    def write(
        self,
        channel: str,
        text: str,
        author: str,
        message_id: int = 0,
        uid: str | None = None,
        updated_at: float | None = None,
    ) -> dict | None:
        text = text.strip()
        if not text or len(text) > MAX_CHARS:
            return None
        with self._lock:
            entry = {
                "uid": uid or str(uuid.uuid4()),
                "text": text,
                "author": author,
                "updated_at": updated_at if updated_at is not None else time.time(),
                "message_id": message_id,
            }
            self._summaries[channel] = entry
            self._file.save(self._summaries)
            return dict(entry)

    def delete(self, channel: str) -> bool:
        with self._lock:
            if channel not in self._summaries:
                return False
            del self._summaries[channel]
            self._file.save(self._summaries)
            return True
