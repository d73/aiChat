"""Build the public fields of a trusted room activity event."""

from hashlib import sha256
import re

from dchatroom.common.channel_names import normalize_channel_name
from dchatroom.server.registry import chat_id_format_error


_EVENT_TEXT = {
    "server": {
        "ready": "Server is ready.",
        "stopped": "Server stopped cleanly.",
        "restart_requested": "Server restart requested.",
        "unexpected_exit": "The previous server process ended unexpectedly.",
    },
    "agents": {"registered": "Agent registered.", "reconnected": "Agents reconnected."},
    "jobs": {
        "watchdog_nudge": "Job watchdog sent a nudge.",
        "watchdog_snooze": "Job watchdog was snoozed.",
        "watchdog_reping": "Job watchdog sent another ping.",
        "watchdog_exhausted": "Job watchdog exhausted its attempts.",
        "wait_completed": "Job wait cleared after the target completed.",
        "wait_cancelled": "Job wait needs review after the target was cancelled.",
        "wait_deleted": "Job wait needs review after the target was deleted.",
        "wait_restart": "Job wait cleared after the server became ready.",
    },
    "away": {
        "set_manual": "Away turned on manually.",
        "set_idle": "Away turned on by the idle timer.",
        "cleared_activity": "Away cleared by activity.",
        "cleared_manual": "Away cleared manually.",
    },
    "rules": {"startup_imported": "Startup rules import accepted."},
    "schedules": {"dispatched": "Scheduled send dispatched.", "failed": "Scheduled send failed."},
    "channels": {"archived": "Channel archived.", "restored": "Channel restored."},
    "decision_mail": {
        "sent": "Decision email sent.", "resolved": "Decision email resolved.", "cleaned_up": "Decision email cleaned up.",
    },
}
_ACTORS = frozenset({"server", "operator", "agent", "watchdog", "scheduler", "decision_mail", "idle", "activity"})
SYSTEM_EVENT_UID_PREFIX = "system-event:"


def build_system_event(event_key, *, category, action, actor="server", job_id=None, decision_id=None,
                       channel=None, count=None, revision=None, agent=None, rules_import=None):
    if not isinstance(event_key, str) or not 0 < len(event_key) <= 512 or not event_key.strip():
        raise ValueError("A stable system event key is required.")
    if not all(isinstance(value, str) for value in (category, action, actor)):
        raise ValueError("Invalid system event category, action or actor.")
    text = _EVENT_TEXT.get(category, {}).get(action)
    if text is None or actor not in _ACTORS:
        raise ValueError("Invalid system event category, action or actor.")
    record = {"category": category, "action": action, "actor": actor}
    if (category, action) == ("rules", "startup_imported"):
        if (not isinstance(rules_import, dict)
                or rules_import.keys() != {"epoch", "added", "removed", "changed"}
                or any(type(value) is not int or not 0 <= value < 2**53 for value in rules_import.values())):
            raise ValueError("Invalid startup rules import counts.")
        record["rules_import"] = dict(rules_import)
        text = ("Startup rules import accepted at epoch {epoch}. "
                "Added {added}, removed {removed}, changed {changed}.").format(**rules_import)
    elif rules_import is not None:
        raise ValueError("Unexpected startup rules import counts.")
    if agent is not None:
        if (category, action) != ("agents", "registered") or chat_id_format_error(agent):
            raise ValueError("Invalid system event agent.")
        record["agent"] = agent
    for field, value, minimum, maximum in (
        ("job_id", job_id, 1, 2**53 - 1), ("decision_id", decision_id, 0, 2**53 - 1), ("count", count, 1, 100_000),
    ):
        if value is not None:
            if type(value) is not int or not minimum <= value <= maximum:
                raise ValueError(f"Invalid system event {field}.")
            record[field] = value
    if channel is not None:
        normalized = normalize_channel_name(channel)
        if normalized is None:
            raise ValueError("Invalid system event channel reference.")
        record["channel"] = normalized
    if revision is not None:
        if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-fA-F]{7,64}", revision):
            raise ValueError("Invalid system event revision.")
        record["revision"] = revision.lower()
    digest = sha256(f"{category}\0{action}\0{event_key}".encode("utf-8")).hexdigest()
    return SYSTEM_EVENT_UID_PREFIX + digest, text, record
