"""Job store — bounded work conversations with threaded messages."""

import json
import logging
import os
import re
import sqlite3
from aichat.common.atomic_io import atomic_write_text
import time
import threading
import uuid
from copy import deepcopy
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
from itertools import chain
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from aichat.common.attachment_storage import upload_references
from aichat.common.channel_names import SYSTEM_READ_ONLY, is_system_channel
from aichat.common.decision_cards import ordinary_decision
from aichat.jobs.job_lifecycle import ACTIVE, AGENT_CLOSE_KINDS, CLOSED, LEGACY_STATUS, TODO, core_status
from aichat.jobs.job_lifecycle import new_lifecycle, next_lifecycle, read_lifecycle, validate_lifecycle
from aichat.jobs.job_reopen import ReopenConflict, create_request, record_decision
from aichat.jobs.job_watchdog import WatchdogConflict, eligible, public_state, reset_state
from aichat.common.loop_guard_state import JobResetHistory
from aichat.common.rotation import (
    ARCHIVE_READ_ERRORS, DAY, JOB_ARCHIVE_NAME, archive_entries, archive_records,
    archived_attachment_messages, archived_id, check_archive_unchanged, eligible_job_archives,
    job_expiry_journal, open_regular_file, recover_rotation, regular_file, rotation_pending,
)

if TYPE_CHECKING:
    from aichat.server.store import MessageStore

log = logging.getLogger(__name__)

MAX_JOB_BODY_LENGTH = 1000
MAX_ASSIGNMENT_SUMMARY_LENGTH = 200
MAX_WAIT_CHAIN = 50
_WAIT_TARGET = "_wait_target"
_WAIT_WAKES = "_wait_wakes"

_PUBLIC_JOB_FIELDS = frozenset({
    "id", "uid", "type", "title", "body", "status", "lifecycle", "channel",
    "created_by", "assignee", "waiting_on", "anchor_msg_id", "source_msg_id", "messages",
    "created_at", "updated_at", "sort_order", "proposal_writer", "proposal_author",
    "proposal_author_identity", "lifecycle_events", "imported_lifecycle_events", "reopen_requests", "assignment",
    "waiting_on_events", "decision_cards", "handoff_policy", "quota_pause_card", "quota_pause_history",
})

_DETACHED_OPTIONAL_JOB_FIELDS = (
    "decision_cards",
    "lifecycle_events",
    "waiting_on_events",
    "reopen_requests",
    "assignment",
    "imported_lifecycle_events",
    "handoff_policy",
    "quota_pause_card",
    "quota_pause_history",
)

_GUARD_HISTORY_KEY = "_loop_guard_reset_history"
# Thread messages keep their positions after soft deletion. This private Job
# field is committed with reopening and follows the Job through retention.
_WAKE_GENERATION_START = "_wake_generation_start"
_GUARD_REVIEW_LIMIT = 3
# Use digests of invalid UTF-8 so valid review cycle IDs can't match these receipts.
_EXHAUSTED_GUARD_REVIEWS = tuple(
    sha256(b"\xffexhausted-job-guard-review:" + bytes([index])).hexdigest()
    for index in range(_GUARD_REVIEW_LIMIT)
)


@dataclass(frozen=True)
class JobGuardContext:
    uid: str
    is_open: bool
    # None represents the initial generation before any committed reopen.
    generation: str | None
    history: JobResetHistory


def _audit_core(event: dict, edge: str) -> str | None:
    state = event.get(edge)
    return state.get("core_id") if isinstance(state, dict) else None


def _guard_history_from_audit(job: dict, *, reviews: tuple[str, ...] = ()) -> JobResetHistory:
    # Old Jobs require no rewrite. Only local committed events can establish
    # earlier activation. A closed record is already at the cleanup boundary.
    activated = False
    closed = job["lifecycle"]["core_id"] == CLOSED
    for event in job.get("lifecycle_events", []):
        if not isinstance(event, dict):
            continue
        before = _audit_core(event, "before")
        after = _audit_core(event, "after")
        activated |= event.get("event") == "start" and (before, after) == (TODO, ACTIVE)
        closed |= before in (TODO, ACTIVE) and after == CLOSED
    return JobResetHistory(activated=activated, closed=closed, reviews=reviews)


def _guard_generation(job: dict) -> str | None:
    for event in reversed(job.get("lifecycle_events", [])):
        if not isinstance(event, dict):
            continue
        operation_id = event.get("operation_id")
        if (event.get("event") == "reopen" and event.get("approved_reopen") is True
                and _audit_core(event, "before") == CLOSED and _audit_core(event, "after") == ACTIVE
                and isinstance(operation_id, str) and operation_id.strip()):
            return operation_id
    return None


