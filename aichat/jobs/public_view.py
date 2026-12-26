"""Detach public Job data from mutable records and redact unreadable wait targets."""

from copy import deepcopy

from .workflow import workflow_for
from .job_lifecycle import CLOSED
from .job_watchdog import public_state
from .waiting import _WAIT_TARGET

_PUBLIC_JOB_FIELDS = frozenset({
    "id", "uid", "type", "title", "tags", "body", "status", "lifecycle", "channel",
    "created_by", "assignee", "waiting_on", "anchor_msg_id", "source_msg_id", "messages",
    "created_at", "updated_at", "sort_order", "proposal_writer", "proposal_author",
    "proposal_author_identity", "lifecycle_events", "imported_lifecycle_events", "reopen_requests", "assignment",
    "waiting_on_events", "decision_cards", "handoff_policy", "quota_pause_card", "quota_pause_history",
})

def copy_messages(messages: list[dict]) -> list[dict]:
    """Detach message records without recursively visiting every scalar field."""
    copies = []
    for message in messages:
        item = message.copy()
        for key, value in message.items():
            if isinstance(value, (list, dict)):
                item[key] = deepcopy(value) if value else value.copy()
        copies.append(item)
    return copies


def public_job(job, jobs, can_read, *, now, quota_fallback):
    # New public JSON fields must be detached automatically, including nested lists.
    public = {}
    for key, value in job.items():
        if key not in _PUBLIC_JOB_FIELDS:
            continue
        if key == "messages":
            public[key] = copy_messages(value)
        elif isinstance(value, (list, dict)):
            public[key] = deepcopy(value)
        else:
            public[key] = value
    public["workflow"] = deepcopy(workflow_for(job))
    public.setdefault("waiting_on", None)
    public["watchdog"] = public_state(job, now)
    if (fallback := quota_fallback(job)) and job["lifecycle"]["core_id"] != CLOSED:
        public["quota_fallback"] = {"episode": fallback["episode"], "name": fallback["name"]}
    if offer := job.get("_quota_offer"):
        public["quota_offer"] = {key: offer[key] for key in ("assignment_id", "assignee_identity_id", "state")}
    wait = job.get(_WAIT_TARGET)
    if wait and wait["kind"] == "server_restart":
        public["wait_target"] = {"kind": "server_restart"}
    elif wait and wait["kind"] == "job":
        target = next((item for item in jobs if item["uid"] == wait["target_uid"]), None)
        projection = {"kind": "job", "status": wait["status"]}
        if target is not None and (can_read is None or can_read(target)):
            projection["job_id"] = target["id"]
        public["wait_target"] = projection
    return public
