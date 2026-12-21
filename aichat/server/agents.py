"""Agent trigger — writes to queue files picked up by visible worker terminals."""

import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import stat
import threading
import time
import uuid

from aichat.common.atomic_io import atomic_write_text, quota_wake_lock
from aichat.jobs.job_lifecycle import TODO
from aichat.common.channel_names import SYSTEM_READ_ONLY, is_system_channel
from aichat.server.mention_recovery import WAKE_CLAIM_SECONDS, MentionRecovery
from aichat.server.quota_reports import read_quota_retirements
from aichat.common.role_labels import mention_role, role_memberships, profile_mention
from aichat.common.profile_groups import active_groups

log = logging.getLogger(__name__)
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
    return (entry.get("channel", "general"), entry.get("job_id"), entry.get("kind", default_kind),
            entry.get("invitation_id"), entry.get("quota_assignment_id"), entry.get("job_version"))


def _receipt_keys(payload):
    try:
        entry = json.loads(payload)
    except ValueError:
        return []
    keys = entry.get("receipts") if isinstance(entry, dict) else None
    return keys if isinstance(keys, list) else []


def _recent_wake_claims(queue):
    cutoff = time.time() - WAKE_CLAIM_SECONDS
    for path in queue.glob("*.claimed"):
        try:
            if path.stat().st_mtime >= cutoff:
                yield path
            else:
                path.unlink()
        except FileNotFoundError:
            continue


def _claim_wake(path, payload):
    if _receipt_keys(payload):
        os.utime(path, None)
        path.rename(path.with_suffix(".claimed"))
    else:
        path.unlink()


