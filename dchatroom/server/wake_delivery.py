"""Durable admission and publication for already-resolved ordinary wakes.

Routing supplies the stable scope and recipient IDs. The source owner holds
its read lease through admission and enqueue. Delivery owns the outbox and
its replay cutoffs. It stores source IDs and wake options, including any
explicit wrapper prompt.
"""

import json
import logging
import re
from dataclasses import asdict, dataclass
from hashlib import sha256
from pathlib import Path
from threading import Lock

from dchatroom.common.atomic_io import atomic_write_text
from dchatroom.common.loop_guard_state import GuardScope, WakeDecision, WakeResult

log = logging.getLogger(__name__)
_IDENTITY = re.compile(r"[0-9a-f]{32}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_VERSION = 2


def _encode(value):
    return json.dumps(value, separators=(",", ":"), sort_keys=True)


def _digest(value):
    return sha256(_encode(value).encode("ascii")).hexdigest()


def _identifier(value):
    return isinstance(value, str) and bool(value.strip()) and len(value.encode("utf-8")) <= 256


@dataclass(frozen=True)
class WakeSource:
    scope: GuardScope
    uid: str
    message_id: int
    job_id: int | None = None
    generation: str | None = None

    def __post_init__(self):
        if not isinstance(self.scope, GuardScope) or not _identifier(self.uid):
            raise ValueError("Invalid wake source")
        if type(self.message_id) is not int or not 0 <= self.message_id < 2**63:
            raise ValueError("Invalid wake source message ID")
        if self.scope.kind == "job":
            if type(self.job_id) is not int or not 0 < self.job_id < 2**63:
                raise ValueError("Invalid wake source Job ID")
            if self.generation is not None and not _identifier(self.generation):
                raise ValueError("Invalid wake source generation")
        elif self.job_id is not None or self.generation is not None:
            raise ValueError("Channel wakes cannot carry Job context")

    @property
    def key(self):
        return _digest((self.scope.kind, self.scope.id, self.uid, self.generation))


@dataclass(frozen=True)
class WakeRecipient:
    identity_id: str
    prompt: str = ""
    track_mention: bool = False

    def __post_init__(self):
        if not isinstance(self.identity_id, str) or not _IDENTITY.fullmatch(self.identity_id):
            raise ValueError("Wake recipient must be a resolved registration")
        if not isinstance(self.prompt, str) or type(self.track_mention) is not bool:
            raise ValueError("Invalid wake recipient options")


@dataclass(frozen=True)
class DeliveryResult:
    status: str
    pending: int = 0
    decision: WakeDecision | None = None


class WakeDelivery:
    """Single server owner. The source lease yields (status, current channel).

    A source is 'live', 'retired' upon a committed replay boundary, or
    'unavailable' if authority cannot be established. Scope leases yield status,
    a proven retired-prefix limit, and the scope's allocation high-water mark.
    Lock order is delivery, source store, guard, then spool.
    """

    def __init__(self, directory, source_lease, spool, *, scope_lease, known_scopes):
        self._directory = Path(directory)
        self._source_lease = source_lease
        self._scope_lease = scope_lease
        self._known_scopes = known_scopes
        self._spool = spool
        self._lock = Lock()
        self._reported_deferred = set()
        self._reported_capacity = False

    def _path(self, scope):
        return self._directory / (_digest((scope.kind, scope.id)) + ".json")

    @staticmethod
    def _empty(scope, cutoff=-1):
        return {"version": _VERSION, "scope": asdict(scope), "events": {}, "cutoff": cutoff}

    def _read(self, path, scope=None, *, incoming=None):
        backup = path.with_suffix(".corrupt")
        data = None
        try:
            try:
                raw = path.read_text(encoding="utf-8")
            except FileNotFoundError:
                if backup.exists():
                    return self._recover(path, scope, None, incoming=incoming)
                return self._empty(scope) if scope is not None else None
            wrapper = json.loads(raw)
            data = wrapper["data"]
            if wrapper["sha256"] != _digest(data):
                raise ValueError("Delivery checksum mismatch")
            actual = GuardScope(**data["scope"])
            if (type(data["version"]) is not int or data["version"] != _VERSION
                    or self._path(actual) != path or (scope is not None and scope != actual)):
                raise ValueError("Invalid delivery scope or version")
            self._validate(data, actual)
            return data
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
            try:
                if not backup.exists():
                    path.replace(backup)
                    log.warning("Quarantined unreadable wake delivery ledger %s", path.name)
            except OSError:
                self._report_deferred(path)
                return None
            return self._recover(path, scope, self._pending_count(data), incoming=incoming)

    @staticmethod
    def _pending_count(data):
        try:
            return sum(any(state["accepted"] is False for state in event["recipients"].values())
                       for event in data["events"].values())
        except (AttributeError, KeyError, TypeError):
            return None

    def _report_deferred(self, path):
        if path not in self._reported_deferred:
            self._reported_deferred.add(path)
            log.warning("Wake delivery recovery deferred for %s; no safe replay boundary", path.name)

    def _recover(self, path, scope, pending_count, *, incoming):
        if scope is not None:
            try:
                incoming_id = None
                if incoming is not None:
                    with self._source_lease(incoming) as (source_status, _):
                        if source_status == "live":
                            incoming_id = incoming.message_id
                with self._scope_lease(scope) as (status, _, high_water):
                    if status == "live" and type(high_water) is int and -1 <= high_water < 2**63:
                        # Live delivery already allocated its source. Keep that
                        # message eligible while excluding its older receipts.
                        cutoff = min(high_water, incoming_id - 1) if incoming_id is not None else high_water
                        data = self._empty(scope, cutoff)
                        self._save(path, data)
                        self._reported_deferred.discard(path)
                        log.warning("Rebuilt wake delivery ledger %s at source boundary %d; discarded pending events: %s",
                                    path.name, cutoff, pending_count if pending_count is not None else "unknown")
                        return data
            except OSError:
                pass
        self._report_deferred(path)
        return None

    @staticmethod
    def _validate(data, scope):
        events, cutoff = data["events"], data["cutoff"]
        if not isinstance(events, dict) or type(cutoff) is not int or not -1 <= cutoff < 2**63:
            raise ValueError("Invalid delivery events or cutoff")
        for key, event in events.items():
            source = WakeSource(scope, **event["source"])
            if key != source.key or not isinstance(event["recipients"], dict) or not event["recipients"]:
                raise ValueError("Invalid delivery event")
            for identity, state in event["recipients"].items():
                WakeRecipient(identity, state["prompt"], state["track_mention"])
                if type(state["accepted"]) is not bool:
                    raise ValueError("Invalid receipt state")

    def _save(self, path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(path, _encode({"data": data, "sha256": _digest(data)}) + "\n")

    def deliver(self, source, recipients, guard):
        """Admit once, persist intents, and publish to each original recipient."""
        path = self._path(source.scope)
        key = source.key
        with self._lock:
            data = self._read(path, source.scope, incoming=source)
            if data is None:
                return DeliveryResult("deferred")
            if source.message_id <= data["cutoff"]:
                return DeliveryResult("retired")
            with self._source_lease(source) as (status, channel):
                if status != "live":
                    return DeliveryResult(status)
                decision = None
                if key not in data["events"]:
                    resolved = {recipient.identity_id: recipient for recipient in recipients}
                    if not resolved:
                        raise ValueError("A new wake requires a resolved fan-out")
                    if any(r.track_mention and (source.job_id is not None or r.prompt)
                           for r in resolved.values()):
                        raise ValueError("Only ordinary channel wakes can track mention recovery")
                    event = {"source": {"uid": source.uid, "message_id": source.message_id,
                                        "job_id": source.job_id, "generation": source.generation},
                             "recipients": {
                                 identity: {"prompt": r.prompt, "track_mention": r.track_mention,
                                            "accepted": False} for identity, r in resolved.items()}}

                    def persist_admission():
                        data["events"][key] = event
                        self._save(path, data)

                    decision = guard.record_wake(source.scope, key, source.message_id, recipient_count=len(resolved),
                                                 persist_admission=persist_admission)
                    if decision.result is WakeResult.CAPACITY:
                        persist_admission()
                        if not self._reported_capacity:
                            self._reported_capacity = True
                            log.warning("Loop guard at capacity; delivering durable wakes without charging")
                    elif decision.result is not WakeResult.ALLOW:
                        return DeliveryResult("denied", decision=decision)
                original = data["events"][key]
                if original["source"]["message_id"] != source.message_id:
                    return DeliveryResult("duplicate", decision=decision)
                pending = self._publish(path, data, source, channel, original["recipients"])
                return DeliveryResult("pending" if pending else "accepted", pending, decision)

    @staticmethod
    def _receipt(key, identity_id):
        return _digest((key, identity_id))

    def _publish(self, path, data, source, channel, recipients):
        pending = 0
        for identity_id, state in recipients.items():
            if state["accepted"]:
                continue
            mention_id = source.message_id if state["track_mention"] else None
            if self._spool.accept_guarded_wake(
                identity_id, self._receipt(source.key, identity_id), channel=channel, job_id=source.job_id,
                prompt=state["prompt"], mention_id=mention_id,
            ):
                state["accepted"] = True
                self._save(path, data)
            else:
                pending += 1
        return pending

    def maintain(self):
        """Recover admitted work and reclaim only after publishing a cutoff."""
        with self._lock:
            try:
                files = list(self._directory.iterdir())
            except FileNotFoundError:
                return
            except OSError:
                log.warning("Could not scan wake delivery ledgers; will retry")
                return
            paths = {path.with_suffix(".json") for path in files
                     if path.suffix in (".json", ".corrupt") and _DIGEST.fullmatch(path.stem)}
            if not paths:
                return
            scopes = {self._path(scope): scope for scope in self._known_scopes()}
            for path in paths:
                try:
                    self._maintain_scope(path, scopes.get(path))
                except OSError:
                    log.warning("Wake delivery maintenance could not finish %s; will retry", path.name)

    def _maintain_scope(self, path, known_scope):
        data = self._read(path, known_scope)
        if data is None:
            return
        scope = GuardScope(**data["scope"])
        events = data["events"]
        with self._scope_lease(scope) as (status, prefix, _):
            if status == "deferred":
                self._report_deferred(path)
                return
        self._reported_deferred.discard(path)

        cutoff = data["cutoff"]
        if status == "removed":
            cutoff = max((event["source"]["message_id"] for event in events.values()), default=cutoff)
        else:
            # The prefix survives a later append because source IDs are never
            # reused. Confirm each retiring receipt and stop on any uncertainty.
            ordered = sorted(events.values(), key=lambda event: event["source"]["message_id"])
            for event in ordered:
                source = WakeSource(scope, **event["source"])
                if source.message_id <= cutoff:
                    continue
                if source.message_id > prefix:
                    break
                with self._source_lease(source) as (source_status, _):
                    if source_status != "retired":
                        break
                cutoff = source.message_id
        if cutoff > data["cutoff"]:
            data["cutoff"] = cutoff
            self._save(path, data)

        reclaimed = False
        for key, event in list(events.items()):
            source = WakeSource(scope, **event["source"])
            if source.message_id <= data["cutoff"]:
                for identity in event["recipients"]:
                    self._spool.reclaim_guarded_wake(identity, self._receipt(key, identity))
                del events[key]
                reclaimed = True
                continue
            recipients = event["recipients"]
            if any(not state["accepted"] for state in recipients.values()):
                with self._source_lease(source) as (source_status, channel):
                    if source_status == "live":
                        self._publish(path, data, source, channel, recipients)

        if status == "removed":
            path.with_suffix(".corrupt").unlink(missing_ok=True)
            path.unlink(missing_ok=True)
        elif reclaimed:
            self._save(path, data)
