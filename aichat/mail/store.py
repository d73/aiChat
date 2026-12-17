"""Atomic decision mail tracking. The file never stores message bodies."""

from dataclasses import asdict, dataclass, replace
import hashlib
import json
from pathlib import Path
import threading

from aichat.common.atomic_io import atomic_write_text

RETENTION_SECONDS = 7 * 24 * 60 * 60
_CONFIRMATION_SOURCE = "confirmation_source"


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
    expected_subject: str | None = None


@dataclass(frozen=True)
class DeliveryProjection:
    msg_id: int
    emailed_at: float | None
    resolved_at: float
    sent_message_ids: tuple[str, ...]
    processed_inbound_ids: tuple[str, ...]
    message_uid: str | None = None


@dataclass(frozen=True)
class CleanupRequest:
    """The coordinator retains only verified request linkage, never mailbox bodies."""

    message_id: str
    thread_id: str
    msg_id: int
    message_uid: str
    job_id: int
    job_uid: str
    ref: str
    token: str
    resolved_at: float | None = None
    archive_at: float | None = None
    archive_done: bool = False
    expected_subject: str | None = None


@dataclass(frozen=True)
class RelayTask:
    task_id: str
    kind: str
    until: float
    msg_id: int | None = None
    target_ids: tuple[int, ...] = ()
    owner: str | None = None
    claim_id: str | None = None
    lease_until: float = 0
    attempted_claim: str | None = None
    searched: bool = False
    retry_at: float = 0
    reconcile_misses: int = 0
    reply_message_id: str | None = None
    reply_thread_id: str | None = None
    label_thread_id: str | None = None
    subject: str | None = None
    outcome: str | None = None
    channel: str | None = None
    choice: str | None = None
    choice_index: int | None = None
    cleanup_message_id: str | None = None
    cleanup_job_version: int | None = None
    cleanup_attempts: int = 0


def _ids_as_tuples(entry: dict) -> dict:
    for key in ("sent_message_ids", "processed_inbound_ids"):
        if key in entry:
            entry[key] = tuple(entry[key])
    return entry


def _verified_initial_send(entry: DecisionMailEntry) -> bool:
    return bool(entry.emailed_at is not None and entry.thread_id and entry.sent_message_ids
                and entry.sent_message_ids[0] and not entry.send_pending and entry.outcome != "send_uncertain")


class DecisionMailStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._attachment_holds: dict[int, str] = {}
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
        self._relay_tasks = {
            value["task_id"]: RelayTask(**{**value, "target_ids": tuple(value.get("target_ids", []))})
            for value in saved.get("relay_tasks", [])
        }
        self._relay_checked_at = saved.get("relay_checked_at")
        self._relay_seen_ids = saved.get("relay_seen_ids", {})
        self._cleanup_requests = {
            value["message_id"]: CleanupRequest(**value) for value in saved.get("cleanup_requests", [])
        }

    def _commit(
        self, entries, resolved, cursor, *, retired=None, enabled_at=None,
        relay_tasks=None, relay_checked_at=None, relay_seen_ids=None, cleanup_requests=None,
    ):
        retired = self._retired if retired is None else retired
        enabled_at = self._enabled_at if enabled_at is None else enabled_at
        relay_tasks = self._relay_tasks if relay_tasks is None else relay_tasks
        relay_checked_at = self._relay_checked_at if relay_checked_at is None else relay_checked_at
        relay_seen_ids = self._relay_seen_ids if relay_seen_ids is None else relay_seen_ids
        cleanup_requests = self._cleanup_requests if cleanup_requests is None else cleanup_requests
        data = {
            "entries": [asdict(entry) for entry in entries.values()],
            "resolved": [asdict(item) for item in resolved.values()],
            "retired": retired,
            "cursor": cursor,
            "enabled_at": enabled_at,
            "relay_tasks": [asdict(task) for task in relay_tasks.values()],
            "relay_checked_at": relay_checked_at,
            "relay_seen_ids": relay_seen_ids,
            "cleanup_requests": [asdict(request) for request in cleanup_requests.values()],
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(self.path, json.dumps(data, indent=2))
        self._entries, self._resolved, self._cursor = entries, resolved, cursor
        self._retired = retired
        self._enabled_at = enabled_at
        self._relay_tasks = relay_tasks
        self._relay_checked_at = relay_checked_at
        self._relay_seen_ids = relay_seen_ids
        self._cleanup_requests = cleanup_requests

    def ensure_enabled(self, now: float) -> float:
        with self._lock:
            if self._enabled_at is None:
                self._commit(self._entries, self._resolved, self._cursor, enabled_at=now)
                return now
            return self._enabled_at

    def entries(self) -> tuple[DecisionMailEntry, ...]:
        with self._lock:
            return tuple(entry for entry in self._entries.values() if entry.outcome != _CONFIRMATION_SOURCE)

    def get(self, msg_id: int) -> DecisionMailEntry | None:
        with self._lock:
            entry = self._entries.get(msg_id)
            return entry if entry is None or entry.outcome != _CONFIRMATION_SOURCE else None

    def confirmation_source(self, msg_id: int) -> DecisionMailEntry | None:
        """Look up the original scope for rendering only, including settled entries."""
        with self._lock:
            return self._entries.get(msg_id)

    def verified_deliveries(self, msg_id: int | None = None) -> set[tuple[int, str]]:
        """Return exact message identities from durable proof of an initial send."""
        with self._lock:
            deliveries = {
                (entry.msg_id, entry.message_uid)
                for entry in self._entries.values()
                if entry.message_uid and _verified_initial_send(entry)
                and (msg_id is None or entry.msg_id == msg_id)
            }
            deliveries.update(
                (item.msg_id, item.message_uid)
                for item in self._resolved.values()
                if item.message_uid and item.emailed_at is not None
                and item.sent_message_ids and item.sent_message_ids[0]
                and (msg_id is None or item.msg_id == msg_id)
            )
            deliveries.update(
                (request.msg_id, request.message_uid)
                for request in self._cleanup_requests.values()
                if request.message_uid and request.message_id and request.thread_id
                and (msg_id is None or request.msg_id == msg_id)
            )
            return deliveries

    @staticmethod
    def _has_confirmation(tasks, msg_id):
        return any(task.kind == "confirm" and task.msg_id == msg_id for task in tasks.values())

    def put(self, entry: DecisionMailEntry) -> None:
        with self._lock:
            self._commit({**self._entries, entry.msg_id: entry}, self._resolved, self._cursor)

    def remove(self, msg_id: int, *, now: float) -> None:
        with self._lock:
            entries = self._entries.copy()
            entry = entries.pop(msg_id)
            if self._has_confirmation(self._relay_tasks, msg_id):
                entries[msg_id] = replace(entry, outcome=_CONFIRMATION_SOURCE)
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
                message_uid=entry.message_uid if _verified_initial_send(entry) else None,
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
            seen_ids = {key: expiry for key, expiry in self._relay_seen_ids.items() if now < expiry}
            if removed or retired != self._retired or seen_ids != self._relay_seen_ids:
                self._commit(self._entries, current, self._cursor, retired=retired, relay_seen_ids=seen_ids)
            return removed

    def retired_ids(self) -> set[int]:
        with self._lock:
            sources = {entry.msg_id for entry in self._entries.values() if entry.outcome == _CONFIRMATION_SOURCE}
            return self._resolved.keys() | self._retired.keys() | sources

    def seen_mail(self, message_id: str) -> bool:
        with self._lock:
            return message_id in self._cleanup_requests or message_id in self._relay_seen_ids or any(
                message_id in item.sent_message_ids or message_id in item.processed_inbound_ids
                for item in (*self._entries.values(), *self._resolved.values())
            )

    def relay_tasks(self) -> tuple[RelayTask, ...]:
        with self._lock:
            return tuple(self._relay_tasks.values())

    @property
    def relay_checked_at(self) -> float | None:
        with self._lock:
            return self._relay_checked_at

    def put_relay_task(self, task: RelayTask, *, entry=None) -> None:
        with self._lock:
            entries = self._entries if entry is None else {**self._entries, entry.msg_id: entry}
            tasks = {**self._relay_tasks, task.task_id: task}
            self._commit(entries, self._resolved, self._cursor, relay_tasks=tasks)

    def cleanup_requests(self) -> tuple[CleanupRequest, ...]:
        with self._lock:
            return tuple(self._cleanup_requests.values())

    def get_cleanup_request(self, message_id: str) -> CleanupRequest | None:
        with self._lock:
            return self._cleanup_requests.get(message_id)

    def update_cleanup_request(self, message_id, request) -> None:
        with self._lock:
            requests = self._cleanup_requests.copy()
            if request is None:
                requests.pop(message_id, None)
            else:
                requests[message_id] = request
            self._commit(self._entries, self._resolved, self._cursor, cleanup_requests=requests)

    def finish_relay_task(
        self, task_id: str, *, entry=None, checked_at=None, sent_id=None, expires_at=None,
        cleanup_request=None, forget_cleanup=None,
    ) -> None:
        with self._lock:
            tasks = self._relay_tasks.copy()
            finished = tasks.pop(task_id)
            entries = self._entries if entry is None else {**self._entries, entry.msg_id: entry}
            if finished.kind == "confirm":
                source = entries.get(finished.msg_id)
                if (source and source.outcome == _CONFIRMATION_SOURCE
                        and not self._has_confirmation(tasks, source.msg_id)):
                    entries = entries.copy()
                    del entries[source.msg_id]
            seen_ids = self._relay_seen_ids if sent_id is None else {**self._relay_seen_ids, sent_id: expires_at}
            requests = self._cleanup_requests.copy()
            if cleanup_request is not None:
                requests[cleanup_request.message_id] = cleanup_request
            if forget_cleanup is not None:
                requests.pop(forget_cleanup, None)
            self._commit(
                entries, self._resolved, self._cursor, relay_tasks=tasks,
                relay_checked_at=checked_at, relay_seen_ids=seen_ids, cleanup_requests=requests,
            )

    def settle_relay_reply(self, entry: DecisionMailEntry, confirmation: RelayTask, *, resolved_at=None, cleanup_request=None) -> None:
        with self._lock:
            entries = self._entries.copy()
            resolved = self._resolved
            if resolved_at is None:
                entries[entry.msg_id] = entry
            else:
                entries[entry.msg_id] = replace(entry, outcome=_CONFIRMATION_SOURCE)
                resolved = {**resolved, entry.msg_id: DeliveryProjection(
                    entry.msg_id, entry.emailed_at, resolved_at, entry.sent_message_ids, entry.processed_inbound_ids,
                    message_uid=entry.message_uid if _verified_initial_send(entry) else None,
                )}
            tasks = {**self._relay_tasks, confirmation.task_id: confirmation}
            seen_ids = {**self._relay_seen_ids, confirmation.reply_message_id: confirmation.until}
            requests = self._cleanup_requests
            if cleanup_request is not None:
                requests = {**requests, cleanup_request.message_id: cleanup_request}
            self._commit(
                entries, resolved, self._cursor, relay_tasks=tasks, relay_seen_ids=seen_ids,
                cleanup_requests=requests,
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
                str(key): {
                    "status": "send_uncertain" if item.outcome == "send_uncertain" else "emailed",
                    "emailed_at": item.emailed_at, "resolved_at": None,
                }
                for key, item in self._entries.items()
                if item.outcome != _CONFIRMATION_SOURCE
                and (item.emailed_at is not None or item.outcome == "send_uncertain")
            }
            state.update({
                str(key): {
                    "status": "resolved_via_email", "emailed_at": item.emailed_at,
                    "resolved_at": item.resolved_at,
                }
                for key, item in self._resolved.items()
            })
            state.update({
                str(msg_id): {
                    "status": "attachment_pending", "reason": reason,
                    "emailed_at": None, "resolved_at": None,
                }
                for msg_id, reason in self._attachment_holds.items()
                if msg_id in self._entries and str(msg_id) not in state
            })
            return state

    def attachment_holds(self) -> tuple[int, ...]:
        with self._lock:
            return tuple(self._attachment_holds)

    def set_attachment_hold(self, msg_id: int, reason: str | None) -> bool:
        with self._lock:
            if self._attachment_holds.get(msg_id) == reason:
                return False
            if reason is None:
                self._attachment_holds.pop(msg_id, None)
            else:
                self._attachment_holds[msg_id] = reason
            return True
