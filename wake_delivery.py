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

from atomic_io import atomic_write_text
from loop_guard_state import GuardScope, WakeDecision, WakeResult

log = logging.getLogger(__name__)
_IDENTITY = re.compile(r"[0-9a-f]{32}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_VERSION = 1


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
    'unavailable' if authority cannot be established. Lock order is delivery,
    source store, guard, then spool. No policy callback runs inside this service.
    """

    def __init__(self, directory, source_lease, spool):
        self._directory = Path(directory)
        self._source_lease = source_lease
        self._spool = spool
        self._lock = Lock()
        self._suspended = set()

    def _path(self, scope):
        return self._directory / (_digest((scope.kind, scope.id)) + ".json")

    def _empty(self, scope):
        return {"version": _VERSION, "scope": asdict(scope), "events": {}, "cutoffs": {}}

    def _read(self, path, scope=None):
        backup = path.with_suffix(".corrupt")
        if path in self._suspended:
            return None
        try:
            if backup.exists():
                self._suspended.add(path)
                return None
            try:
                raw = path.read_text(encoding="utf-8")
            except FileNotFoundError:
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
            self._suspended.add(path)
            log.warning("Unreadable wake delivery ledger %s; replay suspended", path.name)
            try:
                if not backup.exists():
                    path.replace(backup)
            except OSError:
                log.warning("Could not quarantine wake delivery ledger %s", path.name)
            return None

    @staticmethod
    def _validate(data, scope):
        events, cutoffs = data["events"], data["cutoffs"]
        if not isinstance(events, dict) or not isinstance(cutoffs, dict) or events.keys() & cutoffs.keys():
            raise ValueError("Invalid delivery events or cutoff")
        for key, event in events.items():
            source = WakeSource(scope, **event["source"])
            if key != source.key or not isinstance(event["recipients"], dict) or not event["recipients"]:
                raise ValueError("Invalid delivery event")
            for identity, state in event["recipients"].items():
                WakeRecipient(identity, state["prompt"], state["track_mention"])
                if type(state["accepted"]) is not bool:
                    raise ValueError("Invalid receipt state")
        for key, identities in cutoffs.items():
            if (not _DIGEST.fullmatch(key) or not isinstance(identities, list)
                    or any(not isinstance(identity, str) or not _IDENTITY.fullmatch(identity)
                           for identity in identities) or len(set(identities)) != len(identities)):
                raise ValueError("Invalid replay cutoff")

    def _save(self, path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(path, _encode({"data": data, "sha256": _digest(data)}) + "\n")

    def deliver(self, source, recipients, guard):
        """Admit once, persist intents, and publish to each original recipient."""
        path = self._path(source.scope)
        key = source.key
        with self._lock:
            data = self._read(path, source.scope)
            if data is None:
                return DeliveryResult("suspended")
            if key in data["cutoffs"]:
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
                    if decision.result is not WakeResult.ALLOW:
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
            for path in files:
                if path.suffix != ".json" or not _DIGEST.fullmatch(path.stem):
                    continue
                try:
                    self._maintain_scope(path)
                except OSError:
                    log.warning("Wake delivery maintenance could not finish %s; will retry", path.name)

    def _maintain_scope(self, path):
        data = self._read(path)
        if data is None:
            return
        scope = GuardScope(**data["scope"])
        for key, event in list(data["events"].items()):
            source = WakeSource(scope, **event["source"])
            with self._source_lease(source) as (status, channel):
                if status == "retired":
                    data["cutoffs"][key] = list(event["recipients"])
                    del data["events"][key]
                    self._save(path, data)
                elif status == "live":
                    self._publish(path, data, source, channel, event["recipients"])
        for key, identities in data["cutoffs"].items():
            if identities:
                for identity in identities:
                    self._spool.reclaim_guarded_wake(identity, self._receipt(key, identity))
                identities.clear()
                self._save(path, data)
