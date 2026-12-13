"""Agent trigger — writes to queue files picked up by visible worker terminals."""

import hashlib
import json
import logging
from pathlib import Path
import re
import shutil
import stat
import threading
import time
import uuid

from dchatroom.common.atomic_io import atomic_write_text
from dchatroom.common.channel_names import SYSTEM_READ_ONLY, is_system_channel
from dchatroom.server.mention_recovery import MentionRecovery
from dchatroom.server.quota_reports import quota_wake_lock, read_quota_retirements
from dchatroom.common.role_labels import mention_role, role_memberships

log = logging.getLogger(__name__)
PROPOSAL_WRITER_BASES = ("antigravity", "claude", "codex")
PROPOSAL_DISPATCH_GRACE_SECONDS = 10
WATCHDOG_WAKE_PREFIX = "watchdog-"
GUARDED_WAKE_PREFIX = "guarded-"
_RETAINED_WAKE_PREFIXES = (WATCHDOG_WAKE_PREFIX, GUARDED_WAKE_PREFIX)


def _watchdog_wake_name(alert_uid: str) -> str:
    return WATCHDOG_WAKE_PREFIX + hashlib.sha256(alert_uid.encode()).hexdigest()


def _wake_key(payload: str, default_kind: str) -> tuple | None:
    try:
        entry = json.loads(payload)
    except json.JSONDecodeError:
        return None
    if not isinstance(entry, dict):
        return None
    prompt = entry.get("prompt")
    if isinstance(prompt, str) and prompt.strip():
        return None
    return entry.get("channel", "general"), entry.get("job_id"), entry.get("kind", default_kind)


def _take_spooled_trigger(queue: Path, default_kind: str | None = None, *, allowed=lambda _entry: True) -> str | None:
    paths = iter(sorted(queue.glob("*.json")))
    for path in paths:
        try:
            payload = path.read_text(encoding="utf-8")
            if not allowed(payload):
                if path.name.startswith(_RETAINED_WAKE_PREFIXES):
                    path.rename(path.with_suffix(".delivered"))
                else:
                    path.unlink()
                continue
            if path.name.startswith(_RETAINED_WAKE_PREFIXES):
                # Keep the publication proof after the wrapper claims the queue entry.
                path.rename(path.with_suffix(".delivered"))
                return payload
            path.unlink()
        except FileNotFoundError:
            continue
        key = _wake_key(payload, default_kind) if default_kind is not None else None
        if key is not None:
            entry = json.loads(payload)
            for other in paths:
                if other.name.startswith(_RETAINED_WAKE_PREFIXES):
                    continue
                try:
                    other_payload = other.read_text(encoding="utf-8")
                    if _wake_key(other_payload, default_kind) == key:
                        other.unlink()
                        mention_id = json.loads(other_payload).get("mention_id")
                        if type(mention_id) is int and mention_id > entry.get("mention_id", -1):
                            entry["mention_id"] = mention_id
                except (OSError, UnicodeError):
                    # The selected wake is already claimed. Let a later poll
                    # handle records we could not inspect or remove this time.
                    continue
            return json.dumps(entry) if "mention_id" in entry else payload
        return payload
    return None


def take_identity_trigger(data_dir: Path, identity_id: str) -> str | None:
    """Read one complete trigger addressed to this registration."""
    if not identity_id:
        return None
    try:
        with quota_wake_lock(data_dir, blocking=False):
            held, allowed = _quota_wake_gate(data_dir, identity_id)
            return None if held else _take_spooled_trigger(data_dir / "identity_triggers" / identity_id, allowed=allowed)
    except (OSError, TypeError, KeyError, ValueError):
        return None


