"""Validate and store session draft revisions from chat."""

import json
import re
import uuid
from typing import TYPE_CHECKING

from aichat.sessions.session_store import validate_session_template

if TYPE_CHECKING:
    from aichat.server.store import MessageStore


_draft_ref_re = re.compile(r'\[([a-f0-9]{8})\]')

def _resolve_draft_lineage(store: "MessageStore", text: str, channel: str) -> tuple[str, int]:
    """Check if a session draft block is a revision of an existing draft.

    Looks at the agent's own message text for a [draft_id] reference, and also
    scans recent channel messages for "revise session draft [XXXX]" requests.
    Returns (draft_id, revision). New drafts get a fresh id and revision=1.
    """
    # Check the message text itself for a draft_id reference
    ref_match = _draft_ref_re.search(text)
    ref_id = ref_match.group(1) if ref_match else None

    if not ref_id:
        # Also check recent messages for a "revise session draft [XXXX]" request
        recent = store.get_recent(count=20, channel=channel)
        for m in reversed(recent):
            m_text = m.get("text", "")
            if "revise session draft" in m_text.lower():
                ref_match = _draft_ref_re.search(m_text)
                if ref_match:
                    ref_id = ref_match.group(1)
                    break

    if ref_id:
        # Find the highest revision for this draft_id in existing messages
        max_rev = 0
        recent = store.get_recent(count=100, channel=channel)
        for m in recent:
            meta = m.get("metadata") or {}
            if meta.get("draft_id") == ref_id:
                max_rev = max(max_rev, meta.get("revision", 1))
        if max_rev > 0:
            return ref_id, max_rev + 1

    return str(uuid.uuid4())[:8], 1


def store_session_draft(store: "MessageStore", text: str, channel: str, sender: str, draft_source: str) -> None:
    # Check if this is a revision of an existing draft
    draft_id, revision = _resolve_draft_lineage(store, text, channel)

    try:
        draft_json = json.loads(draft_source)
        errors = validate_session_template(draft_json)
        if errors:
            store.add(
                "system",
                f"Session draft from {sender} has errors:\n" + "\n".join(f"- {e}" for e in errors),
                msg_type="session_draft",
                channel=channel,
                metadata={"draft_id": draft_id, "revision": revision, "proposed_by": sender,
                          "template": draft_json, "errors": errors, "valid": False},
            )
        else:
            draft_json.setdefault("id", f"draft-{draft_id}")
            store.add(
                "system",
                f"Session draft from {sender}: **{draft_json.get('name', '?')}**",
                msg_type="session_draft",
                channel=channel,
                metadata={"draft_id": draft_id, "revision": revision, "proposed_by": sender,
                          "template": draft_json, "errors": [], "valid": True},
            )
    except json.JSONDecodeError:
        store.add(
            "system",
            f"Session draft from {sender} contains invalid JSON.",
            msg_type="session_draft",
            channel=channel,
            metadata={"draft_id": draft_id, "revision": revision, "proposed_by": sender,
                       "errors": ["Invalid JSON in session block"], "valid": False},
        )
