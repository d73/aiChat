"""Opt-in test-room rule. No global registration, scheduler or live transport."""
import json
from functools import partial
from threading import Lock

from aichat.common.atomic_io import atomic_write_text

from .delivery import stage_review
from .job_lifecycle import ACTIVE
from .workflow import actions, new_workflow

REQUEST = ("Require independent review for new UI Jobs. "
           "Escalate after 30 minutes and show overdue reviews.")
MINUTES = 30


def due(requested_at, now):
    return requested_at is not None and now >= requested_at + MINUTES * 60


def simulate():
    """Use a sample unapproved review, never a stored Job or real notifier."""
    flow = new_workflow("owner", "independent_review", "reviewer")
    flow.update(state="awaiting_review", requested_at=0)
    sample = dict(workflow=flow, assignee="owner", lifecycle=dict(core_id=ACTIVE))
    rows = []
    alerts = 0
    for minute in (0, MINUTES - 1, MINUTES):
        overdue = due(flow["requested_at"], minute * 60)
        if overdue:
            pending = stage_review(sample, "sample", minute * 60)
            alerts += bool(pending)
            sample.update(pending)
        rows.append(dict(minute=minute, overdue=overdue, alerts=alerts,
                         can_close="close" in actions(sample, "owner", can_close=True)))
    return rows


class JobCustomization:
    def __init__(self, store, *, channel, reviewer, test_room=False):
        if test_room is not True or not channel.strip() or not reviewer.strip():
            raise ValueError("Configure a test channel and independent reviewer")
        self.store = store
        self.channel = channel
        self.reviewer = reviewer
        self._lock = Lock()
        self._path = store._path.with_name("test-job-customization.json")
        self.version = 1
        self.active = False
        if self._path.exists():
            saved = json.loads(self._path.read_text(encoding="utf-8"))
            if (saved["channel"], saved["reviewer"]) != (channel, reviewer):
                raise ValueError("Test scope changed")
            self.version = saved["version"]
            self.active = saved["active"]

    def command(self, body, *, operator):
        if body.get("channel") != self.channel:
            raise ValueError("Outside test channel")
        action = body.get("action")
        if action == "preview":
            text = body.get("text")
            if not isinstance(text, str) or " ".join(text.split()).casefold() != REQUEST.casefold():
                raise ValueError("Only the approved UI review request is supported")
        elif action not in ("simulate", "activate", "preview_undo", "undo"):
            raise ValueError("Unknown customization action")

        with self._lock:
            if action in ("activate", "undo"):
                if not operator:
                    raise PermissionError
                enable = action == "activate"
                version = body.get("version")
                if type(version) is not int or version != self.version or enable == self.active:
                    raise RuntimeError("Refresh the preview")
                updated = dict(channel=self.channel, reviewer=self.reviewer,
                               version=self.version + 1, active=enable)
                atomic_write_text(self._path, json.dumps(updated))
                self.version += 1
                self.active = enable
            result = dict(channel=self.channel, version=self.version, active=self.active,
                          can_activate=bool(operator), minutes=MINUTES, tag="UI", existing_changed=0,
                          reviewer=self.reviewer)
            if action == "simulate":
                result["simulation"] = simulate()
            return result

    def creation(self, channel, tags):
        """Called only for creation. Undo never rewrites open or completed Jobs."""
        with self._lock:
            if channel != self.channel or not self.active:
                return {}
            if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
                raise ValueError("Expected a list of tags")
            if not any(t.strip().casefold() == "ui" for t in tags):
                return {}
            return dict(workflow="independent_review", reviewer=self.reviewer,
                        workflow_scope="UI", workflow_policy_version=self.version)

    def tick(self, now, notify):
        """Drive from the test clock. The notifier must not reenter JobStore."""
        pending = []
        changed = []
        with self.store._lock:
            for job in self.store._jobs:
                flow = job.get("workflow", {})
                if (job["channel"] != self.channel or job["lifecycle"]["core_id"] != ACTIVE
                        or flow.get("scope") != "UI" or flow.get("id") != "independent_review"
                        or flow.get("state") != "awaiting_review"
                        or not due(flow["requested_at"], now)):
                    continue
                cycle = str(flow["cycle"])
                changes = stage_review(job, cycle, now)
                if not flow.get("overdue"):
                    changes["workflow"] = dict(flow, overdue=True)
                if changes:
                    self.store._save_job_update_locked(job, changes)
                    changed.append(self.store._snapshot(job))
                pending.append((job, cycle))
        for snapshot in changed:
            self.store._fire("update", snapshot)
        for job, cycle in pending:
            send = partial(self._notify_current, job, cycle, notify)
            self.store.deliver_review(job["id"], cycle, send)

    @staticmethod
    def _notify_current(job, cycle, notify):
        # Delivery holds the store lock again. A reviewer may have acted since staging.
        flow = job["workflow"]
        if (job["lifecycle"]["core_id"] != ACTIVE or flow["state"] != "awaiting_review"
                or str(flow["cycle"]) != cycle):
            return False
        assigner = (job.get("assignment") or {}).get("assigned_by") or job["created_by"]
        return notify(job["id"], assigner)
