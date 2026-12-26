"""Read-only hints for the Job inspector. Commands recheck authorization."""

from aichat.common.channel_names import is_system_channel
from .job_lifecycle import ACTIVE, CLOSED, TODO
from .waiting import Waiting


def allowed_actions(job, viewer) -> list[str]:
    """Use the visible Job before identity redaction. Never dispatch commands."""
    lifecycle = job["lifecycle"]
    core = lifecycle["core_id"]
    if core not in (TODO, ACTIVE, CLOSED) or is_system_channel(job["channel"]):
        return []
    if viewer.is_operator:
        if core == TODO:
            return ["Reply", "Start Job", "Cancel Job"]
        if core == ACTIVE:
            return ["Reply", "Change wait", "Close Job", "Return to backlog", "Cancel Job"]
        requests = job.get("reopen_requests") or []
        pending = (requests and requests[-1]["status"] == "pending"
                   and requests[-1]["job_version"] == lifecycle["version"])
        if lifecycle.get("close_outcome") == "completed":
            return ["Decide reopen"] if pending else ["Request reopen"]
        return []

    agent = viewer.agent
    if not agent or not agent.get("identity_id") or not agent.get("name") or core == CLOSED:
        return []
    identity = agent["identity_id"]
    assignment = job.get("assignment") or {}
    state = assignment.get("state")
    owner = identity == assignment.get("assignee_identity_id")
    assigner = viewer.is_peer and identity == assignment.get("assigned_by_identity_id")
    fenced = Waiting._quota_fenced_owner(job, identity) or (owner and job.get("quota_offer"))
    actions = [] if fenced else ["Reply"]
    if identity == assignment.get("assigned_by_identity_id") and job.get("quota_fallback"):
        return actions
    if core == TODO:
        if owner and not assignment.get("invalidated") and Waiting._assignment_is_pending(job):
            actions.extend(["Accept", "Decline"])
        if assigner and state in ("pending", "declined"):
            actions.append("Reassign")
        return actions

    target = job.get("_wait_target") or job.get("wait_target") or {}
    recipient = (target.get("kind", "person") == "person"
                 and agent["name"] == job.get("waiting_on") != "Derek")
    if not fenced and (Waiting._is_wait_assignee(job, agent) or assigner or recipient):
        actions.append("Change wait")
    if viewer.is_peer and state != "pending":
        actions.append("Close Job")
    return actions