def _take_spooled_trigger(queue: Path, default_kind: str | None = None, *, allowed=lambda _entry: True, managed=False, direct_only=False) -> str | None:
    paths = iter(sorted(queue.glob("*.json")))
    for path in paths:
        try:
            payload = path.read_text(encoding="utf-8")
            if direct_only and "human_message_id" not in json.loads(payload):
                continue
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
            _claim_wake(path, payload)
        except FileNotFoundError:
            continue
        if _receipt_keys(payload):
            try:
                list(_recent_wake_claims(queue))
            except OSError:
                log.warning("Could not prune expired mention wake claims")
        if managed and "human_message_id" in json.loads(payload):
            return payload
        key = _wake_key(payload, default_kind) if default_kind is not None else None
        if key is not None and default_kind is not None:
            entry = json.loads(payload)
            for other in paths:
                if other.name.startswith(_RETAINED_WAKE_PREFIXES):
                    continue
                try:
                    other_payload = other.read_text(encoding="utf-8")
                    if managed and "human_message_id" in json.loads(other_payload):
                        continue
                    if _wake_key(other_payload, default_kind) == key:
                        _claim_wake(other, other_payload)
                        other_entry = json.loads(other_payload)
                        if keys := other_entry.get("receipts"):
                            entry.setdefault("receipts", []).extend(keys)
                        mention_id = other_entry.get("mention_id")
                        if type(mention_id) is int and mention_id > entry.get("mention_id", -1):
                            entry["mention_id"] = mention_id
                except (OSError, UnicodeError):
                    # The selected wake is already claimed. Let a later poll
                    # handle records we could not inspect or remove this time.
                    continue
            return json.dumps(entry) if "mention_id" in entry or "receipts" in entry else payload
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
        invitation = entry.get("kind") == "job_invitation"
        if invitation and (not job_id or not entry.get("invitation_id") or type(entry.get("job_version")) is not int):
            return False
        if not invitation and (job_id is None or (pause is None and offer_id is None)):
            return True
        try:
            jobs = json.loads((data_dir / "jobs.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            # No native Jobs have been written in this room.
            return not invitation and offer_id is None
        job = next((item for item in jobs if item["id"] == job_id), None)
        if job is None:
            return False
        if invitation:
            assignment = job.get("assignment") or {}
            lifecycle = job.get("lifecycle") or {}
            return (job.get("channel") == entry.get("channel")
                    and lifecycle.get("core_id") == TODO and lifecycle.get("version") == entry["job_version"]
                    and assignment.get("state") == "pending"
                    and assignment.get("assignment_id") == entry["invitation_id"]
                    and assignment.get("assignee_identity_id") == identity_id
                    and job.get("assignee") == assignment.get("assignee_name"))
        if offer_id is not None:
            offer = job.get("_quota_offer") or {}
            return (offer.get("assignment_id") == offer_id and offer.get("assignee_identity_id") == identity_id
                    and job["lifecycle"]["version"] == entry.get("job_version"))
        assignment = job.get("assignment") or {}
        return (identity_id not in job.get("_quota_fenced", ())
                or identity_id == assignment.get("assignee_identity_id"))

    return False, allowed


def dispatch_managed(queue_file, identity_id, entry, send):
    """Recheck quota fences immediately before enqueue. Never replay ambiguous sends."""
    with quota_wake_lock(queue_file.parent, blocking=True):
        held, allowed = _quota_wake_gate(queue_file.parent, identity_id)
        if not held and (allowed is None or not allowed(json.dumps(entry))):
            return False
        if held or send() is False:
            _spool_trigger(queue_file.parent / "identity_triggers" / identity_id, entry)
            return False
        return True


def take_trigger(queue_file: Path, identity_id: str = "", *, managed=False, direct_only=False) -> dict | None:
    """Consume a wake only once its registration can receive it."""
    try:
        with quota_wake_lock(queue_file.parent, blocking=False):
            held, allowed = _quota_wake_gate(queue_file.parent, identity_id)
            return None if held else _take_trigger(queue_file, identity_id, allowed, managed, direct_only)
    except (OSError, TypeError, KeyError, ValueError):
        # Do not consume a wake when a persisted pause or assignment cannot be checked.
        return None


def _take_trigger(queue_file, identity_id, allowed, managed=False, direct_only=False):
    """Take one wake, preserving any other queued work for later polls."""
    payload = (_take_spooled_trigger(queue_file.parent / "identity_triggers" / identity_id,
                                     "suggestion_accepted", allowed=allowed,
                                     managed=managed, direct_only=direct_only) if identity_id else None)
    if payload is not None:
        entry = json.loads(payload)
        # Older identity spool records are suggestion acceptances.
        entry.setdefault("kind", "suggestion_accepted")
        return entry

    if direct_only:
        return None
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
        self._job_invitation_lock = threading.Lock()
        self._job_invitation_wakes: set[tuple[str, int]] = set()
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
        from aichat.server.mcp_bridge import is_active, is_needs_input, is_online

        with self._job_invitation_lock:
            deliveries = jobs.pending_assignment_deliveries()
            self._job_invitation_wakes.intersection_update((item["uid"], item["job_version"]) for item in deliveries)
            for entry in deliveries:
                uid = (entry["uid"], entry["job_version"])
                identity = entry["recipient_identity"]
                instance = self._registry.get_active_instance_by_identity(identity)
                if instance is None or self.quota_pause(identity) or not is_online(instance["name"]):
                    self._job_invitation_wakes.discard(uid)
                    continue
                name = instance["name"]
                if uid in self._job_invitation_wakes or is_active(name) or is_needs_input(name):
                    continue
                try:
                    binding = ({"quota_assignment_id": entry["quota_assignment_id"], "alert_uid": entry["uid"]}
                               if "quota_assignment_id" in entry else {"invitation_id": entry["uid"]})
                    self.trigger_sync(name, channel=entry["channel"], job_id=entry["job_id"], identity_id=identity,
                                      job_version=entry["job_version"], **binding)
                except OSError:
                    log.exception("Could not queue Job #%s invitation; will retry", entry["job_id"])
                    continue
                self._job_invitation_wakes.add(uid)

    def quota_pause(self, identity_id):
        return self._quota_pause(identity_id) if identity_id is not None else None

    def on_leave(self, name):
        instance = self._registry.get_instance(name, include_reclaimable=True)
        base = instance["base"] if instance else name
        config = self._registry.get_base_config(base) or {}
        return config.get("status") == "on_leave"

    def is_available(self, name: str) -> bool:
        from aichat.server.agent_status import AVAILABLE_MANAGED_STATUSES
        from aichat.server.mcp_bridge import managed_status

        instance = self._registry.get_instance(name)
        return (instance is not None and not self.on_leave(name)
                and managed_status(name) in AVAILABLE_MANAGED_STATUSES
                and self.quota_pause(instance["identity_id"]) is None)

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

    def queue_reminder(self, identity_id, key, message=None):
        queue = self._data_dir / "identity_triggers" / identity_id

        def is_pending(row):
            if any(key in _receipt_keys(path.read_text(encoding="utf-8")) for path in queue.glob("*.json")):
                return True
            if "delivered" in row:
                return False
            if any(key in _receipt_keys(path.read_text(encoding="utf-8")) for path in _recent_wake_claims(queue)):
                return True
            return not row["job"] and not self.mentions.prepare_manual_retry(
                identity_id, row["channel"], row["message"],
            )

        def publish(row):
            entry = dict(kind="mention", channel=row["channel"], receipts=[key])
            if message and message.get("text"):
                entry.update(human_message_id=row["message"], text=f"{message['sender']}: {message['text']}")
            if row["job"]:
                entry["job_id"] = row["job_id"]
            return self._queue_identity_wake(identity_id, entry, alert_uid=None)

        # See either the queued file or its recent claim while a wrapper takes it.
        with quota_wake_lock(self._data_dir, blocking=True):
            return self.mentions.history.remind(key, identity_id, publish, is_pending)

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
        from aichat.server.mcp_bridge import get_all_roles, is_online, is_active, is_needs_input, is_activity_known, managed_status
        instances = self._registry.get_all()
        roles = get_all_roles()
        groups = active_groups()
        return {
            name: {
                "available": is_online(name),
                **({"managed_status": label} if (label := managed_status(name)) and is_online(name) else {}),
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
                "profile_group": profile_mention(groups.get(name.casefold())),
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
        entry: dict = {
            "sender": message.split(":")[0].strip() if ":" in message else "?",
            "text": message,
            "time": time.strftime("%H:%M:%S"),
            "channel": channel,
            "kind": "mention",
        }
        if type(kwargs.get("human_message_id")) is int:
            entry["human_message_id"] = kwargs["human_message_id"]
        custom_prompt = kwargs.get("prompt", "")
        if isinstance(custom_prompt, str) and custom_prompt.strip():
            entry["prompt"] = custom_prompt.strip()
        if job_id is not None:
            entry["job_id"] = job_id
        if invitation_id := kwargs.get("invitation_id"):
            entry.update(kind="job_invitation", invitation_id=invitation_id, job_version=kwargs["job_version"])
        elif quota_assignment_id := kwargs.get("quota_assignment_id"):
            entry.update(quota_assignment_id=quota_assignment_id, job_version=kwargs["job_version"])

        tracked = identity_id and mention_id is not None and job_id is None and "prompt" not in entry
        if receipt := kwargs.get("receipt"):
            entry["receipts"] = [receipt]
        if tracked:
            entry["mention_id"] = mention_id
        if identity_id:
            try:
                if not self._queue_identity_wake(identity_id, entry, alert_uid=alert_uid):
                    if receipt:
                        self.mentions.history.attempt(identity_id, [receipt], False, failed=True)
                    return
            except OSError:
                if receipt:
                    self.mentions.history.attempt(identity_id, [receipt], False, failed=True)
                raise
        else:
            _spool_trigger(self._data_dir / f"{agent_name}_queue.d", entry)
        if tracked and identity_id and mention_id is not None:
            try:
                self.mentions.track(identity_id, channel, mention_id)
            except OSError:
                log.exception("Could not save mention #%s for recovery; original wake was queued", mention_id)

        log.info("Queued @%s trigger (ch=%s, job=%s): %s", agent_name, channel, job_id, message[:80])