def _quota_wake_gate(data_dir, identity_id):
    records = read_quota_retirements(data_dir)
    if records is not None and (identity_id not in records or records[identity_id]["retired"]):
        return True, None
    if not identity_id:
        return False, lambda _entry: True
    try:
        states = json.loads((data_dir / "quota-wake-state.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        states = {}
    if not isinstance(states, dict):
        raise ValueError("Invalid quota wake state")
    pause = states.get(identity_id)
    if pause is not None and type(pause) is not bool:
        raise ValueError("Invalid registration wake state")
    if pause:
        return True, None

    def allowed(payload):
        entry = json.loads(payload)
        if not isinstance(entry, dict):
            return True
        job_id = entry.get("job_id")
        offer_id = entry.get("quota_assignment_id")
        if job_id is None or (pause is None and offer_id is None):
            return True
        try:
            jobs = json.loads((data_dir / "jobs.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            # No native Jobs have been written in this room.
            return offer_id is None
        job = next((item for item in jobs if item["id"] == job_id), None)
        if job is None:
            return False
        if offer_id is not None:
            offer = job.get("_quota_offer") or {}
            return (offer.get("assignment_id") == offer_id and offer.get("assignee_identity_id") == identity_id
                    and job["lifecycle"]["version"] == entry.get("job_version"))
        assignment = job.get("assignment") or {}
        return (identity_id not in job.get("_quota_fenced", ())
                or identity_id == assignment.get("assignee_identity_id"))

    return False, allowed


def take_trigger(queue_file: Path, identity_id: str = "") -> dict | None:
    """Consume a wake only once its registration can receive it."""
    try:
        with quota_wake_lock(queue_file.parent, blocking=False):
            held, allowed = _quota_wake_gate(queue_file.parent, identity_id)
            return None if held else _take_trigger(queue_file, identity_id, allowed)
    except (OSError, TypeError, KeyError, ValueError):
        # Do not consume a wake when a persisted pause or assignment cannot be checked.
        return None


def _take_trigger(queue_file, identity_id, allowed):
    """Take one wake, preserving any other queued work for later polls."""
    payload = (_take_spooled_trigger(queue_file.parent / "identity_triggers" / identity_id,
                                     "suggestion_accepted", allowed=allowed) if identity_id else None)
    if payload is not None:
        entry = json.loads(payload)
        # Older identity spool records are suggestion acceptances.
        entry.setdefault("kind", "suggestion_accepted")
        return entry

    payload = _take_spooled_trigger(queue_file.with_suffix(".d"), "mention", allowed=allowed)
    if payload is not None:
        return json.loads(payload)

    # Older servers used a JSONL file. Rotate it before reading so a new
    # append that opens the original name cannot be erased by the reader.
    pending = queue_file.with_name(f"{queue_file.name}.pending")
    if not pending.exists():
        try:
            queue_file.rename(pending)
        except FileNotFoundError:
            return None
    lines = pending.read_text(encoding="utf-8").splitlines(keepends=True)
    for index, line in enumerate(lines):
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(entry, dict):
            if not allowed(line):
                continue
            key = _wake_key(line, "mention")
            remaining = [other for other in lines[index + 1:]
                         if key is None or _wake_key(other, "mention") != key]
            if remaining:
                atomic_write_text(pending, "".join(remaining))
            else:
                pending.unlink()
            return entry
    pending.unlink()
    return None


def _spool_trigger(queue: Path, entry: dict, *, alert_uid: str | None = None) -> None:
    queue.mkdir(parents=True, exist_ok=True)
    name = _watchdog_wake_name(alert_uid) if alert_uid else f"{time.time_ns():020d}-{uuid.uuid4().hex}"
    path = queue / (name + ".json")
    # The consumer can only move the file from pending to delivered.
    if alert_uid and (path.exists() or path.with_suffix(".delivered").exists()):
        return
    atomic_write_text(path, json.dumps(entry))


def _is_trigger_directory(path: Path) -> bool:
    """Only clean real spool directories, leaving symlinks and junctions alone."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISDIR(info.st_mode) and not (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


class AgentTrigger:
    def __init__(self, registry, data_dir: str = "./data", *, quota_pause=lambda _identity: None):
        self._registry = registry
        self._quota_pause = quota_pause
        self._data_dir = Path(data_dir)
        self.mentions = MentionRecovery(self._data_dir)
        self._proposal_queue = self._data_dir / "proposal_writer_queue"
        self._proposal_lock = threading.Lock()
        self._proposal_dispatch_at: dict[str, float] = {}
        self._job_invitation_lock = threading.Lock()
        self._job_invitation_wakes: set[str] = set()
        self._identity_trigger_lock = threading.Lock()

    def _guarded_wake_path(self, identity_id, receipt_id):
        if not re.fullmatch(r"[0-9a-f]{32}", identity_id) or not re.fullmatch(r"[0-9a-f]{64}", receipt_id):
            raise ValueError("Invalid guarded wake identity or receipt")
        return self._data_dir / "identity_triggers" / identity_id / f"{GUARDED_WAKE_PREFIX}{receipt_id}.json"

    def accept_guarded_wake(self, identity_id, receipt_id, *, channel, job_id=None, prompt="", mention_id=None):
        """Durably publish once to the resolved registration, including after consumption."""
        if is_system_channel(channel):
            return False
        path = self._guarded_wake_path(identity_id, receipt_id)
        with self._identity_trigger_lock:
            # Read the pending path before the consumed path: the wrapper can
            # move it between these two checks, but never the other way round.
            already_queued = path.is_file() or path.with_suffix(".delivered").is_file()
            if not already_queued:
                if not self._registry.is_known_identity(identity_id):
                    return False
                entry = {"kind": "mention", "channel": channel}
                if job_id is not None:
                    entry["job_id"] = job_id
                if prompt:
                    entry["prompt"] = prompt
                if mention_id is not None:
                    entry["mention_id"] = mention_id
                path.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_text(path, json.dumps(entry))
        if mention_id is not None:
            try:
                self.mentions.track(identity_id, channel, mention_id)
            except OSError:
                log.exception("Could not save mention #%s for recovery; original wake was queued", mention_id)
        return True

    def reclaim_guarded_wake(self, identity_id, receipt_id):
        """Remove queue evidence after delivery has persisted a replay cutoff."""
        path = self._guarded_wake_path(identity_id, receipt_id)
        with self._identity_trigger_lock:
            path.unlink(missing_ok=True)
            path.with_suffix(".delivered").unlink(missing_ok=True)

    def prune_watchdog_receipts(self, pending_alert_uids):
        """Delete consumed wake receipts after the Jobs server no longer needs them."""
        root = self._data_dir / "identity_triggers"
        if not _is_trigger_directory(root):
            return
        # List receipts before reading Jobs. A receipt created after this scan is
        # reconsidered on the next pass, with the corresponding Job state.
        receipts = [path for queue in root.iterdir() if _is_trigger_directory(queue)
                    for path in queue.glob(f"{WATCHDOG_WAKE_PREFIX}*.delivered")]
        if not receipts:
            return
        pending = {_watchdog_wake_name(uid) for uid in pending_alert_uids()}
        for path in receipts:
            if path.stem not in pending:
                path.unlink(missing_ok=True)

    def prune_identity_triggers(self, retired_ids: set[str] | None = None):
        """Remove stale registration queues and report dropped triggers by count."""
        root = self._data_dir / "identity_triggers"
        folders_removed = triggers_dropped = failures = 0
        try:
            with self._identity_trigger_lock:
                _, known_ids = self._registry.get_identity_snapshot()
                if not _is_trigger_directory(root):
                    return
                for queue in root.iterdir():
                    if queue.name in known_ids or (retired_ids is not None and queue.name not in retired_ids):
                        continue
                    try:
                        if not _is_trigger_directory(queue):
                            continue
                        # Retiring a registration cannot retire its source event.
                        # Keep guarded publication proof for delivery reclamation.
                        for path in queue.glob(f"{GUARDED_WAKE_PREFIX}*.json"):
                            try:
                                path.rename(path.with_suffix(".delivered"))
                            except FileNotFoundError:
                                pass  # The wrapper already claimed it.
                            else:
                                triggers_dropped += 1
                        for path in queue.glob("*.json"):
                            if path.is_file():
                                try:
                                    path.unlink()
                                except FileNotFoundError:
                                    continue  # A wrapper already consumed it.
                                triggers_dropped += 1
                        if not any(queue.glob(f"{GUARDED_WAKE_PREFIX}*.delivered")):
                            shutil.rmtree(queue)
                            folders_removed += 1
                    except OSError:
                        failures += 1
        except OSError:
            failures += 1
        if folders_removed or triggers_dropped:
            log.info("Removed %d stale identity trigger folders and dropped %d trigger files",
                     folders_removed, triggers_dropped)
        if failures:
            log.warning("Could not finish %d stale identity trigger cleanup operations", failures)

    def dispatch_job_invitations(self, jobs):
        """Wake idle recipients once per connection while their invitation is pending."""
        from dchatroom.server.mcp_bridge import is_active, is_needs_input, is_online

        with self._job_invitation_lock:
            deliveries = jobs.pending_assignment_deliveries()
            self._job_invitation_wakes.intersection_update(entry["uid"] for entry in deliveries)
            for entry in deliveries:
                uid = entry["uid"]
                identity = entry["recipient_identity"]
                instance = self._registry.get_active_instance_by_identity(identity)
                if instance is None or self.quota_pause(identity) or not is_online(instance["name"]):
                    self._job_invitation_wakes.discard(uid)
                    continue
                name = instance["name"]
                if uid in self._job_invitation_wakes or is_active(name) or is_needs_input(name):
                    continue
                try:
                    quota = ({"quota_assignment_id": entry["quota_assignment_id"], "job_version": entry["job_version"],
                              "alert_uid": entry["uid"]} if "quota_assignment_id" in entry else {})
                    self.trigger_sync(name, channel=entry["channel"], job_id=entry["job_id"], identity_id=identity,
                                      **quota)
                except OSError:
                    log.exception("Could not queue Job #%s invitation; will retry", entry["job_id"])
                    continue
                self._job_invitation_wakes.add(uid)

    def queue_proposal_writer(self, *, base: str, channel: str, prompt: str, source_msg_id: int) -> bool:
        """Persist a manual proposal request and return whether it was dispatched now."""
        if is_system_channel(channel):
            raise ValueError(SYSTEM_READ_ONLY)
        if base not in PROPOSAL_WRITER_BASES:
            raise ValueError("Unknown proposal writer type")
        self._proposal_queue.mkdir(parents=True, exist_ok=True)
        queued = self._proposal_queue / f"{time.time_ns():020d}-{uuid.uuid4().hex}.json"
        with self._proposal_lock:
            atomic_write_text(queued, json.dumps({
                "kind": "mention", "channel": channel, "prompt": prompt,
                "proposal_writer_base": base, "source_msg_id": source_msg_id,
            }))
            self._dispatch_proposals()
            return not queued.exists()

    def dispatch_proposal_writers(self):
        """Give one queued proposal to each confirmed-idle writer of the requested type."""
        with self._proposal_lock:
            self._dispatch_proposals()

    def _dispatch_proposals(self):
        pending = sorted(self._proposal_queue.glob("*.json"))
        if not pending:
            return
        status = self.get_status()
        now = time.monotonic()
        writers = {}
        for instance in sorted(self._registry.get_all().values(), key=lambda record: record["slot"]):
            base = instance["base"]
            if base not in PROPOSAL_WRITER_BASES or instance["state"] != "active":
                continue
            identity = instance["identity_id"]
            state = status.get(instance["name"], {})
            if not state.get("available") or state.get("busy") is not False or state.get("needs_input"):
                continue
            if self._proposal_dispatch_at.get(identity, float("-inf")) + PROPOSAL_DISPATCH_GRACE_SECONDS > now:
                continue
            queue = self._data_dir / "identity_triggers" / identity
            if next(queue.glob("*.json"), None) is None:
                writers.setdefault(base, []).append((identity, queue))
        self._proposal_dispatch_at = {
            identity: dispatched for identity, dispatched in self._proposal_dispatch_at.items()
            if dispatched + PROPOSAL_DISPATCH_GRACE_SECONDS > now
        }
        for path in pending:
            try:
                entry = json.loads(path.read_text(encoding="utf-8"))
                candidates = writers.get(entry["proposal_writer_base"], [])
            except (OSError, ValueError, KeyError, TypeError):
                log.warning("Could not read pending proposal request %s", path.name)
                continue
            if is_system_channel(entry.get("channel")):
                path.unlink(missing_ok=True)
                continue
            if not candidates:
                continue
            identity, queue = candidates.pop(0)
            try:
                with self._identity_trigger_lock:
                    if not self._registry.is_active_identity(identity):
                        continue
                    queue.mkdir(parents=True, exist_ok=True)
                    path.rename(queue / path.name)
            except OSError:
                log.exception("Could not dispatch pending proposal request %s", path.name)
                continue
            self._proposal_dispatch_at[identity] = now

    def quota_pause(self, identity_id):
        return self._quota_pause(identity_id) if identity_id is not None else None

    def is_available(self, name: str) -> bool:
        instance = self._registry.get_instance(name)
        return instance is not None and self.quota_pause(instance["identity_id"]) is None

    def notify_suggestion_accepted(self, identity_id: str, channel: str, job_id: int):
        """Queue a Job wake that survives renames and cannot follow a reused ID."""
        if is_system_channel(channel):
            return
        with self._identity_trigger_lock:
            if not self._registry.is_active_identity(identity_id):
                return
            queue = self._data_dir / "identity_triggers" / identity_id
            _spool_trigger(queue, {"channel": channel, "job_id": job_id, "kind": "suggestion_accepted"})

    def queue_job_wait_wake(self, identity_id, *, channel, job_id, text, wake_uid):
        if is_system_channel(channel):
            return False
        entry = {"sender": "system", "text": f"system: {text}", "time": time.strftime("%H:%M:%S"),
                 "channel": channel, "job_id": job_id, "kind": "mention"}
        return self._queue_identity_wake(identity_id, entry, alert_uid=wake_uid)

    def _queue_identity_wake(self, identity_id, entry, *, alert_uid):
        with self._identity_trigger_lock:
            if not self._registry.is_known_identity(identity_id):
                return False
            queue = self._data_dir / "identity_triggers" / identity_id
            if alert_uid is None:
                _spool_trigger(queue, entry)
            else:
                _spool_trigger(queue, entry, alert_uid=alert_uid)
        return True

    def get_status(self) -> dict:
        from dchatroom.server.mcp_bridge import get_all_roles, is_online, is_active, is_needs_input, is_activity_known
        instances = self._registry.get_all()
        roles = get_all_roles()
        return {
            name: {
                "available": is_online(name),
                "quota_pause": (
                    {"reason": pause["reason"], "retry_at": pause["retry_at"]}
                    if (pause := self.quota_pause(info["identity_id"])) else None
                ),
                "busy": is_active(name) if is_activity_known(name) else None,
                "activity_known": is_activity_known(name),
                "needs_input": is_online(name) and is_needs_input(name),
                "label": info["label"],
                "color": info["color"],
                "role": roles.get(name, ""),
                "mention_role": mention_role(roles.get(name, "")),
                "mention_roles": role_memberships(roles.get(name, "")),
            }
            for name, info in instances.items()
        }

    async def trigger(self, agent_name: str, message: str = "", channel: str = "general",
                      job_id: int | None = None, **kwargs):
        """Queue a wake for the worker."""
        self.trigger_sync(agent_name, message, channel, job_id, **kwargs)

    def trigger_sync(self, agent_name: str, message: str = "", channel: str = "general",
                     job_id: int | None = None, *, identity_id: str | None = None,
                     mention_id: int | None = None, alert_uid: str | None = None, **kwargs):
        """Publish a complete wake for the addressed registration."""
        if is_system_channel(channel):
            return
        if identity_id is None and self._registry:
            instance = self._registry.get_instance(agent_name)
            identity_id = instance.get("identity_id") if instance else None
        entry = {
            "sender": message.split(":")[0].strip() if ":" in message else "?",
            "text": message,
            "time": time.strftime("%H:%M:%S"),
            "channel": channel,
            "kind": "mention",
        }
        custom_prompt = kwargs.get("prompt", "")
        if isinstance(custom_prompt, str) and custom_prompt.strip():
            entry["prompt"] = custom_prompt.strip()
        if job_id is not None:
            entry["job_id"] = job_id
        if quota_assignment_id := kwargs.get("quota_assignment_id"):
            entry.update(quota_assignment_id=quota_assignment_id, job_version=kwargs["job_version"])

        tracked = identity_id and mention_id is not None and job_id is None and "prompt" not in entry
        if tracked:
            entry["mention_id"] = mention_id
        if identity_id:
            if not self._queue_identity_wake(identity_id, entry, alert_uid=alert_uid):
                return
        else:
            _spool_trigger(self._data_dir / f"{agent_name}_queue.d", entry)
        if tracked:
            try:
                self.mentions.track(identity_id, channel, mention_id)
            except OSError:
                log.exception("Could not save mention #%s for recovery; original wake was queued", mention_id)

        log.info("Queued @%s trigger (ch=%s, job=%s): %s", agent_name, channel, job_id, message[:80])
