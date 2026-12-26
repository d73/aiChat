"""Agent trigger — writes to queue files picked up by visible worker terminals."""

import json
import logging
from pathlib import Path
import re
import shutil
import threading
import time

from aichat.common.atomic_io import atomic_write_text, quota_wake_lock
from aichat.common.channel_names import is_system_channel
from aichat.server.mention_recovery import MentionRecovery
from aichat.jobs.wake_queue import (
    GUARDED_WAKE_PREFIX, WATCHDOG_WAKE_PREFIX, is_trigger_directory, receipt_keys,
    recent_wake_claims, watchdog_wake_name, jobs_paused,
    dispatch_managed as dispatch_managed, take_identity_trigger as take_identity_trigger,
    take_trigger as take_trigger, spool_trigger as _spool_trigger,
)
from aichat.common.role_labels import mention_role, role_memberships, profile_mention
from aichat.common.profile_groups import active_groups

log = logging.getLogger(__name__)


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
        if not is_trigger_directory(root):
            return
        # List receipts before reading Jobs. A receipt created after this scan is
        # reconsidered on the next pass, with the corresponding Job state.
        receipts = [path for queue in root.iterdir() if is_trigger_directory(queue)
                    for path in queue.glob(f"{WATCHDOG_WAKE_PREFIX}*.delivered")]
        if not receipts:
            return
        pending = {watchdog_wake_name(uid) for uid in pending_alert_uids()}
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
                if not is_trigger_directory(root):
                    return
                for queue in root.iterdir():
                    if queue.name in known_ids or (retired_ids is not None and queue.name not in retired_ids):
                        continue
                    try:
                        if not is_trigger_directory(queue):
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
        from aichat.server.mcp_bridge import presence

        if jobs_paused(self._data_dir):
            return
        with self._job_invitation_lock:
            deliveries = jobs.pending_assignment_deliveries()
            self._job_invitation_wakes.intersection_update((item["uid"], item["job_version"]) for item in deliveries)
            for entry in deliveries:
                uid = (entry["uid"], entry["job_version"])
                identity = entry["recipient_identity"]
                instance = self._registry.get_active_instance_by_identity(identity)
                if instance is None or self.quota_pause(identity) or not presence.is_online(instance["name"]):
                    self._job_invitation_wakes.discard(uid)
                    continue
                name = instance["name"]
                if uid in self._job_invitation_wakes or presence.is_active(name) or presence.is_needs_input(name):
                    continue
                try:
                    binding = ({"quota_assignment_id": entry["quota_assignment_id"], "alert_uid": entry["uid"]}
                               if "quota_assignment_id" in entry else {"invitation_id": entry["uid"], "alert_uid": entry["uid"]})
                    if not jobs.deliver_invitation(entry, lambda: self.trigger_sync(
                        name, channel=entry["channel"], job_id=entry["job_id"], identity_id=identity,
                        job_version=entry["job_version"], **binding,
                    )):
                        continue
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
        from aichat.server.mcp_bridge import presence

        instance = self._registry.get_instance(name)
        return (instance is not None and not self.on_leave(name)
                and presence.managed_status(name) in AVAILABLE_MANAGED_STATUSES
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
        if is_system_channel(channel) or jobs_paused(self._data_dir):
            return False
        entry = {"sender": "system", "text": f"system: {text}", "time": time.strftime("%H:%M:%S"),
                 "channel": channel, "job_id": job_id, "kind": "mention"}
        return self._queue_identity_wake(identity_id, entry, alert_uid=wake_uid)

    def queue_reminder(self, identity_id, key, message=None):
        queue = self._data_dir / "identity_triggers" / identity_id

        def is_pending(row):
            if any(key in receipt_keys(path.read_text(encoding="utf-8")) for path in queue.glob("*.json")):
                return True
            if "delivered" in row:
                return False
            if any(key in receipt_keys(path.read_text(encoding="utf-8")) for path in recent_wake_claims(queue)):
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
        from aichat.server.mcp_bridge import presence, roles as agent_roles
        instances = self._registry.get_all()
        roles = agent_roles.snapshot()
        groups = active_groups()
        return {
            name: {
                "available": presence.is_online(name),
                **({"managed_status": label} if (label := presence.managed_status(name)) and presence.is_online(name) else {}),
                "quota_pause": (
                    {"reason": pause["reason"], "retry_at": pause["retry_at"]}
                    if (pause := self.quota_pause(info["identity_id"])) else None
                ),
                "busy": presence.is_active(name) if presence.is_activity_known(name) else None,
                "activity_known": presence.is_activity_known(name),
                "needs_input": presence.is_online(name) and presence.is_needs_input(name),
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
                    return False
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
