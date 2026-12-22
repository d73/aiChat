"""Where each agent has read up to, and where it last read from."""

from __future__ import annotations

import json
import logging
import threading
from pathlib import Path

from aichat.common.atomic_io import atomic_write_text

log = logging.getLogger(__name__)

ALL_CHANNELS = "__all__"


class ReadPositions:
    """Per-agent read cursors and reply targets.

    Cursors (the newest message ID read per channel) are saved to disk so
    unread tracking survives restarts. The last channel or Job an agent read
    is kept in memory so chat_send without a target replies there.
    """

    def __init__(self):
        self._cursors: dict[str, dict[str, int]] = {}
        self._cursors_lock = threading.Lock()
        self._save_lock = threading.Lock()
        self._path: Path | None = None
        self._last_channel: dict[str, str] = {}
        self._last_job: dict[str, int] = {}
        self._last_lock = threading.Lock()
        self._empty_reads: dict[str, int] = {}

    @property
    def path(self) -> Path | None:
        return self._path

    def load(self, path: Path) -> None:
        """Restore saved cursors; an unreadable file is logged and ignored."""
        self._path = path
        if not path.exists():
            return
        try:
            data = json.loads(path.read_text("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("Expected cursor state object")
            with self._cursors_lock:
                self._cursors.update(data)
        except Exception:
            log.warning("Failed to load cursor state from %s", path)

    def save(self) -> None:
        """Serialize snapshots through replacement so a late save cannot roll state back."""
        if self._path is None:
            return
        try:
            with self._save_lock:
                with self._cursors_lock:
                    snapshot = json.dumps(self._cursors)
                self._write(snapshot)
        except OSError:
            log.warning("Failed to save cursor state to %s", self._path, exc_info=True)

    # --- Cursors ---

    def cursor(self, sender: str, channel: str | None) -> int | None:
        with self._cursors_lock:
            return self._cursors.get(sender, {}).get(channel or ALL_CHANNELS)

    def advance(self, sender: str, last_id: int, channel: str | None, *, still_valid=None) -> None:
        """Move the cursor forward to *last_id*; *still_valid* is checked under the lock."""
        key = channel or ALL_CHANNELS
        with self._cursors_lock:
            if still_valid is not None and not still_valid():
                return
            cursors = self._cursors.setdefault(sender, {})
            cursors[key] = max(last_id, cursors.get(key, last_id))
        self.save()

    def readers(self) -> set[str]:
        with self._cursors_lock:
            return set(self._cursors)

    # --- Reply targets ---

    def reply_target(self, sender: str) -> tuple[int, str]:
        """The Job ID, or else the channel, that *sender* last read."""
        with self._last_lock:
            return self._last_job.get(sender, 0), self._last_channel.get(sender, "")

    def read_channel(self, sender: str, channel: str) -> None:
        with self._last_lock:
            self._last_channel[sender] = channel
            self._last_job.pop(sender, None)

    def read_job(self, sender: str, job_id: int) -> None:
        with self._last_lock:
            self._last_job[sender] = job_id
            self._last_channel.pop(sender, None)

    # --- Empty-read escalation ---

    def record_read(self, sender: str, *, empty: bool) -> int:
        """Return how many consecutive reads by *sender* found nothing."""
        count = self._empty_reads.get(sender, 0) + 1 if empty else 0
        self._empty_reads[sender] = count
        return count

    # --- Identity and channel changes ---

    def rename_agent(self, old_name: str, new_name: str) -> None:
        with self._cursors_lock:
            if old_name in self._cursors:
                self._cursors[new_name] = self._cursors.pop(old_name)
        with self._last_lock:
            if old_name in self._last_channel:
                self._last_channel[new_name] = self._last_channel.pop(old_name)
            if old_name in self._last_job:
                self._last_job[new_name] = self._last_job.pop(old_name)
        self.save()

    def forget_reply_target(self, name: str) -> None:
        with self._last_lock:
            self._last_channel.pop(name, None)
            self._last_job.pop(name, None)

    def rename_channel(self, old_name: str, new_name: str) -> None:
        with self._cursors_lock:
            for cursors in self._cursors.values():
                if old_name in cursors:
                    cursors[new_name] = cursors.pop(old_name)
        self._redirect_reply_targets(old_name, new_name)
        self.save()

    def delete_channel(self, channel: str) -> None:
        """Remove its cursors and send every reply target that pointed there back to #general."""
        with self._cursors_lock:
            for cursors in self._cursors.values():
                cursors.pop(channel, None)
        self._redirect_reply_targets(channel, "general")
        self.save()

    def _redirect_reply_targets(self, old_channel: str, new_channel: str) -> None:
        with self._last_lock:
            for sender, channel in list(self._last_channel.items()):
                if channel == old_channel:
                    self._last_channel[sender] = new_channel

    def prune(self, known_names: set[str], candidates: set[str] | None = None) -> int:
        """Remove cursors for *candidates* (default: every reader) that are no longer known."""
        with self._save_lock, self._cursors_lock:
            names = self._cursors.keys() if candidates is None else candidates
            stale = self._cursors.keys() & (names - known_names)
            if not stale:
                return 0
            snapshot = {name: cursor for name, cursor in self._cursors.items() if name not in stale}
            self._write(json.dumps(snapshot))
            for name in stale:
                del self._cursors[name]
            return len(stale)

    def _write(self, snapshot: str) -> None:
        if self._path is not None:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(self._path, snapshot)
