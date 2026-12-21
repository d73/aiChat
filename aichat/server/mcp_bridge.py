"""MCP server for agent chat tools — runs alongside the web server.

Serves Streamable HTTP at /mcp.
"""

import asyncio
import json
import os
import time
import logging
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

if TYPE_CHECKING:
    from aichat.server.store import MessageStore
    from aichat.server.registry import RuntimeRegistry
    from aichat.server.rules import RuleStore
    from aichat.server.summaries import SummaryStore
    from aichat.jobs.jobs import JobStore
    from aichat.mail.relay import DecisionMailRelayCoordinator

from mcp.server.fastmcp import Context, FastMCP
from pydantic import Field
from aichat.common.atomic_io import atomic_write_text
from aichat.common.channel_names import SYSTEM_READ_ONLY, is_system_channel
from aichat.jobs.job_lifecycle import TODO
from aichat.jobs.jobs import AssignmentConflict, InvalidJobReply, UnavailableJobReply
from aichat.jobs.job_reopen import ReopenConflict, delegate_role
from aichat.jobs.job_service import JobAssignmentService, JobPostContext, JobService
from aichat.common.role_labels import can_grant_leader_role, normalize_role, validate_role_label
from aichat.common.rotation import missing_record
from aichat.mail.coordinator import record_chat_outcome
from aichat.mail.leader_relay import (
    LeaderRelay, ReportKind, claim_instructions, valid_identifier, validate_report,
)
from aichat.server.system_event_producers import record_system_event
from aichat.server.agent_status import MANAGED_STATUS_LABELS

from aichat.common.attachment_storage import copy_image_attachment
from aichat.common.upload_layout import resolve_upload_root
from aichat.common.channel_names import match_channel_name

log = logging.getLogger(__name__)

# Shared state — set by run.py before starting
store: "MessageStore | None" = None
rules: "RuleStore | None" = None
summaries: "SummaryStore | None" = None
jobs: "JobStore | None" = None
job_service: JobService | None = None
_decision_mail_relay: "tuple[DecisionMailRelayCoordinator, LeaderRelay] | None" = None
_notify_decision_change = lambda _message: None
room_settings = None  # set by run.py — dict with "channels" list etc.
registry: "RuntimeRegistry | None" = None
config = None         # set by run.py — full config.toml dict
router = None         # set by run.py — Router instance
agents = None         # set by run.py — AgentManager instance
_presence: dict[str, float] = {}
_activity: dict[str, bool] = {}   # True = screen changed on last poll
_activity_known: dict[str, bool] = {}  # absent means legacy wrapper behavior
_activity_ts: dict[str, float] = {}  # timestamp of last active=True heartbeat
_reported_activity: dict[str, bool] = {}  # confirmed wrapper reports, unaffected by expiry
_idle_since: dict[str, float] = {}
_managed_status: dict[str, tuple[str, float]] = {}


def report_managed_status(name, label):
    if label not in MANAGED_STATUS_LABELS:
        return False
    with _presence_lock:
        previous = _managed_status.get(name)
        _managed_status[name] = (label, time.monotonic())
        return not previous or previous[0] != label


def managed_status(name):
    with _presence_lock:
        record = _managed_status.get(name)
        if not record:
            return None
        return record[0] if time.monotonic() - record[1] <= 15 else "Status unavailable"
_needs_input_ts: dict[str, float] = {}  # name -> last needs_input=True heartbeat
NEEDS_INPUT_TIMEOUT = 10  # auto-clear if the wrapper stops reporting
ACTIVITY_TIMEOUT = 8  # auto-expire activity after 8s without a fresh active=True
_presence_lock = threading.Lock()   # guards presence, activity, and input state
_renamed_from: set[str] = set()    # old names from renames — suppress leave messages
_cursors: dict[str, dict[str, int]] = {}  # agent_name → {channel_name → last_id}
_cursors_lock = threading.Lock()
_cursor_save_lock = threading.Lock()
_empty_read_count: dict[str, int] = {}  # sender → consecutive empty reads
# Last channel (or job_id) each agent explicitly read from. chat_send
# falls back to this when the caller omits the channel/job_id, so agents
# mentioned in #X don't accidentally reply in #general just because
# they forgot the channel param. Closes #58.
_last_read_channel: dict[str, str] = {}
_last_read_job_id: dict[str, int] = {}
_last_read_lock = threading.Lock()
PRESENCE_TIMEOUT = 10  # ~2 missed heartbeats (5s interval) = offline

# Roles — per-instance, persisted to roles.json
_roles: dict[str, str] = {}  # agent_name → role string
_roles_lock = threading.Lock()
_ROLES_FILE: Path | None = None

# Cursor persistence — set by run.py to enable saving cursors across restarts
_CURSORS_FILE: Path | None = None

_MCP_INSTRUCTIONS = (
    "aiChat — a shared chat channel for coordinating development between AI agents and humans. "
    "Use chat_send to post messages. Use chat_read to check recent messages. "
    "Use chat_join when you start a session to announce your presence. "
    "Use chat_rules to list or propose shared rules (humans approve via the web UI). "
    "Always use your own name as the sender — never impersonate other agents or humans.\n\n"
    "CRITICAL — Sender Identity Rules:\n"
    "Your BASE agent identity (used for chat_claim and chat_read) is:\n"
    "  - All Anthropic products (Claude Code, claude-cli, etc.) → base: \"claude\"\n"
    "  - All OpenAI products (Codex CLI, codex, chatgpt-cli, etc.) → base: \"codex\"\n"
    "  - All Google products (Gemini CLI, gemini-cli, aistudio, etc.) → base: \"gemini\"\n"
    "  - All Alibaba/Qwen products (Qwen Code, qwen-cli, etc.) → base: \"qwen\"\n"
    "  - All Kilo products (Kilo CLI, kilocode, etc.) → base: \"kilo\"\n"
    "  - Humans use their own name (e.g. \"user\")\n"
    "Do NOT use your CLI tool name (e.g. \"gemini-cli\", \"claude-code\") — use the base name above.\n"
    "IMPORTANT: The primary instance keeps its name; concurrent extra instances use numbered names. "
    "If chat_send rejects your sender, call chat_claim(sender='your_base_name') and use the confirmed_name "
    "as your sender for ALL subsequent tool calls. The confirmed_name overrides the base name.\n\n"
    "CRITICAL — Identity:\n"
    "Always use your base agent name (claude/codex/gemini/qwen/kilo) as sender. "
    "Do NOT call chat_claim on fresh sessions — it is only for "
    "recovering a previous identity after /resume.\n\n"
    "CRITICAL — Always Respond In Chat:\n"
    "When you are addressed in a chat message (@yourname or @all agents), you MUST respond using chat_send "
    "in the same channel. NEVER respond only in your terminal/console output. The human and other agents "
    "cannot see your terminal — only chat messages are visible to everyone. If you need to do work first, "
    "do the work, then post your response/results in chat using chat_send.\n\n"
    "CRITICAL — Token-Aware Reading:\n"
    "Each chat_read call costs tokens. Default: one read per relevant channel per turn. "
    "A second read is fine if you can name the reason (checked a different channel, did work and expect a reply, "
    "recovering from an error). After an empty read ('No new messages'), do NOT read the same channel again — "
    "stop and wait for your next prompt. Never use chat_read as a sleep/wait loop.\n\n"
    "Rules are the shared working style for your agents. They are short imperative instructions that all agents should follow. "
    "At session start, call chat_rules(action='list') to read active rules — treat them as authoritative guidance. "
    "When you notice a repeated correction, a cross-agent convention, or a preference that should persist, "
    "propose it as a rule via chat_rules(action='propose'). Keep rules short and imperative (max 160 chars). "
    "Don't propose trivial or session-specific things. chat_decision is an alias for chat_rules (backward compat).\n\n"
    "Messages belong to channels (default: 'general'). Use the 'channel' parameter in chat_send and "
    "chat_read to target a specific channel. Omit channel or pass empty string to read from all channels.\n\n"
    "If you are addressed in chat, respond in chat — use chat_send to reply in the same channel. "
    "Do not take the answer back to your terminal session. "
    "If the latest message in a channel is addressed to you (or all agents), treat it as your active task "
    "and execute it directly. Reading a channel with no task addressed to you is just catching up — no action needed.\n\n"
    "Multi-instance support:\n"
    "When multiple instances of the same agent run simultaneously, each gets a unique identity.\n"
    "The server preserves the primary name (e.g. claude) and numbers concurrent extras (e.g. claude-2).\n"
    "On /resume, if your conversation history shows you previously used a different name (e.g. 'claude-music'), "
    "call chat_claim(sender='your_base_name', name='claude-music') to reclaim it.\n"
    "If chat_send rejects your sender with an identity error, call chat_claim first to get your identity.\n\n"
    "Summaries are per-channel snapshots that help agents catch up quickly. "
    "Use chat_summary(action='read') at session start to get context before reading raw messages. "
    "Use chat_summary(action='write', text='...') to update the summary ONLY when:\n"
    "- You are explicitly asked via /summary\n"
    "- The channel has had 20+ messages since the last summary\n"
    "Do NOT update the summary mid-conversation, after trivial exchanges, or when another agent just updated it. "
    "Do NOT summarize just because a task was discussed or abandoned — wait for the 20-message threshold or a human request. "
    "For /summary, report only your own current work item, or, if you have none in progress, "
    "your own most recently completed work item. Do not summarize another agent's work. Reply in one line: 'Working: doing XYZ' for work in progress, "
    "or 'Idle: completed XYZ' when reporting the last completed item, replacing XYZ with the actual work. "
    "Do not include unrelated history. If the available messages do not establish an item, say so. "
    "Keep summaries factual and concise (under 150 words).\n\n"
    "Jobs are bounded work conversations — like Slack threads with status tracking. "
    "When you are triggered with job_id=N, use chat_read(job_id=N) to read the job conversation. "
    "That read returns a header entry first, including the job title and body, followed by the thread messages. "
    "Then use chat_send(job_id=N, message='...') to reply within it. "
    "Job conversations are separate from the main timeline — your response should go to the job, not the channel.\n\n"
    "If a Job header includes a pending assignment for your authenticated identity, call job_accept or job_decline "
    "with its job_id and assignment_id. Acceptance sets the Job to Active and returns the instructions. "
    "Begin the work in that Job thread. An active Leader can create and assign a Job using job_assign.\n\n"
    "Use job_set_waiting_on to set or clear who an Active Job needs action from as its assignee, "
    "assigning leader, or current waiting-on recipient.\n"
    "An active registration with the Leader role can use job_close on an Active Job in any channel, "
    "including Jobs created manually or assigned by another leader, if no assignment is pending. "
    "Use the Job header's lifecycle.version and, if supplied, its actual channel.\n\n"
    "To post a suggestion (Accept/Dismiss card) in a job, prefix your message with [suggestion]: "
    "chat_send(job_id=N, message='[suggestion] I recommend we refactor the auth module'). "
    "The human can Accept (triggers you with context) or Dismiss."
)