def normalize_waiting_on(value: str | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        name = value.strip().lower()
        if re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?", name):
            return "Derek" if name == "derek" else name
    raise ValueError("waiting_on must be an agent chat ID, Derek, or null")


class AssignmentConflict(ValueError):
    """The Job no longer allows the requested assignment decision."""


class InvalidJobReply(ValueError):
    """The request did not supply a valid reply pair."""


class UnavailableJobReply(ValueError):
    """The selected source no longer belongs to this conversation."""


class JobPinConflict(ValueError):
    """The supplied Job identity is stale or the Job is closed."""


class DecisionReconciliationPending(OSError):
    """A closed Job's decision cards still need to be written before deletion."""


class WaitPermissionError(ValueError):
    """The caller cannot change the current or requested wait target."""


def parse_wait_target(value):
    if isinstance(value, dict):
        if value == {"kind": "server_restart"}:
            return "server_restart", None
        if (value.keys() == {"kind", "job_id"} and value["kind"] == "job"
                and type(value["job_id"]) is int and value["job_id"] > 0):
            return "job", value["job_id"]
    raise ValueError("wait_target must specify a positive Job number or server_restart")


def authorize_assigning_leader(job, actor, is_leader):
    """Require the active Leader registration that assigned this Job."""
    assignment = job.get("assignment")
    if not assignment:
        raise AssignmentConflict("Job was not assigned through job_assign; ask Derek to use the web UI.")
    assigner = assignment["assigned_by"]
    if actor["name"] != assigner:
        raise AssignmentConflict(f"Only the leader who assigned this Job can do that; ask {assigner} or Derek.")
    if not is_leader:
        raise AssignmentConflict("An active registration with the Leader role is required; ask Derek.")


def _waiting_on_history(job, waiting_on, actor, role, now):
    entry = {"time": now, "actor_identity_id": actor["identity_id"], "actor_name": actor["name"],
             "actor_role": role, "old": job.get("waiting_on"), "new": waiting_on}
    return [*job.get("waiting_on_events", []), entry]


class JobStore:
    def __init__(self, path: str, *, history_next_id: Callable[[], int] | None = None,
                 message_store: "MessageStore | None" = None, boot_id: str | None = None,
                 wait_identity: Callable[[str], str | None] | None = None,
                 record_event=lambda *_args, **_fields: None,
                 notify_decision_closed=lambda _card: None, known_handoff_identity=lambda _identity: False):
        self._path = Path(path)
        self._message_store = message_store
        self._boot_id = boot_id or uuid.uuid4().hex
        self._wait_identity = wait_identity
        self._record_event = record_event
        self._notify_decision_closed = notify_decision_closed
        self._known_handoff_identity = known_handoff_identity
        self._quota_fallback = lambda _job: None
        self._quota_state = None
        self._quota_fallback_views = {}
        self._path.parent.mkdir(parents=True, exist_ok=True)
        recover_rotation(self._path, self._path.parent / "archive")
        self._id_path = self._path.with_name(self._path.name + ".next-id")
        self._jobs: list[dict] = []
        self._warned_guard_history: set[int] = set()
        self._next_id = 1
        self._lock = threading.Lock()
        self._callbacks: list = []  # (action, job) on any change
        marker = self._read_next_id_marker()
        if marker is not None:
            self._next_id = max(self._next_id, marker)
        self._load()
        self._pending_decision_closures = {
            job["id"] for job in self._jobs if self._closed_decision_owner(job)
        }
        if marker is None and history_next_id is not None:
            self._next_id = max(self._next_id, history_next_id())
            atomic_write_text(self._id_path, str(self._next_id))

    def _read_next_id_marker(self) -> int | None:
        if not self._id_path.exists():
            return None
        try:
            marker = int(self._id_path.read_text(encoding="utf-8"))
            if marker < 1:
                raise ValueError("next ID must be positive")
        except (OSError, ValueError) as exc:
            raise ValueError(f"Cannot read Job ID marker {self._id_path.resolve()}: {exc}") from exc
        return marker

    def _load(self):
        if not self._path.exists():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            if not isinstance(raw, list):
                raise ValueError("expected a JSON list of jobs")
            needs_save = False
            for job in raw:
                needs_save |= self._load_job(job)
            self._jobs = raw
            self._next_id = max(self._next_id, max((job["id"] for job in raw), default=0) + 1)
            reordered = self._ensure_sort_orders_locked()
            if needs_save or reordered:
                self._save()
        except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"Cannot load jobs from {self._path.resolve()}: {exc}. The file was not changed.") from exc

    @staticmethod
    def _load_job(job: dict) -> bool:
        """Load the canonical record and report whether it needs a stable ID."""
        if not isinstance(job, dict):
            raise ValueError("expected a Job record")
        if "status" in job:
            raise ValueError("unexpected stored Job status; use the lifecycle field only")
        job["lifecycle"] = read_lifecycle(job.get("lifecycle"))

        missing_uid = not isinstance(job.get("uid"), str) or not job["uid"]
        if missing_uid:
            job["uid"] = str(uuid.uuid4())
        job["status"] = LEGACY_STATUS[job["lifecycle"]["core_id"]]
        return missing_uid

    def _save(self):
        try:
            atomic_write_text(self._path, self._archive_job_lines(self._jobs))
        except OSError as exc:
            raise OSError(exc.errno, f"Could not save jobs: {exc}", str(self._path.resolve())) from exc

    def archive_for_id(self, job_id):
        with self._lock:
            return archived_id(self._path.parent / "archive", "jobs", job_id)

    def resolve_message(self, job_id, index, resolution):
        with self._lock:
            job = next((job for job in self._jobs if job["id"] == job_id), None)
            if job is None:
                return None
            messages = job["messages"]
            if not 0 <= index < len(messages):
                raise IndexError(index)
            message = {**messages[index], "resolved": resolution}
            updated = [*messages]
            updated[index] = message
            self._save_job_update_locked(job, {"messages": updated, "updated_at": time.time()})
            return message.get("sender_identity"), job.get("channel", "general")

    def rotate(self, limits, now):
        with self._lock:
            recover_rotation(self._path, self._path.parent / "archive")
            if not self._path.is_file():
                return None
            cutoff = now - limits.max_days * DAY
            eligible = sorted(
                (job for job in self._jobs if job["lifecycle"]["core_id"] == CLOSED
                 and job["id"] not in self._pending_decision_closures),
                key=lambda job: (self._last_update(job) or 0, job["id"]),
            )
            archived = [job for job in eligible
                        if (updated := self._last_update(job)) is not None and updated < cutoff]
            ids = {job["id"] for job in archived}
            if self._path.stat().st_size >= limits.max_bytes:
                # Each indented array entry contributes its bytes and a comma/newline.
                sizes = {job["id"]: len(self._archive_job_entry(job).encode("utf-8")) + 2
                         for job in self._jobs if job["id"] not in ids}
                live_bytes = sum(sizes.values()) + 2 if sizes else 3
                for job in eligible:
                    if live_bytes < limits.max_bytes and archived:
                        break
                    if job["id"] in sizes:
                        live_bytes -= sizes[job["id"]]
                        archived.append(job)
                        ids.add(job["id"])
            if not archived:
                return None
            live = [job for job in self._jobs if job["id"] not in ids]
            dates = [updated for job in archived if (updated := self._last_update(job)) is not None]
            atomic_write_text(self._id_path, str(self._next_id))
            result = archive_records(
                self._path, "jobs", dates, ids,
                lambda: (line.encode("utf-8") for line in self._archive_job_lines(archived)),
                lambda: self._archive_job_lines(live),
                lambda: atomic_write_text(self._path, self._archive_job_lines(live)), now,
            )
            self._jobs = live
            return result

    def expire_archives(self, now):
        with self._lock:
            directory = self._path.parent / "archive"
            if rotation_pending(self._path):
                log.warning("Deferred Job ZIP expiry while a rotation transaction is pending")
                return
            for journal in archive_entries(directory):
                if journal.name.startswith(".") and journal.name.endswith(".expiry.json"):
                    name = journal.name[1:-len(".expiry.json")]
                    if JOB_ARCHIVE_NAME.fullmatch(name) and not os.path.lexists(directory / name):
                        self._finish_archive_expiry(journal, name, retry=True)
            for archive, info, ids, paths in eligible_job_archives(directory, now):
                journal = job_expiry_journal(archive)
                try:
                    if paths and self._message_store is not None:
                        if os.path.lexists(journal):
                            regular_file(journal)
                        atomic_write_text(journal, json.dumps({
                            "ids": ids, "paths": paths,
                            "upload_root": str(self._message_store.upload_dir.resolve()),
                        }))
                    check_archive_unchanged(archive, info)
                    archive.unlink()
                except ARCHIVE_READ_ERRORS:
                    log.warning("Could not expire Job ZIP %s", archive.name)
                    continue
                removed = 0
                if paths and self._message_store is not None:
                    removed = self._finish_archive_expiry(journal, archive.name)
                log.warning("Expired Job ZIP %s (Job IDs %s, %d uploads removed)", archive.name, ids, removed)

    def _finish_archive_expiry(self, journal, archive_name, *, retry=False):
        """Retry cleanup only after the ZIP is gone, using current references."""
        removed = 0
        try:
            with open_regular_file(journal, regular_file(journal)) as stream:
                pending = json.load(stream)
            ids, paths = pending["ids"], pending["paths"]
            if (not isinstance(ids, list) or not ids or any(type(job_id) is not int or job_id < 1 for job_id in ids)
                    or not isinstance(paths, list) or not paths
                    or not all(isinstance(path, str) for path in paths)):
                raise ValueError("Invalid Job ZIP expiry journal")
            if (self._message_store is None
                    or str(self._message_store.upload_dir.resolve()) != pending["upload_root"]):
                raise ValueError("Upload directory changed since archive expiry")
            removed, complete = self._remove_upload_paths_locked(paths, strict=True)
            if complete:
                journal.unlink()
            if retry and removed:
                log.warning("Cleaned uploads for expired Job ZIP %s (Job IDs %s, %d uploads removed)",
                            archive_name, ids, removed)
        except (*ARCHIVE_READ_ERRORS, sqlite3.Error):
            log.warning("Deferred attachment cleanup for expired Job ZIP %s", archive_name)
        return removed

    @staticmethod
    def _last_update(job):
        for field in ("updated_at", "created_at"):
            value = job.get(field)
            if type(value) in (int, float) and 0 < value < 253402300800:
                return value
        return None

    @staticmethod
    def _archive_job_entry(job):
        record = {key: value for key, value in job.items() if key != "status"}
        return "\n".join("  " + line for line in json.dumps(record, indent=2, ensure_ascii=False).split("\n"))

    @classmethod
    def _archive_job_lines(cls, jobs):
        if not jobs:
            yield "[]\n"
            return
        yield "[\n"
        yield cls._archive_job_entry(jobs[0])
        for job in jobs[1:]:
            yield ",\n"
            yield cls._archive_job_entry(job)
        yield "\n]\n"

    def _next_sort_order_locked(self, status: str) -> int:
        max_order = 0
        for a in self._jobs:
            if a.get("status") != status:
                continue
            try:
                max_order = max(max_order, int(a.get("sort_order", 0)))
            except (TypeError, ValueError):
                continue
        return max_order + 1

    def _ensure_sort_orders_locked(self):
        max_by_group: dict[str, int] = {}
        changed = False
        for a in self._jobs:
            key = a.get("status", "open")
            try:
                cur = int(a.get("sort_order", 0))
            except (TypeError, ValueError):
                cur = 0
            if cur > 0:
                max_by_group[key] = max(max_by_group.get(key, 0), cur)

        for a in self._jobs:
            key = a.get("status", "open")
            try:
                cur = int(a.get("sort_order", 0))
            except (TypeError, ValueError):
                cur = 0
            if cur <= 0:
                next_order = max_by_group.get(key, 0) + 1
                a["sort_order"] = next_order
                max_by_group[key] = next_order
                changed = True
        return changed

    def on_change(self, callback):
        """Register a callback(action, job) on any change.
        action: 'create', 'update', 'message', 'message_delete', 'message_pin'."""
        self._callbacks.append(callback)

    def _fire(self, action: str, job: dict):
        for cb in self._callbacks:
            try:
                cb(action, job)
            except Exception:
                pass

    def _snapshot(self, job, can_read=None):
        public = {key: value for key, value in job.items() if key in _PUBLIC_JOB_FIELDS}
        public.setdefault("waiting_on", None)
        public["watchdog"] = public_state(job, time.time())
        public["lifecycle"] = deepcopy(job["lifecycle"])
        for field in _DETACHED_OPTIONAL_JOB_FIELDS:
            if field in public:
                public[field] = deepcopy(public[field])
        if (fallback := self._quota_fallback(job)) and job["lifecycle"]["core_id"] != CLOSED:
            public["quota_fallback"] = {"episode": fallback["episode"], "name": fallback["name"]}
        if offer := job.get("_quota_offer"):
            public["quota_offer"] = {key: offer[key] for key in ("assignment_id", "assignee_identity_id", "state")}
        wait = job.get(_WAIT_TARGET)
        if wait and wait["kind"] == "server_restart":
            public["wait_target"] = {"kind": "server_restart"}
        elif wait and wait["kind"] == "job":
            target = next((item for item in self._jobs if item["uid"] == wait["target_uid"]), None)
            projection = {"kind": "job", "status": wait["status"]}
            if target is not None and (can_read is None or can_read(target)):
                projection["job_id"] = target["id"]
            public["wait_target"] = projection
        return public

    def list_all(self, channel: str | None = None,
                 status: str | None = None, *, can_read=None) -> list[dict]:
        """List jobs, optionally filtered by channel and/or status."""
        if status:
            core = core_status(status)
            if core is None:
                return []
            status = LEGACY_STATUS[core]
        with self._lock:
            changed = self._ensure_sort_orders_locked()
            if changed:
                self._save()
            return [
                self._snapshot(job, can_read) for job in self._jobs
                if (not channel or job.get("channel") == channel)
                and (not status or job["status"] == status)
                and (can_read is None or can_read(job))
            ]

    def _find_snapshot(self, matches: Callable[[dict], bool], can_read=None) -> dict | None:
        with self._lock:
            job = next((item for item in self._jobs if matches(item)), None)
            return self._snapshot(job, can_read) if job is not None and (can_read is None or can_read(job)) else None

    def get(self, job_id: int, *, can_read=None) -> dict | None:
        return self._find_snapshot(lambda job: job["id"] == job_id, can_read)

    def get_for_proposal(self, anchor_msg_id: int) -> dict | None:
        return self._find_snapshot(lambda job: job.get("anchor_msg_id") == anchor_msg_id)

    def get_for_source(self, source_msg_id: int) -> dict | None:
        return self._find_snapshot(lambda job: job.get("source_msg_id") == source_msg_id)

    def _guard_history_locked(self, job: dict) -> JobResetHistory:
        if _GUARD_HISTORY_KEY not in job:
            return _guard_history_from_audit(job)
        raw = job[_GUARD_HISTORY_KEY]
        try:
            if not isinstance(raw, dict) or raw.keys() != {"activated", "closed", "reviews"}:
                raise ValueError("invalid Job guard history fields")
            return JobResetHistory(**raw)
        except (TypeError, ValueError):
            job_id = job["id"]
            if job_id not in self._warned_guard_history:
                self._warned_guard_history.add(job_id)
                log.warning("Invalid loop guard reset history for Job %s; review budget exhausted", job_id)
            return _guard_history_from_audit(job, reviews=_EXHAUSTED_GUARD_REVIEWS)

    def get_guard_context(self, job_id: int) -> JobGuardContext | None:
        """Read the committed Job identity, generation and guard history together."""
        with self._lock:
            job = next((item for item in self._jobs if item["id"] == job_id), None)
            if job is None:
                return None
            return JobGuardContext(
                uid=job["uid"],
                is_open=job["lifecycle"]["core_id"] != CLOSED,
                generation=_guard_generation(job),
                history=self._guard_history_locked(job),
            )

    @contextmanager
    def lease_wake_source(self, job_id, job_uid, generation, message_id, message_uid):
        """Hold the committed Job generation stable through wake publication."""
        with self._lock:
            job = next((item for item in self._jobs if item["id"] == job_id), None)
            if job is None:
                yield ("retired" if job_id < self._next_id else "unavailable"), None
                return
            if (job["uid"] != job_uid or job["lifecycle"]["core_id"] == CLOSED
                    or generation != _guard_generation(job)):
                yield "retired", None
                return
            messages = job["messages"]
            start = job.get(_WAKE_GENERATION_START, 0 if generation is None else None)
            if type(start) is not int or not 0 <= start <= len(messages):
                yield "unavailable", None
                return
            for index, message in enumerate(messages):
                if message.get("id") == message_id and message.get("uid") == message_uid:
                    if index < start:
                        yield "retired", None
                    elif message.get("deleted"):
                        yield "unavailable", None
                    else:
                        yield "live", job["channel"]
                    return
            yield "unavailable", None

    def wake_scope_ids(self):
        with self._lock:
            return tuple(job["uid"] for job in self._jobs)

    @contextmanager
    def lease_wake_scope(self, job_uid):
        """Prove a prefix by the committed lifecycle and monotonic thread positions."""
        with self._lock:
            job = next((item for item in self._jobs if item["uid"] == job_uid), None)
            if job is None:
                yield "removed", None, None
                return
            messages = job["messages"]
            ids = [message.get("id") for message in messages]
            if any(type(value) is not int or not 0 <= value < 2**63 for value in ids) or ids != sorted(set(ids)):
                yield "deferred", None, None
                return
            high_water = ids[-1] if ids else -1
            if job["lifecycle"]["core_id"] == CLOSED:
                yield "live", high_water, high_water
                return
            start = job.get(_WAKE_GENERATION_START)
            prefix = ids[start - 1] if type(start) is int and 0 < start <= len(ids) else -1
            yield "live", prefix, high_water

    def record_guard_review(
        self, job_id: int, *, expected_uid: str, expected_version: int, review_cycle_id: str,
    ) -> JobResetHistory | None:
        """Persist an already verified server-side review, returning history on retry."""
        if not isinstance(review_cycle_id, str):
            raise ValueError("invalid Job review cycle ID")
        key = review_cycle_id.encode("utf-8")
        if not 1 <= len(key) <= 256:
            raise ValueError("invalid Job review cycle ID")
        # The guard state contract stores SHA-256 receipts for review cycle IDs.
        receipt = sha256(key).hexdigest()
        with self._lock:
            job = next((item for item in self._jobs if item["id"] == job_id), None)
            if job is None or job["uid"] != expected_uid:
                return None
            state = job["lifecycle"]
            if (state["core_id"] != ACTIVE or type(expected_version) is not int
                    or state["version"] != expected_version):
                return None
            history = self._guard_history_locked(job)
            if receipt in history.reviews:
                return history
            if len(history.reviews) >= _GUARD_REVIEW_LIMIT:
                return None
            updated = replace(history, reviews=(*history.reviews, receipt))
            self._save_job_update_locked(job, {_GUARD_HISTORY_KEY: asdict(updated)})
            return updated

    def rename_channel(self, old_name: str, new_name: str):
        with self._lock:
            changed = [job for job in self._jobs if job.get("channel") == old_name]
            if not changed:
                return
            for job in changed:
                job["channel"] = new_name
            try:
                self._save()
            except OSError:
                for job in changed:
                    job["channel"] = old_name
                raise

    def create(self, title: str, job_type: str, channel: str,
               created_by: str, anchor_msg_id: int | None = None,
               assignee: str | None = None,
               body: str | None = None,
               uid: str | None = None,
               status: str | None = None,
               created_at: float | None = None,
               updated_at: float | None = None, *,
               from_proposal: bool = False,
               source_msg_id: int | None = None,
               proposal_writer: str | None = None,
               proposal_author: str | None = None,
               proposal_author_identity: str | None = None,
               archived_lifecycle: dict | None = None,
               archived_lifecycle_events: list[dict] | None = None,
               decision_cards: list[dict] | None = None,
               handoff_policy: dict | None = None) -> dict:
        """Create a new job. Returns the job dict."""
        if is_system_channel(channel):
            raise ValueError(SYSTEM_READ_ONLY)
        core = core_status("open" if status is None else status)
        if core is None:
            raise ValueError(f"unknown Job status: {status!r}")
        if source_msg_id is not None and (type(source_msg_id) is not int or source_msg_id < 0):
            raise ValueError("invalid Job source message")
        lifecycle = new_lifecycle(core)
        if archived_lifecycle is not None:
            archived_lifecycle = read_lifecycle(archived_lifecycle)
            if status is not None and archived_lifecycle["core_id"] != core:
                raise ValueError("conflicting archived Job status and lifecycle")
            lifecycle = dict(archived_lifecycle, flags=[], version=0)
        if archived_lifecycle_events is not None and (
            not isinstance(archived_lifecycle_events, list)
            or not all(isinstance(record, dict) for record in archived_lifecycle_events)
        ):
            raise ValueError("invalid archived Job lifecycle history")
        validate_lifecycle(lifecycle)
        with self._lock, self._quota_lock():
            if source_msg_id is not None:
                for existing in self._jobs:
                    if existing.get("source_msg_id") == source_msg_id:
                        return self._snapshot(existing)
            if from_proposal and anchor_msg_id is not None:
                for existing in self._jobs:
                    if existing.get("anchor_msg_id") == anchor_msg_id:
                        return self._snapshot(existing)
            identity = self._wait_identity(assignee) if assignee and self._wait_identity else None
            if self._quota_registration_paused(identity):
                raise AssignmentConflict("A quota-paused agent cannot receive a new assignment.")
            a = self._new_job_locked(title, job_type, channel, created_by, lifecycle, uid=uid, body=body,
                                     assignee=assignee, anchor_msg_id=anchor_msg_id,
                                     created_at=created_at, updated_at=updated_at)
            if source_msg_id is not None:
                a["source_msg_id"] = source_msg_id
            if proposal_writer is not None:
                a["proposal_writer"] = proposal_writer
            if from_proposal or proposal_author is not None or proposal_author_identity is not None:
                a["proposal_author"] = proposal_author
                a["proposal_author_identity"] = proposal_author_identity
            if archived_lifecycle_events:
                a["imported_lifecycle_events"] = deepcopy(archived_lifecycle_events)
            if decision_cards:
                a["decision_cards"] = self._validate_decision_cards_locked(a, decision_cards)
            if handoff_policy is not None:
                a["handoff_policy"] = self._checked_handoff_policy_locked(handoff_policy, None, 1)
            self._save_new_job_locked(a)
            result = self._snapshot(a)
        self._fire("create", result)
        return result

    def _validate_decision_cards_locked(self, job, links):
        if not isinstance(links, list):
            raise ValueError("decision_cards must be a list")
        checked = []
        seen = set()
        for link in links:
            if (not isinstance(link, dict) or link.keys() != {"message_id", "message_uid"}
                    or type(link["message_id"]) is not int or link["message_id"] < 0
                    or not isinstance(link["message_uid"], str) or not link["message_uid"]):
                raise ValueError("Each decision card requires a message_id and message_uid")
            card = self._message_store.get_by_id(link["message_id"]) if self._message_store else None
            if (not ordinary_decision(card) or card["uid"] != link["message_uid"]
                    or card.get("channel", "general") != job["channel"]):
                raise AssignmentConflict("Decision card is stale, unsupported, or in another channel")
            if card["id"] in seen or any(
                link in other.get("decision_cards", ()) for other in self._jobs if other is not job
            ):
                raise AssignmentConflict("Decision card belongs to another Job or is listed twice")
            seen.add(card["id"])
            checked.append(dict(link))
        return checked

    def set_decision_cards(self, job_id, job_uid, links, *, is_leader):
        """Replace a To Do Job's decision-card links, including clearing them."""
        if not is_leader:
            raise AssignmentConflict("An active registration with the Leader role is required")
        if type(job_id) is not int or job_id <= 0 or not isinstance(job_uid, str) or not job_uid:
            raise ValueError("A current Job ID and UID are required")
        with self._lock:
            job = next((item for item in self._jobs
                        if item["id"] == job_id and item["uid"] == job_uid), None)
            if job is None:
                return None
            if job["lifecycle"]["core_id"] != TODO or self._closed_decision_owner(job):
                raise AssignmentConflict("Decision card links can only be edited during Job setup")
            checked = self._validate_decision_cards_locked(job, links)
            if checked == job.get("decision_cards", []):
                return self._snapshot(job)
            self._save_job_update_locked(job, {"decision_cards": checked, "updated_at": time.time()})
            result = self._snapshot(job)
        self._fire("update", result)
        return result

    @staticmethod
    def _closed_decision_owner(job):
        if job.get("decision_cards") and any(
            (event.get("after") or {}).get("core_id") == CLOSED
            for event in job.get("lifecycle_events", ()) if isinstance(event, dict)
        ):
            return {"job_id": job["id"], "job_uid": job["uid"]}
        return None

    @contextmanager
    def decision_answer_guard(self, message_id):
        """Serialize choices with the Job close. Acquire the Job lock before the message lock."""
        with self._lock:
            owners = [
                job for job in self._jobs if job["id"] in self._pending_decision_closures
                and any(link["message_id"] == message_id for link in job["decision_cards"])
            ]
            for job in owners:
                self._reconcile_decision_cards_locked(job)
            yield lambda card: self._pending_decision_owner(card, owners)

    def _pending_decision_owner(self, card, owners):
        if (ordinary_decision(card) and not card["metadata"].get("resolved")
                and not card["metadata"].get("chosen")):
            link = {"message_id": card["id"], "message_uid": card["uid"]}
            for job in owners:
                if card.get("channel", "general") == job["channel"] and link in job["decision_cards"]:
                    return self._closed_decision_owner(job)
        return None

    def is_decision_closed_by_job(self, message_id, message_uid):
        with self.decision_answer_guard(message_id) as pending_owner:
            card = self._message_store.get_by_id(message_id) if self._message_store else None
            if not card or card["uid"] != message_uid:
                return False
            metadata = card.get("metadata")
            return bool(isinstance(metadata, dict) and (metadata.get("closed_by_job") or pending_owner(card)))

    def reconcile_decision_cards(self):
        with self._lock:
            for job in self._jobs:
                self._reconcile_decision_cards_locked(job)

    def _reconcile_decision_cards_locked(self, job):
        if job["id"] not in self._pending_decision_closures or self._message_store is None:
            return
        try:
            cards = self._message_store.close_job_decisions(
                job["channel"], job["decision_cards"], self._closed_decision_owner(job),
            )
        except OSError:
            log.exception("Could not settle decision cards for Job %s; will retry", job["id"])
            return
        self._pending_decision_closures.remove(job["id"])
        for card in cards:
            self._notify_decision_closed(card)

    def _new_job_locked(self, title, job_type, channel, created_by, lifecycle, *, uid=None, body=None,
                        assignee=None, anchor_msg_id=None, created_at=None, updated_at=None):
        now = time.time()
        status = LEGACY_STATUS[lifecycle["core_id"]]
        return {
            "id": self._next_id,
            "uid": uid or str(uuid.uuid4()),
            "type": job_type,
            "title": title.strip()[:120],
            "body": (body or "").strip()[:MAX_JOB_BODY_LENGTH],
            "status": status,
            "lifecycle": lifecycle,
            "channel": channel,
            "created_by": created_by,
            "assignee": assignee or "",
            "anchor_msg_id": anchor_msg_id,
            "messages": [],
            "created_at": created_at or now,
            "updated_at": updated_at or now,
            "sort_order": self._next_sort_order_locked(status),
        }

    def _save_new_job_locked(self, job):
        self._next_id += 1
        self._jobs.append(job)
        try:
            self._save()
        except OSError:
            self._jobs.pop()
            self._next_id -= 1
            raise

    def _checked_handoff_policy_locked(self, policy, assignment_id, version):
        if not isinstance(policy, dict) or policy.keys() != {
            "worker_subtype", "review_revision", "lead", "security", "qa", "excluded",
        }:
            raise ValueError("Handoff policy must specify subtype, revision, all reviewer slots and exclusions.")
        if policy["worker_subtype"] not in ("builder", "qa", "support"):
            raise ValueError("Handoff policy requires a recognized worker subtype.")
        revision = policy["review_revision"]
        if revision is not None and (not isinstance(revision, str) or not re.fullmatch("[0-9a-f]{40}", revision)):
            raise ValueError("Review revision must be a full commit SHA or null.")
        excluded = policy["excluded"]
        if not isinstance(excluded, list) or any(not isinstance(value, str) for value in excluded):
            raise ValueError("Handoff exclusions must be registration identities.")
        identities = [policy[key] for key in ("lead", "security", "qa") if policy[key] is not None]
        if any(not isinstance(value, str) or not self._known_handoff_identity(value)
               for value in [*identities, *excluded]):
            raise ValueError("Handoff policy requires verified registration identities.")
        if len(identities) != len(set(identities)):
            raise ValueError("Handoff policy reviewer slots must be independent.")
        return {**policy, "excluded": sorted(set(excluded)), "assignment_id": assignment_id, "version": version}

    def update_handoff_policy(self, job_id, job_uid, expected_version, policy, *, expected_assignment_id, actor=None,
                              is_operator=False, is_leader=lambda _actor: False):
        with self._lock, self._quota_lock():
            job = next((item for item in self._jobs if item["id"] == job_id and item["uid"] == job_uid), None)
            if job is None:
                return None
            assignment = job.get("assignment") or {}
            assigner = assignment.get("assigned_by_identity_id")
            delegated = actor is not None and self.quota_lifecycle_delegate(job, actor)
            if not is_operator and not (actor and (
                delegated or (actor["identity_id"] == assigner and is_leader(actor)
                              and not self._quota_assigner_paused(job, actor["identity_id"]))
            )):
                raise WaitPermissionError("Only the verified operator, assigning leader or lifecycle delegate can edit handoff policy.")
            if job["lifecycle"]["core_id"] == CLOSED:
                raise AssignmentConflict("A closed Job cannot change its handoff policy.")
            current_version = (job.get("handoff_policy") or {}).get("version", 0)
            if (type(expected_version) is not int or expected_version != current_version
                    or expected_assignment_id != assignment.get("assignment_id")):
                raise AssignmentConflict("Handoff policy revision changed; reload the Job.")
            updated = self._checked_handoff_policy_locked(
                policy, assignment.get("assignment_id"), current_version + 1,
            )
            self._save_job_update_locked(job, {"handoff_policy": updated, "_quota_offer": None})
            result = self._snapshot(job)
        self._fire("update", result)
        return result

    def assign(self, job_id: int | None, *, channel: str, assigned_by: str, assigned_by_identity_id: str,
               assignee_identity_id: str, assignee_name: str, instructions: str,
               title: str | None = None, spec: str | None = None,
               decision_cards: list[dict] | None = None, handoff_policy: dict | None = None,
               authorize_policy=lambda: False, quota_episode=None, expected_version=None) -> dict | None:
        """Create or reassign a creator-owned To Do Job with one bound invitation."""
        if is_system_channel(channel):
            raise ValueError(SYSTEM_READ_ONLY)
        if not all(isinstance(value, str) and value.strip() for value in
                   (channel, assigned_by, assigned_by_identity_id, assignee_identity_id, assignee_name, instructions)):
            raise ValueError("Job assignment fields must be nonempty text")
        instructions = instructions.strip()
        if spec is None and len(instructions) > MAX_JOB_BODY_LENGTH:
            raise ValueError(f"Job instructions are limited to {MAX_JOB_BODY_LENGTH} characters")
        if spec is not None:
            if not isinstance(spec, str) or not spec.strip():
                raise ValueError("Job spec must be nonblank text")
            if len(instructions) > MAX_ASSIGNMENT_SUMMARY_LENGTH:
                raise ValueError(f"Job assignment summary is limited to {MAX_ASSIGNMENT_SUMMARY_LENGTH} characters")
        if job_id is None and (not isinstance(title, str) or not title.strip()):
            raise ValueError("A title is required to create an assigned Job")
        if job_id is not None and (type(job_id) is not int or job_id < 1 or title is not None):
            raise ValueError("Specify either a Job ID or a title")
        if job_id is not None and decision_cards is not None:
            raise ValueError("Use job_set_decision_cards to edit an existing To Do Job's links")

        assignment = {"assignment_id": str(uuid.uuid4()), "assignee_identity_id": assignee_identity_id,
                      "assignee_name": assignee_name, "state": "pending", "instructions": instructions,
                      "assigned_by": assigned_by, "assigned_by_identity_id": assigned_by_identity_id,
                      "dispatch_id": None}
        with self._lock, self._quota_lock():
            if self._quota_registration_paused(assignee_identity_id):
                raise AssignmentConflict("A quota-paused agent cannot receive a new assignment.")
            if quota_episode is not None and job_id is None:
                raise WaitPermissionError("Quota delegation applies only to an existing Job.")
            if handoff_policy is not None and not authorize_policy() and quota_episode is None:
                raise WaitPermissionError("Only a verified assigning leader can set handoff policy on an assignment.")
            if job_id is None:
                job = self._new_job_locked(title, "job", channel, assigned_by, new_lifecycle())
                if decision_cards is not None:
                    job["decision_cards"] = self._validate_decision_cards_locked(job, decision_cards)
            else:
                job = self._assignment_job_locked(job_id, channel)
                if job is None:
                    return None
                current = job.get("assignment")
                if quota_episode is not None:
                    self._checked_quota_delegate(
                        job, {"identity_id": assigned_by_identity_id}, quota_episode, expected_version,
                    )
                    if not current:
                        raise AssignmentConflict("The Job has no native assignment.")
                    assignment.update(
                        assigned_by=current["assigned_by"], assigned_by_identity_id=current["assigned_by_identity_id"],
                        quota_reassigned_by=assigned_by_identity_id, quota_reassignment_reason="Assigning leader quota pause",
                    )
                elif not current or current["assigned_by_identity_id"] != assigned_by_identity_id:
                    raise AssignmentConflict("Only the verified Job creator can reassign it")
                elif self._quota_assigner_paused(job, assigned_by_identity_id):
                    raise WaitPermissionError("The assigning leader is quota-paused.")
                if job["lifecycle"]["core_id"] != TODO or current["state"] not in ("pending", "declined"):
                    raise AssignmentConflict("Only pending or declined To Do assignments can be reassigned")
                spec_id = current.get("spec_message_id")
                current_spec = job["messages"][spec_id]["text"] if spec_id is not None else None
                if (self._assignment_is_pending(job) and current["assignee_identity_id"] == assignee_identity_id
                        and current["instructions"] == instructions and current_spec == spec
                        and handoff_policy is None):
                    return self._snapshot(job)

            policy = None
            if handoff_policy is not None:
                version = (job.get("handoff_policy") or {}).get("version", 0) + 1
                policy = self._checked_handoff_policy_locked(handoff_policy, assignment["assignment_id"], version)
            new_messages = self._save_assignment_invitation_locked(
                job, assignment, spec, creating=job_id is None, handoff_policy=policy,
            )
            result = self._snapshot(job)
        self._fire("create" if job_id is None else "update", result)
        for message in new_messages:
            self._fire("message", {"job_id": result["id"], "message": dict(message, job_id=result["id"])})
        return result

    def _save_assignment_invitation_locked(self, job: dict, assignment: dict, spec: str | None,
                                           *, creating: bool, handoff_policy=None) -> list[dict]:
        """Save an invitation and its optional spec in the same write as the assignment."""
        assignment_id = assignment["assignment_id"]
        messages = []
        next_message_id = len(job["messages"])
        invitation_text = (
            f"You have been assigned this Job. Accept or decline assignment {assignment_id} for Job #{job['id']}."
        )
        if spec is not None:
            spec_message = self._new_message(next_message_id, assignment["assigned_by"], spec)
            spec_message["sender_identity"] = assignment["assigned_by_identity_id"]
            messages.append(spec_message)
            assignment["spec_message_id"] = next_message_id
            next_message_id += 1
            invitation_text += f"\n\nSummary: {self._assignment_work_text(assignment)}"

        invitation = self._assignment_message(next_message_id, assignment, assignment_id, invitation_text)
        messages.append(invitation)
        changes = {
            "assignment": assignment,
            "assignee": assignment["assignee_name"],
            "updated_at": invitation["timestamp"],
            "messages": [*job["messages"], *messages],
        }
        if handoff_policy is not None or "handoff_policy" in job:
            changes["handoff_policy"] = handoff_policy
        if creating:
            job.update(changes)
            self._save_new_job_locked(job)
        else:
            self._save_job_update_locked(job, changes)
        return messages

    def accept(self, job_id: int, assignment_id: str, *, assignee_identity_id: str, channel: str) -> dict | None:
        """Start the Job and append its work exactly once in the same write."""
        return self._decide_assignment(job_id, assignment_id, assignee_identity_id, channel, "accepted")

    def decline(self, job_id: int, assignment_id: str, *, assignee_identity_id: str, channel: str,
                reason: str | None = None) -> dict | None:
        """Keep the Job in To Do and close the current invitation."""
        if reason is not None and (not isinstance(reason, str) or len(reason.strip()) > MAX_JOB_BODY_LENGTH):
            raise ValueError(f"Job decline reason must be at most {MAX_JOB_BODY_LENGTH} characters")
        return self._decide_assignment(job_id, assignment_id, assignee_identity_id, channel, "declined",
                                       (reason or "").strip() or None)

    def pending_assignment_deliveries(self) -> list[dict]:
        """Return the current invitations to wake on startup or reconnect."""
        with self._lock:
            return [
                {"job_id": job["id"], "channel": job["channel"],
                 "recipient_identity": job["assignment"]["assignee_identity_id"],
                 "uid": job["assignment"]["assignment_id"]}
                for job in self._jobs if self._assignment_is_pending(job)
            ] + [
                {"job_id": job["id"], "channel": job["channel"],
                 "recipient_identity": offer["assignee_identity_id"], "uid": offer["assignment_id"],
                 "quota_assignment_id": offer["assignment_id"], "job_version": offer["job_version"]}
                for job in self._jobs if (offer := job.get("_quota_offer"))
            ]

    def configure_quota_handoffs(self, state, *, grace, select, accept_recipient, clock,
                                 reservation_valid=lambda _job, _offer, _excluded: True, fallback=lambda _job: None):
        self._quota_state = state
        self._quota_grace = grace
        self._quota_select = select
        self._quota_accept_recipient = accept_recipient
        self._quota_reservation_valid = reservation_valid
        self._quota_clock = clock
        self._quota_fallback = fallback

    def _quota_lock(self):
        return self._quota_state.lock if self._quota_state is not None else nullcontext()

    def _quota_registration_paused(self, identity):
        return bool(identity and self._quota_state is not None and self._quota_state.pause(identity))

    def _quota_assigner_paused(self, job, identity):
        assignment = job.get("assignment") or {}
        return (identity == assignment.get("assigned_by_identity_id")
                and self._quota_registration_paused(identity) and self._quota_fallback(job) is not None)

    def quota_lifecycle_delegate(self, job, actor, episode=None):
        fallback = self._quota_fallback(job)
        return bool(fallback and fallback["identity_id"] == actor["identity_id"]
                    and (episode is None or episode == fallback["episode"]))

    def _checked_quota_delegate(self, job, actor, episode, expected_version):
        if (actor is None or not isinstance(episode, str) or type(expected_version) is not int
                or expected_version != job["lifecycle"]["version"]
                or not self.quota_lifecycle_delegate(job, actor, episode)):
            raise WaitPermissionError("Quota lifecycle delegation is no longer current.")

    def _quota_owner_pause_locked(self, job, *, reconciled=False):
        assignment = job.get("assignment") or {}
        if (job["lifecycle"]["core_id"] != ACTIVE or assignment.get("state") != "accepted"
                or job["assignee"] != assignment.get("assignee_name")):
            return None
        return self._quota_state.pause(assignment["assignee_identity_id"], reconciled=reconciled)

    def _quota_offer_current_locked(self, job, offer, pause):
        assignment = job.get("assignment") or {}
        policy = job.get("handoff_policy") or {}
        return (pause is not None and pause["episode"] == offer["episode"]
                and assignment.get("assignment_id") == offer["original_assignment_id"]
                and job["lifecycle"]["version"] == offer["job_version"]
                and policy.get("version") == offer["policy_version"]
                and (not offer["automatic"] or self._quota_grace() > 0))

    def _update_quota_pause_locked(self, job, now, *, action=None, actor=None):
        pause = self._quota_owner_pause_locked(job)
        offer = job.get("_quota_offer")
        existing = job.get("quota_pause_card")
        if pause is None:
            if offer or (existing and existing["state"] != "transferred"):
                self._save_job_update_locked(job, {"_quota_offer": None, "quota_pause_card": None})
                return self._snapshot(job), None
            return None, None
        assignment = job["assignment"]
        grace = self._quota_grace()
        deadline = pause["paused_at"] + grace * 60 if grace else None
        policy = job.get("handoff_policy") or {}
        complete_policy = policy.get("assignment_id") == assignment["assignment_id"]
        card = {
            **pause, "deadline": deadline, "state": "waiting",
            "detail": "No handoff policy; manual handoff only" if not complete_policy else None,
        }
        if offer and (not self._quota_offer_current_locked(job, offer, pause)
                      or (offer["automatic"] and (deadline is None or deadline > now))
                      or not self._quota_reservation_valid(job, offer, self._quota_unavailable_locked(job, include_own_offer=False))):
            offer = None
        message = None
        due = deadline is not None and deadline <= now
        confirmed = self._quota_owner_pause_locked(job, reconciled=True) is not None
        prior = job.get("_quota_attempts") or {}
        excluded = set(prior.get("identities", ())) if prior.get("episode") == pause["episode"] else set()
        if offer:
            card["state"] = "offered"
        elif complete_policy and confirmed and (action == "handoff" or due):
            recipient = self._quota_select(job, self._quota_unavailable_locked(job) | excluded)
            if recipient is None:
                card["detail"] = "No eligible worker is available"
            else:
                offer = self._reserve_quota_offer(assignment, job, pause, recipient, action is None, actor)
                card["state"] = "offered"
                message = self._assignment_message(
                    len(job["messages"]), offer, offer["assignment_id"],
                    f"Quota handoff for Job #{job['id']}. Inspect its thread and checkpoint before accepting "
                    f"assignment {offer['assignment_id']}.",
                )
        changes = {"quota_pause_card": card, "_quota_offer": offer}
        if message is not None:
            changes["messages"] = [*job["messages"], message]
        if card == existing and offer == job.get("_quota_offer") and message is None:
            return None, None
        self._save_job_update_locked(job, changes)
        return self._snapshot(job), message

    def _quota_unavailable_locked(self, job, *, include_own_offer=True):
        identities = {job["assignment"]["assignee_identity_id"]}
        for item in self._jobs:
            assignment = item.get("assignment") or {}
            if item["lifecycle"]["core_id"] == ACTIVE or self._assignment_is_pending(item):
                if assignment.get("assignee_identity_id"):
                    identities.add(assignment["assignee_identity_id"])
                for name in (item.get("assignee"), item.get("waiting_on")):
                    identity = self._wait_identity(name) if name and self._wait_identity else None
                    if identity is not None:
                        identities.add(identity)
            if (include_own_offer or item is not job) and (offer := item.get("_quota_offer")):
                identities.add(offer["assignee_identity_id"])
        return identities

    @staticmethod
    def _reserve_quota_offer(assignment, job, pause, recipient, automatic, actor):
        offer = {
            **assignment, "assignment_id": str(uuid.uuid4()), "state": "pending", "dispatch_id": None,
            "assignee_identity_id": recipient["identity_id"], "assignee_name": recipient["name"],
            "original_assignment_id": assignment["assignment_id"], "episode": pause["episode"],
            "job_version": job["lifecycle"]["version"], "policy_version": job["handoff_policy"]["version"],
            "automatic": automatic, "requested_by": actor["identity_id"] if actor else None,
        }
        return offer

    def save_quota_grace(self, save):
        with self._lock:
            save()

    def reconcile_quota_pauses(self, now):
        if self._quota_state is None:
            return
        events = []
        with self._lock, self._quota_state.lock:
            for job in self._jobs:
                result, message = self._update_quota_pause_locked(job, now)
                fallback = self._quota_fallback(job) if job["lifecycle"]["core_id"] != CLOSED else None
                if fallback != self._quota_fallback_views.get(job["uid"]):
                    if fallback is None:
                        self._quota_fallback_views.pop(job["uid"], None)
                    else:
                        self._quota_fallback_views[job["uid"]] = fallback
                    result = result or self._snapshot(job)
                if result is not None:
                    events.append((result, message))
        for job, message in events:
            self._fire("update", job)
            if message is not None:
                self._fire("message", {"job_id": job["id"], "message": dict(message, job_id=job["id"])})

    def quota_handoff_action(self, job_id, episode, choice, now, *, actor=None, is_operator=False,
                             is_leader=lambda _actor: False):
        if choice not in ("wait", "handoff") or not isinstance(episode, str):
            raise ValueError("Invalid quota handoff action.")
        if self._quota_state is None:
            raise AssignmentConflict("Quota handoff is unavailable.")
        with self._lock, self._quota_state.lock:
            job = next((item for item in self._jobs if item["id"] == job_id), None)
            if job is None:
                return None
            pause = self._quota_owner_pause_locked(job)
            if pause is None or pause["episode"] != episode:
                raise AssignmentConflict("The quota pause has changed.")
            assignment = job["assignment"]
            if not is_operator and not (actor and (
                (actor["identity_id"] == assignment["assigned_by_identity_id"] and is_leader(actor)
                 and not self._quota_assigner_paused(job, actor["identity_id"]))
                or self.quota_lifecycle_delegate(job, actor)
                or (choice == "wait" and actor["identity_id"] == assignment["assignee_identity_id"])
            )):
                raise WaitPermissionError("Only the verified operator, assigning leader or lifecycle delegate can hand off.")
            if choice == "wait":
                return self._snapshot(job)
            result, message = self._update_quota_pause_locked(job, now, action=choice, actor=actor)
            result = result or self._snapshot(job)
        self._fire("update", result)
        if message is not None:
            self._fire("message", {"job_id": job_id, "message": dict(message, job_id=job_id)})
        return result

    def _decide_quota_offer_locked(self, job, offer, identity_id, state, reason):
        pause = self._quota_owner_pause_locked(job, reconciled=True)
        if (offer["assignee_identity_id"] != identity_id
                or not self._quota_offer_current_locked(job, offer, pause)):
            raise AssignmentConflict("This quota handoff offer is no longer current.")
        if state == "declined":
            previous = job.get("_quota_attempts") or {}
            attempted = previous.get("identities", []) if previous.get("episode") == offer["episode"] else []
            self._save_job_update_locked(job, {
                "_quota_offer": None,
                "_quota_attempts": {"episode": offer["episode"], "identities": [*attempted, identity_id]},
            })
            # The assignee deciding the invitation receives its decision, while the stored owner stays.
            return dict(self._snapshot(job), assignment=dict(offer, state=state, decline_reason=reason)), None

        if not self._quota_accept_recipient(job, offer, self._quota_unavailable_locked(job, include_own_offer=False)):
            raise AssignmentConflict("This quota handoff recipient is no longer eligible.")
        if offer["automatic"] and self._quota_clock() < pause["paused_at"] + self._quota_grace() * 60:
            raise AssignmentConflict("This quota handoff is no longer due.")
        assignment = {key: value for key, value in offer.items() if key not in {
            "original_assignment_id", "episode", "job_version", "policy_version", "automatic", "requested_by",
        }}
        assignment.update(state="accepted", dispatch_id=str(uuid.uuid4()))
        message = self._assignment_message(
            len(job["messages"]), assignment, assignment["dispatch_id"],
            "Quota handoff accepted. Inspect the current checkpoint and in-flight work before continuing.\n\n"
            + self._assignment_work_text(assignment),
        )
        lifecycle = dict(job["lifecycle"], version=job["lifecycle"]["version"] + 1)
        policy = dict(job["handoff_policy"], assignment_id=assignment["assignment_id"],
                      version=job["handoff_policy"]["version"] + 1)
        card = dict(job["quota_pause_card"], state="transferred", detail=None)
        result = self._commit_lifecycle_locked(
            job, lifecycle, "quota_handoff", identity_id, "assigned_agent", assignment["dispatch_id"],
            "Automatic quota pause handoff" if offer["automatic"] else "Manual quota pause handoff",
            actor_name=assignment["assignee_name"], changes={
                "assignment": assignment, "assignee": assignment["assignee_name"],
                "handoff_policy": policy, "_quota_offer": None, "_quota_attempts": None,
                "quota_pause_card": card, "messages": [*job["messages"], message],
                "quota_pause_history": [*job.get("quota_pause_history", ()), card],
                "_quota_fenced": [*job.get("_quota_fenced", ()), job["assignment"]["assignee_identity_id"]],
                "_quota_transfer_audit": [*job.get("_quota_transfer_audit", ()), {
                    "episode": offer["episode"], "old_assignment_id": offer["original_assignment_id"],
                    "new_assignment_id": assignment["assignment_id"], "requested_by": offer["requested_by"],
                    "automatic": offer["automatic"],
                }],
            },
        )
        return result, message

    def _assignment_job_locked(self, job_id, channel):
        return next((job for job in self._jobs if job["id"] == job_id and job["channel"] == channel), None)

    @staticmethod
    def _assignment_is_pending(job):
        assignment = job.get("assignment") or {}
        return (assignment.get("state") == "pending" and job["lifecycle"]["core_id"] == TODO
                and job["assignee"] == assignment["assignee_name"])

    @staticmethod
    def _new_message(message_id, sender, text, *, uid=None, timestamp=None, time_str=None, attachments=None):
        return {"id": message_id, "uid": uid or str(uuid.uuid4()), "sender": sender, "text": text,
                "time": time_str or time.strftime("%H:%M:%S"),
                "timestamp": timestamp if timestamp is not None else time.time(), "attachments": attachments or []}

    def _assignment_message(self, message_id, assignment, uid, text):
        message = self._new_message(message_id, assignment["assigned_by"], text, uid=uid)
        message.update(sender_identity=assignment["assigned_by_identity_id"], recipient=assignment["assignee_name"],
                       recipient_identity=assignment["assignee_identity_id"])
        return message

    @staticmethod
    def _assignment_work_text(assignment):
        instructions = assignment["instructions"]
        if "spec_message_id" in assignment:
            instructions += f"\n\nRead the full spec in Job thread message #{assignment['spec_message_id']}."
        return instructions

    def _save_job_update_locked(self, job, changes, related=()):
        if ("updated_at" in changes and "_watchdog" not in changes
                and job["lifecycle"]["core_id"] == ACTIVE and not job.get("_watchdog")):
            # Preserve the fallback clock for legacy Jobs before an unrelated edit.
            changes = {"_watchdog": reset_state(job, job["updated_at"]), **changes}
        self._save_job_updates_locked([(job, changes), *related])

    def _save_job_updates_locked(self, updates):
        previous = [(job, dict(job)) for job, _ in updates]
        for job, changes in updates:
            job.update(changes)
        try:
            self._save()
        except OSError:
            for job, original in previous:
                job.clear()
                job.update(original)
            raise

    def _accept_assignment_locked(self, job: dict, assignment: dict, identity_id: str) -> tuple[dict, dict]:
        """Commit the lifecycle change together with the identity-bound work message."""
        dispatch_id = str(uuid.uuid4())
        assignment["dispatch_id"] = dispatch_id
        message = self._assignment_message(
            len(job["messages"]), assignment, dispatch_id, self._assignment_work_text(assignment),
        )
        updated = next_lifecycle(job["lifecycle"], "start", "assigned_agent")
        result = self._commit_lifecycle_locked(
            job, updated, "start", identity_id, "assigned_agent", dispatch_id, None,
            changes={"assignment": assignment, "messages": [*job["messages"], message]},
        )
        return result, message

    def _decide_assignment(self, job_id, assignment_id, identity_id, channel, state, reason=None):
        message = None
        declined_quota_offer = False
        with self._lock:
            job = self._assignment_job_locked(job_id, channel)
            if job is None:
                return None
            current = job.get("assignment") or {}
            if (current.get("assignment_id") == assignment_id and not current.get("invalidated")
                    and current.get("assignee_identity_id") == identity_id and current.get("state") == state):
                return self._snapshot(job)
            quota_offer = job.get("_quota_offer")
            if self._quota_state is not None and quota_offer and quota_offer["assignment_id"] == assignment_id:
                with self._quota_state.lock:
                    result, message = self._decide_quota_offer_locked(job, quota_offer, identity_id, state, reason)
                    declined_quota_offer = state == "declined"
            else:
                result, message = self._decide_native_assignment_locked(job, assignment_id, identity_id, state, reason)
        update = self.get(job_id) if declined_quota_offer else result
        if update is not None:
            self._fire("update", update)
        if message is not None:
            self._fire("message", {"job_id": job_id, "message": dict(message, job_id=job_id)})
        return result

    def _decide_native_assignment_locked(self, job, assignment_id, identity_id, state, reason):
        message = None
        current = job.get("assignment")
        if not current or current["assignment_id"] != assignment_id or current.get("invalidated"):
            raise AssignmentConflict("This Job assignment is no longer current")
        if current["assignee_identity_id"] != identity_id:
            raise AssignmentConflict("Only the assigned identity can decide this Job")
        if not self._assignment_is_pending(job):
            raise AssignmentConflict("This Job assignment is no longer pending")

        assignment = dict(current, state=state)
        if state == "accepted":
            result, message = self._accept_assignment_locked(job, assignment, identity_id)
        else:
            assignment["decline_reason"] = reason
            self._save_job_update_locked(job, {"assignment": assignment, "updated_at": time.time()})
            result = self._snapshot(job)
        return result, message

    def update_status(self, job_id: int, status: str, *, expected_status: str | None = None,
                      expected_scope: dict | None = None, cancel: bool = False) -> dict | None:
        """Adapt legacy status writes to the same guarded lifecycle events."""
        target = core_status(status)
        if target is None:
            return None
        with self._lock:
            job = next((item for item in self._jobs if item["id"] == job_id), None)
            if job is None or (expected_scope and any(job.get(key) != value for key, value in expected_scope.items())):
                return None
            current = job["lifecycle"]["core_id"]
            if target == current or (expected_status is not None and core_status(expected_status) != current):
                if target == current == CLOSED:
                    self._reconcile_decision_cards_locked(job)
                return self._snapshot(job)
            events = {TODO: "return_to_backlog", ACTIVE: "start",
                      CLOSED: "cancel" if current == TODO or cancel else "complete"}
            event = events[target]
            updated = next_lifecycle(job["lifecycle"], event, "human")
            if updated is None:
                return None
            wait_events = []
            result = self._commit_lifecycle_locked(
                job, updated, event, "legacy-client", "human", str(uuid.uuid4()), None, wait_events=wait_events,
            )
        self._fire("update", result)
        self._fire_wait_events(wait_events)
        return result

    def transition_job(self, job_id: int, event: str, *, actor: str, actor_kind: str,
                       expected_uid: str, expected_version: int, operation_id: str,
                       reason: str | None = None, flags: list[str] | None = None,
                       approved_reopen: bool = False,
                       expected_scope: dict | None = None) -> dict | None:
        """Commit an authenticated caller's event and its audit entry atomically."""
        if (not all(isinstance(value, str) and value.strip()
                    for value in (event, actor, actor_kind, expected_uid, operation_id))
                or type(expected_version) is not int or expected_version < 0
                    or (reason is not None and not isinstance(reason, str))
                    or type(approved_reopen) is not bool):
            raise ValueError("invalid Job transition request")
        if actor_kind != "human":
            return None
        reason = reason.strip() if reason else None
        with self._lock:
            job = next((item for item in self._jobs if item["id"] == job_id), None)
            if job is None or job.get("uid") != expected_uid:
                return None
            if expected_scope and any(job.get(key) != value for key, value in expected_scope.items()):
                return None
            seen = next((record for record in job.get("lifecycle_events", [])
                         if record["operation_id"] == operation_id), None)
            if seen is not None:
                if (seen["event"], seen["actor"], seen["actor_kind"], seen["before"]["version"],
                        seen["reason"], seen.get("approved_reopen", False)) != (
                        event, actor, actor_kind, expected_version, reason, approved_reopen
                ) or (event == "set_flags" and seen["after"]["flags"] != flags):
                    raise ValueError("Job operation ID was already used")
                result = self._snapshot(job)
                result["lifecycle"] = read_lifecycle(deepcopy(seen["after"]))
                result["status"] = LEGACY_STATUS[seen["after"]["core_id"]]
                return result
            if job["lifecycle"]["version"] != expected_version:
                return None
            updated = next_lifecycle(job["lifecycle"], event, actor_kind, reason=reason,
                                     flags=flags, approved_reopen=approved_reopen)
            if updated is None:
                return None
            wait_events = []
            result = self._commit_lifecycle_locked(
                job, updated, event, actor, actor_kind, operation_id, reason, approved_reopen,
                wait_events=wait_events,
            )
        self._fire("update", result)
        self._fire_wait_events(wait_events)
        return result

    def close_as_leader(self, job_id: int, *, channel: str | None, actor: dict, is_leader: bool,
                        expected_version: int, note: str | None = None, quota_episode=None) -> dict | None:
        """Let a Leader complete one activation, with its audit and note in the same write."""
        identity_id = actor["identity_id"]
        if not is_leader and quota_episode is None:
            raise AssignmentConflict("An active registration with the Leader role is required; ask Derek.")
        if type(job_id) is not int or job_id <= 0:
            raise ValueError("job_id must be a positive integer.")
        if type(expected_version) is not int or expected_version < 0:
            raise ValueError("expected_version must be a non-negative integer.")
        if note is not None and (not isinstance(note, str) or len(note.strip()) > 500):
            raise ValueError("Job close note must be at most 500 characters.")
        note = (note or "").strip() or None
        with self._lock, self._quota_lock():
            job = next((item for item in self._jobs
                        if item["id"] == job_id and (channel is None or item["channel"] == channel)), None)
            if job is None:
                return None
            if quota_episode is not None:
                self._checked_quota_delegate(job, actor, quota_episode, expected_version)
            elif self._quota_assigner_paused(job, identity_id):
                raise WaitPermissionError("The assigning leader is quota-paused.")
            lifecycle = job["lifecycle"]
            operation_id = f"close:{job['uid']}:{expected_version}"
            if lifecycle["core_id"] == CLOSED:
                last_event = job["lifecycle_events"][-1] if job.get("lifecycle_events") else {}
                if (last_event.get("operation_id") == operation_id and last_event.get("event") == "complete"
                        and last_event.get("actor_kind") in AGENT_CLOSE_KINDS and last_event.get("actor") == identity_id
                        and last_event.get("before", {}).get("version") == expected_version):
                    self._reconcile_decision_cards_locked(job)
                    return self._snapshot(job)
                raise AssignmentConflict("already closed")
            if lifecycle["version"] != expected_version:
                raise AssignmentConflict(f"Job changed since version {expected_version}; re-read it and call again")
            assignment = job.get("assignment") or {}
            if lifecycle["core_id"] != ACTIVE or assignment.get("state") == "pending":
                raise AssignmentConflict("Only Active Jobs without a pending assignment can be closed through MCP.")

            is_assigner = assignment.get("assigned_by_identity_id") == identity_id
            actor_kind = "assigning_agent" if is_assigner else "job_leader"
            waiting_role = "assigning_leader" if is_assigner else "job_leader"
            if quota_episode is not None:
                waiting_role = "quota_lifecycle_delegate"
                note = "Assigning leader quota pause" + (f". {note}" if note else "")
            updated = next_lifecycle(lifecycle, "complete", actor_kind)
            now = time.time()
            name = actor["name"]
            text = f"Closed as completed by {name}."
            if note:
                text += f" {note}"
            message = {"id": len(job["messages"]), "uid": f"close:{operation_id}", "sender": name,
                       "sender_identity": identity_id, "text": text, "time": time.strftime("%H:%M:%S"),
                       "timestamp": now, "attachments": []}
            wait_events = []
            result = self._commit_lifecycle_locked(
                job, updated, "complete", identity_id, actor_kind, operation_id, note,
                actor_name=name, wait_events=wait_events, changes={
                    "waiting_on": None,
                    "waiting_on_events": _waiting_on_history(job, None, actor, waiting_role, now),
                    "messages": [*job["messages"], message],
                },
            )
        self._fire("update", result)
        self._fire("message", {"job_id": job_id, "message": dict(message, job_id=job_id)})
        self._fire_wait_events(wait_events)
        return result

    def _commit_lifecycle_locked(self, job, updated, event, actor, actor_kind,
                                 operation_id, reason, approved_reopen=False, *, reopen_requests=None,
                                 changes=None, actor_name=None, wait_events=None):
        changes = dict(changes or {})
        status = LEGACY_STATUS[updated["core_id"]]
        if status != job["status"]:
            changes["sort_order"] = self._next_sort_order_locked(status)
        now = time.time()
        record = {"operation_id": operation_id, "event": event, "actor": actor, "actor_kind": actor_kind,
                  "approved_reopen": approved_reopen,
                  "time": now, "reason": reason, "before": deepcopy(job["lifecycle"]), "after": deepcopy(updated)}
        if actor_name is not None:
            record["actor_name"] = actor_name
        if reopen_requests is not None:
            approval = reopen_requests[-1]
            record["reopen_approval"] = {key: deepcopy(approval[key])
                                         for key in ("id", "approval_basis", "decisions")}
            source = approval["decisions"][-1].get("source")
            if source:
                record["source"] = source
            changes["reopen_requests"] = reopen_requests
        if "assignment" not in changes and updated["core_id"] != TODO and self._assignment_is_pending(job):
            changes["assignment"] = dict(job["assignment"], state="declined", invalidated=True,
                                         decline_reason="Job status changed using manual controls")
        changes.update(status=status, lifecycle=deepcopy(updated), updated_at=now,
                       lifecycle_events=[*job.get("lifecycle_events", []), record])
        if event == "reopen" and approved_reopen:
            changes[_WAKE_GENERATION_START] = len(job["messages"])
        before, after = job["lifecycle"]["core_id"], updated["core_id"]
        if after != ACTIVE and job.get("_quota_offer"):
            changes["_quota_offer"] = None
        if _GUARD_HISTORY_KEY in job or (before, after) == (TODO, ACTIVE) or CLOSED in (before, after):
            history = self._guard_history_locked(job)
            changes[_GUARD_HISTORY_KEY] = asdict(replace(
                history,
                activated=history.activated or (before, after) == (TODO, ACTIVE),
                closed=history.closed or after == CLOSED,
            ))
        changes["_watchdog"] = reset_state(job, now) if updated["core_id"] == ACTIVE else None
        related, messages = [], []
        if after == CLOSED and before != CLOSED:
            if _WAIT_TARGET in job:
                changes[_WAIT_TARGET] = None
            related, messages = self._resolve_waits_locked(
                "job", lambda wait: wait["target_uid"] == job["uid"], updated["close_outcome"], now,
            )
        self._save_job_update_locked(job, changes, related)
        if after == CLOSED and before != CLOSED and job.get("decision_cards"):
            self._pending_decision_closures.add(job["id"])
            self._reconcile_decision_cards_locked(job)
        if wait_events is not None:
            wait_events.extend(self._wait_events_locked(related, messages, updated.get("close_outcome")))
        return self._snapshot(job)

    def request_reopen(self, job_id, *, expected_uid, expected_version, requester, reason):
        """Record a reopen request without changing the Job lifecycle."""
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("A reopen request requires a reason")
        reason = reason.strip()
        with self._lock:
            job = next((item for item in self._jobs if item["id"] == job_id), None)
            if job is None or job["uid"] != expected_uid:
                raise ReopenConflict("Job no longer matches the requested identity")
            state = job["lifecycle"]
            if (type(expected_version) is not int or state["version"] != expected_version
                    or state["core_id"] != CLOSED or state["close_outcome"] != "completed"):
                raise ReopenConflict("Job is no longer at the requested completed version")
            requests = job.get("reopen_requests", [])
            current = requests[-1] if requests else None
            if current and current["job_version"] == expected_version and current["status"] == "pending":
                if (current["requester"], current["reason"]) != (requester, reason):
                    raise ReopenConflict("A reopen request is already pending")
                return {"request": deepcopy(current), "job": self._snapshot(job)}
            current = create_request(request_id=str(uuid.uuid4()), job_uid=expected_uid,
                                     job_version=expected_version, requester=requester,
                                     reason=reason, now=time.time())
            self._save_reopen_requests_locked(job, [*requests, current])
            snapshot = self._snapshot(job)
        self._fire("update", snapshot)
        return {"request": deepcopy(current), "job": snapshot}

    def decide_reopen(self, job_id, request_id, *, expected_uid, expected_version, actor, role, decision,
                      source=None):
        """Persist an authorized decision and any resulting reopen atomically."""
        with self._lock:
            job = next((item for item in self._jobs if item["id"] == job_id), None)
            if job is None or job["uid"] != expected_uid:
                raise ReopenConflict("Job no longer matches the requested identity")
            requests = job.get("reopen_requests", [])
            current = requests[-1] if requests else None
            if (not current or current["id"] != request_id or current["job_uid"] != expected_uid
                    or type(expected_version) is not int or current["job_version"] != expected_version):
                raise ReopenConflict("Reopen request no longer matches the Job")
            state = job["lifecycle"]
            try:
                updated = record_decision(current, actor=actor, role=role, decision=decision,
                                          now=time.time(), source=source)
            except ValueError as exc:
                raise ReopenConflict(str(exc)) from exc
            if updated is current:
                if current["status"] == "pending" and state["version"] != expected_version:
                    raise ReopenConflict("Job has changed since the reopen request")
                return {"request": deepcopy(current), "job": self._snapshot(job)}
            if state["version"] != expected_version:
                raise ReopenConflict("Job has changed since the reopen request")
            replacement = [*requests[:-1], updated]
            if updated["status"] == "approved":
                next_state = next_lifecycle(state, "reopen", "human",
                                            reason=updated["reason"], approved_reopen=True)
                if next_state is None:
                    raise ReopenConflict("Job can no longer be reopened")
                kind = "human" if role == "owner" else "agent"
                snapshot = self._commit_lifecycle_locked(
                    job, next_state, "reopen", actor, kind, request_id, updated["reason"],
                    approved_reopen=True, reopen_requests=replacement,
                )
            else:
                self._save_reopen_requests_locked(job, replacement)
                snapshot = self._snapshot(job)
        self._fire("update", snapshot)
        if updated["status"] != "pending":
            self._fire("decision", {"job_id": job_id})
        return {"request": deepcopy(updated), "job": snapshot}

    def _save_reopen_requests_locked(self, job, requests):
        original = job.get("reopen_requests")
        job["reopen_requests"] = requests
        try:
            self._save()
        except OSError:
            if original is None:
                job.pop("reopen_requests")
            else:
                job["reopen_requests"] = original
            raise

    def update_title(self, job_id: int, title: str) -> dict | None:
        with self._lock:
            for a in self._jobs:
                if a["id"] == job_id:
                    self._save_job_update_locked(a, {"title": title.strip()[:120], "updated_at": time.time()})
                    result = self._snapshot(a)
                    break
            else:
                return None
        self._fire("update", result)
        return result

    def update_assignee(self, job_id: int, assignee: str) -> dict | None:
        with self._lock, self._quota_lock():
            for a in self._jobs:
                if a["id"] == job_id:
                    changes = {"assignee": assignee.strip(), "updated_at": time.time()}
                    if changes["assignee"] == a["assignee"]:
                        return self._snapshot(a)
                    identity = self._wait_identity(changes["assignee"]) if changes["assignee"] and self._wait_identity else None
                    if self._quota_registration_paused(identity):
                        raise AssignmentConflict("A quota-paused agent cannot receive a new assignment.")
                    if a.get("_quota_offer"):
                        changes["_quota_offer"] = None
                    if a["lifecycle"]["core_id"] == ACTIVE:
                        changes["_watchdog"] = reset_state(a, changes["updated_at"])
                    if self._assignment_is_pending(a):
                        changes["assignment"] = dict(a["assignment"], state="declined", invalidated=True,
                                                     decline_reason="Assignee changed using manual controls")
                    self._save_job_update_locked(a, changes)
                    result = self._snapshot(a)
                    break
            else:
                return None
        self._fire("update", result)
        return result

    @staticmethod
    def _quota_fenced_owner(job, identity):
        assignment = job.get("assignment") or {}
        if identity == assignment.get("assignee_identity_id"):
            return bool(job.get("_quota_offer"))
        return identity in job.get("_quota_fenced", ())

    @staticmethod
    def _is_wait_assignee(job, agent):
        assignment = job.get("assignment") or {}
        if assignment.get("state") == "accepted" and job["assignee"] == assignment.get("assignee_name"):
            return agent["identity_id"] == assignment["assignee_identity_id"]
        return agent["name"] == job["assignee"]

    def _authorize_typed_wait(self, job, agent, is_leader, is_operator):
        if is_operator:
            return
        if agent is not None:
            if self._is_wait_assignee(job, agent):
                return
            assignment = job.get("assignment") or {}
            if is_leader and assignment.get("assigned_by_identity_id") == agent["identity_id"]:
                return
        raise WaitPermissionError("Only the assignee, assigning leader, or verified operator can change this wait.")

    def update_waiting_on(self, job_id: int, waiting_on: str | None, *, agent: dict | None = None,
                          is_leader: bool = False, is_operator: bool = False,
                          quota_episode=None, expected_version=None) -> dict | None:
        waiting_on = normalize_waiting_on(waiting_on)
        with self._lock, self._quota_lock():
            job = next((item for item in self._jobs if item["id"] == job_id), None)
            if job is None:
                return None
            delegated = quota_episode is not None
            if delegated:
                self._checked_quota_delegate(job, agent, quota_episode, expected_version)
            elif agent and self._quota_assigner_paused(job, agent["identity_id"]):
                raise WaitPermissionError("The assigning leader is quota-paused.")
            current_wait = job.get(_WAIT_TARGET)
            typed = current_wait and current_wait["kind"] != "person"
            if typed and not delegated:
                self._authorize_typed_wait(job, agent, is_leader, is_operator)
            if agent is not None:
                if job["lifecycle"]["core_id"] != ACTIVE:
                    raise AssignmentConflict(
                        "Only the assignee, assigning leader, or current waiting-on recipient "
                        "of an Active Job can set waiting_on."
                    )
                assigned = self._is_wait_assignee(job, agent)
                if self._quota_fenced_owner(job, agent["identity_id"]):
                    raise WaitPermissionError("This Job assignment is fenced by a quota handoff.")
                role = "quota_lifecycle_delegate" if delegated else ("assignee" if assigned else "assigning_leader")
                if not delegated and not assigned and not typed:
                    try:
                        authorize_assigning_leader(job, agent, is_leader)
                    except AssignmentConflict as exc:
                        current = job.get("waiting_on")
                        if current in (None, "Derek") or agent["name"] != current:
                            raise AssignmentConflict(
                                "Only the assignee, assigning leader, or current waiting-on recipient "
                                f"can set waiting_on. {exc}"
                            ) from exc
                        role = "waiting_on_recipient"
            if not typed and job.get("waiting_on") == waiting_on:
                return self._snapshot(job)
            now = time.time()
            target = {"kind": "person", "name": waiting_on, "wait_id": uuid.uuid4().hex} if waiting_on else None
            changes = {"waiting_on": waiting_on, _WAIT_TARGET: target, "updated_at": now}
            if job["lifecycle"]["core_id"] == ACTIVE:
                changes["_watchdog"] = reset_state(job, now)
            if agent is not None:
                changes["waiting_on_events"] = _waiting_on_history(job, waiting_on, agent, role, now)
                if delegated:
                    changes["waiting_on_events"][-1]["reason"] = "Assigning leader quota pause"
                    changes["lifecycle"] = dict(job["lifecycle"], version=expected_version + 1)
            self._save_job_update_locked(job, changes)
            result = self._snapshot(job)
        self._fire("update", result)
        return result

    def set_wait_target(self, job_id, value, *, can_read, agent=None, is_leader=False, is_operator=False):
        kind, target_id = parse_wait_target(value)
        with self._lock:
            job = next((item for item in self._jobs if item["id"] == job_id), None)
            if job is None or not can_read(job):
                return None
            self._authorize_typed_wait(job, agent, is_leader, is_operator)
            if agent is not None and self._quota_fenced_owner(job, agent["identity_id"]):
                raise WaitPermissionError("This Job assignment is fenced by a quota handoff.")
            if job["lifecycle"]["core_id"] != ACTIVE:
                raise AssignmentConflict("Only Active Jobs can wait on another Job or server restart.")
            if kind == "job":
                target = next((item for item in self._jobs if item["id"] == target_id), None)
                if target is None or not can_read(target):
                    raise AssignmentConflict("The target Job is unavailable.")
                if target["lifecycle"]["core_id"] == CLOSED:
                    raise AssignmentConflict("The target Job is closed.")
                self._validate_wait_chain_locked(job["uid"], target["uid"])
                details = {"target_uid": target["uid"], "status": "waiting"}
            else:
                details = {"boot_id": self._boot_id}
            current = job.get(_WAIT_TARGET)
            if current and all(current.get(key) == val for key, val in {"kind": kind, **details}.items()):
                return self._snapshot(job, can_read)
            now = time.time()
            wait = {"kind": kind, "wait_id": uuid.uuid4().hex, **details}
            self._save_job_update_locked(job, {"waiting_on": None, _WAIT_TARGET: wait, "updated_at": now,
                                               "_watchdog": reset_state(job, now)})
            result = self._snapshot(job, can_read)
            broadcast = self._snapshot(job)
        self._fire("update", broadcast)
        return result

    def _validate_wait_chain_locked(self, owner_uid, target_uid):
        links = {}
        incoming = {}
        for job in self._jobs:
            wait = job.get(_WAIT_TARGET) or {}
            if job["uid"] != owner_uid and wait.get("kind") == "job" and wait["status"] == "waiting":
                links[job["uid"]] = wait["target_uid"]
                incoming.setdefault(wait["target_uid"], []).append(job["uid"])
        if target_uid == owner_uid:
            raise AssignmentConflict("A Job cannot wait on itself.")
        seen = {owner_uid}
        depth = 0
        while target_uid is not None:
            if target_uid in seen:
                raise AssignmentConflict("This target would create a circular Job wait.")
            seen.add(target_uid)
            depth += 1
            if depth > MAX_WAIT_CHAIN:
                raise AssignmentConflict(f"Job wait chains cannot exceed {MAX_WAIT_CHAIN} links.")
            target_uid = links.get(target_uid)
        ancestry = [(owner_uid, depth)]
        while ancestry:
            uid, length = ancestry.pop()
            if length > MAX_WAIT_CHAIN:
                raise AssignmentConflict(f"Job wait chains cannot exceed {MAX_WAIT_CHAIN} links.")
            ancestry.extend((parent, length + 1) for parent in incoming.get(uid, ()))

    def _wait_resolution_locked(self, job, expected_wait_id, outcome, now):
        wait = job.get(_WAIT_TARGET)
        if not wait or wait["wait_id"] != expected_wait_id or job["lifecycle"]["core_id"] == CLOSED:
            return None
        if outcome in ("completed", "ready"):
            target = None
        else:
            target = {**wait, "status": outcome}
        if wait.get("status") in ("cancelled", "deleted"):
            return ({_WAIT_TARGET: target}, None) if outcome == "deleted" and target != wait else None
        text = {
            "completed": "Waiting on Job cleared (target completed).",
            "cancelled": "Waiting on Job needs review (target cancelled).",
            "deleted": "Waiting on Job needs review (target deleted).",
            "ready": "Waiting on Server restart cleared (server ready).",
        }[outcome]
        uid = f"job-wait-{expected_wait_id}"
        message = self._new_message(len(job["messages"]), "system", text, uid=uid, timestamp=now)
        message["type"] = "system"
        changes = {_WAIT_TARGET: target, "messages": [*job["messages"], message], "updated_at": now,
                   "_watchdog": reset_state(job, now)}
        if job.get("assignee"):
            assignment = job.get("assignment") or {}
            assignee = job["assignee"]
            identity = (assignment.get("assignee_identity_id")
                        if assignment.get("state") == "accepted" and assignment.get("assignee_name") == assignee
                        else self._wait_identity(assignee) if self._wait_identity else None)
            pending = {"uid": uid, "assignee": assignee, "identity": identity, "text": text}
            changes[_WAIT_WAKES] = [*job.get(_WAIT_WAKES, ()), pending]
        return changes, dict(message, job_id=job["id"])

    def _resolve_waits_locked(self, kind, matches, outcome, now):
        updates, messages = [], []
        for job in self._jobs:
            wait = job.get(_WAIT_TARGET)
            if wait and wait["kind"] == kind and matches(wait):
                resolution = self._wait_resolution_locked(job, wait["wait_id"], outcome, now)
                if resolution:
                    changes, message = resolution
                    updates.append((job, changes))
                    if message:
                        messages.append(message)
        return updates, messages

    def _wait_events_locked(self, updates, messages, outcome):
        events = [("update", self._snapshot(job)) for job, _ in updates]
        events.extend(("message", {"job_id": msg["job_id"], "message": msg}) for msg in messages)
        if not updates:
            return events
        action = {
            "completed": "wait_completed", "cancelled": "wait_cancelled",
            "deleted": "wait_deleted", "ready": "wait_restart",
        }[outcome]
        notices = {msg["job_id"]: msg["uid"] for msg in messages}
        for job, changes in updates:
            wait = changes.get(_WAIT_TARGET)
            uid = notices[job["id"]] if job["id"] in notices else f"job-wait-{wait['wait_id']}"
            events.append(("system_event", {"key": f"{uid}:{action}", "action": action, "job_id": job["id"]}))
        return events

    def _fire_wait_events(self, events):
        for action, payload in events:
            if action == "system_event":
                self._record_event(payload["key"], category="jobs", action=payload["action"],
                                   job_id=payload["job_id"])
            else:
                self._fire(action, payload)

    def resolve_restart_waits(self):
        with self._lock:
            updates, messages = self._resolve_waits_locked(
                "server_restart", lambda wait: wait["boot_id"] != self._boot_id, "ready", time.time(),
            )
            if updates:
                self._save_job_updates_locked(updates)
            events = self._wait_events_locked(updates, messages, "ready")
        self._fire_wait_events(events)

    def pending_wait_wakes(self):
        with self._lock:
            return [dict(wake, job_id=job["id"], channel=job["channel"])
                    for job in self._jobs for wake in job.get(_WAIT_WAKES, ())]

    def bind_wait_wake(self, job_id, wake_uid, identity):
        """Bind a previously offline manual assignee before publishing its wake."""
        with self._lock:
            job = next((item for item in self._jobs if item["id"] == job_id), None)
            if job is not None:
                pending = job.get(_WAIT_WAKES, ())
                wake = next((item for item in pending if item["uid"] == wake_uid), None)
                if wake is not None:
                    if wake["identity"] is not None:
                        return wake["identity"]
                    updated = [dict(item, identity=identity) if item is wake else item for item in pending]
                    self._save_job_update_locked(job, {_WAIT_WAKES: updated})
                    return identity
            return None

    def finish_wait_wake(self, job_id, wake_uid):
        with self._lock:
            for job in self._jobs:
                if job["id"] == job_id:
                    pending = job.get(_WAIT_WAKES, ())
                    remaining = [item for item in pending if item["uid"] != wake_uid]
                    if len(remaining) != len(pending):
                        self._save_job_update_locked(job, {_WAIT_WAKES: remaining})
                    break

    def add_message(self, job_id: int, sender: str, text: str,
                    attachments: list | None = None,
                    msg_type: str = "chat",
                    uid: str | None = None,
                    timestamp: float | None = None,
                    time_str: str | None = None,
                    sender_identity: str | None = None,
                    recipient_identity: str | None = None,
                    expected_scope: dict | None = None, *,
                    recipient: str | None = None,
                    verified_operator: bool = False,
                    reply: dict | None = None,
                    archived_resolution: str | None = None,
                    archived_metadata: dict | None = None) -> dict | None:
        """Add a message to a job's conversation. Returns the message."""
        with self._lock:
            for a in self._jobs:
                if a["id"] == job_id:
                    if is_system_channel(a.get("channel")):
                        return None
                    if sender_identity and self._quota_fenced_owner(a, sender_identity):
                        raise AssignmentConflict("This Job assignment is fenced by a quota handoff.")
                    if expected_scope and any(a.get(key) != value for key, value in expected_scope.items()):
                        return None
                    if reply is not None:
                        parent_id = reply.get("reply_to")
                        source = reply.get("reply_job_uid")
                        if type(parent_id) is not int or parent_id < 0 or not isinstance(source, str) or not source:
                            raise InvalidJobReply("reply_to and reply_job_uid must identify a Job message")
                        if source != a["uid"] or not any(
                            item["id"] == parent_id and not item.get("deleted") for item in a["messages"]
                        ):
                            raise UnavailableJobReply("Cannot reply: original message is unavailable.")
                    msg = self._new_message(len(a["messages"]), sender, text.strip(), uid=uid, timestamp=timestamp,
                                            time_str=time_str, attachments=attachments)
                    if reply is not None:
                        msg["reply_to"] = parent_id
                    if msg_type != "chat":
                        msg["type"] = msg_type
                    if msg_type == "suggestion" and archived_resolution in ("accepted", "dismissed"):
                        msg["resolved"] = archived_resolution
                    if isinstance(archived_metadata, dict):
                        msg["metadata"] = deepcopy(archived_metadata)
                    if sender_identity:
                        msg["sender_identity"] = sender_identity
                    if verified_operator:
                        msg["verified_operator"] = True
                    if recipient_identity:
                        msg["recipient_identity"] = recipient_identity
                        if recipient:
                            msg["recipient"] = recipient
                    now = time.time()
                    changes = {"messages": [*a["messages"], msg], "updated_at": now}
                    if (_WAKE_GENERATION_START not in a and a["lifecycle"]["core_id"] != CLOSED
                            and _guard_generation(a) is not None):
                        # A legacy reopened Job lacks a provable boundary for its
                        # prior messages. Establish it with its first new post.
                        changes[_WAKE_GENERATION_START] = len(a["messages"])
                    reset = (a["lifecycle"]["core_id"] == ACTIVE and sender != "system"
                             and msg_type not in ("system", "join", "leave", "heartbeat"))
                    was_stalled = reset and public_state(a, now)["stalled"]
                    if reset:
                        changes["_watchdog"] = reset_state(a, now)
                    self._save_job_update_locked(a, changes)
                    if was_stalled:
                        updated = self._snapshot(a)
                    result_msg = dict(msg)
                    result_msg["job_id"] = job_id
                    break
            else:
                return None
        self._fire("message", {"job_id": job_id, "message": result_msg})
        if was_stalled:
            self._fire("update", updated)
        return result_msg

    def tick_watchdog(self, job_id, now, operator, plan, publish):
        """Advance one stage while serialized with edits to the Job."""
        message = None
        alert = None
        with self._lock:
            job = next((item for item in self._jobs if item["id"] == job_id), None)
            if job is None or not eligible(job, operator):
                return False
            state = job.get("_watchdog") or reset_state(job, job["updated_at"])
            snooze = state.get("snoozed_until")
            if snooze is not None and now < snooze:
                return False
            alert = state.get("pending") or plan(self._snapshot(job), state)
            if alert is None and snooze is None:
                return False
            updated = dict(state)
            updated.pop("snoozed_until", None)
            if alert is not None:
                if alert["stage"] == "worker":
                    message = self._watchdog_job_message_locked(job, alert, now)
                else:
                    # Commit the decision before touching the separately persisted channel log.
                    if not state.get("pending"):
                        self._save_job_update_locked(job, {"_watchdog": dict(state, pending=alert)})
                    publish(dict(alert, channel=job["channel"]))
                    updated.pop("pending", None)
                if alert["identity"]:
                    updated["wake"] = alert
                updated.update(stage=alert["stage"], sent_at=now)
            changes = {"_watchdog": updated}
            if message is not None:
                changes["messages"] = [*job["messages"], message]
            self._save_job_update_locked(job, changes)
            result = self._snapshot(job)
        if message is not None:
            self._fire("message", {"job_id": job_id, "message": dict(message, job_id=job_id)})
        self._fire("update", result)
        if alert is not None:
            action = "watchdog_exhausted" if alert["stage"] == "operator" else "watchdog_nudge"
            cycle_key = alert["uid"].rsplit("-", 1)[0]
            self._record_event(f"{cycle_key}:{action}", category="jobs", action=action,
                               actor="watchdog", job_id=job_id)
        return alert is not None

    def deliver_watchdog_wake(self, job_id, operator, wake):
        with self._lock:
            job = next((item for item in self._jobs if item["id"] == job_id), None)
            if job is None or not eligible(job, operator):
                return
            state = job.get("_watchdog") or {}
            alert = state.get("wake")
            if alert is None:
                return
            wake(dict(alert, channel=job["channel"]))
            updated = dict(state)
            del updated["wake"]
            self._save_job_update_locked(job, {"_watchdog": updated})

    def pending_watchdog_wake_uids(self):
        with self._lock:
            return {
                wake["uid"] for job in self._jobs
                if (wake := (job.get("_watchdog") or {}).get("wake"))
            } | {wake["uid"] for job in self._jobs for wake in job.get(_WAIT_WAKES, ())} | {
                offer["assignment_id"] for job in self._jobs if (offer := job.get("_quota_offer"))
            }

    def watchdog_action(self, job_id, now, operator, action, minutes, reping):
        message = None
        with self._lock:
            job = next((item for item in self._jobs if item["id"] == job_id), None)
            if job is None:
                return None
            if not eligible(job, operator):
                raise WatchdogConflict("Watchdog actions require an Active Job that is not waiting on the operator.")
            state = job.get("_watchdog") or reset_state(job, job["updated_at"])
            if action == "snooze":
                snoozed_until = now + 60 * minutes
                key = f"watchdog:{job['uid']}:{state.get('cycle', 'legacy')}:snooze:{snoozed_until}"
                self._save_job_update_locked(job, {"_watchdog": dict(state, snoozed_until=snoozed_until)})
            else:
                alert = reping(self._snapshot(job))
                key = alert["uid"]
                message = self._watchdog_job_message_locked(job, alert, now)
                changes = {"_watchdog": dict(state, wake=alert), "messages": [*job["messages"], message]}
                self._save_job_update_locked(job, changes)
            result = self._snapshot(job)
        if message is not None:
            self._fire("message", {"job_id": job_id, "message": dict(message, job_id=job_id)})
        self._fire("update", result)
        self._record_event(key, category="jobs", action=f"watchdog_{action}", actor="operator", job_id=job_id)
        return result

    def _watchdog_job_message_locked(self, job, alert, now):
        message = self._new_message(len(job["messages"]), "system", alert["text"],
                                    uid=alert["uid"], timestamp=now)
        message.update(type="system", metadata=alert["metadata"])
        if alert["identity"]:
            message.update(recipient=alert["target"], recipient_identity=alert["identity"])
        return message

    def channel_activity(self) -> dict[str, float]:
        """Epoch timestamp of the newest real reply in each channel's job threads.

        Deleted replies and automated (system) notices don't count as activity."""
        latest: dict[str, float] = {}
        with self._lock:
            for job in self._jobs:
                channel = job.get("channel", "general")
                for m in job.get("messages", []):
                    ts = m.get("timestamp")
                    if m.get("deleted") or m.get("sender") == "system" or m.get("type") == "system":
                        continue
                    if isinstance(ts, (int, float)) and ts > latest.get(channel, 0):
                        latest[channel] = ts
        return latest

    def get_messages(self, job_id: int) -> list[dict] | None:
        """Get all messages for a job."""
        with self._lock:
            for a in self._jobs:
                if a["id"] == job_id:
                    return list(a["messages"])
            return None

    def _remove_unreferenced_uploads_locked(self, removed_messages):
        """Collect uploads after persisting deletion, with Jobs locked before chat."""
        self._remove_upload_paths_locked(dict.fromkeys(upload_references(removed_messages)))

    def _remove_upload_paths_locked(self, removed_paths, *, strict=False):
        if not removed_paths or self._message_store is None:
            return 0, not removed_paths

        try:
            root = self._message_store.upload_dir.resolve()
        except (OSError, RuntimeError, ValueError) as exc:
            log.warning("Could not resolve upload directory for Job attachment cleanup: %s", exc)
            return 0, False

        def resolve_upload(relative_path, *, reference=False):
            relative = Path(relative_path)
            if relative.anchor or ":" in relative_path:
                return None
            candidate = root / relative
            try:
                resolved = candidate.resolve()
                if resolved != root and resolved.is_relative_to(root):
                    return candidate, resolved
            except (OSError, RuntimeError, ValueError):
                if strict and reference:
                    raise
            return None

        candidates = {}
        for relative_path in removed_paths:
            upload = resolve_upload(relative_path)
            if upload is None:
                log.warning("Refused to delete unsafe Job attachment path %r", relative_path)
            else:
                candidate, resolved = upload
                candidates[candidate] = resolved
        if not candidates:
            return 0, True

        job_messages = (msg for job in self._jobs for msg in job.get("messages", ()))
        removed, complete = 0, True
        with self._message_store.locked_attachment_messages() as chat_messages:
            archived_jobs = archived_attachment_messages(self._path.parent / "archive", "jobs")
            archived_chat = self._message_store.archived_attachment_messages()
            try:
                messages = chain(job_messages, chat_messages, archived_jobs, archived_chat)
                referenced = {
                    upload[1] for path in set(upload_references(messages, strict=strict))
                    if (upload := resolve_upload(path, reference=True)) is not None
                }
            except ARCHIVE_READ_ERRORS as exc:
                log.warning("Retained Job uploads because references could not be checked (%s)", type(exc).__name__)
                return 0, False
            for candidate, resolved in candidates.items():
                if resolved not in referenced:
                    try:
                        if strict:
                            if candidate != resolved:
                                raise ValueError("Linked or noncanonical upload path")
                            regular_file(candidate)
                        candidate.unlink()
                        removed += 1
                    except FileNotFoundError:
                        pass
                    except (OSError, ValueError) as exc:
                        complete = False
                        log.warning("Could not delete Job attachment %s (%s)", candidate.name, type(exc).__name__)
        return removed, complete

    @staticmethod
    def _find_message(messages, message_id):
        for index, message in enumerate(messages):
            try:
                current_id = int(message.get("id", -1))
            except (TypeError, ValueError):
                continue
            if current_id == message_id:
                return index, message
        return None

    def set_message_pin(self, job_id: int, job_uid: str, msg_id: int, state: str | None) -> dict | None:
        """Set a Job message's desired pin state and notify after persistence."""
        if state not in (None, "todo", "done"):
            raise ValueError("invalid pin state")
        with self._lock:
            job = next((item for item in self._jobs if item["id"] == job_id), None)
            if job is None:
                return None
            if job["uid"] != job_uid:
                raise JobPinConflict("Job identity has changed")
            messages = job["messages"]
            hit = self._find_message(messages, msg_id)
            if hit is None:
                return None
            index, message = hit
            if message.get("deleted"):
                return None
            if job["lifecycle"]["core_id"] == CLOSED:
                raise JobPinConflict("Job is closed")
            payload = {"job_id": job_id, "job_uid": job_uid, "message_id": msg_id, "state": state}
            if message.get("pin_state") == state:
                return payload

            updated_message = dict(message)
            if state is None:
                updated_message.pop("pin_state", None)
            else:
                updated_message["pin_state"] = state
            updated_messages = list(messages)
            updated_messages[index] = updated_message
            self._save_job_update_locked(job, {"messages": updated_messages})
        self._fire("message_pin", payload)
        return payload

    def delete_message(self, job_id: int, msg_id: int) -> dict | None:
        """Soft-delete a message from a job conversation by message id."""
        with self._lock:
            for a in self._jobs:
                if a["id"] != job_id:
                    continue
                msgs = a.get("messages", [])
                hit = self._find_message(msgs, msg_id)
                if hit is None:
                    return None
                index, msg = hit
                if msg.get("deleted"):
                    return {"job_id": job_id, "message_id": msg_id}
                now = time.time()
                updated_messages = list(msgs)
                updated_messages[index] = {**msg, "deleted": True, "text": "", "attachments": [], "updated_at": now}
                updated_messages[index].pop("pin_state", None)
                updated_messages[index].pop("reply_to", None)
                self._save_job_update_locked(a, {"messages": updated_messages, "updated_at": now})
                self._remove_unreferenced_uploads_locked([msg])
                payload = {"job_id": job_id, "message_id": msg_id}
                break
            else:
                return None
        self._fire("message_delete", payload)
        return payload

    def delete(self, job_id: int) -> dict | None:
        """Permanently delete a job."""
        with self._lock:
            for i, a in enumerate(self._jobs):
                if a["id"] == job_id:
                    if a["lifecycle"]["core_id"] != CLOSED:
                        return None
                    self._reconcile_decision_cards_locked(a)
                    if job_id in self._pending_decision_closures:
                        raise DecisionReconciliationPending("Linked decision cards have not been saved. Retry deletion later.")
                    # Save the allocation floor before removing its evidence from jobs.json.
                    atomic_write_text(self._id_path, str(self._next_id))
                    removed = self._jobs.pop(i)
                    try:
                        related, messages = self._resolve_waits_locked(
                            "job", lambda wait: wait["target_uid"] == removed["uid"], "deleted", time.time(),
                        )
                        self._save_job_updates_locked(related)
                    except OSError:
                        self._jobs.insert(i, removed)
                        raise
                    self._remove_unreferenced_uploads_locked(removed.get("messages", ()))
                    result = self._snapshot(removed)
                    wait_events = self._wait_events_locked(related, messages, "deleted")
                    break
            else:
                return None
        self._fire("delete", result)
        self._fire_wait_events(wait_events)
        return result

    def reorder(self, status: str, ordered_ids: list[int]) -> list[dict]:
        """Reorder jobs within a status group by explicit id order (top to bottom)."""
        core = core_status(status)
        if core is None:
            return []
        status = LEGACY_STATUS[core]
        with self._lock:
            self._ensure_sort_orders_locked()
            group = [
                a for a in self._jobs
                if a.get("status") == status
            ]
            if not group:
                return []

            by_id = {int(a["id"]): a for a in group}
            ordered: list[int] = []
            seen = set()
            for raw in ordered_ids:
                try:
                    aid = int(raw)
                except (TypeError, ValueError):
                    continue
                if aid in by_id and aid not in seen:
                    ordered.append(aid)
                    seen.add(aid)

            if not ordered:
                return []

            existing_sorted = sorted(
                group,
                key=lambda x: (int(x.get("sort_order", 0) or 0), float(x.get("updated_at", 0) or 0)),
                reverse=True,
            )
            for a in existing_sorted:
                aid = int(a["id"])
                if aid not in seen:
                    ordered.append(aid)

            changed: list[dict] = []
            n = len(ordered)
            for idx, aid in enumerate(ordered):
                item = by_id.get(aid)
                if not item:
                    continue
                new_order = n - idx
                old_order = int(item.get("sort_order", 0) or 0)
                if old_order != new_order:
                    item["sort_order"] = new_order
                    changed.append(self._snapshot(item))

            if changed:
                self._save()

        for item in changed:
            self._fire("update", item)
        return changed
