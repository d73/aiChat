"""Atomic decision mail tracking. The file never stores message bodies."""

from dataclasses import asdict, dataclass
import hashlib
import json
from pathlib import Path
import threading

from dchatroom.common.atomic_io import atomic_write_text

RETENTION_SECONDS = 7 * 24 * 60 * 60


def hash_choices(choices: list[str]) -> str:
    encoded = json.dumps(choices, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class DecisionMailEntry:
    msg_id: int
    message_uid: str | None
    job_id: int | None
    job_uid: str | None
    job_version: int | None
    choices_hash: str
    ref: str
    token: str
    created_at: float
    updated_at: float
    expires_at: float
    thread_id: str | None = None
    sent_message_ids: tuple[str, ...] = ()
    processed_inbound_ids: tuple[str, ...] = ()
    emailed_at: float | None = None
    reminder_sent_at: float | None = None
    outcome: str | None = None
    resolved_at: float | None = None
    send_pending: bool = False
    pending_label: bool = False


@dataclass(frozen=True)
class DeliveryProjection:
    msg_id: int
    emailed_at: float | None
    resolved_at: float
    sent_message_ids: tuple[str, ...]
    processed_inbound_ids: tuple[str, ...]


def _ids_as_tuples(entry: dict) -> dict:
    for key in ("sent_message_ids", "processed_inbound_ids"):
        if key in entry:
            entry[key] = tuple(entry[key])
    return entry


class DecisionMailStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()
        saved = json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {}
        self._entries = {
            value["msg_id"]: DecisionMailEntry(**_ids_as_tuples(value))
            for value in saved.get("entries", [])
        }
        self._resolved = {
            value["msg_id"]: DeliveryProjection(**_ids_as_tuples(value))
            for value in saved.get("resolved", [])
        }
        self._retired = {int(key): expiry for key, expiry in saved.get("retired", {}).items()}
        self._cursor = saved.get("cursor")
        self._enabled_at = saved.get("enabled_at")

    def _commit(self, entries, resolved, cursor, *, retired=None, enabled_at=None):
        retired = self._retired if retired is None else retired
        enabled_at = self._enabled_at if enabled_at is None else enabled_at
        data = {
            "entries": [asdict(entry) for entry in entries.values()],
            "resolved": [asdict(item) for item in resolved.values()],
            "retired": retired,
            "cursor": cursor,
            "enabled_at": enabled_at,
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(self.path, json.dumps(data, indent=2))
        self._entries, self._resolved, self._cursor = entries, resolved, cursor
        self._retired = retired
        self._enabled_at = enabled_at

    def ensure_enabled(self, now: float) -> float:
        with self._lock:
            if self._enabled_at is None:
                self._commit(self._entries, self._resolved, self._cursor, enabled_at=now)
            return self._enabled_at

    def entries(self) -> tuple[DecisionMailEntry, ...]:
        with self._lock:
            return tuple(self._entries.values())

    def get(self, msg_id: int) -> DecisionMailEntry | None:
        with self._lock:
            return self._entries.get(msg_id)

    def put(self, entry: DecisionMailEntry) -> None:
        with self._lock:
            self._commit({**self._entries, entry.msg_id: entry}, self._resolved, self._cursor)

    def remove(self, msg_id: int, *, now: float) -> None:
        with self._lock:
            entries = self._entries.copy()
            entry = entries.pop(msg_id)
            retired = self._retired
            # Closing or deleting a linked Job must not turn its already emailed
            # decision into a fresh standalone @mention.
            if now < entry.expires_at and (entry.emailed_at is not None or entry.send_pending):
                retired = {**retired, msg_id: entry.expires_at}
            self._commit(entries, self._resolved, self._cursor, retired=retired)

    def resolve(self, entry: DecisionMailEntry, resolved_at: float) -> None:
        with self._lock:
            entries = self._entries.copy()
            del entries[entry.msg_id]
            projection = DeliveryProjection(
                entry.msg_id, entry.emailed_at, resolved_at, entry.sent_message_ids, entry.processed_inbound_ids,
            )
            self._commit(entries, {**self._resolved, entry.msg_id: projection}, self._cursor)

    def prune_retired(self, now: float) -> list[int]:
        with self._lock:
            current = {
                key: item for key, item in self._resolved.items()
                if now < item.resolved_at + RETENTION_SECONDS
            }
            removed = list(self._resolved.keys() - current.keys())
            retired = {key: expiry for key, expiry in self._retired.items() if now < expiry}
            if removed or retired != self._retired:
                self._commit(self._entries, current, self._cursor, retired=retired)
            return removed

    def retired_ids(self) -> set[int]:
        with self._lock:
            return self._resolved.keys() | self._retired.keys()

    def seen_mail(self, message_id: str) -> bool:
        with self._lock:
            return any(
                message_id in item.sent_message_ids or message_id in item.processed_inbound_ids
                for item in (*self._entries.values(), *self._resolved.values())
            )

    @property
    def cursor(self) -> str | None:
        with self._lock:
            return self._cursor

    def set_cursor(self, cursor: str) -> None:
        with self._lock:
            if self._cursor != cursor:
                self._commit(self._entries, self._resolved, cursor)

    def delivery_state(self) -> dict[str, dict]:
        with self._lock:
            state = {
                str(key): {"status": "emailed", "emailed_at": item.emailed_at, "resolved_at": None}
                for key, item in self._entries.items() if item.emailed_at is not None
            }
            state.update({
                str(key): {
                    "status": "resolved_via_email", "emailed_at": item.emailed_at,
                    "resolved_at": item.resolved_at,
                }
                for key, item in self._resolved.items()
            })
            return state