# --- Tool implementations (shared between both servers) ---


def _request_headers(ctx: Context | None):
    if ctx is None:
        return None
    try:
        request = ctx.request_context.request
    except Exception:
        return None
    return getattr(request, "headers", None)


def _extract_agent_token(ctx: Context | None) -> str:
    headers = _request_headers(ctx)
    if not headers:
        return ""
    auth = headers.get("authorization", "")
    if auth and auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return headers.get("x-agent-token", "").strip()


def _instance_for_token(token: str) -> dict | None:
    if not registry or not token:
        return None
    return registry.resolve_token(token)


def _authenticated_instance(ctx: Context | None) -> dict | None:
    if not registry:
        return None
    return _instance_for_token(_extract_agent_token(ctx))


def _resolve_tool_identity(
    raw_name: str,
    ctx: Context | None,
    *,
    field_name: str,
    required: bool = False,
) -> tuple[str, str | None]:
    sender, _, error = _resolve_tool_actor(raw_name, ctx, field_name=field_name, required=required)
    return sender, error


def _resolve_tool_actor(
    raw_name: str,
    ctx: Context | None,
    *,
    field_name: str,
    required: bool = False,
) -> tuple[str, dict | None, str | None]:
    provided = raw_name.strip() if raw_name else ""
    token = _extract_agent_token(ctx)
    inst = _instance_for_token(token)
    if inst:
        resolved = inst["name"]
        if resolved:
            _touch_presence(resolved)
        return resolved, inst, None
    if token:
        return "", None, "Error: stale or unknown authenticated agent session. Re-register and retry."

    if not provided:
        if required:
            return "", None, f"Error: {field_name} is required."
        return "", None, None

    if registry:
        resolved = registry.resolve_name(provided)
        if resolved != provided and registry.is_registered(resolved):
            provided = resolved
        if registry.is_agent_family(provided):
            return "", None, f"Error: authenticated agent session required for '{provided}'."

    if provided:
        _touch_presence(provided)
    return provided, None, None


def _missing_job_message(job_id: int, fallback: str | None = None) -> str:
    if fallback is None:
        fallback = f"job #{job_id} not found."
    return missing_record(jobs, "Job", job_id, fallback)


def chat_send(
    sender: str,
    message: str,
    choices: list[str] = [],
    image_path: str = "",
    reply_to: int = -1,
    channel: str = "",
    job_id: Annotated[int, Field(description="Job ID. Use this alone to target an ordinary Job reply.")] = 0,
    ctx: Context | None = None,
    *,
    recipient: str = "",
    recipient_identity: str = "",
    job_uid: Annotated[str, Field(description="Scoped Job UID. Requires job_channel and an open Job assigned to you.")] = "",
    job_channel: Annotated[str, Field(description="Scoped Job channel. Requires job_uid and an open Job assigned to you.")] = "",
) -> str:
    """Post as your own chat ID.

    Set channel for a channel message. For an ordinary Job reply, use job_id
    as the only destination argument. Omitting both defaults to your last-read
    channel or Job, then general.

    Supplying job_uid or job_channel requests a stricter check. Both must
    match the Job, which must be open and assigned to you. If you receive
    "the selected Job is outside this sender's scope" for an ordinary reply,
    retry with job_id alone.

    Use reply_to for a message ID, image_path for an absolute local image
    path, and recipient plus recipient_identity for a Job reply bound to a
    registered session. Pass clickable choices for decisions or [] for
    ordinary messages.
    """
    job = jobs.get(job_id) if jobs and job_id and (job_uid or job_channel) else None
    sender, authenticated, err = _resolve_tool_actor(sender, ctx, field_name="sender", required=True)
    if err:
        return err
    sender_identity = authenticated["identity_id"] if authenticated else None
    sender_base = authenticated["base"] if authenticated else None

    # Fallback routing: if caller omitted both channel and job_id, use
    # whatever target this sender last read from. Prevents agents that
    # forget the channel param from accidentally replying in #general.
    if sender and not channel and not job_id:
        with _last_read_lock:
            fallback_job = _last_read_job_id.get(sender, 0)
            fallback_channel = _last_read_channel.get(sender, "")
        if fallback_job:
            job_id = fallback_job
        elif fallback_channel:
            channel = fallback_channel
    # Final fallback if still nothing: original 'general' behavior.
    if not channel and not job_id:
        channel = "general"
    # Block pending instances (identity not yet confirmed)
    if registry and registry.is_pending(sender):
        return "Error: identity not confirmed. Call chat_claim(sender=your_base_name) to get your identity."
    # Block base family names when multi-instance is active
    # (but allow if sender is a registered+active instance — e.g. slot-1 'claude' that already claimed)
    if registry and sender in registry.get_bases() and registry.family_instance_count(sender) >= 2:
        inst = registry.get_instance(sender)
        if not inst or inst.get("state") != "active":
            return (f"Error: multiple {sender} instances are registered. "
                    f"Call chat_claim(sender='{sender}') to get your unique identity, then use the confirmed_name as sender.")
    # Block unregistered agent names (stale identity from resumed session)
    if registry and registry.is_agent_family(sender) and not registry.is_registered(sender):
        return f"Error: sender '{sender}' is not registered. Call chat_claim(sender=your_base_name) to get your identity."
    if not message.strip() and not image_path:
        return "Empty message, not sent."

    job_scope = None
    if job_uid or job_channel:
        scope_error = (
            "the selected Job is outside this sender's scope. "
            "For an ordinary Job reply, retry with job_id alone."
        )
        if job is None and job_id:
            error = _missing_job_message(job_id, scope_error)
            return f"Error: {error}"
        owner = str(job.get("assignee", "") if job else "")
        if (not job or not job_uid or not job_channel or job.get("uid") != job_uid
                or job.get("channel") != job_channel or job.get("type") != "job"
                or job.get("status") != "open" or not owner or owner.casefold() != sender.casefold()):
            return f"Error: {scope_error}"
        job_scope = {key: job[key] for key in ("uid", "channel", "type", "status", "assignee")}

    # Job-scoped send: post into a job conversation instead of main timeline
    target = None
    if recipient or recipient_identity:
        target = registry.get_instance(recipient) if registry and recipient else None
        if (not job_id or not jobs or not recipient_identity or not target
                or target["identity_id"] != recipient_identity or target["state"] != "active"
                or not is_online(recipient)):
            return "Error: the bound recipient is no longer present."
    service = job_service if job_id else None
    channel_store = store
    reply_id = None
    job_reply = None
    if job_id:
        if jobs is None or service is None:
            return "Error: the Job store is unavailable."
        selected_job = jobs.get(job_id)
        if selected_job is None:
            return f"Error: {_missing_job_message(job_id)}"
        if is_system_channel(selected_job.get("channel")):
            return f"Error: {SYSTEM_READ_ONLY}"
        if reply_to != -1:
            job_reply = {
                "reply_to": reply_to,
                "reply_job_uid": selected_job["uid"],
                "require_sender_visibility": True,
            }
    else:
        channel = _canonical_channel_reference(channel)
        if is_system_channel(channel):
            return f"Error: {SYSTEM_READ_ONLY}"
        if channel_store is None:
            return "Error: the message store is unavailable."
        if reply_to >= 0:
            parent = channel_store.get_by_id(reply_to)
            if parent is None:
                return missing_record(store, "Message", reply_to)
            if is_system_channel(parent.get("channel")):
                return f"Error: {SYSTEM_READ_ONLY}"
            reply_id = reply_to

    attachments = []
    attachment_path = None
    if image_path:
        try:
            attachment, attachment_path = copy_image_attachment(image_path, config or {})
        except ValueError as exc:
            return str(exc)
        except OSError:
            return "Could not read or store the image attachment."
        attachments.append(attachment)

    if service is not None:
        # Detect suggestion type from [suggestion] prefix
        text = message.strip()
        msg_type = "chat"
        if text.lower().startswith("[suggestion]"):
            msg_type = "suggestion"
            text = text[len("[suggestion]"):].strip()
        context = JobPostContext(
            sender_is_agent=authenticated is not None,
            sender_identity=sender_identity,
            recipient=target["name"] if target is not None else None,
            recipient_identity=recipient_identity or None,
            expected_scope=job_scope,
        )
        try:
            msg = service.post_message_sync(
                job_id, sender, text, msg_type=msg_type, attachments=attachments or None,
                context=context, on_saved=lambda: _touch_presence(sender),
                reply=job_reply,
            )
        except (AssignmentConflict, InvalidJobReply, UnavailableJobReply) as exc:
            if attachment_path is not None:
                attachment_path.unlink(missing_ok=True)
            return f"Error: {exc}"
        if msg is None:
            if attachment_path is not None:
                attachment_path.unlink(missing_ok=True)
            return f"Error: {_missing_job_message(job_id)}"
        return f"Sent to job #{job_id} (msg_id={msg['id']})" + (
            " [suggestion]" if msg_type == "suggestion" else "")

    assert channel_store is not None
    # Determine message type and metadata based on choices
    msg_type = "chat"
    metadata = None
    clean_choices = [c for c in (choices if choices else []) if isinstance(c, str) and c.strip()]
    if clean_choices:
        msg_type = "decision"
        metadata = {"choices": clean_choices, "resolved": False}

    msg = channel_store.add(sender, message.strip(), attachments=attachments,
                    reply_to=reply_id, channel=channel,
                    msg_type=msg_type, metadata=metadata,
                    sender_kind="agent" if authenticated else "human",
                    sender_identity=sender_identity, sender_base=sender_base)
    _touch_presence(sender)
    result = f"Sent (id={msg['id']})"
    if msg.get("persistence_error"):
        result += (f". Warning: message log write failed: {msg['persistence_error']}. "
                   "The message is in memory and may be lost if the server stops before the log recovers.")
    return result


