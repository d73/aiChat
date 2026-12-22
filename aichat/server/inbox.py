"""Actionable, unanswered operator mentions across retained room and Job history."""

import re

from aichat.common.mention_text import without_code


def _operator(message, username):
    return message.get("verified_operator") or (
        not message.get("sender_identity") and message.get("sender_kind") != "agent"
        and message.get("sender", "").casefold() == username.casefold()
    )


def _entry(message, channel, job_id=None):
    meta = message.get("metadata") if isinstance(message.get("metadata"), dict) else {}
    choices = []
    if message.get("type") == "suggestion" and job_id is not None:
        choices = ["Dismiss", "Accept"]
    elif message.get("type") == "decision" and job_id is None and (
        "job_reopen" in meta or not meta.keys() - {"choices", "resolved", "chosen"}
    ):
        choices = meta.get("choices") or []
    if not isinstance(choices, list) or not choices or not all(
        isinstance(choice, str) and choice.strip() for choice in choices
    ):
        return None
    return {
        "id": message["id"], "channel": channel, "job": job_id, "sender": message["sender"],
        "timestamp": message.get("timestamp") or 0, "time": message.get("time", ""),
        "summary": " ".join(message["text"].split())[:320], "choices": choices,
        "reopen": meta.get("job_reopen"),
    }


def unanswered(messages, jobs, username):
    mention = re.compile(rf"(?<![\w@])@{re.escape(username)}(?![\w-])", re.I)

    def pending(msg):
        meta = msg.get("metadata") if isinstance(msg.get("metadata"), dict) else {}
        return (not msg.get("deleted") and not msg.get("resolved")
                and not meta.get("resolved") and not meta.get("chosen") and not meta.get("closed_by_job")
                and "@" in (msg.get("text") or "") and mention.search(without_code(msg["text"])))

    result = {}
    for msg in messages:
        if msg.get("deleted") or msg.get("type", "chat") not in ("chat", "decision"):
            continue
        if _operator(msg, username):
            result.pop(msg.get("reply_to"), None)
        elif msg.get("channel") != "system" and pending(msg):
            if entry := _entry(msg, msg.get("channel") or "general"):
                result[msg["id"]] = entry
    items = list(result.values())
    for job in jobs:
        # A later operator post answers preceding mentions in this thread only.
        for msg in reversed(job.get("messages", [])):
            if msg.get("deleted"):
                continue
            if _operator(msg, username):
                break
            if pending(msg) and (entry := _entry(msg, job["channel"], job["id"])):
                items.append(entry)
    return sorted(items, key=lambda item: item["timestamp"])
