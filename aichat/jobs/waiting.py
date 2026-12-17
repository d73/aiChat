import re
import time
import uuid

from aichat.jobs.job_lifecycle import (
    ACTIVE,
    CLOSED,
)
from aichat.jobs.job_watchdog import reset_state

MAX_WAIT_CHAIN = 50
_WAIT_TARGET = "_wait_target"
_WAIT_WAKES = "_wait_wakes"


def normalize_waiting_on(value: str | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        name = value.strip().lower()
        if re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?", name):
            return "Derek" if name == "derek" else name
    raise ValueError("waiting_on must be an agent chat ID, Derek, or null")


class WaitPermissionError(ValueError):
    """The caller cannot change the current or requested wait target."""


def parse_wait_target(value):
    if isinstance(value, dict):
        if value == {"kind": "server_restart"}:
            return "server_restart", None
        if (value.keys() == {"kind", "job_id"} and value["kind"] == "job"
                and type(value["job_id"]) is int and value["job_id"] > 0):
            return "job", value["job_id"]
    raise ValueError("wait_target must specify a positive Job number or server_restart")


def _waiting_on_history(job, waiting_on, actor, role, now):
    entry = {"time": now, "actor_identity_id": actor["identity_id"], "actor_name": actor["name"],
             "actor_role": role, "old": job.get("waiting_on"), "new": waiting_on}
    return [*job.get("waiting_on_events", []), entry]


class Waiting:
    def _person_wait_reply_changes(self, job, sender, verified_operator, authenticated_agent_identity, now):
        waiting_on = job.get("waiting_on")
        target = job.get(_WAIT_TARGET)
        if not waiting_on or (target and (target["kind"], target.get("name")) != ("person", waiting_on)):
            return {}
        changes = {"waiting_on": None, _WAIT_TARGET: None}
        if waiting_on == "Derek":
            return changes if verified_operator else {}
        if (sender != waiting_on or not authenticated_agent_identity or self._wait_identity is None
                or self._wait_identity(waiting_on) != authenticated_agent_identity):
            return {}
        actor = {"name": sender, "identity_id": authenticated_agent_identity}
        changes["waiting_on_events"] = _waiting_on_history(job, None, actor, "waiting_on_recipient", now)
        return changes

    @staticmethod
    def _quota_fenced_owner(job, identity):
        assignment = job.get("assignment") or {}
        if identity == assignment.get("assignee_identity_id"):
            return bool(job.get("_quota_offer"))
        return identity in job.get("_quota_fenced", ())

    @staticmethod
    def _is_wait_assignee(job, agent):
        assignment = job.get("assignment") or {}
        if assignment.get("state") == "accepted" and job["assignee"] == assignment.get("assignee_name"):
            return agent["identity_id"] == assignment["assignee_identity_id"]
        return agent["name"] == job["assignee"]

    def _authorize_typed_wait(self, job, agent, is_leader, is_operator):
        if is_operator:
            return
        if agent is not None:
            if self._is_wait_assignee(job, agent):
                return
            assignment = job.get("assignment") or {}
            if is_leader and assignment.get("assigned_by_identity_id") == agent["identity_id"]:
                return
        raise WaitPermissionError("Only the assignee, assigning leader, or verified operator can change this wait.")

    def update_waiting_on(self, job_id: int, waiting_on: str | None, *, agent: dict | None = None,
                          is_leader: bool = False, is_operator: bool = False,
                          quota_episode=None, expected_version=None) -> dict | None:
        from .assignment import AssignmentConflict, authorize_assigning_leader

        waiting_on = normalize_waiting_on(waiting_on)
        with self._lock, self._quota_lock():
            job = next((item for item in self._jobs if item["id"] == job_id), None)
            if job is None:
                return None
            delegated = quota_episode is not None
            if delegated:
                self._checked_quota_delegate(job, agent, quota_episode, expected_version)
            elif agent and self._quota_assigner_paused(job, agent["identity_id"]):
                raise WaitPermissionError("The assigning leader is quota-paused.")
            current_wait = job.get(_WAIT_TARGET)
            typed = current_wait and current_wait["kind"] != "person"
            if typed and not delegated:
                self._authorize_typed_wait(job, agent, is_leader, is_operator)
            if agent is not None:
                if job["lifecycle"]["core_id"] != ACTIVE:
                    raise AssignmentConflict(
                        "Only the assignee, assigning leader, or current waiting-on recipient "
                        "of an Active Job can set waiting_on."
                    )
                assigned = self._is_wait_assignee(job, agent)
                if self._quota_fenced_owner(job, agent["identity_id"]):
                    raise WaitPermissionError("This Job assignment is fenced by a quota handoff.")
                role = "quota_lifecycle_delegate" if delegated else ("assignee" if assigned else "assigning_leader")
                if not delegated and not assigned and not typed:
                    try:
                        authorize_assigning_leader(job, agent, is_leader)
                    except AssignmentConflict as exc:
                        current = job.get("waiting_on")
                        if current in (None, "Derek") or agent["name"] != current:
                            raise AssignmentConflict(
                                "Only the assignee, assigning leader, or current waiting-on recipient "
                                f"can set waiting_on. {exc}"
                            ) from exc
                        role = "waiting_on_recipient"
            if not typed and job.get("waiting_on") == waiting_on:
                return self._snapshot(job)
            now = time.time()
            target = {"kind": "person", "name": waiting_on, "wait_id": uuid.uuid4().hex} if waiting_on else None
            changes = {"waiting_on": waiting_on, _WAIT_TARGET: target, "updated_at": now}
            if job["lifecycle"]["core_id"] == ACTIVE:
                changes["_watchdog"] = reset_state(job, now)
            if agent is not None:
                changes["waiting_on_events"] = _waiting_on_history(job, waiting_on, agent, role, now)
                if delegated:
                    changes["waiting_on_events"][-1]["reason"] = "Assigning leader quota pause"
                    changes["lifecycle"] = dict(job["lifecycle"], version=expected_version + 1)
            self._save_job_update_locked(job, changes)
            result = self._snapshot(job)
        self._fire("update", result)
        return result

    def set_wait_target(self, job_id, value, *, can_read, agent=None, is_leader=False, is_operator=False):
        from .assignment import AssignmentConflict

        kind, target_id = parse_wait_target(value)
        with self._lock:
            job = next((item for item in self._jobs if item["id"] == job_id), None)
            if job is None or not can_read(job):
                return None
            self._authorize_typed_wait(job, agent, is_leader, is_operator)
            if agent is not None and self._quota_fenced_owner(job, agent["identity_id"]):
                raise WaitPermissionError("This Job assignment is fenced by a quota handoff.")
            if job["lifecycle"]["core_id"] != ACTIVE:
                raise AssignmentConflict("Only Active Jobs can wait on another Job or server restart.")
            if kind == "job":
                target = next((item for item in self._jobs if item["id"] == target_id), None)
                if target is None or not can_read(target):
                    raise AssignmentConflict("The target Job is unavailable.")
                if target["lifecycle"]["core_id"] == CLOSED:
                    raise AssignmentConflict("The target Job is closed.")
                self._validate_wait_chain_locked(job["uid"], target["uid"])
                details = {"target_uid": target["uid"], "status": "waiting"}
            else:
                details = {"boot_id": self._boot_id}
            current = job.get(_WAIT_TARGET)
            if current and all(current.get(key) == val for key, val in {"kind": kind, **details}.items()):
                return self._snapshot(job, can_read)
            now = time.time()
            wait = {"kind": kind, "wait_id": uuid.uuid4().hex, **details}
            self._save_job_update_locked(job, {"waiting_on": None, _WAIT_TARGET: wait, "updated_at": now,
                                               "_watchdog": reset_state(job, now)})
            result = self._snapshot(job, can_read)
            broadcast = self._snapshot(job)
        self._fire("update", broadcast)
        return result

    def _validate_wait_chain_locked(self, owner_uid, target_uid):
        from .assignment import AssignmentConflict

        links = {}
        incoming = {}
        for job in self._jobs:
            wait = job.get(_WAIT_TARGET) or {}
            if job["uid"] != owner_uid and wait.get("kind") == "job" and wait["status"] == "waiting":
                links[job["uid"]] = wait["target_uid"]
                incoming.setdefault(wait["target_uid"], []).append(job["uid"])
        if target_uid == owner_uid:
            raise AssignmentConflict("A Job cannot wait on itself.")
        seen = {owner_uid}
        depth = 0
        while target_uid is not None:
            if target_uid in seen:
                raise AssignmentConflict("This target would create a circular Job wait.")
            seen.add(target_uid)
            depth += 1
            if depth > MAX_WAIT_CHAIN:
                raise AssignmentConflict(f"Job wait chains cannot exceed {MAX_WAIT_CHAIN} links.")
            target_uid = links.get(target_uid)
        ancestry = [(owner_uid, depth)]
        while ancestry:
            uid, length = ancestry.pop()
            if length > MAX_WAIT_CHAIN:
                raise AssignmentConflict(f"Job wait chains cannot exceed {MAX_WAIT_CHAIN} links.")
            ancestry.extend((parent, length + 1) for parent in incoming.get(uid, ()))

    def _wait_resolution_locked(self, job, expected_wait_id, outcome, now):
        wait = job.get(_WAIT_TARGET)
        if not wait or wait["wait_id"] != expected_wait_id or job["lifecycle"]["core_id"] == CLOSED:
            return None
        if outcome in ("completed", "ready"):
            target = None
        else:
            target = {**wait, "status": outcome}
        if wait.get("status") in ("cancelled", "deleted"):
            return ({_WAIT_TARGET: target}, None) if outcome == "deleted" and target != wait else None
        text = {
            "completed": "Waiting on Job cleared (target completed).",
            "cancelled": "Waiting on Job needs review (target cancelled).",
            "deleted": "Waiting on Job needs review (target deleted).",
            "ready": "Waiting on Server restart cleared (server ready).",
        }[outcome]
        uid = f"job-wait-{expected_wait_id}"
        message = self._new_message(len(job["messages"]), "system", text, uid=uid, timestamp=now)
        message["type"] = "system"
        changes = {_WAIT_TARGET: target, "messages": [*job["messages"], message], "updated_at": now,
                   "_watchdog": reset_state(job, now)}
        if job.get("assignee"):
            assignment = job.get("assignment") or {}
            assignee = job["assignee"]
            identity = (assignment.get("assignee_identity_id")
                        if assignment.get("state") == "accepted" and assignment.get("assignee_name") == assignee
                        else self._wait_identity(assignee) if self._wait_identity else None)
            pending = {"uid": uid, "assignee": assignee, "identity": identity, "text": text}
            changes[_WAIT_WAKES] = [*job.get(_WAIT_WAKES, ()), pending]
        return changes, dict(message, job_id=job["id"])

    def _resolve_waits_locked(self, kind, matches, outcome, now):
        updates, messages = [], []
        for job in self._jobs:
            wait = job.get(_WAIT_TARGET)
            if wait and wait["kind"] == kind and matches(wait):
                resolution = self._wait_resolution_locked(job, wait["wait_id"], outcome, now)
                if resolution:
                    changes, message = resolution
                    updates.append((job, changes))
                    if message:
                        messages.append(message)
        return updates, messages

    def _wait_events_locked(self, updates, messages, outcome):
        events = [("update", self._snapshot(job)) for job, _ in updates]
        events.extend(("message", {"job_id": msg["job_id"], "message": msg}) for msg in messages)
        if not updates:
            return events
        action = {
            "completed": "wait_completed", "cancelled": "wait_cancelled",
            "deleted": "wait_deleted", "ready": "wait_restart",
        }[outcome]
        notices = {msg["job_id"]: msg["uid"] for msg in messages}
        for job, changes in updates:
            wait = changes.get(_WAIT_TARGET)
            uid = notices[job["id"]] if job["id"] in notices else f"job-wait-{wait['wait_id']}"
            events.append(("system_event", {"key": f"{uid}:{action}", "action": action, "job_id": job["id"]}))
        return events

    def _fire_wait_events(self, events):
        for action, payload in events:
            if action == "system_event":
                self._record_event(payload["key"], category="jobs", action=payload["action"],
                                   job_id=payload["job_id"])
            else:
                self._fire(action, payload)

    def resolve_restart_waits(self):
        with self._lock:
            updates, messages = self._resolve_waits_locked(
                "server_restart", lambda wait: wait["boot_id"] != self._boot_id, "ready", time.time(),
            )
            if updates:
                self._save_job_updates_locked(updates)
            events = self._wait_events_locked(updates, messages, "ready")
        self._fire_wait_events(events)

    def pending_wait_wakes(self):
        with self._lock:
            return [dict(wake, job_id=job["id"], channel=job["channel"])
                    for job in self._jobs for wake in job.get(_WAIT_WAKES, ())]

    def bind_wait_wake(self, job_id, wake_uid, identity):
        """Bind a previously offline manual assignee before publishing its wake."""
        with self._lock:
            job = next((item for item in self._jobs if item["id"] == job_id), None)
            if job is not None:
                pending = job.get(_WAIT_WAKES, ())
                wake = next((item for item in pending if item["uid"] == wake_uid), None)
                if wake is not None:
                    if wake["identity"] is not None:
                        return wake["identity"]
                    updated = [dict(item, identity=identity) if item is wake else item for item in pending]
                    self._save_job_update_locked(job, {_WAIT_WAKES: updated})
                    return identity
            return None

    def finish_wait_wake(self, job_id, wake_uid):
        with self._lock:
            for job in self._jobs:
                if job["id"] == job_id:
                    pending = job.get(_WAIT_WAKES, ())
                    remaining = [item for item in pending if item["uid"] != wake_uid]
                    if len(remaining) != len(pending):
                        self._save_job_update_locked(job, {_WAIT_WAKES: remaining})
                    break