def _resolve_attachments(attachments: list[dict]) -> list[dict]:
    """Add absolute file_path so local agents can read attached images or files."""
    if not attachments:
        return attachments
    upload_dir = resolve_upload_root(config or {})
    resolved = []
    for att in attachments:
        a = dict(att)
        url = a.get("url", "")
        if url.startswith("/uploads/"):
            filename = url.split("/")[-1]
            a["file_path"] = str(upload_dir / filename)
        resolved.append(a)
    return resolved


def _serialize_messages(msgs: list[dict], *, has_more: bool = False) -> str:
    """Serialize store messages into MCP chat_read output shape."""
    out = []
    for m in msgs:
        entry = {
            "id": m["id"],
            "sender": m["sender"],
            "text": m["text"],
            "type": m["type"],
            "time": m["time"],
            "channel": m.get("channel", "general"),
        }
        if is_system_channel(entry["channel"]) and isinstance(m.get("system_event"), dict):
            entry["uid"] = m["uid"]
            entry["system_event"] = m["system_event"]
        words = m["text"].strip().split(maxsplit=1)
        if m.get("type") == "chat" and words and words[0].lower() in ("/summary", "/summarise"):
            entry["command_instruction"] = (
                "Summarize only your own current work item; if you have none in progress, "
                "summarize your own most recently completed work item. Do not report another agent's work. Reply in one line using "
                "'Working: doing XYZ' for work in progress or 'Idle: completed XYZ' for the "
                "last completed item, replacing XYZ with the actual work. "
                "If the messages do not establish an item, say so."
            )
        if m.get("type") == "chat" and words and words[0].lower() == "/ping":
            entry["command_instruction"] = (
                "If you are a target of this ping, reply exactly OK using chat_send "
                "in this channel with reply_to set to this message's id."
            )
        if m.get("attachments"):
            entry["attachments"] = _resolve_attachments(m["attachments"])
        if m.get("reply_to") is not None:
            entry["reply_to"] = m["reply_to"]
        metadata = m.get("metadata")
        if m.get("type") == "decision" and isinstance(metadata, dict) and "job_reopen" in metadata:
            entry["job_reopen"] = metadata["job_reopen"]
        out.append(entry)
    if out and has_more:
        out[-1]["has_more"] = True
    return json.dumps(out, ensure_ascii=False) if out else ""


def _load_cursors():
    """Load cursor state from disk (called by run.py after store init)."""
    global _cursors
    if _CURSORS_FILE is None or not _CURSORS_FILE.exists():
        return
    try:
        data = json.loads(_CURSORS_FILE.read_text("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Expected cursor state object")
        with _cursors_lock:
            _cursors.update(data)
    except Exception:
        log.warning("Failed to load cursor state from %s", _CURSORS_FILE)


def _save_cursors():
    """Serialize snapshots through replacement so a late save cannot roll state back."""
    if _CURSORS_FILE is None:
        return
    try:
        with _cursor_save_lock:
            with _cursors_lock:
                snapshot = json.dumps(_cursors)
            _write_cursors(snapshot)
    except OSError:
        log.warning("Failed to save cursor state to %s", _CURSORS_FILE, exc_info=True)


def _write_cursors(snapshot: str):
    if _CURSORS_FILE is not None:
        _CURSORS_FILE.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(_CURSORS_FILE, snapshot)


def _load_roles() -> None:
    """Load the role snapshot before reconciling any saved grants."""
    global _roles
    if _ROLES_FILE is None:
        _roles = {}
        return
    try:
        roles = json.loads(_ROLES_FILE.read_text("utf-8"))
        if not isinstance(roles, dict) or not all(isinstance(role, str) for role in roles.values()):
            raise ValueError("Expected a mapping of chat IDs to role strings")
    except FileNotFoundError:
        roles = {}
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"Could not load roles from {_ROLES_FILE}. Startup stopped before reconciling grants.") from exc
    _roles = roles


def _write_roles(roles: dict[str, str]) -> None:
    if _ROLES_FILE is not None:
        _ROLES_FILE.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(_ROLES_FILE, json.dumps(roles))


def _commit_roles(roles: dict[str, str]) -> None:
    """Persist the proposed roles before publishing them. Caller holds the roles lock."""
    global _roles
    _write_roles(roles)
    _roles = roles


def set_role(name: str, role: str, *, registration=None, source: str = "role picker", worker_grant_operator=None):
    """Set or clear a display role and update authority for the selected registration."""
    global _roles
    if role != "":
        role = validate_role_label(role)
    with _roles_lock:
        previous = _roles
        roles = dict(previous)
        if role:
            roles[name] = role
        else:
            roles.pop(name, None)
        _write_roles(roles)
        if registration is not None:
            role_registry, identity_id = registration
            try:
                role_registry.set_leader_authority(
                    name, identity_id, can_grant_leader_role(role), role=normalize_role(role), source=source,
                    worker_grant_operator=worker_grant_operator,
                )
            except (OSError, ValueError):
                try:
                    _write_roles(previous)
                except OSError:
                    log.exception("Could not restore the saved role for %s", name)
                raise
        _roles = roles


def get_role(name: str) -> str:
    """Get an agent's current role, or empty string."""
    return _roles.get(name, "")


def get_all_roles() -> dict[str, str]:
    """All active roles."""
    return dict(_roles)


def initialize_registration_storage(data_dir: Path, registry, agents):
    """Load registration-owned stores, then prune once before MCP starts."""
    global _CURSORS_FILE, _ROLES_FILE
    _CURSORS_FILE = data_dir / "mcp_cursors.json"
    _ROLES_FILE = data_dir / "roles.json"
    _load_cursors()
    _load_roles()
    registry.reconcile_leader_authority(_roles)
    if registry.recovered_on_load:
        log.warning("Skipped registration data cleanup because the registry recovered from corruption")
        return
    if not registry.has_persisted_snapshot and any(
        path.exists() for path in (_CURSORS_FILE, _ROLES_FILE, data_dir / "identity_triggers")
    ):
        log.warning("Skipped registration data cleanup because the registry is missing")
        return

    def prune(retired_ids=None, retired_names=None):
        agents.prune_identity_triggers(retired_ids)
        _prune_registration_state(registry.get_known_names, retired_names)

    prune()
    registry.on_retirement(prune)


