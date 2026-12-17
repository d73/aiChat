"""Build the pre-wake response to an explicit /status request."""

import re
from datetime import datetime

from aichat.jobs.job_lifecycle import ACTIVE

STATUS_COMMAND = re.compile(r"^\s*/status(?:\s|$)", re.IGNORECASE)
TARGET = re.compile(r"@[\w-]+")
USAGE = "No status targets matched. Use /status for all agents or /status @agent for one."
DETAILS_PENDING = "Working · details pending"
WORKING_ACTIVITY_LABELS = {
    "running_command": "Working · running command",
    "reading_files": "Working · reading files",
    "editing_files": "Working · editing files",
    "searching": "Working · searching",
    "running_tests": "Working · running tests",
}
WAITING_FOR_APPROVAL = "Waiting for approval"
MANAGED_STATUS_LABELS = (
    "Working", "Idle", "Blocked on You", WAITING_FOR_APPROVAL, "Sign-in required",
    "Rate-Limited", "Status unavailable", "Check prior work",
    *WORKING_ACTIVITY_LABELS.values(),
)
AVAILABLE_MANAGED_STATUSES = (None, "Idle", "Working", *WORKING_ACTIVITY_LABELS.values())


def resolve_targets(text, roster, configured):
    """Use chat IDs, family aliases and @all from a single roster snapshot."""
    mentions = STATUS_COMMAND.sub("", text, count=1).lower().split() or ["@all"]
    if any(not TARGET.fullmatch(mention) for mention in mentions):
        return []
    targets = []
    registered = roster or {}
    named = {name: agent for name, agent in registered.items() if agent["state"] == "active"}
    for mention in mentions:
        name = mention[1:]
        if name == "all":
            targets.extend(sorted(named if roster is not None else configured))
        elif name in registered:
            targets.append(name)
        elif name in configured:
            family = [key for key, agent in named.items() if agent["base"] == name]
            targets.extend(sorted(family) or [name])
        else:
            return []
    return list(dict.fromkeys(targets))


def _job_ref(job, channel, *, include_title=False):
    ref = f"#{job['id']}"
    if include_title:
        ref += " · " + " ".join(job["title"].split())
    if job.get("channel") and job["channel"] != channel:
        ref += f" · #{job['channel']}"
    return ref


def _idle_label(idle_seconds):
    if idle_seconds is None:
        return "Idle"
    minutes = int(idle_seconds // 60)
    return f"Idle for {minutes} min" if minutes else "Idle for <1 min"


def _work_state(name, jobs, channel, presence):
    owned = [job for job in jobs if (job.get("assignee") or "").casefold() == name]
    stalled = next((job for job in owned if job.get("watchdog", {}).get("stalled")), None)
    if presence.needs_input:
        if stalled:
            return f"Awaiting your input · Stalled · {_job_ref(stalled, channel)}"
        return "Awaiting your input"
    waiting = next((job for job in owned if job.get("waiting_on")), None)
    if waiting:
        return f"Waiting on {waiting['waiting_on']} · {_job_ref(waiting, channel)}"
    incoming = next(
        (job for job in jobs if (job.get("waiting_on") or "").casefold() == name
         and (job.get("assignee") or "").casefold() != name),
        None,
    )
    if incoming:
        return f"Action needed on {_job_ref(incoming, channel)}"
    if stalled:
        return f"Stalled · {_job_ref(stalled, channel)}"
    if owned:
        job = owned[0]
        if presence.active is False:
            return f"{_idle_label(presence.idle_seconds)} · {_job_ref(job, channel)}"
        if presence.active is None:
            return f"Status unavailable · {_job_ref(job, channel)}"
        return f"Working on {_job_ref(job, channel, include_title=True)}"
    return None


def build_snapshot(targets, presence, visible_jobs, channel, *, quota_pauses=None, managed=None):
    """Return one line per target, plus the targets that need a follow-up."""
    jobs = sorted(
        (job for job in visible_jobs if job["lifecycle"]["core_id"] == ACTIVE),
        key=lambda job: (job.get("channel") != channel, job["id"]),
    )
    lines = []
    followups = []
    quota_pauses = quota_pauses or {}
    for name in targets:
        state = presence[name]
        pause = quota_pauses.get(name)
        if pause:
            reason = {"quota": "usage limit", "spend_limit": "monthly spend limit",
                      "both": "usage limit and monthly spend limit"}[pause["reason"]]
            label = f"Quota paused · {reason}"
            if retry := pause["retry_at"]:
                local = datetime.fromisoformat(retry.upper().replace("Z", "+00:00")).astimezone()
                label += f" · retries ~{local.strftime('%I:%M%p').lstrip('0').lower()}"
            fallback = next((job["quota_fallback"] for job in jobs
                             if (job.get("assignment") or {}).get("assigned_by") == name
                             and job.get("quota_fallback")), None)
            if fallback:
                label += f" · fallback leader: {fallback['name'] or 'unavailable'}"
            label += " · active Jobs preserved"
        elif not state.online:
            label = "Offline"
        elif (runtime := (managed or {}).get(name)) and runtime not in ("Working", "Idle"):
            label = runtime
        elif work := _work_state(name, jobs, channel, state):
            label = work
        elif runtime:
            label = runtime
        elif state.active is None:
            label = "Status unavailable"
        elif state.active:
            label = DETAILS_PENDING
            followups.append(name)
        else:
            label = _idle_label(state.idle_seconds)
        lines.append(f"{name} · {label}")
    return "\n".join(lines), followups
