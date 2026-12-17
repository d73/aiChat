import logging
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from hashlib import sha256

from aichat.common.loop_guard_state import JobResetHistory
from aichat.jobs.job_lifecycle import (
    ACTIVE,
    CLOSED,
    TODO,
)

from .contracts import JobStorage

log = logging.getLogger("aichat.jobs.jobs")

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


class GuardHistory(JobStorage):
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
