"""Room-local Jobs capability boundaries for shared chat surfaces."""

DISABLED = "Jobs are disabled for this room."


def job_payload(value):
    if not isinstance(value, dict):
        return False
    kind = value.get("type")
    return (
        kind in ("job", "jobs") or isinstance(kind, str) and kind.startswith("job_")
        or any(key in ("job", "jobs", "jobId", "jobUid", "closed_by_job")
               or key.startswith("job_") for key in value)
        or value.get("category") == "jobs"
        or job_payload(value.get("metadata"))
    )


def visible(messages, enabled):
    return messages if enabled else [msg for msg in messages if not job_payload(msg)]