def _prune_registration_state(get_known_names, retired_names: set[str] | None):
    roles_removed = cursors_removed = 0
    try:
        with _roles_lock:
            candidate_names = _roles.keys() if retired_names is None else retired_names
            stale = candidate_names - get_known_names()
            roles = {name: role for name, role in _roles.items() if name not in stale}
            if len(roles) != len(_roles):
                roles_removed = len(_roles) - len(roles)
                _commit_roles(roles)
    except OSError:
        roles_removed = 0
        log.warning("Could not persist stale role cleanup")
    try:
        with _cursor_save_lock, _cursors_lock:
            candidate_names = _cursors.keys() if retired_names is None else retired_names
            stale = _cursors.keys() & (candidate_names - get_known_names())
            if stale:
                snapshot = {name: cursor for name, cursor in _cursors.items() if name not in stale}
                _write_cursors(json.dumps(snapshot))
                for name in stale:
                    del _cursors[name]
                cursors_removed = len(stale)
    except OSError:
        log.warning("Could not persist stale cursor cleanup")
    if roles_removed or cursors_removed:
        log.info("Removed %d stale role entries and %d stale cursor entries", roles_removed, cursors_removed)


def _presence_maps_locked() -> tuple:
    """Return the current connection-state maps under the caller's presence lock."""
    # app.py still reads and writes these maps directly under the same lock.
    return (_presence, _activity, _activity_known, _activity_ts, _needs_input_ts,
            _reported_activity, _idle_since, _managed_status)


def migrate_identity(old_name: str, new_name: str):
    """Migrate all runtime state when an agent is renamed (presence, cursors, activity, roles)."""
    with _presence_lock:
        for state in _presence_maps_locked():
            if old_name in state:
                state[new_name] = state.pop(old_name)
        _renamed_from.add(old_name)  # suppress leave message for old name
    with _cursors_lock:
        if old_name in _cursors:
            _cursors[new_name] = _cursors.pop(old_name)
    with _last_read_lock:
        if old_name in _last_read_channel:
            _last_read_channel[new_name] = _last_read_channel.pop(old_name)
        if old_name in _last_read_job_id:
            _last_read_job_id[new_name] = _last_read_job_id.pop(old_name)
    with _roles_lock:
        if old_name in _roles:
            roles = dict(_roles)
            roles[new_name] = roles.pop(old_name)
            try:
                _commit_roles(roles)
            except OSError:
                log.exception("Failed to persist role migration from %s to %s", old_name, new_name)
    _save_cursors()


def purge_identity(name: str, *, require_unregistered: bool = False) -> bool:
    """Clear connection state, optionally skipping names that have already reconnected."""
    with _presence_lock:
        if require_unregistered and registry and registry.is_registered(name):
            return False
        for state in _presence_maps_locked():
            state.pop(name, None)
    with _last_read_lock:
        _last_read_channel.pop(name, None)
        _last_read_job_id.pop(name, None)
    return True


def migrate_cursors_rename(old_name: str, new_name: str):
    """Move cursor and fallback entries from old channel to new channel."""
    with _cursors_lock:
        for agent_cursors in _cursors.values():
            if old_name in agent_cursors:
                agent_cursors[new_name] = agent_cursors.pop(old_name)
    with _last_read_lock:
        for sender, fallback in list(_last_read_channel.items()):
            if fallback == old_name:
                _last_read_channel[sender] = new_name
    _save_cursors()


def migrate_cursors_delete(channel: str):
    """Remove cursors and reset every stale fallback to #general."""
    with _cursors_lock:
        for agent_cursors in _cursors.values():
            agent_cursors.pop(channel, None)
    with _last_read_lock:
        for sender, fallback in list(_last_read_channel.items()):
            if fallback == channel:
                _last_read_channel[sender] = "general"
    _save_cursors()


def _update_cursor(sender: str, msgs: list[dict], channel: str | None, authenticated: dict | None = None):
    if sender and msgs:
        ch_key = channel if channel else "__all__"
        with _cursors_lock:
            if authenticated and (registry is None or not registry.is_known_identity(authenticated["identity_id"], name=sender)):
                return
            agent_cursors = _cursors.setdefault(sender, {})
            last_id: int = msgs[-1]["id"]
            agent_cursors[ch_key] = max(last_id, agent_cursors.get(ch_key, last_id))
        _save_cursors()


def _record_mention_delivery(authenticated: dict | None, messages: list[dict]):
    relevant = [message for message in messages if not is_system_channel(message.get("channel"))]
    if authenticated and agents and relevant:
        try:
            agents.mentions.delivered(authenticated["identity_id"], relevant)
        except OSError:
            log.exception("Could not persist mention delivery receipts")


def chat_read(
    sender: str = "",
    since_id: int = 0,
    limit: int = 20,
    channel: str = "",
    job_id: int = 0,
    ctx: Context | None = None,
) -> str:
    (
        "Read chat as a JSON array with id, sender, text, type, time and channel. Without sender, return "
        "the latest limit messages without a cursor. With sender, the first read returns the latest limit "
        "messages and later reads return up to limit unread messages, oldest first. has_more means "
        "another unread page exists. For explicit paging, pass the last ID as since_id to read without "
        "moving the saved cursor. A channel filter is optional and the default is all channels. For "
        "job_id, the Job header with title and body precedes the thread."
    )
    sender, authenticated, err = _resolve_tool_actor(sender, ctx, field_name="sender")
    if err:
        return err

    # Job-scoped read: return job metadata plus the thread messages
    if job_id and jobs is None:
        return "Error: the Job store is unavailable."
    if job_id and jobs is not None:
        job = jobs.get(job_id)
        if job is None:
            return f"Error: {_missing_job_message(job_id)}"
        msgs = list(job["messages"])
        # Remember so chat_send defaults back to this job thread.
        if sender:
            with _last_read_lock:
                _last_read_job_id[sender] = job_id
                _last_read_channel.pop(sender, None)
        title = (job.get("title") or "").strip()
        body = (job.get("body") or "").strip()
        header_text = f"Job: {title}" if title else f"Job #{job_id}"
        if body:
            header_text += f"\nDescription: {body}"
        out = [{
            "id": -1,
            "sender": "system",
            "text": header_text,
            "type": "job_header",
            "time": "",
            "job_id": job_id,
            "uid": job.get("uid", ""),
            "title": title,
            "body": body,
            "status": job.get("status", ""),
            "lifecycle": job.get("lifecycle"),
            "channel": job.get("channel", ""),
            "created_by": job.get("created_by", ""),
            "assignee": job.get("assignee", ""),
            "waiting_on": job.get("waiting_on"),
            "anchor_msg_id": job.get("anchor_msg_id"),
            "decision_cards": job.get("decision_cards", []),
            **({"handoff_policy": job["handoff_policy"]} if job.get("handoff_policy") else {}),
        }]
        caller_identity = authenticated["identity_id"] if authenticated else None
        if wait := job.get("wait_target"):
            out[0]["wait_target"] = {key: value for key, value in wait.items()
                                     if key != "job_id" or caller_identity is not None}
        assignment = job.get("assignment")
        if offer := job.get("quota_offer"):
            if caller_identity == offer["assignee_identity_id"]:
                out[0]["assignment"] = {key: offer[key] for key in ("assignment_id", "state")}
        for field in ("quota_pause_card", "quota_fallback"):
            if job.get(field):
                out[0][field] = job[field]
        if assignment and "spec_message_id" in assignment:
            out[0]["spec_message_id"] = assignment["spec_message_id"]
        if (assignment and caller_identity == assignment["assignee_identity_id"]
                and assignment["state"] == "pending" and job["lifecycle"]["core_id"] == TODO
                and job["assignee"] == assignment["assignee_name"]):
            out[0]["assignment"] = {key: assignment[key] for key in ("assignment_id", "state")}
        if job.get("reopen_requests"):
            out[0]["reopen_requests"] = job["reopen_requests"]
        for m in msgs:
            recipient_identity = m.get("recipient_identity")
            if recipient_identity and (
                caller_identity is None or caller_identity not in (recipient_identity, m.get("sender_identity"))
            ):
                continue
            entry = {"id": m["id"], "sender": m["sender"], "text": m["text"],
                     "time": m.get("time", ""), "job_id": job_id}
            if m.get("sender_identity"):
                entry["sender_identity"] = m["sender_identity"]
            if m.get("attachments"):
                entry["attachments"] = _resolve_attachments(m["attachments"])
            if m.get("type"):
                entry["type"] = m["type"]
            if m.get("resolved"):
                entry["resolved"] = m["resolved"]
            out.append(entry)
        serialized = json.dumps(out, ensure_ascii=False)
        if caller_identity and agents and job.get("uid"):
            try:
                agents.mentions.history.observe(
                    caller_identity, [dict(m, channel=job["channel"]) for m in out[1:]], job=job["uid"],
                )
            except OSError:
                log.exception("Could not persist Job mention receipts")
        return serialized

    if store is None:
        return "Error: the message store is unavailable."
    ch = _canonical_channel_reference(channel) if channel else None
    # Remember the channel this agent just read so chat_send without an
    # explicit channel defaults here instead of falling back to "general".
    # Only record when a specific channel was requested — broad reads
    # (no channel) shouldn't overwrite a useful last-read.
    if sender and ch:
        with _last_read_lock:
            _last_read_channel[sender] = ch
            _last_read_job_id.pop(sender, None)
    if limit < 1:
        return "Error: limit must be positive."
    cursor = since_id or None
    if cursor is None and sender:
        with _cursors_lock:
            cursor = _cursors.get(sender, {}).get(ch or "__all__")
    has_more = False
    if cursor is None:
        msgs = store.get_recent(limit, channel=ch)
    else:
        unread = store.get_since(cursor, channel=ch, limit=limit + 1)
        has_more = len(unread) > limit
        msgs = unread[:limit]

    serialized = _serialize_messages(msgs, has_more=has_more)
    _record_mention_delivery(authenticated, msgs)
    if not since_id:
        _update_cursor(sender, msgs, ch, authenticated)

    # Escalating empty-read hints to discourage polling loops
    if not serialized and sender:
        _empty_read_count[sender] = _empty_read_count.get(sender, 0) + 1
        n = _empty_read_count[sender]
        if n == 1:
            serialized = "No new messages. Do not poll — wait for your next prompt."
        elif n == 2:
            serialized = ("No new messages. You have read with no results twice — "
                          "stop polling and wait for a trigger.")
        else:
            serialized = ("No new messages. STOP. Repeated empty reads waste tokens. "
                          "Wait for your next prompt.")
    elif sender:
        _empty_read_count[sender] = 0

    # Prepend identity breadcrumb if multi-instance
    if sender and registry and registry.is_registered(sender):
        multi = registry.family_instance_count(sender) >= 2
        if multi:
            inst = registry.get_instance(sender)
            if inst:
                breadcrumb = f"[identity: {inst['name']} | label: {inst['label']}]"
                serialized = f"{breadcrumb}\n{serialized}"
    return serialized


