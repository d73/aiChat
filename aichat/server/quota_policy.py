"""Connect room presence and registry state to Jobs handoff rules."""

from aichat.jobs.job_service import select_quota_handoff_worker


def configure_handoffs(job_store, room_registry, producers, *, grace, clock, presence):
    def quota_fallback(job):
        assignment = job.get("assignment") or {}
        assigner = assignment.get("assigned_by_identity_id")
        pause = producers.pause(assigner)
        if pause is None:
            return None
        # Never select a replacement by title or hard-coded chat handle.
        return {"episode": pause["episode"], "identity_id": None, "name": None}

    def quota_policy_exclusions(job, blocked):
        policy = job["handoff_policy"]
        return blocked | set(policy["excluded"]) | {policy[key] for key in ("lead", "security", "qa")}

    def select_handoff(job, blocked):
        return select_quota_handoff_worker(
            room_registry.get_all(), required_subtype=job["handoff_policy"]["worker_subtype"],
            subtype_for=room_registry.verified_worker_subtype, excluded=quota_policy_exclusions(job, blocked),
            is_paused=producers.pause, capture_presence=presence.capture_status_presence,
        )

    def valid_handoff_reservation(job, offer, blocked):
        identity = offer["assignee_identity_id"]
        subtype = room_registry.verified_worker_subtype(offer["assignee_name"], identity, include_reclaimable=True)
        return identity not in quota_policy_exclusions(job, blocked) and subtype == job["handoff_policy"]["worker_subtype"]

    def accept_handoff(job, offer, blocked):
        identity = offer["assignee_identity_id"]
        name = offer["assignee_name"]
        return (
            valid_handoff_reservation(job, offer, blocked)
            and room_registry.is_active_identity(identity)
            and producers.pause(identity) is None and presence.is_online(name) and not presence.is_needs_input(name)
        )

    job_store.configure_quota_handoffs(
        producers, grace=grace,
        select=select_handoff, accept_recipient=accept_handoff, clock=clock,
        reservation_valid=valid_handoff_reservation, fallback=quota_fallback,
    )
