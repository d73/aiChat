"""Validation for dChatroom quota-pause reports from a bound producer."""

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import threading
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

from dchatroom.common.atomic_io import atomic_write_text


log = logging.getLogger(__name__)


QUOTA_REPORT_PATH = "/api/quota-pause/v1/reports"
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

@contextmanager
def quota_wake_lock(data_dir, *, blocking):
    """Serialize persisted wake holds with the existing cross-process spool reader."""
    with (data_dir / "quota-wake.lock").open("a+b") as lock:
        lock.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock, fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


class QuotaProducers:
    """Room-local credential bindings and verified quota state.

    The caller must attest isolation of both paths before provisioning. State
    reads used for handoff must be held through the Job store commit.
    """

    def __init__(self, data_dir, *, current_registration, isolated, clock,
                 generation_verified=lambda *_: False):
        self._wake_state_path = Path(data_dir) / "quota-wake-state.json"
        self._directory = Path(data_dir) / "private" / "quota-producers"
        self._path = self._directory.parent / "quota-bindings.json"
        self._current_registration = current_registration
        self._isolated = isolated
        self._generation_verified = generation_verified
        self._clock = clock
        self.lock = threading.RLock()
        self._reconciled = set()
        try:
            self._bindings = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            self._bindings = {}

    @staticmethod
    def _digest(token):
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def _save(self, bindings):
        atomic_write_text(self._path, json.dumps(bindings, separators=(",", ":")))
        self._bindings = bindings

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
            if current.get(identity) is paused:
                return
            current[identity] = paused
            atomic_write_text(self._wake_state_path, json.dumps(current, separators=(",", ":")))

    def _remove_secret(self, binding):
        if binding is None:
            return
        try:
            (self._directory / f"{binding['id']}.env").unlink(missing_ok=True)
        except OSError:
            log.warning("Could not remove an obsolete quota-producer file")

    def provision(self, agent, identity, epoch, session):
        """Issue into protected storage after local operator verification."""
        with self.lock:
            if not self._isolated(self._path, self._directory):
                raise PermissionError("Quota producer storage isolation is required")
            if not self._current_registration(agent, identity, epoch):
                raise PermissionError("The producer registration is no longer current")
            if not self._generation_verified(agent, identity, session):
                raise PermissionError("The producer generation is not verified")
            previous = self._bindings.get(identity)
            same_session = previous and (previous["epoch"], previous["session"]) == (epoch, session)
            binding_id = uuid.uuid4().hex
            token = secrets.token_hex(32)
            binding = {
                **(previous if same_session else {}),
                "id": binding_id, "digest": self._digest(token), "agent": agent,
                "epoch": epoch, "session": session,
            }
            path = self._directory / f"{binding_id}.env"
            atomic_write_text(path, f"QUOTA_PRODUCER_TOKEN={token}\n")
            try:
                self._save({**self._bindings, identity: binding})
            except OSError:
                self._remove_secret(binding)
                raise
            if not same_session:
                self._reconciled.discard(identity)
                if previous and "episode" in previous:
                    self._project_wake_state(identity, False)
            self._remove_secret(previous)
            return path

    def retire(self, identities):
        """Revoke digests before attempting to remove retired secret files."""
        with self.lock:
            retired = self._bindings.keys() & identities
            if not retired:
                return
            previous = self._bindings
            self._save({identity: binding for identity, binding in previous.items() if identity not in retired})
            self._reconciled.difference_update(retired)
            for identity in retired:
                if "episode" in previous[identity]:
                    self._project_wake_state(identity, False)
                self._remove_secret(previous[identity])

    def _authenticate_locked(self, token):
        if not token or not self._isolated(self._path, self._directory):
            return None
        digest = self._digest(token)
        for identity, binding in self._bindings.items():
            if (hmac.compare_digest(digest, binding["digest"])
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
                (isinstance(body.get("agent"), str) and body["agent"] and body["agent"] != binding["agent"])
                or (isinstance(body.get("session"), str) and body["session"] and body["session"] != binding["session"])
            ):
                return "denied", None
            try:
                report = QuotaReport.parse(body)
            except ValueError:
                return "invalid", None
            previous = binding.get("report")
            payload = asdict(report)
            if previous and report.seq <= previous["seq"]:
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
            if (not binding or "episode" not in binding
                    or (reconciled and identity not in self._reconciled)
                    or not self._isolated(self._path, self._directory)
                    or not self._current_registration(binding["agent"], identity, binding["epoch"])):
                return None
            report = binding["report"]
            return {
                "episode": binding["episode"], "paused_at": binding["paused_at"],
                "reason": report["reason"], "retry_at": report["retry_at"],
            }
