"""Persisted per-scope loop guard state for trusted server events.

The routing and lifecycle owners resolve live scope IDs, authorize resets and
exclude scripted wakes before calling this store. The routing owner must use
durable upstream receipts to reject replays outside the local receipt window.
"""

from collections import deque
from dataclasses import asdict, dataclass, field, replace
from enum import Enum
from hashlib import sha256
import json
import logging
from pathlib import Path
import re
from threading import Lock
import time

from dchatroom.common.atomic_io import atomic_write_text


_MAX_HOP_LIMIT = 50  # Room Settings caps max_agent_hops at 50.
_REVIEW_LIMIT = 3
_RECEIPT_LIMIT = 256
_SCOPE_LIMIT = 512
_FILE_LIMIT = 12 * 1024 * 1024
_FLUSH_INTERVAL = 1.0
_SCOPE_SIGNAL = "hop_limit"
_BURST_SIGNAL = "global_burst"
_DIGEST = re.compile(r"[0-9a-f]{64}")
log = logging.getLogger(__name__)


def _checked_id(value, max_bytes):
    if not isinstance(value, str) or not value or len(value.encode("utf-8")) > max_bytes:
        raise ValueError("Invalid guard identifier")
    return value


def _receipt(value, *, kind=None):
    data = _checked_id(value, 256).encode("utf-8")
    if kind is not None:
        data = kind.encode("ascii") + b":" + data
    return sha256(data).hexdigest()


def _checked_hop_limit(value):
    if type(value) is not int or not 1 <= value <= _MAX_HOP_LIMIT:
        raise ValueError(f"Hop limit must be an integer from 1 to {_MAX_HOP_LIMIT}")
    return value


def _message_id(value):
    if type(value) is not int or not 0 <= value < 2**63:
        raise ValueError("Invalid message ID")
    return value


def _digests(values, limit):
    if not isinstance(values, (list, tuple)) or len(values) > limit:
        raise ValueError("Invalid guard receipt list")
    if any(not isinstance(value, str) or not _DIGEST.fullmatch(value) for value in values):
        raise ValueError("Invalid guard receipt")
    if len(set(values)) != len(values):
        raise ValueError("Duplicate persisted guard receipt")
    return tuple(values)


@dataclass(frozen=True)
class GuardScope:
    """A stable channel ID or a Job UID, in separate namespaces."""

    kind: str
    id: str

    def __post_init__(self):
        if self.kind not in ("job", "channel"):
            raise ValueError("Invalid guard scope kind")
        _checked_id(self.id, 128)


@dataclass(frozen=True)
class JobResetHistory:
    """Lifetime milestones that the Job owner carries across close and reopen."""

    activated: bool = False
    closed: bool = False
    reviews: tuple[str, ...] = ()

    def __post_init__(self):
        if type(self.activated) is not bool or type(self.closed) is not bool:
            raise ValueError("Invalid Job milestones")
        object.__setattr__(self, "reviews", _digests(self.reviews, _REVIEW_LIMIT))


def _merge_history(current, saved):
    reviews = tuple(dict.fromkeys((*saved.reviews, *current.reviews)))[:_REVIEW_LIMIT]
    return JobResetHistory(current.activated or saved.activated, current.closed or saved.closed, reviews)


class WakeResult(Enum):
    ALLOW = "allow"
    DUPLICATE = "duplicate"
    PAUSED = "paused"
    TRIPPED = "tripped"
    BURST_BLOCKED = "burst_blocked"
    CAPACITY = "capacity"


@dataclass(frozen=True)
class BurstLimit:
    """Maximum resolved recipients admitted during one rolling window."""

    count: int
    window_seconds: float

    def __post_init__(self):
        if type(self.count) is not int or not 1 <= self.count <= 10_000:
            raise ValueError("Invalid global burst size")
        if type(self.window_seconds) not in (float, int) or not 0 < self.window_seconds <= 86_400:
            raise ValueError("Invalid global burst window")


@dataclass(frozen=True)
class GuardSnapshot:
    paused: bool = False
    message_ids: tuple[int, ...] = ()
    trip_id: str | None = None
    signals: tuple[str, ...] = ()

    @property
    def hop_count(self):
        return len(self.message_ids)


@dataclass(frozen=True)
class WakeDecision:
    result: WakeResult
    snapshot: GuardSnapshot
    signals: tuple[str, ...] = ()


@dataclass
class _ScopeState:
    snapshot: GuardSnapshot = field(default_factory=GuardSnapshot)
    receipts: list[str] = field(default_factory=list)
    history: JobResetHistory = field(default_factory=JobResetHistory)
    reopen_receipt: str | None = None

    def remember(self, receipt):
        self.receipts.append(receipt)
        if len(self.receipts) > _RECEIPT_LIMIT:
            self.receipts.pop(0)