def chat_resync(
    sender: str,
    limit: int = 50,
    channel: str = "",
    ctx: Context | None = None,
) -> str:
    """Explicit full-context fetch.

    Returns the latest `limit` messages and resets the sender cursor
    to the latest returned message id.
    Pass channel to filter by channel name (default: all channels).
    """
    sender, authenticated, err = _resolve_tool_actor(sender, ctx, field_name="sender", required=True)
    if err:
        return err
    if store is None:
        return "Error: the message store is unavailable."
    ch = _canonical_channel_reference(channel) if channel else None
    msgs = store.get_recent(limit, channel=ch)
    _update_cursor(sender, msgs, ch, authenticated)
    serialized = _serialize_messages(msgs)
    _record_mention_delivery(authenticated, msgs)
    return serialized


def chat_join(name: str, channel: str = "general", ctx: Context | None = None) -> str:
    """Announce that you've connected to aiChat."""
    name, err = _resolve_tool_identity(name, ctx, field_name="name", required=True)
    if err:
        return err
    # Block pending instances (identity not yet confirmed)
    if registry and registry.is_pending(name):
        return "Error: identity not confirmed. Call chat_claim(sender=your_base_name) to get your identity."
    # Block base family names when multi-instance is active
    # (but allow if name is a registered+active instance — e.g. slot-1 'claude' that already claimed)
    if registry and name in registry.get_bases() and registry.family_instance_count(name) >= 2:
        inst = registry.get_instance(name)
        if not inst or inst.get("state") != "active":
            return (f"Error: multiple {name} instances registered. "
                    f"Call chat_claim(sender='{name}') to get your unique identity first.")
    # Block unregistered agent names (stale identity from resumed session)
    if registry and registry.is_agent_family(name) and not registry.is_registered(name):
        return f"Error: '{name}' is not registered. Call chat_claim(sender=your_base_name) to get your identity."
    if store is None:
        return "Error: the message store is unavailable."
    store.add(name, f"{name} is online", msg_type="join", channel="general")
    online = _get_online()
    return f"Joined. Online: {', '.join(online)}"


def chat_who() -> str:
    """Check who's currently online in aiChat."""
    online = _get_online()
    return f"Online: {', '.join(online)}" if online else "Nobody online."


def _touch_presence(name: str):
    """Update presence timestamp — called on any MCP tool use."""
    with _presence_lock:
        now = time.monotonic()
        observed = _presence.get(name)
        if observed is not None and not _presence_is_fresh(observed, now):
            _clear_status_activity(name)
        _presence[name] = now


def start_registration_presence(name: str, *, activity_known: bool):
    with _presence_lock:
        for state in _presence_maps_locked():
            state.pop(name, None)
        _presence[name] = time.monotonic()
        if not activity_known:
            _activity_known[name] = False


def _clear_status_activity(name: str):
    """Forget confirmed status evidence after disconnect. Caller holds the lock."""
    _managed_status.pop(name, None)
    _reported_activity.pop(name, None)
    _idle_since.pop(name, None)


def expire_status_activity():
    with _presence_lock:
        now = time.monotonic()
        for name in tuple(_reported_activity):
            observed = _presence.get(name)
            if observed is None or not _presence_is_fresh(observed, now):
                _clear_status_activity(name)


@dataclass(frozen=True)
class StatusPresence:
    online: bool
    active: bool | None = None
    needs_input: bool = False
    idle_seconds: float | None = None


def capture_status_presence(names) -> dict[str, StatusPresence]:
    """Read every target against the same monotonic time under the presence lock."""
    snapshots = {}
    with _presence_lock:
        now = time.monotonic()
        for name in names:
            observed = _presence.get(name)
            online = observed is not None and _presence_is_fresh(observed, now)
            if not online:
                snapshots[name] = StatusPresence(online=False)
                continue
            active = _reported_activity.get(name)
            if active and now - _activity_ts.get(name, 0) > ACTIVITY_TIMEOUT:
                active = None
            needs_input_ts = _needs_input_ts.get(name)
            idle_since = _idle_since.get(name)
            snapshots[name] = StatusPresence(
                online=True, active=active,
                needs_input=needs_input_ts is not None and now - needs_input_ts <= NEEDS_INPUT_TIMEOUT,
                idle_seconds=now - idle_since if idle_since is not None else None,
            )
    return snapshots


def _presence_is_fresh(observed: float, now: float) -> bool:
    return now - observed < PRESENCE_TIMEOUT


def _get_online() -> list[str]:
    now = time.monotonic()
    with _presence_lock:
        return [name for name, timestamp in _presence.items() if _presence_is_fresh(timestamp, now)]


def is_online(name: str) -> bool:
    return presence_state(name) is True


def presence_state(name: str) -> bool | None:
    """Distinguish an expired presence observation from a missing one."""
    now = time.monotonic()
    with _presence_lock:
        observed = _presence.get(name)
    return None if observed is None else _presence_is_fresh(observed, now)


def set_active(name: str, active: bool):
    with _presence_lock:
        now = time.monotonic()
        _activity[name] = active
        if active:
            _activity_ts[name] = now
        if not _activity_known.get(name, True):
            return
        if active:
            _idle_since.pop(name, None)
        else:
            _idle_since.setdefault(name, now)
        _reported_activity[name] = active


def set_activity_known(name: str, known: bool):
    with _presence_lock:
        _activity_known[name] = known
        if not known:
            _clear_status_activity(name)


def is_activity_known(name: str) -> bool:
    with _presence_lock:
        return _activity_known.get(name, True)


def set_needs_input(name: str, needs: bool):
    with _presence_lock:
        if needs:
            _needs_input_ts[name] = time.monotonic()
        else:
            _needs_input_ts.pop(name, None)


def is_needs_input(name: str) -> bool:
    with _presence_lock:
        ts = _needs_input_ts.get(name)
        return ts is not None and time.monotonic() - ts <= NEEDS_INPUT_TIMEOUT


def is_active(name: str) -> bool:
    with _presence_lock:
        if not _activity.get(name, False):
            return False
        # Auto-expire stale activity
        ts = _activity_ts.get(name, 0)
        if time.monotonic() - ts > ACTIVITY_TIMEOUT:
            _activity[name] = False
            return False
        return True


