"""Viewer-specific read models. Only display fields cross this boundary."""
import hashlib
import hmac
import json
import secrets
from collections.abc import Callable
from dataclasses import dataclass

_PAGE = 25
_KEY = secrets.token_bytes(32)
_EVENTS = {
    "start": "Started Job", "return_to_backlog": "Returned to backlog",
    "complete": "Completed Job", "cancel": "Cancelled Job", "reopen": "Reopened Job",
    "set_flags": "Changed flags", "quota_handoff": "Transferred assignment",
}


@dataclass(frozen=True)
class InspectionViewer:
    key: str
    can_read: Callable[[dict], bool]
    is_operator: bool = False
    agent: dict | None = None
    is_peer: bool = False


def summary(job):
    return dict(id=job["id"], title=job["title"], channel=job["channel"],
                status=job["lifecycle"]["core_id"])


def _history(job, assignment):
    rows = []

    def add(label, actor, when=None):
        rows.append(dict(label=label, actor=actor if isinstance(actor, str) else None,
                         time=when if type(when) in (int, float) else None))

    if job.get("created_at") is not None:
        add("Created Job", job.get("created_by"), job["created_at"])
    if assignment:
        add("Assigned Job", assignment.get("assigned_by"))
        if assignment.get("state") == "declined" and not assignment.get("invalidated"):
            add("Declined assignment", assignment.get("assignee_name"))
    for field in ("imported_lifecycle_events", "lifecycle_events"):
        for event in job.get(field, ()):
            name = event.get("actor_name")  # actor itself may be an identity ID
            label = _EVENTS.get(event.get("event"), "Changed Job state")
            if (event.get("event") == "start" and assignment.get("dispatch_id")
                    and event.get("operation_id") == assignment["dispatch_id"]):
                label, name = "Accepted assignment", assignment.get("assignee_name")
            add(label, name, event.get("time"))
    for event in job.get("waiting_on_events", ()):
        add("Changed wait" if event.get("new") else "Cleared wait",
            event.get("actor_name"), event.get("time"))
    return sorted(reversed(rows), key=lambda row: (row["time"] is not None, row["time"]), reverse=True)


def _wait(job, target):
    wait = job.get("wait_target")
    if not wait:
        return dict(kind="person", name=job["waiting_on"]) if job.get("waiting_on") else None
    if wait["kind"] == "server_restart":
        return dict(kind="server_restart")
    if target is None:
        return dict(kind="unavailable")
    return dict(kind="job", job_id=target["id"], title=target["title"], status=target["status"])


def inspect_snapshot(job, target, viewer, cursor):
    from .inspector_policy import allowed_actions

    assignment = job.get("assignment") or {}
    rows = _history(job, assignment)
    result = dict(summary=summary(job), wait=_wait(job, target),
                  assignment=dict(assignee=job.get("assignee"), assigned_by=assignment.get("assigned_by"),
                                  state=assignment.get("state")),
                  actions=list(allowed_actions(job, viewer)))
    # Stateless, process-local cursors expire on restart or any visible snapshot change.
    payload = json.dumps([viewer.key, job["uid"], job["lifecycle"]["version"],
                          assignment.get("assignment_id"), result, rows], sort_keys=True)
    digest = hashlib.sha256(payload.encode()).digest()

    def token(offset):
        return f"{offset}." + hmac.digest(_KEY, digest + str(offset).encode(), "sha256").hex()

    start = 0
    if cursor is not None:
        if not isinstance(cursor, str) or not cursor.isascii() or len(cursor) > 90:
            raise ValueError("Invalid cursor")
        start = int(cursor.partition(".")[0])
        if not 0 < start < len(rows) or start % _PAGE or not hmac.compare_digest(cursor, token(start)):
            raise ValueError("Stale or invalid cursor")
    end = start + _PAGE
    return dict(result, history=rows[start:end], next_cursor=token(end) if end < len(rows) else None)