class LoopGuardStore:
    """Single server owner of a bounded atomically replaced JSON state file."""

    def __init__(self, path, *, hop_limit: int, burst_limit: BurstLimit | None = None, clock=time.monotonic):
        self._path = Path(path)
        self._clock = clock
        self._lock = Lock()
        self._flush_at = None
        self._quarantine_pending = False
        self._hop_limit = _checked_hop_limit(hop_limit)
        self._burst_limit = burst_limit
        # The short burst window is process-local. Scope pauses are durable.
        self._burst_wakes: deque[tuple[float, int]] = deque()
        self._burst_recipient_count = 0
        self._states = self._load()

    def _load(self):
        try:
            with self._path.open("rb") as source:
                data = source.read(_FILE_LIMIT + 1)
            if len(data) > _FILE_LIMIT:
                raise ValueError("State file exceeds size limit")
            payload = json.loads(data)
            if not isinstance(payload, dict) or type(payload.get("version")) is not int or payload["version"] != 1:
                raise ValueError("Unknown loop guard state version")
            rows = payload["scopes"]
            if not isinstance(rows, list) or len(rows) > _SCOPE_LIMIT:
                raise ValueError("Invalid scope list")
            states = {}
            for row in rows:
                scope = GuardScope(row["kind"], row["id"])
                if scope in states:
                    raise ValueError("Duplicate persisted guard scope")
                ids, paused = row["message_ids"], row["paused"]
                if not isinstance(ids, list) or len(ids) > _MAX_HOP_LIMIT or type(paused) is not bool:
                    raise ValueError("Invalid guard counter")
                trip_id, signals = row["trip_id"], row["signals"]
                if paused:
                    _digests([trip_id], 1)
                    if signals not in ([_SCOPE_SIGNAL], [_SCOPE_SIGNAL, _BURST_SIGNAL]):
                        raise ValueError("Invalid guard trip signals")
                elif trip_id is not None or signals != []:
                    raise ValueError("Trip metadata requires a paused guard")
                snapshot = GuardSnapshot(paused, tuple(map(_message_id, ids)), trip_id, tuple(signals))
                receipts = list(_digests(row["receipts"], _RECEIPT_LIMIT))
                history = JobResetHistory(**row["history"]) if scope.kind == "job" else JobResetHistory()
                reopen_receipt = row.get("reopen_receipt")
                if reopen_receipt is not None:
                    if not history.closed:
                        raise ValueError("Reopen receipt requires closed Job history")
                    _digests([reopen_receipt], 1)
                states[scope] = _ScopeState(snapshot, receipts, history, reopen_receipt)
            return states
        except FileNotFoundError:
            return {}
        except OSError:
            log.exception("Could not read loop guard state at %s; starting fresh", self._path)
            return {}
        except (ValueError, TypeError, KeyError, RecursionError):
            log.exception("Corrupt loop guard state at %s; starting fresh", self._path)
            self._quarantine_pending = True
            self._quarantine_corrupt()
            return {}

    def _quarantine_corrupt(self):
        # Preserve one sibling copy, replacing any prior corrupt fixture.
        backup = self._path.with_name(self._path.name + ".corrupt")
        try:
            self._path.replace(backup)
        except FileNotFoundError:
            pass
        except OSError:
            log.exception("Could not quarantine loop guard state at %s", self._path)
            return False
        self._quarantine_pending = False
        return True

    def _save_locked(self):
        if self._quarantine_pending and not self._quarantine_corrupt():
            self._flush_at = self._clock() + _FLUSH_INTERVAL
            return False
        rows = []
        for scope, state in self._states.items():
            row = {**asdict(scope), **asdict(state.snapshot), "receipts": state.receipts}
            if scope.kind == "job":
                row["history"] = asdict(state.history)
                row["reopen_receipt"] = state.reopen_receipt
            rows.append(row)
        try:
            atomic_write_text(self._path, json.dumps({"version": 1, "scopes": rows}, separators=(",", ":")) + "\n")
        except OSError:
            log.exception("Could not save loop guard state at %s; retaining state in memory", self._path)
            self._flush_at = self._clock() + _FLUSH_INTERVAL
            return False
        self._flush_at = None
        return True

    def _flush_locked(self, force):
        if self._flush_at is None or (not force and self._clock() < self._flush_at):
            return True
        return self._save_locked()

    def flush(self, *, force=False):
        """Persist pending counters when due. The server calls this periodically and at shutdown."""
        with self._lock:
            return self._flush_locked(force)

    def _buffer_locked(self):
        if self._flush_at is None:
            self._flush_at = self._clock() + _FLUSH_INTERVAL
        else:
            self._flush_locked(force=False)

    def _touch_locked(self, scope):
        # Dict order represents least-recently-updated first and survives saves.
        self._states[scope] = self._states.pop(scope)

    def _create_locked(self, scope, *, history=JobResetHistory(), persist_admission=None):
        oldest = None
        if len(self._states) >= _SCOPE_LIMIT:
            unused_history = JobResetHistory()
            evictable = (
                key for key, state in self._states.items()
                if not state.snapshot.paused and state.history == unused_history
            )
            # Prefer the fewest hops, then the oldest scope. A Job with consumed
            # lifetime milestones cannot be evicted safely before lifecycle handoff.
            oldest = min(evictable, key=lambda key: self._states[key].snapshot.hop_count, default=None)
            if oldest is None:
                if persist_admission is None:
                    log.warning("Loop guard at capacity; no safely evictable scope for %s %s", scope.kind, scope.id)
                return None
        if persist_admission is not None:
            persist_admission()
        if oldest is not None:
            del self._states[oldest]
            log.warning("Evicted idle loop guard scope %s %s at capacity", oldest.kind, oldest.id)
        state = _ScopeState(history=history)
        self._states[scope] = state
        return state

    def _get_or_create_locked(self, scope):
        state = self._states.get(scope)
        return state if state is not None else self._create_locked(scope)

    def set_hop_limit(self, hop_limit: int) -> None:
        """Apply the saved Settings limit to future wakes, preserving existing pauses."""
        limit = _checked_hop_limit(hop_limit)
        with self._lock:
            self._hop_limit = limit

    def snapshot(self, scope: GuardScope) -> GuardSnapshot:
        with self._lock:
            state = self._states.get(scope)
            return self._snapshot(state)

    @staticmethod
    def _snapshot(state):
        return state.snapshot if state is not None else GuardSnapshot()

    def _burst_would_exceed_locked(self, now, recipient_count):
        if self._burst_limit is None:
            return False
        cutoff = now - self._burst_limit.window_seconds
        while self._burst_wakes and self._burst_wakes[0][0] <= cutoff:
            _, expired_count = self._burst_wakes.popleft()
            self._burst_recipient_count -= expired_count
        return self._burst_recipient_count + recipient_count > self._burst_limit.count

    def record_wake(
        self, scope: GuardScope, event_id: str, message_id: int, *, recipient_count: int = 1,
        persist_admission=None,
    ) -> WakeDecision:
        """Commit an optional delivery intent before charging the resolved group."""
        if type(recipient_count) is not int or recipient_count < 1:
            raise ValueError("Resolved recipient count must be a positive integer")
        receipt = _receipt(event_id, kind="wake")
        message_id = _message_id(message_id)
        with self._lock:
            state = self._states.get(scope)
            if state is not None:
                if receipt in state.receipts:
                    return WakeDecision(WakeResult.DUPLICATE, state.snapshot)
                if state.snapshot.paused:
                    return WakeDecision(WakeResult.PAUSED, state.snapshot)

            now = self._clock()
            burst_blocked = self._burst_would_exceed_locked(now, recipient_count)
            if state is not None and state.snapshot.hop_count >= self._hop_limit:
                # The decision carries the immutable metadata even if a reset races with reporting.
                signals = (_SCOPE_SIGNAL, _BURST_SIGNAL) if burst_blocked else (_SCOPE_SIGNAL,)
                key = json.dumps([scope.kind, scope.id, _receipt(event_id)]).encode()
                state.snapshot = replace(state.snapshot, paused=True, trip_id=sha256(key).hexdigest(), signals=signals)
                self._touch_locked(scope)
                self._save_locked()
                return WakeDecision(WakeResult.TRIPPED, state.snapshot, signals)
            if burst_blocked:
                return WakeDecision(WakeResult.BURST_BLOCKED, self._snapshot(state), (_BURST_SIGNAL,))

            if state is None:
                state = self._create_locked(scope, persist_admission=persist_admission)
                if state is None:
                    return WakeDecision(WakeResult.CAPACITY, GuardSnapshot())
            elif persist_admission is not None:
                persist_admission()
            if self._burst_limit is not None:
                self._burst_wakes.append((now, recipient_count))
                self._burst_recipient_count += recipient_count
            state.remember(receipt)
            state.snapshot = GuardSnapshot(message_ids=(*state.snapshot.message_ids, message_id))
            self._touch_locked(scope)
            self._buffer_locked()
            return WakeDecision(WakeResult.ALLOW, state.snapshot)

    def reset_from_human(self, scope: GuardScope, event_id: str, *, paused_only=False) -> bool:
        """Reset only the resolved scope after authorization. Resume uses paused_only."""
        receipt = _receipt(event_id, kind="human")
        with self._lock:
            state = self._states.get(scope)
            if paused_only and (state is None or not state.snapshot.paused):
                return False
            if state is None:
                state = self._create_locked(scope)
            if state is None or receipt in state.receipts:
                return False
            state.remember(receipt)
            state.snapshot = GuardSnapshot()
            self._touch_locked(scope)
            self._save_locked()
            return True

    @staticmethod
    def _require_job(scope):
        if scope.kind != "job":
            raise ValueError("Job milestone requires a Job scope")

    def reset_for_activation(self, scope: GuardScope) -> bool:
        """Consume the first verified To Do to Active milestone."""
        self._require_job(scope)
        with self._lock:
            state = self._get_or_create_locked(scope)
            if state is None or state.snapshot.paused or state.history.activated:
                return False
            state.history = replace(state.history, activated=True)
            state.snapshot = GuardSnapshot()
            self._touch_locked(scope)
            self._save_locked()
            return True

    def reset_for_review(self, scope: GuardScope, review_cycle_id: str) -> bool:
        """Consume one of three resets for a distinct verified review cycle."""
        self._require_job(scope)
        receipt = _receipt(review_cycle_id)
        with self._lock:
            state = self._get_or_create_locked(scope)
            if state is None or state.snapshot.paused:
                return False
            reviews = state.history.reviews
            if len(reviews) == _REVIEW_LIMIT or receipt in reviews:
                return False
            state.history = replace(state.history, reviews=(*reviews, receipt))
            state.snapshot = GuardSnapshot()
            self._touch_locked(scope)
            self._save_locked()
            return True

    def job_history_for_close(self, scope: GuardScope, *, existing=JobResetHistory()) -> JobResetHistory:
        """Return history for the Job owner to persist before removing live state."""
        self._require_job(scope)
        with self._lock:
            state = self._states.get(scope)
            history = _merge_history(state.history, existing) if state is not None else existing
            return replace(history, closed=True)

    def close_job(self, scope: GuardScope, saved_history: JobResetHistory) -> bool:
        """Remove the live record after the Job owner has saved its lifetime history."""
        self._require_job(scope)
        if not isinstance(saved_history, JobResetHistory) or not saved_history.closed:
            raise ValueError("Persist the closed Job reset history before cleanup")
        with self._lock:
            state = self._states.get(scope)
            if state is None:
                return False
            if _merge_history(state.history, saved_history) != saved_history:
                raise ValueError("Job reset history changed before cleanup")
            del self._states[scope]
            self._save_locked()
            return True

    def restore_job_history(self, scope: GuardScope, history: JobResetHistory, reopen_event_id: str) -> bool:
        """Start a fresh counter for the current recorded reopen event.

        The caller validates the lifecycle event. Replaying that event after
        a restart retains the current counter.
        """
        self._require_job(scope)
        if not isinstance(history, JobResetHistory) or not history.closed:
            raise ValueError("Reopened Job requires saved lifetime reset history")
        receipt = _receipt(reopen_event_id)
        with self._lock:
            state = self._states.get(scope)
            if state is None:
                state = self._create_locked(scope, history=history)
                if state is None:
                    return False
            else:
                history = _merge_history(state.history, history)
                if state.reopen_receipt == receipt:
                    if state.history != history:
                        state.history = history
                        self._save_locked()
                    return False
                state.history = history
                state.snapshot = GuardSnapshot()
            state.reopen_receipt = receipt
            self._touch_locked(scope)
            self._save_locked()
            return True

    def delete_channel(self, scope: GuardScope) -> bool:
        if scope.kind != "channel":
            raise ValueError("Channel cleanup requires a channel scope")
        with self._lock:
            if self._states.pop(scope, None) is None:
                return False
            self._save_locked()
            return True

    def prune_orphans(self, *, live_job_ids, live_channel_ids):
        """Drop inactive scopes using complete authoritative inventories at startup."""
        live = {GuardScope("job", key) for key in live_job_ids}
        live.update(GuardScope("channel", key) for key in live_channel_ids)
        with self._lock:
            orphans = self._states.keys() - live
            for scope in orphans:
                del self._states[scope]
            if orphans:
                self._save_locked()
            return len(orphans)
