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


def timeline(messages, enabled):
    """Retain inert links to historical Jobs without exposing their contents."""
    if enabled:
        return messages
    rows = []
    for msg in messages:
        if not job_payload(msg):
            rows.append(msg)
            continue
        meta = msg.get("metadata")
        if not isinstance(meta, dict):
            continue
        key = meta.get("job_id")
        if type(key) is not int or key <= 0:
            continue
        if msg.get("type") == "job_created" or (
            msg.get("type") == "job_proposal" and meta.get("status") == "accepted"
        ):
            row = {k: msg[k] for k in ("id", "uid", "channel", "timestamp", "time", "sender") if k in msg}
            rows.append(dict(row, type="job_created", text=f"Job #{key}", metadata={"job_id": key}))
    return rows
