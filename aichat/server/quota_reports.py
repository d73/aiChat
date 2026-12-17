"""Validation for aiChat quota-pause reports from a bound producer."""

import hashlib
import hmac
import json
import logging
import re
import secrets
import threading
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

from aichat.common.atomic_io import atomic_write_text, quota_wake_lock


log = logging.getLogger(__name__)


QUOTA_REPORT_PATH = "/api/quota-pause/v1/reports"
_QUOTA_RETIREMENTS = "quota-retired-registrations.json"
_QUOTA_RETIREMENT_INITIALIZED = "quota-retirements.initialized"
_RETRY_UTC = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]+)?(?:[Zz]|\+00:00)"
)
_REASONS = ("quota", "spend_limit", "both")


@dataclass(frozen=True)
class QuotaReport:
    agent: str
    session: str
    seq: int
    state: str
    reason: str | None
    retry_at: str | None

    @classmethod
    def parse(cls, body: object) -> "QuotaReport":
        if not isinstance(body, dict) or body.keys() - {"version", "agent", "session", "seq", "state", "reason", "retry_at"}:
            raise ValueError("report must be a v1 report object")
        if type(body.get("version")) is not int or body["version"] != 1:
            raise ValueError("unsupported report version")
        agent = body.get("agent")
        session = body.get("session")
        if not isinstance(agent, str) or not agent or not isinstance(session, str) or not session:
            raise ValueError("agent and session must be nonempty strings")
        seq = body.get("seq")
        if type(seq) is not int:
            raise ValueError("seq must be an integer")
        state = body.get("state")
        reason = body.get("reason")
        retry_at = body.get("retry_at")
        if state == "quota_paused":
            if reason not in _REASONS:
                raise ValueError("invalid pause reason")
            if retry_at is not None:
                if not isinstance(retry_at, str) or not _RETRY_UTC.fullmatch(retry_at):
                    raise ValueError("retry_at must be a UTC RFC 3339 timestamp")
                datetime.fromisoformat(retry_at.upper().replace("Z", "+00:00"))
        elif state != "recovered" or reason is not None or retry_at is not None:
            raise ValueError("invalid recovery report")
        return cls(agent, session, seq, state, reason, retry_at)



def read_quota_retirements(data_dir):
    """Read the reader-safe registry, or return None for a legacy room."""
    directory = Path(data_dir)
    try:
        (directory / _QUOTA_RETIREMENT_INITIALIZED).stat()
    except FileNotFoundError:
        return None
    records = json.loads((directory / _QUOTA_RETIREMENTS).read_text(encoding="utf-8"))
    if not isinstance(records, dict) or any(
        not identity or not isinstance(record, dict) or record.keys() != {"retired", "epoch"}
        or type(record["retired"]) is not bool or type(record["epoch"]) is not int
        for identity, record in records.items()
    ):
        raise ValueError("Invalid quota retirement state")
    return records


def _write_quota_retirements(directory, records):
    atomic_write_text(directory / _QUOTA_RETIREMENTS, json.dumps(records, separators=(",", ":")))


def _registry_fences(records, identities):
    return {
        **{identity: {**record, "retired": True} for identity, record in records.items()
           if identity not in identities},
        **{identity: {"retired": False, "epoch": epoch} for identity, epoch in identities.items()},
    }


def sync_quota_registry(data_dir, identities, *, persist=None):
    """Fence removed IDs before publishing registry state, then publish new IDs.

    Lock order is registry persistence/registry lock -> spool lock. The
    callback writes registry bytes only and never acquires the producer lock.
    Producer code reads the registration snapshot before taking the spool lock.
    """
    directory = Path(data_dir)
    directory.mkdir(parents=True, exist_ok=True)
    with quota_wake_lock(directory, blocking=True):
        try:
            records = read_quota_retirements(directory)
        except ValueError as exc:
            raise OSError("Quota retirement ledger is invalid") from exc
        if records is None:
            if persist is not None:
                persist()
            return
        updated = _registry_fences(records, identities)
        if persist is None:
            if updated != records:
                _write_quota_retirements(directory, updated)
            return

        # New registrations become readable only after the private registry save.
        fenced = {identity: updated[identity] if identity not in identities else record
                  for identity, record in records.items()}
        if fenced != records:
            _write_quota_retirements(directory, fenced)
        try:
            persist()
        except OSError:
            if fenced != records:
                try:
                    _write_quota_retirements(directory, records)
                except OSError:
                    log.warning("Quota fence rollback will retry from the durable registry")
            raise

        if updated != fenced:
            try:
                _write_quota_retirements(directory, updated)
            except OSError:
                log.warning("Quota fence publication will retry from the durable registry")


