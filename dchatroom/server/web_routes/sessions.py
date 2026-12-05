"""Session and rule routes."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from dchatroom.common.channel_names import SYSTEM_READ_ONLY, is_system_channel

from dchatroom.server.registry import RuntimeRegistry
from dchatroom.server.store import MessageStore
from dchatroom.server.web_routes import rules
from dchatroom.sessions.session_engine import SessionEngine
from dchatroom.sessions.session_store import InvalidInlineTemplate, SessionStore, validate_inline_template


@dataclass
class SessionHandlers:
    get_store: Callable[[], MessageStore]
    get_session_store: Callable[[], SessionStore | None]
    get_session_engine: Callable[[], SessionEngine | None]
    get_registry: Callable[[], RuntimeRegistry | None]

    async def get_session_templates(self):
        session_store = self.get_session_store()
        if not session_store:
            return JSONResponse({"error": "sessions not configured"}, status_code=500)
        return JSONResponse(session_store.get_templates())

    async def get_active_session(self, channel: str = "general"):
        session_engine = self.get_session_engine()
        if not session_engine:
            return JSONResponse(None)
        session = session_engine.get_active(channel)
        return JSONResponse(session)

    async def get_all_active_sessions(self):
        session_engine = self.get_session_engine()
        if not session_engine:
            return JSONResponse([])
        return JSONResponse(session_engine.list_active())

    async def start_session(self, request: Request):
        session_engine = self.get_session_engine()
        session_store = self.get_session_store()
        if not session_engine or not session_store:
            return JSONResponse({"error": "sessions not configured"}, status_code=500)
        body = await request.json()
        template_id = body.get("template_id", "")
        draft_message_id = body.get("draft_message_id")
        channel = body.get("channel", "general")
        if is_system_channel(channel):
            return JSONResponse({"error": SYSTEM_READ_ONLY}, status_code=403)
        cast = body.get("cast", {})
        goal = body.get("goal", "")
        started_by = body.get("started_by", "user")

        # Keep the draft definition on its run, leaving the saved catalog alone.
        inline_template = None
        if draft_message_id or type(draft_message_id) is int:
            try:
                draft_message_id = int(draft_message_id)
            except (TypeError, ValueError, OverflowError):
                return JSONResponse({"error": "invalid draft message ID"}, status_code=400)
            draft_msg = self.get_store().get_by_id(draft_message_id)
            if not draft_msg:
                return JSONResponse({"error": "draft message not found"}, status_code=404)
            meta = draft_msg.get("metadata", {})
            if not meta.get("valid"):
                return JSONResponse({"error": "draft is not valid"}, status_code=400)
            inline_template = meta.get("template")
            if not isinstance(inline_template, dict) or not inline_template:
                return JSONResponse({"error": "draft has no template"}, status_code=400)
            template_id = inline_template.get("id", f"draft-{draft_message_id}")
            try:
                validate_inline_template(template_id, inline_template)
            except InvalidInlineTemplate as exc:
                return JSONResponse({"error": str(exc)}, status_code=400)

        tmpl = inline_template if inline_template is not None else session_store.get_template(template_id)
        if not tmpl:
            return JSONResponse({"error": f"unknown template: {template_id}"}, status_code=400)

        # Auto-fill cast from available agents if not fully provided
        if not cast:
            registry = self.get_registry()
            online = registry.get_active_names() if registry else []
            roles = tmpl.get("roles", [])
            cast = _auto_cast(roles, online)
            if not cast:
                return JSONResponse(
                    {"error": "not enough agents online to fill all roles"},
                    status_code=400,
                )

        session = session_engine.start_session(
            template_id, channel, cast, started_by, goal, inline_template=inline_template,
        )
        if not session:
            return JSONResponse({"error": "could not start session (one may already be active)"}, status_code=409)

        # Add start banner to chat (only after confirmed success)
        self.get_store().add(
            sender="system",
            text=f"Session started: {tmpl.get('name', template_id)}",
            msg_type="session_start",
            channel=channel,
            metadata={"template_id": template_id, "goal": goal, "session_id": session["id"]},
        )
        session_engine.emit_current_phase_banner(session)

        return JSONResponse(session)

    async def end_session(self, session_id: int):
        session_engine = self.get_session_engine()
        if not session_engine:
            return JSONResponse({"error": "sessions not configured"}, status_code=500)
        session = session_engine.end_session(session_id)
        if not session:
            return JSONResponse({"error": "session not found or already ended"}, status_code=404)

        # Banner is added by _on_session_change("interrupt", ...) callback
        return JSONResponse(session)

    async def request_session_draft(self, request: Request):
        """Ask an agent to design a session template. Called by the 'Design a session' UI."""
        body = await request.json()
        agent_name = body.get("agent", "").strip()
        description = body.get("description", "").strip()
        channel = body.get("channel", "general")
        if is_system_channel(channel):
            return JSONResponse({"error": SYSTEM_READ_ONLY}, status_code=403)
        sender = body.get("sender", "user")
        if not agent_name or not description:
            return JSONResponse({"error": "agent and description required"}, status_code=400)

        store = self.get_store()
        mention_str = f"@{agent_name}"
        store.add(
            "system",
            f"Requested session draft from {mention_str}. Wait for a proposal.",
            channel=channel,
        )
        store.add(
            sender,
            f"{mention_str} Design a session workflow for: **{description}**\n\n"
            "Respond with a single chat message containing a fenced JSON code block with this exact structure:\n"
            "```session\n"
            '{"name": "...", "description": "...", "roles": ["role1", "role2", ...], '
            '"phases": [{"name": "...", "participants": ["role1"], "prompt": "...", "is_output": false}, ...]}\n'
            "```\n"
            "Rules: max 6 roles, max 6 phases, max 4 participants per phase, max 200 chars per prompt. "
            "Mark exactly one phase as `is_output: true` (the final deliverable). "
            f"Keep it focused and sequential. Use the chat_send tool to post your response in the #{channel} channel. "
            "Do NOT respond only in your terminal.",
            channel=channel,
            msg_type="session_request",
            metadata={"session_request": True, "mentions": [f"@{agent_name}"], "request": description},
            sender_kind="human",
        )
        return JSONResponse({"ok": True})

    async def save_draft(self, request: Request):
        session_store = self.get_session_store()
        if not session_store:
            return JSONResponse({"error": "sessions not configured"}, status_code=500)
        body = await request.json()
        msg_id = body.get("message_id")
        if not msg_id:
            return JSONResponse({"error": "message_id required"}, status_code=400)
        msg = self.get_store().get_by_id(int(msg_id))
        if not msg:
            return JSONResponse({"error": "message not found"}, status_code=404)
        meta = msg.get("metadata", {})
        if not meta.get("valid"):
            return JSONResponse({"error": "draft is not valid"}, status_code=400)
        tmpl = meta.get("template")
        if not tmpl:
            return JSONResponse({"error": "no template in draft"}, status_code=400)

        tmpl.setdefault("id", f"custom-{msg_id}")
        session_store.save_custom_template(tmpl)
        return JSONResponse({"ok": True, "template_id": tmpl["id"]})

    async def delete_session_template(self, template_id: str):
        session_store = self.get_session_store()
        if not session_store:
            return JSONResponse({"error": "sessions not configured"}, status_code=500)
        deleted = session_store.delete_custom_template(template_id)
        if not deleted:
            return JSONResponse({"error": "template not found or not custom"}, status_code=404)
        return JSONResponse({"ok": True, "template_id": template_id})


def _auto_cast(roles: list[str], online_agents: list[str]) -> dict:
    """Auto-assign roles to available agents. Returns empty dict if not enough agents."""
    cast = {}
    available = list(online_agents)

    for role in roles:
        if not available:
            # Reuse agents if we run out (one agent, multiple roles)
            available = list(online_agents)
        if not available:
            return {}
        agent = available.pop(0)
        cast[role] = agent

    return cast


def build_router(
    handlers: SessionHandlers,
    *,
    missing_message: Callable[[int], JSONResponse],
    broadcast: Callable[[str], Awaitable[None]],
    refresh_interval: Callable[[], int],
    operator_for: Callable[[Request], str | None] = lambda request: None,
) -> APIRouter:
    router = APIRouter()
    rules.add_routes(
        router, missing_message=missing_message, broadcast=broadcast, refresh_interval=refresh_interval,
        operator_for=operator_for,
    )
    router.add_api_route("/api/sessions/templates", handlers.get_session_templates, methods=["GET"])
    router.add_api_route("/api/sessions/active", handlers.get_active_session, methods=["GET"])
    router.add_api_route("/api/sessions/active-all", handlers.get_all_active_sessions, methods=["GET"])
    router.add_api_route("/api/sessions/start", handlers.start_session, methods=["POST"])
    router.add_api_route("/api/sessions/{session_id}/end", handlers.end_session, methods=["POST"])
    router.add_api_route("/api/sessions/request-draft", handlers.request_session_draft, methods=["POST"])
    router.add_api_route("/api/sessions/save-draft", handlers.save_draft, methods=["POST"])
    router.add_api_route("/api/sessions/templates/{template_id}", handlers.delete_session_template, methods=["DELETE"])
    return router
