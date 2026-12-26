"""Pinned Job workflows. Caller authorization remains separate from approval."""
import time

from .job_lifecycle import ACTIVE, CLOSED


def new_workflow(assignee, workflow="standard", reviewer=None, workflow_scope=None, workflow_policy_version=1):
    if workflow == "standard":
        if reviewer or workflow_scope:
            raise ValueError("Standard Jobs do not have reviewers or scope")
        reviewer = None
    elif workflow == "independent_review":
        if not isinstance(reviewer, str) or not reviewer.strip() or not assignee.strip():
            raise ValueError("Choose an assignee and a reviewer")
        reviewer = reviewer.strip()
        if reviewer.casefold() == assignee.strip().casefold():
            raise ValueError("The reviewer must differ from the assignee")
    else:
        raise ValueError("Unknown Job workflow")
    return dict(id=workflow, version=1, reviewer=reviewer, state="idle", history=[],
                requested_at=None, scope=workflow_scope, cycle=0, overdue=False,
                policy_version=workflow_policy_version)


def restored_workflow(assignee, archived):
    """Preserve the version and past reviews without trusting imported authorization."""
    if not isinstance(archived, dict) or archived.get("version") != 1:
        raise ValueError("Unsupported archived workflow")
    flow = new_workflow(assignee, archived.get("id"), archived.get("reviewer"),
                        archived.get("scope"), archived.get("policy_version", 1))
    history = archived.get("history", [])
    if not isinstance(history, list) or not all(isinstance(row, dict) for row in history):
        raise ValueError("Invalid review history")
    flow["history"] = [{k: row.get(k) for k in ("action", "actor", "time", "note")} for row in history]
    flow["cycle"] = sum(row.get("action") == "request" for row in history)
    return flow


def workflow_for(job):
    # A missing pin always means Standard v1, even if creation defaults change.
    return job["workflow"] if "workflow" in job else new_workflow("")


def actions(job, actor, *, can_close=False):
    if not actor or job["lifecycle"]["core_id"] != ACTIVE:
        return []
    flow = workflow_for(job)
    if flow["version"] != 1:
        return []
    if flow["id"] == "standard":
        return ["close"] if can_close else []
    if flow["id"] != "independent_review":
        return []
    if flow["state"] == "approved":
        return ["close"] if can_close else []
    if flow["state"] == "awaiting_review":
        if actor == flow["reviewer"] and actor.casefold() != job["assignee"].casefold():
            return ["request_changes", "approve"]
    elif actor == job["assignee"]:
        return ["request"]
    return []


def guard_changes(job, changes):
    flow = workflow_for(job)
    if flow["version"] != 1 or flow["id"] not in ("standard", "independent_review"):
        raise ValueError("Unsupported workflow version")
    if flow["id"] == "standard":
        return
    before = job["lifecycle"]["core_id"]
    after = changes.get("lifecycle", job["lifecycle"])["core_id"]
    if after == CLOSED and before != CLOSED and flow["state"] != "approved":
        raise ValueError("Independent approval required before closing")
    owner = changes.get("assignee", job["assignee"])
    if (owner != job["assignee"] or changes.get("title", job["title"]) != job["title"]
            or (before != after and after != CLOSED)):
        new_workflow(owner, flow["id"], flow["reviewer"])
        changes["workflow"] = dict(flow, state="idle", requested_at=None, overdue=False)
        if "lifecycle" not in changes:
            changes["lifecycle"] = dict(job["lifecycle"], version=job["lifecycle"]["version"] + 1)


class ReviewCommands:
    def review(self, job_id, *, job_uid, expected_version, actor, action, note="", identity=None):
        if not isinstance(note, str) or len(note) > 4000:
            raise ValueError("Review notes must be at most 4000 characters")
        with self._lock:
            job = next((j for j in self._jobs if j["id"] == job_id and j["uid"] == job_uid), None)
            if job is None:
                return None
            lifecycle = job["lifecycle"]
            if type(expected_version) is not int or expected_version != lifecycle["version"]:
                raise ValueError("Job changed. Refresh before reviewing")
            flow = workflow_for(job)
            if flow["id"] != "independent_review" or action not in actions(job, actor):
                raise PermissionError("Review action unavailable")
            bound = job.get("_worker_identity" if action == "request" else "_reviewer_identity")
            if bound and identity != bound:
                raise PermissionError("Review registration changed")
            assignment = job.get("assignment") or {}
            owner = assignment.get("assignee_identity_id")
            if identity and (self._quota_fenced_owner(job, identity)
                             or (action != "request" and owner == identity)
                             or (action == "request" and assignment.get("state") == "accepted"
                                 and assignment.get("assignee_name") == actor and owner != identity)):
                raise PermissionError("Review identity mismatch")
            now = time.time()
            state = {"request": "awaiting_review", "approve": "approved",
                     "request_changes": "changes_requested"}[action]
            event = dict(action=action, actor=actor, time=now, note=note.strip())
            updated = dict(flow, state=state, overdue=False, cycle=flow["cycle"] + int(action == "request"), history=[*flow["history"], event],
                           requested_at=now if action == "request" else flow["requested_at"])
            self._save_job_update_locked(job, dict(workflow=updated, updated_at=now,
                                         lifecycle=dict(lifecycle, version=expected_version + 1)))
            result = self._snapshot(job)
        self._fire("update", result)
        return result