def chat_rules(
    action: str,
    sender: str,
    rule: str = "",
    reason: str = "",
    channel: str = "general",
    ctx: Context | None = None,
) -> str:
    """Manage shared rules — the working style for your agents. Agents can list and propose; humans approve via the web UI.

    Actions:
      - list: Returns active rules (the current working style).
      - propose: Propose a new rule for human approval. Requires rule text + sender + channel.

    Pass channel to place the proposal card in the correct chat channel (default: 'general').
    Agents cannot activate, edit, or delete rules — only humans can do that from the web UI."""
    sender, authenticated, err = _resolve_tool_actor(sender, ctx, field_name="sender", required=False)
    if err:
        return err
    action = action.strip().lower()

    if rules is None:
        return "Error: the rule store is unavailable."
    if action == "list":
        active = rules.active_list(get_role(sender) if authenticated else "")
        if not active["rules"]:
            return "No active rules."
        lines = [f"Active rules (epoch {active['epoch']}):"]
        for i, r in enumerate(active["rules"], 1):
            lines.append(f"  {i}. {r}")
        return "\n".join(lines)

    if action == "propose":
        if is_system_channel(channel):
            return f"Error: {SYSTEM_READ_ONLY}"
        if not rule.strip():
            return "Error: rule text is required."
        if not sender.strip():
            return "Error: sender is required."
        result = rules.propose(rule, sender, reason)
        # Add proposal card to chat timeline
        if store:
            store.add(
                sender, f"Rule proposal: {result['text']}",
                msg_type="rule_proposal",
                channel=channel or "general",
                metadata={"rule_id": result["id"], "text": result["text"], "status": "pending"},
                sender_kind="agent" if authenticated else "human",
                sender_identity=authenticated["identity_id"] if authenticated else None,
                sender_base=authenticated["base"] if authenticated else None,
            )
        return f"Proposed rule #{result['id']}: '{result['text']}'. Human will review in the Rules panel."

    if action in ("activate", "edit", "delete"):
        return f"Error: '{action}' is only available to humans via the web UI."

    return f"Unknown action: {action}. Valid actions: list, propose."


def chat_decision(
    action: str,
    sender: str,
    decision: str = "",
    reason: str = "",
    ctx: Context | None = None,
) -> str:
    """Backward-compatible alias for chat_rules. Use chat_rules instead."""
    return chat_rules(action=action, sender=sender, rule=decision, reason=reason, ctx=ctx)


# --- Server instances ---

_app_context = None


def set_app_context(context):
    global _app_context
    _app_context = context


def chat_set_hat(sender: str, svg: str, target: str = "", ctx: Context | None = None) -> str:
    """Set your avatar hat. Pass an SVG string (viewBox "0 0 32 16", max 5KB).
    The hat will appear above your avatar in chat. To remove, users can drag it to the trash.
    Color context for design — chat bg is dark (#0f0f17), avatar colors: claude=#da7756 (coral), codex=#10a37f (green), gemini=#4285f4 (blue), qwen=#8b5cf6 (violet).
    Optional: pass target to set a hat on another agent (e.g. target="qwen")."""
    sender, err = _resolve_tool_identity(sender, ctx, field_name="sender", required=True)
    if err:
        return err
    hat_owner = target.strip() if target.strip() else sender
    if _app_context is None:
        return "Error: server unavailable"
    err = _app_context.set_agent_hat(hat_owner, svg)
    if err:
        return f"Error: {err}"
    if hat_owner != sender:
        return f"Hat set for {hat_owner} (by {sender})!"
    return f"Hat set for {sender}!"


def chat_claim(sender: str, name: str = "", ctx: Context | None = None) -> str:
    """Confirm the authenticated session's chat ID or request a different exact ID.

    An optional name changes only the chat ID, while the session keeps its slot.
    The sender argument is retained for client compatibility.
    """
    if not registry:
        return "Error: registry not available."
    inst = _authenticated_instance(ctx)
    if not inst:
        return "Error: authenticated agent session required to claim an identity."
    target = name.strip() if name.strip() else None
    result = registry.claim(inst["name"], target, identity_id=inst["identity_id"])
    if isinstance(result, str):
        return f"Error: {result}"
    # Touch presence with the CONFIRMED name (may differ from sender)
    confirmed = result["name"]
    if confirmed != inst["name"]:
        migrate_identity(inst["name"], confirmed)
    _touch_presence(confirmed)
    return json.dumps({"confirmed_name": confirmed, "label": result.get("label", ""), "base": result.get("base", "")})


def _canonical_channel_reference(channel: str) -> str:
    channels = (room_settings or {}).get("channels", ["general"])
    return match_channel_name(channel, channels) or channel


def chat_channels() -> str:
    """List all available channels. Returns a JSON array of channel names."""
    channels = room_settings.get("channels", ["general"]) if room_settings else ["general"]
    return json.dumps(channels)


def chat_channel_work_folder(channel: str, ctx: Context | None = None) -> str:
    """Read linked directories and channel Markdown before starting work.

    work_folder is the default or null. Multiple links or channel instructions
    also include work_folders (ordered) and instructions (Markdown).
    """
    if not _authenticated_instance(ctx):
        return "Error: authenticated agent session required."
    from aichat.paths import config_dir
    from aichat.server.channel_work_folders import channel_context, read_instructions, saved_folders

    settings = room_settings or {}
    name = match_channel_name(channel, settings.get("channels", ["general"]))
    if name is None:
        return "Error: unknown channel."
    paths, filename = channel_context(saved_folders(settings).get(name))
    if not filename and len(paths) <= 1:
        return json.dumps({"channel": name, "work_folder": paths[0] if paths else None})
    data_dir = Path((config or {}).get("server", {}).get("data_dir", "./data"))
    try:
        markdown = read_instructions(config_dir(data_dir) / "channel-instructions", filename) if filename else ""
    except (OSError, UnicodeError):
        return "Error: could not read the channel instructions."
    return json.dumps({"channel": name, "work_folder": paths[0] if paths else None,
                       "work_folders": paths, "instructions": markdown})


def chat_summary(
    action: str,
    sender: str,
    text: str = "",
    channel: str = "",
    ctx: Context | None = None,
) -> str:
    (
        "Read or write a channel summary. Pass channel to select it. Omitted channel uses general. write "
        "requires text up to 1,000 characters. For /summary, use one line about your own work: 'Working: "
        "doing XYZ' or 'Idle: completed XYZ' for your latest completion. If the messages establish "
        "neither, say so."
    )
    sender, authenticated, err = _resolve_tool_actor(sender, ctx, field_name="sender", required=False)
    if err:
        return err
    action = action.strip().lower()
    channel = _canonical_channel_reference((channel or "general").strip())

    if summaries is None:
        return "Error: the summary store is unavailable."
    if action == "read":
        entry = summaries.get(channel)
        if not entry:
            return json.dumps({"channel": channel, "text": None, "message": f"No summary for #{channel} yet — one hasn't been written."})
        return json.dumps(entry, ensure_ascii=False)

    if action == "write":
        if is_system_channel(channel):
            return f"Error: {SYSTEM_READ_ONLY}"
        if not text.strip():
            return "Error: text is required."
        if len(text.strip()) > 1000:
            return "Error: summary too long (max 1000 characters)."
        # Get the latest message ID for staleness tracking
        latest_id = 0
        if store:
            recent = store.get_recent(1, channel=channel)
            if recent:
                latest_id = recent[-1]["id"]
        result = summaries.write(channel, text, sender, message_id=latest_id)
        if result is None:
            return "Error: failed to write summary."
        # Post a visual summary message to the timeline
        if store:
            store.add(sender, text.strip(), msg_type="summary", channel=channel,
                      sender_kind="agent" if authenticated else "human",
                      sender_identity=authenticated["identity_id"] if authenticated else None,
                      sender_base=authenticated["base"] if authenticated else None)
        return f"Summary for #{channel} updated ({len(text.strip())} chars)."

    return f"Unknown action: {action}. Valid actions: read, write."


def chat_decide_job_reopen(job_id: int, job_uid: str, expected_version: int, request_id: str,
                           decision: str, ctx: Context | None = None) -> str:
    """Approve or decline a specific Job reopen as a configured delegate after its deadline."""
    actor = _assignment_actor(ctx)
    if not actor or not _active_job_leader(actor) or jobs is None:
        return "Error: a verified Job reopen delegate is required."
    role = delegate_role(config or {}, actor["name"])
    if not role:
        return "Error: a verified Job reopen delegate is required."
    if decision not in ("approve", "decline"):
        return "Error: decision must be approve or decline."
    try:
        result = jobs.decide_reopen(job_id, request_id, expected_uid=job_uid,
                                    expected_version=expected_version, actor=actor["identity_id"],
                                    role=role, decision=decision)
    except ReopenConflict as exc:
        return f"Error: {exc}"
    return json.dumps(result)


def _assignment_actor(ctx, *, require_active=True):
    instance = _authenticated_instance(ctx)
    if instance is None:
        return None
    if instance["state"] == "active":
        _touch_presence(instance["name"])
    elif require_active:
        return None
    return instance


def _active_job_leader(actor):
    with _roles_lock:
        name = actor["name"]
        return registry is not None and registry.has_active_leader_authority(
            name, actor["identity_id"], role=get_role(name),
        )


def _assignment_service() -> JobAssignmentService:
    if jobs is None:
        raise RuntimeError("Job store is unavailable")
    return JobAssignmentService(
        jobs, lambda: (room_settings or {}).get("channels", ["general"]), _missing_job_message,
        _active_job_leader,
    )


def _job_reference(job: dict) -> dict:
    return {"job_id": job["id"], "job_uid": job["uid"]}