def initialize_quota_registry(data_dir, identities):
    """Create the ledger before the durable, ID-free activation marker."""
    directory = Path(data_dir)
    with quota_wake_lock(directory, blocking=True):
        if read_quota_retirements(directory) is None:
            _write_quota_retirements(directory, _registry_fences({}, identities))
            atomic_write_text(directory / _QUOTA_RETIREMENT_INITIALIZED, "1")


class QuotaProducers:
    """Room-local credential bindings and verified quota state.

    File provisioning requires isolated storage. Managed sessions use an
    authenticated local heartbeat and a memory-only lease instead. State
    reads used for handoff must be held through the Job store commit.
    """

    def __init__(self, data_dir, *, current_registration, isolated, clock,
                 generation_verified=lambda *_: False, initialize_registry=None):
        self._data_dir = Path(data_dir)
        self._wake_state_path = self._data_dir / "quota-wake-state.json"
        self._retirement_path = self._data_dir / _QUOTA_RETIREMENTS
        self._retirement_marker = self._data_dir / _QUOTA_RETIREMENT_INITIALIZED
        self._directory = Path(data_dir) / "private" / "quota-producers"
        self._path = self._directory.parent / "quota-bindings.json"
        self._current_registration = current_registration
        self._initialize_registry = initialize_registry
        self._isolated = isolated
        self._generation_verified = generation_verified
        self._clock = clock
        self.lock = threading.RLock()
        self._reconciled = set()
        self._leases = {}
        try:
            self._bindings = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            self._bindings = {}
        self._cleanup = self._bindings.pop("_cleanup", {})
        self.retry_cleanup()

    @staticmethod
    def _digest(token):
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def _save(self, bindings, *, cleanup=None):
        pending = self._cleanup if cleanup is None else cleanup
        snapshot = {**bindings, "_cleanup": pending} if pending else bindings
        atomic_write_text(self._path, json.dumps(snapshot, separators=(",", ":")))
        self._bindings = bindings
        self._cleanup = pending

    def _project_wake_state(self, identity, paused):
        with quota_wake_lock(self._wake_state_path.parent, blocking=True):
            try:
                current = json.loads(self._wake_state_path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                current = {}
            except (ValueError, UnicodeError) as exc:
                raise OSError("The quota wake state cannot be read") from exc
            if not isinstance(current, dict):
                raise OSError("The quota wake state is invalid")
            if paused is None:
                if identity not in current:
                    return
                del current[identity]
            else:
                if current.get(identity) is paused:
                    return
                current[identity] = paused
            atomic_write_text(self._wake_state_path, json.dumps(current, separators=(",", ":")))

    def _remove_secret(self, binding_id):
        if not isinstance(binding_id, str) or not re.fullmatch(r"[0-9a-f]{32}", binding_id):
            raise OSError("Invalid quota-producer file identifier")
        (self._directory / f"{binding_id}.env").unlink(missing_ok=True)

    def retry_cleanup(self):
        """Finish obsolete-file and wake cleanup without restoring any revoked digest."""
        with self.lock:
            try:
                self._remove_retired_bindings()
            except (OSError, ValueError):
                log.warning("Could not journal retired quota bindings; cleanup will retry")
            pending = dict(self._cleanup)
            for binding_id, identity in self._cleanup.items():
                current = self._bindings.get(identity)
                # A retired registration stays fenced. On replacement, project the
                # current generation's state, since it may have paused again.
                paused = None if current is None else "episode" in current
                try:
                    self._project_wake_state(identity, paused)
                    self._remove_secret(binding_id)
                except OSError:
                    log.warning("Quota producer cleanup is pending and will retry")
                else:
                    del pending[binding_id]
            if pending != self._cleanup:
                try:
                    self._save(self._bindings, cleanup=pending)
                except OSError:
                    # Both cleanup operations are safe to repeat after a restart.
                    log.warning("Could not record completed quota producer cleanup")
            try:
                self._prune_retired_fences()
            except (OSError, ValueError):
                log.warning("Could not prune completed quota retirement fences")

    def bind_managed(self, registration, proof):
        """Renew only this local wrapper's capability. No token reaches the wrapper."""
        identity = registration["identity_id"]
        name, epoch = registration["name"], registration["epoch"]
        if (registration["state"] != "active" or not isinstance(proof, dict)
                or proof.get("identity") != identity
                or not isinstance(proof.get("generation"), str)
                or not re.fullmatch("[0-9a-f]{32}", proof["generation"])
                or not isinstance(proof.get("digest"), str)
                or not re.fullmatch("[0-9a-f]{64}", proof["digest"])):
            return False
        session, digest = proof["generation"], proof["digest"]
        with self.lock:
            if not self._current_registration(name, identity, epoch):
                return False
            old = self._bindings.get(identity)
            now = self._clock()
            if old:
                if not old.get("managed") or old["epoch"] != epoch:
                    return False
                if old["session"] == session:
                    if old["digest"] != digest:
                        return False
                    if old["agent"] == name:
                        self._leases[identity] = now + 30
                        return True
                elif (self._leases.get(identity, 0) > now or session in old.get("retired", [])
                      or old["digest"] == digest):
                    return False
            if any(k != identity and v["digest"] == digest for k, v in self._bindings.items()):
                return False
            self._publish_registration(identity, epoch)
            if not self._current_registration(name, identity, epoch):
                return False
            self._path.parent.mkdir(parents=True, exist_ok=True)
            binding = dict(old or {})
            if old and old["session"] != session:
                # Retain an open hold through restart until fresh provider success.
                binding["retired"] = (old.get("retired", []) + [old["session"]])[-64:]
                self._reconciled.discard(identity)
            binding.update(managed=True, agent=name, epoch=epoch, digest=digest,
                           session=session, id=uuid.uuid4().hex)
            self._save({**self._bindings, identity: binding})
            self._leases[identity] = now + 30
            return True

    def provision(self, agent, identity, epoch, session):
        """Issue into protected storage after local operator verification."""
        with self.lock:
            if not self._storage_isolated():
                raise PermissionError("Quota producer storage isolation is required")
            if not self._current_registration(agent, identity, epoch):
                raise PermissionError("The producer registration is no longer current")
            if not self._generation_verified(agent, identity, session):
                raise PermissionError("The producer generation is not verified")
            self._publish_registration(identity, epoch)
            if not self._current_registration(agent, identity, epoch):
                raise PermissionError("The producer registration is no longer current")
            previous = self._bindings.get(identity)
            same_session = previous and (previous["epoch"], previous["session"]) == (epoch, session)
            binding_id = uuid.uuid4().hex
            token = secrets.token_hex(32)
            binding = {
                **(previous if previous and same_session else {}),
                "id": binding_id, "digest": self._digest(token), "agent": agent,
                "epoch": epoch, "session": session,
            }
            path = self._directory / f"{binding_id}.env"
            atomic_write_text(path, f"QUOTA_PRODUCER_TOKEN={token}\n")
            pending = dict(self._cleanup)
            if previous:
                pending[previous["id"]] = identity
            try:
                self._save({**self._bindings, identity: binding}, cleanup=pending)
            except OSError:
                try:
                    self._remove_secret(binding_id)
                except OSError:
                    log.warning("Could not remove an uncommitted quota-producer file")
                raise
            if not same_session:
                self._reconciled.discard(identity)
            self.retry_cleanup()
            return path

    def _remove_retired_bindings(self):
        if not self._bindings:
            return
        with quota_wake_lock(self._data_dir, blocking=True):
            records = read_quota_retirements(self._data_dir)
            if records is None:
                return
            retired = {identity for identity in self._bindings
                       if identity not in records or records[identity]["retired"]}
            if not retired:
                return
            pending = {**self._cleanup, **{self._bindings[identity]["id"]: identity for identity in retired}}
            remaining = {identity: binding for identity, binding in self._bindings.items() if identity not in retired}
            self._save(remaining, cleanup=pending)
            self._reconciled.difference_update(retired)
            for identity in retired:
                self._leases.pop(identity, None)

    def _publish_registration(self, identity, epoch):
        if self._initialize_registry:
            self._initialize_registry()
        else:
            initialize_quota_registry(self._data_dir, {identity: epoch})
        with quota_wake_lock(self._data_dir, blocking=True):
            records = read_quota_retirements(self._data_dir)
            if records is None:
                raise PermissionError("Quota registration ledger unavailable")
            if self._initialize_registry is None and not records.get(identity, {}).get("retired"):
                # Isolated producer fixtures can model registration without a registry.
                records[identity] = {"retired": False, "epoch": epoch}
                _write_quota_retirements(self._data_dir, records)
            record = records.get(identity)
            if record != {"retired": False, "epoch": epoch}:
                raise PermissionError("The producer registration is no longer current")

    def retire(self, identities):
        """Run after registry commit; detached producer fixtures retire directly."""
        with self.lock:
            if self._initialize_registry is None:
                with quota_wake_lock(self._data_dir, blocking=True):
                    records = read_quota_retirements(self._data_dir)
                    if records is not None and any(identity in records for identity in identities):
                        updated = {identity: {**record, "retired": True} if identity in identities else record
                                   for identity, record in records.items()}
                        _write_quota_retirements(self._data_dir, updated)
            self.retry_cleanup()

    def _prune_retired_fences(self):
        with quota_wake_lock(self._data_dir, blocking=True):
            records = read_quota_retirements(self._data_dir)
            if records is None:
                return
            pending = self._bindings.keys() | set(self._cleanup.values())
            updated = {identity: record for identity, record in records.items()
                       if not record["retired"] or identity in pending}
            if updated != records:
                _write_quota_retirements(self._data_dir, updated)

    def _binding_is_current(self, identity, binding):
        try:
            with quota_wake_lock(self._data_dir, blocking=True):
                records = read_quota_retirements(self._data_dir)
        except (OSError, ValueError):
            return False
        return records is not None and records.get(identity) == {"retired": False, "epoch": binding["epoch"]}

    def _storage_isolated(self):
        return self._isolated(self._path, self._directory, (self._retirement_path, self._retirement_marker))

    def _authenticate_locked(self, token):
        if not token:
            return None
        digest = self._digest(token)
        for identity, binding in self._bindings.items():
            if not hmac.compare_digest(digest, binding["digest"]):
                continue
            if binding.get("managed"):
                if self._leases.get(identity, 0) <= self._clock():
                    continue
            elif not self._storage_isolated():
                continue
            if (self._binding_is_current(identity, binding)
                    and self._current_registration(binding["agent"], identity, binding["epoch"])):
                return identity
        return None

    def recognizes(self, token):
        with self.lock:
            return self._authenticate_locked(token) is not None

    def apply(self, token, body):
        """Authenticate first and recheck the binding in the same lock as the write."""
        with self.lock:
            identity = self._authenticate_locked(token)
            if identity is None:
                return "denied", None
            binding = self._bindings[identity]
            if isinstance(body, dict) and (
                (isinstance(body.get("agent"), str) and body["agent"] and body["agent"] != (identity if binding.get("managed") else binding["agent"]))
                or (isinstance(body.get("session"), str) and body["session"] and body["session"] != binding["session"])
            ):
                return "denied", None
            try:
                report = QuotaReport.parse(body)
            except ValueError:
                return "invalid", None
            previous = binding.get("report")
            payload = asdict(report)
            if previous and previous["session"] == report.session and report.seq <= previous["seq"]:
                if payload == previous:
                    self._project_wake_state(identity, report.state == "quota_paused")
                    self._reconciled.add(identity)
                    return "duplicate", report.seq
                return "stale", None

            updated = {**binding, "report": payload}
            if report.state == "quota_paused":
                updated["paused_at"] = binding["paused_at"] if "paused_at" in binding else self._clock()
                if "episode" not in updated:
                    updated["episode"] = uuid.uuid4().hex
            else:
                updated.pop("paused_at", None)
                updated.pop("episode", None)
            # Hold before committing a pause. Release only after committing verified recovery.
            if report.state == "quota_paused":
                self._project_wake_state(identity, True)
            self._save({**self._bindings, identity: updated})
            if report.state == "recovered":
                self._project_wake_state(identity, False)
            self._reconciled.add(identity)
            return "accepted", report.seq

    def pause(self, identity, *, reconciled=False):
        with self.lock:
            binding = self._bindings.get(identity)
            if (not binding or "episode" not in binding or not self._binding_is_current(identity, binding)
                    or (reconciled and identity not in self._reconciled)
                    or (not binding.get("managed") and not self._storage_isolated())
                    or not self._current_registration(binding["agent"], identity, binding["epoch"])):
                return None
            report = binding["report"]
            return {
                "episode": binding["episode"], "paused_at": binding["paused_at"],
                "reason": report["reason"], "retry_at": report["retry_at"],
            }