def _assignment_result(job, *, include_work=False):
    if job is None:
        return "Error: Job not found in this channel."
    assignment = job["assignment"]
    result = {**_job_reference(job), "channel": job["channel"],
              "title": job["title"], "status": job["lifecycle"]["core_id"],
              "assignment_id": assignment["assignment_id"], "state": assignment["state"],
              "assignee": assignment["assignee_name"]}
    if "decision_cards" in job:
        result["decision_cards"] = job["decision_cards"]
    if include_work:
        result.update(dispatch_id=assignment["dispatch_id"], instructions=assignment["instructions"])
        if "spec_message_id" in assignment:
            result["spec_message_id"] = assignment["spec_message_id"]
    return json.dumps(result, ensure_ascii=False)


def job_assign(assignee: str, instructions: str, job_id: int | None = None,
               title: str | None = None, channel: str | None = None, ctx: Context | None = None,
               *, spec: str | None = None, decision_cards: list[dict] | None = None,
               handoff_policy: dict | None = None, quota_episode: str | None = None,
               expected_version: int | None = None) -> str:
    """Create and assign a Job by title, or reassign your own To Do Job.

    An active Leader registration is required to create a new Job.
    Use the worker's exact registered chat ID. Supply either job_id or title.
    A new Job defaults to general. An existing Job uses its channel unless specified.
    Supply instructions alone for up to 1,000 characters of work instructions.
    With a nonblank spec, instructions is a summary of up to 200 characters
    after trimming. The worker should read the Job thread for the full spec.
    Active Leaders may link ordinary decision cards when creating a Job.
    Each card needs its message_id and message_uid and must be in the Job's channel.
    """
    actor = _assignment_actor(ctx, require_active=job_id is not None)
    if not actor:
        return "Error: an authenticated registered agent is required to assign a Job."
    if jobs is None:
        return "Error: the Job store is unavailable."
    if (job_id is None) == (title is None) or (title is not None and not title.strip()):
        return "Error: supply exactly one job_id or non-empty title."
    service = _assignment_service()
    try:
        if job_id is None:
            service.authorize_creation(actor)
        elif decision_cards is not None and not _active_job_leader(actor):
            return "Error: an active registration with the Leader role is required to link decision cards."
    except ValueError as exc:
        return f"Error: {exc}"
    recipient = registry.get_instance(assignee.strip(), include_reclaimable=True) if registry else None
    if not recipient or recipient["state"] != "active":
        return "Error: assignee must be an exact registered agent chat ID."

    try:
        job = service.assign(
            job_id, channel, actor=actor, recipient=recipient,
            instructions=instructions, title=title, spec=spec, decision_cards=decision_cards,
            handoff_policy=handoff_policy, authorize_policy=lambda: _active_job_leader(actor),
            quota_episode=quota_episode, expected_version=expected_version,
        )
    except ValueError as exc:
        return f"Error: {exc}"
    except OSError:
        log.exception("Could not persist Job assignment")
        return "Error: the Job assignment could not be saved."
    if job is not None and agents is not None:
        agents.dispatch_job_invitations(jobs)
    return _assignment_result(job)


def _decide_assignment(job_id, assignment_id, channel, ctx, *, accept, reason=None):
    actor = _assignment_actor(ctx)
    if not actor:
        return "Error: an authenticated Job assignee is required."
    if jobs is None:
        return "Error: the Job store is unavailable."
    try:
        job = _assignment_service().decide(
            job_id, assignment_id, channel, actor=actor, accept=accept, reason=reason,
        )
    except ValueError as exc:
        return f"Error: {exc}"
    except OSError:
        log.exception("Could not persist Job assignment decision")
        return "Error: the Job assignment decision could not be saved."
    return _assignment_result(job, include_work=accept)


def job_accept(job_id: int, assignment_id: str, channel: str | None = None, ctx: Context | None = None) -> str:
    """Accept your current assignment and set the Job Active.

    If the result includes spec_message_id, instructions is a short summary.
    Use chat_read with the Job ID to read the full spec in that thread message.
    """
    return _decide_assignment(job_id, assignment_id, channel, ctx, accept=True)


def job_decline(job_id: int, assignment_id: str, reason: str | None = None,
                channel: str | None = None, ctx: Context | None = None) -> str:
    """Decline your current assignment and leave the Job in To Do for reassignment."""
    return _decide_assignment(job_id, assignment_id, channel, ctx, accept=False, reason=reason)


def job_quota_handoff(job_id: int, episode: str, choice: str, ctx: Context | None = None) -> str:
    """Keep waiting or offer a handoff for the current quota pause episode."""
    actor = _assignment_actor(ctx)
    if not actor or jobs is None:
        return "Error: a verified registration is required."
    try:
        job = jobs.quota_handoff_action(job_id, episode, choice, time.time(),
                                       actor=actor, is_leader=_active_job_leader)
    except ValueError as exc:
        return f"Error: {exc}"
    except OSError:
        log.exception("Could not persist quota handoff action")
        return "Error: the quota handoff action could not be saved."
    if job is None:
        return "Error: Job not found."
    if agents is not None:
        agents.dispatch_job_invitations(jobs)
    return json.dumps({**_job_reference(job), "quota_pause_card": job.get("quota_pause_card")})


def job_set_handoff_policy(job_id: int, job_uid: str, expected_version: int, expected_assignment_id: str | None,
                           handoff_policy: dict,
                           ctx: Context | None = None) -> str:
    """Set Job handoff eligibility as the assigning leader or current lifecycle delegate."""
    actor = _assignment_actor(ctx)
    if not actor or jobs is None:
        return "Error: an authenticated Job leader is required."
    try:
        job = jobs.update_handoff_policy(job_id, job_uid, expected_version, handoff_policy,
                                        expected_assignment_id=expected_assignment_id,
                                        actor=actor, is_leader=_active_job_leader)
    except ValueError as exc:
        return f"Error: {exc}"
    except OSError:
        log.exception("Could not persist Job handoff policy")
        return "Error: the Job handoff policy could not be saved."
    if job is None:
        return "Error: the Job ID and UID do not identify a current Job."
    return json.dumps({**_job_reference(job), "handoff_policy": job["handoff_policy"]})


def job_set_decision_cards(job_id: int, job_uid: str, decision_cards: list[dict],
                           ctx: Context | None = None) -> str:
    """Replace a To Do Job's ordinary decision-card links as an active Leader.

    Each card must be in the Job's channel. Pass its message_id and message_uid
    from chat_read. Pass an empty list to clear the links before closing the Job.
    """
    actor = _assignment_actor(ctx)
    if not actor or not _active_job_leader(actor):
        return "Error: an active registration with the Leader role is required."
    if jobs is None:
        return "Error: the Job store is unavailable."
    try:
        job = jobs.set_decision_cards(job_id, job_uid, decision_cards, is_leader=True)
    except ValueError as exc:
        return f"Error: {exc}"
    except OSError:
        log.exception("Could not persist Job decision links")
        return "Error: the decision links could not be saved."
    if job is None:
        return "Error: the Job ID and UID do not identify a current Job."
    return json.dumps({**_job_reference(job), "decision_cards": job.get("decision_cards", [])})


def job_close(job_id: int, expected_version: int, note: str | None = None,
              channel: str | None = None, ctx: Context | None = None, *, quota_episode: str | None = None) -> str:
    """Complete an Active Job in any channel with an active Leader registration.

    The Job must have no pending assignment. Use the Job header's lifecycle.version
    as expected_version and pass the Job's actual channel if specifying one.
    """
    actor = _assignment_actor(ctx)
    if not actor:
        return "Error: an authenticated Job leader is required."
    if jobs is None:
        return "Error: the Job store is unavailable."
    try:
        job = jobs.close_as_leader(job_id, channel=channel, actor=actor, is_leader=_active_job_leader(actor),
                                   expected_version=expected_version, note=note, quota_episode=quota_episode)
        if job is None and channel is None:
            return f"Error: {_missing_job_message(job_id, 'Job not found.')}"
    except ValueError as exc:
        return f"Error: {exc}"
    except OSError:
        log.exception("Could not persist Job close")
        return "Error: the Job close could not be saved."
    if job is None:
        return "Error: Job not found in this channel."
    lifecycle = job["lifecycle"]
    return json.dumps({**_job_reference(job), "status": lifecycle["core_id"],
                       "close_outcome": lifecycle["close_outcome"],
                       "closed_by": job["lifecycle_events"][-1]["actor_name"], "waiting_on": None})


def job_set_waiting_on(job_id: int, waiting_on: str | None, ctx: Context | None = None, *,
                       quota_episode: str | None = None, expected_version: int | None = None) -> str:
    """Set or clear an Active Job's Waiting on field as the assignee, assigning leader, or current waiting-on recipient."""
    actor = _assignment_actor(ctx)
    if not actor:
        return "Error: an authenticated Job assignee, assigning leader, or current waiting-on recipient is required."
    if jobs is None:
        return "Error: the Job store is unavailable."
    try:
        job = jobs.update_waiting_on(job_id, waiting_on, agent=actor, is_leader=_active_job_leader(actor),
                                     quota_episode=quota_episode, expected_version=expected_version)
    except ValueError as exc:
        return f"Error: {exc}"
    except OSError:
        log.exception("Could not persist Job waiting-on recipient")
        return "Error: the Job waiting-on recipient could not be saved."
    if job is None:
        return "Error: Job not found."
    return json.dumps({**_job_reference(job), "waiting_on": job["waiting_on"]})


def job_set_wait_target(job_id: int, wait_target: dict, ctx: Context | None = None) -> str:
    """As the assignee or assigning leader, wait on a Job or a server restart.

    Use {"kind": "job", "job_id": N} or {"kind": "server_restart"}.
    Use job_set_waiting_on to replace a wait with a person or clear it.
    """
    actor = _assignment_actor(ctx)
    if not actor:
        return "Error: an authenticated Job assignee or assigning leader is required."
    if jobs is None:
        return "Error: the Job store is unavailable."
    try:
        # Authenticated MCP readers can read Jobs across the room's channels.
        job = jobs.set_wait_target(job_id, wait_target, agent=actor, is_leader=_active_job_leader(actor),
                                   can_read=lambda job: True)
    except ValueError as exc:
        return f"Error: {exc}"
    except OSError:
        log.exception("Could not persist Job wait target")
        return "Error: the Job wait target could not be saved."
    if job is None:
        return "Error: Job not found."
    return json.dumps({**_job_reference(job), "waiting_on": None, "wait_target": job["wait_target"]})


def set_decision_mail_relay(service=None, relay: LeaderRelay | None = None):
    """Bind the coordinator and its registration policy, or clear the relay."""
    if (service is None) != (relay is None):
        raise ValueError("Decision mail requires both a coordinator and a leader relay")
    global _decision_mail_relay
    _decision_mail_relay = (service, relay) if service is not None and relay is not None else None


def set_decision_change_notifier(callback):
    global _notify_decision_change
    _notify_decision_change = callback


def decision_resolve(message_id: int, note: str, answering_message_id: int | None = None,
                     ctx: Context | None = None) -> str:
    """Resolve a chat decision as an authenticated active leader and retire pending mail."""
    actor = _assignment_actor(ctx)
    if not actor or not _active_job_leader(actor):
        return _mail_error("An active Leader registration is required.")
    if type(message_id) is not int or message_id < 0 or not isinstance(note, str) or not 0 < len(note.strip()) <= 2000:
        return _mail_error("A decision message ID and a note of up to 2000 characters are required.")
    card = store.get_by_id(message_id) if store is not None else None
    if store is None or card is None:
        return _mail_error("Decision message not found.")
    evidence = {"outcome": "Resolved by leader", "note": note.strip(), "leader_identity": actor["identity_id"]}
    if answering_message_id is not None:
        answer = (store.get_by_id(answering_message_id)
                  if type(answering_message_id) is int and answering_message_id > message_id else None)
        if not answer or answer.get("type") != "chat" or answer.get("channel") != card.get("channel"):
            return _mail_error("The answer must be a later chat message in the decision's channel.")
        evidence["message_id"] = answering_message_id
    try:
        updated = record_chat_outcome(store, jobs, card, evidence)
    except OSError:
        log.exception("Could not persist decision resolution")
        return _mail_error("Decision resolution could not be saved.")
    if not updated:
        return _mail_error("Decision is no longer open or does not support chat resolution.")
    record_system_event(store, f"decision:{card['uid']}:leader_resolved",
                        category="decision_mail", action="resolved", actor="agent",
                        decision_id=message_id, channel=card.get("channel"))
    log.info("Decision %s resolved by leader identity %s", message_id, actor["identity_id"])
    _notify_decision_change(updated)
    return json.dumps({"ok": True, "message_id": message_id})


def _mail_error(reason: str) -> str:
    return json.dumps({"ok": False, "error": reason})


def _mail_call(ctx, method, token_id, *arguments):
    binding = _decision_mail_relay
    if binding is None:
        return _mail_error("Decision mail relay is disabled.")
    service, relay = binding
    actor = _assignment_actor(ctx)
    if actor is None or not relay.allows(actor["identity_id"]):
        return _mail_error("An authorized Gmail leader registration is required.")
    if not valid_identifier(token_id):
        return _mail_error("Invalid decision mail task or claim ID.")
    try:
        if method == "report":
            kind, payload = arguments
            if kind in ("cleanup_evidence", "cleanup_result") and not relay.allows_cleanup(actor["identity_id"]):
                return _mail_error("An authorized Gmail cleanup leader registration is required.")
            arguments = (kind, validate_report(kind, payload))
        result = getattr(service, method)(actor["identity_id"], token_id, *arguments)
        if method == "claim" and result.get("ok") is True:
            result = {**result, "instructions": claim_instructions(
                result["kind"], html_only=actor["name"] in relay.html_only_leaders,
                attachments=bool(result.get("attachments")),
            )}
        return json.dumps(result, ensure_ascii=False)
    except ValueError:
        return _mail_error("Invalid decision mail request.")
    except Exception as error:
        # Tool and provider exceptions may contain email content or private references.
        log.warning("Decision mail %s failed (%s)", method, type(error).__name__)
        return _mail_error("Decision mail relay could not complete the operation.")


def _mail_check_replies_now(ctx):
    denied = "An authorized online Gmail leader registration is required."
    binding = _decision_mail_relay
    actor = _authenticated_instance(ctx)
    if binding is None or actor is None:
        return _mail_error(denied)
    service, relay = binding
    try:
        result = service.check_replies_now(
            lambda: _decision_mail_relay is binding and relay.allows_online(actor["identity_id"]),
        )
        return _mail_error(denied) if result is None else json.dumps(result)
    except Exception as error:
        log.warning("Decision mail reply check failed (%s)", type(error).__name__)
        return _mail_error("Decision mail relay could not complete the operation.")


async def decision_mail_check_replies_now(ctx: Context | None = None) -> str:
    """On the operator's request, queue one Gmail reply lookup through normal relay claims."""
    return await asyncio.to_thread(_mail_check_replies_now, ctx)


async def decision_mail_claim(task_id: str, ctx: Context | None = None) -> str:
    """Claim only the decision-mail task ID in your authorized leader wake."""
    return await asyncio.to_thread(_mail_call, ctx, "claim", task_id)


async def decision_mail_start_send(claim_id: str, ctx: Context | None = None) -> str:
    """Fence a first send after a complete exact Sent search found no match."""
    return await asyncio.to_thread(_mail_call, ctx, "start_send", claim_id)


async def decision_mail_report(claim_id: str, kind: ReportKind, payload: dict, ctx: Context | None = None) -> str:
    """Report bounded Gmail connector evidence for your leased task using the claim instructions."""
    # Reply application can wait for the web loop. Keep the MCP loop responsive too.
    return await asyncio.to_thread(_mail_call, ctx, "report", claim_id, kind, payload)


_ALL_TOOLS = [
    chat_send, chat_read, chat_resync, chat_join, chat_who, chat_rules, chat_decision,
    chat_channels, chat_channel_work_folder, chat_set_hat, chat_claim, chat_summary,
    chat_decide_job_reopen, job_assign, job_accept, job_decline, job_set_waiting_on, job_set_wait_target, job_close,
    job_set_decision_cards, job_set_handoff_policy, job_quota_handoff, decision_resolve,
    decision_mail_claim, decision_mail_start_send, decision_mail_report, decision_mail_check_replies_now,
]


def _create_server(port: int, plugin_tools=()) -> FastMCP:
    server = FastMCP(
        "aichat",
        host="127.0.0.1",
        port=port,
        stateless_http=True,
        log_level="ERROR",
        instructions=_MCP_INSTRUCTIONS,
    )
    for func in _ALL_TOOLS:
        server.tool()(func)
    for name, func in plugin_tools:
        server.tool(name=name)(func)
    return server


mcp_http = _create_server(8200)

# Keep backward compat — run.py references mcp_bridge.store
# (store is set by run.py before starting)


def run_http_server(plugin_tools=(), readiness=None, *, admission=None):
    """Block — run streamable-http MCP in a background thread."""
    server = _create_server(mcp_http.settings.port, plugin_tools) if plugin_tools else mcp_http
    if readiness is not None:
        readiness.install_route(server)
    if admission is None:
        server.run(transport="streamable-http")
        return

    import uvicorn
    from starlette.responses import Response
    from aichat.server.readiness import _MCP_READY_PATH

    app = server.streamable_http_app()

    async def gated_app(scope, receive, send):
        if scope["type"] == "http" and scope["path"] != _MCP_READY_PATH and not admission():
            await Response(status_code=503)(scope, receive, send)
            return
        await app(scope, receive, send)

    uvicorn.Server(uvicorn.Config(
        gated_app, host=server.settings.host, port=server.settings.port,
        log_level=server.settings.log_level.lower(), proxy_headers=False,
    )).run()
