"""Rule HTTP handlers and the shared reminder event."""

import json
import logging
from collections.abc import Awaitable, Callable

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, PlainTextResponse

from aichat.common.channel_names import SYSTEM_READ_ONLY, is_system_channel
from aichat.server.rules import RuleStore
from aichat.server.rules_text import RuleTextError, StaleRulePreview


log = logging.getLogger(__name__)


def _operator_required() -> JSONResponse:
    return JSONResponse({"error": "Local operator session required"}, status_code=403)


def _text_errors(errors: list[dict]) -> JSONResponse:
    return JSONResponse({"errors": errors}, status_code=422)


async def _import_body(request: Request) -> dict:
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict) or not isinstance(body.get("text"), str):
        raise RuleTextError([{"line": 1, "message": "Provide rule text as a JSON string."}])
    return body


async def remind_rules(rules: RuleStore, broadcast: Callable[[str], Awaitable[None]]) -> None:
    rules.set_remind()
    await broadcast(json.dumps({"type": "rules_remind", "data": {}}))


def add_routes(
    router: APIRouter,
    *,
    missing_message: Callable[[int], JSONResponse],
    broadcast: Callable[[str], Awaitable[None]],
    refresh_interval: Callable[[], int],
    operator_for: Callable[[Request], str | None],
) -> None:
    async def resolve_rule_proposal(msg_id: int, request: Request):
        """Activate or dismiss a rule proposal."""
        store = request.app.state.rule_message_store
        rules = request.app.state.rule_store
        msg = store.get_by_id(msg_id)
        if not msg:
            return missing_message(msg_id)
        if is_system_channel(msg.get("channel")):
            return JSONResponse({"error": SYSTEM_READ_ONLY}, status_code=403)
        if msg.get("type") != "rule_proposal":
            return JSONResponse({"error": "not a rule proposal"}, status_code=400)
        body = await request.json()
        action = body.get("action", "")
        meta = dict(msg.get("metadata") or {})
        rule_id = meta.get("rule_id")

        if action == "activate" and rule_id is not None:
            if not rules.activate(int(rule_id)):
                return JSONResponse({"error": "Rule no longer exists."}, status_code=409)
            meta["status"] = "activated"
        elif action == "draft" and rule_id is not None:
            if not rules.make_draft(int(rule_id)):
                return JSONResponse({"error": "Rule no longer exists."}, status_code=409)
            meta["status"] = "drafted"
        elif action == "dismiss" and rule_id is not None:
            rules.delete(int(rule_id))
            meta["status"] = "dismissed"
        else:
            return JSONResponse({"error": "invalid action"}, status_code=400)

        updated = store.update_message(msg_id, {"metadata": meta})
        if updated:
            # Broadcast the updated message so all clients re-render the card
            payload = json.dumps({"type": "edit", "message": updated})
            await broadcast(payload)
        return updated or {"ok": True}

    async def demote_rule_proposal(msg_id: int, request: Request):
        """Demote a rule_proposal message back to a regular chat message and delete the rule."""
        store = request.app.state.rule_message_store
        rules = request.app.state.rule_store
        msg = store.get_by_id(msg_id)
        if not msg:
            return missing_message(msg_id)
        if is_system_channel(msg.get("channel")):
            return JSONResponse({"error": SYSTEM_READ_ONLY}, status_code=403)
        if msg.get("type") != "rule_proposal":
            return JSONResponse({"error": "not a rule proposal"}, status_code=400)
        meta = msg.get("metadata", {})
        rule_id = meta.get("rule_id")
        if rule_id is not None:
            rules.delete(int(rule_id))
        text = meta.get("text", msg.get("text", ""))
        updated = store.update_message(msg_id, {
            "type": "chat",
            "text": text,
            "metadata": {},
        })
        if updated:
            payload = json.dumps({"type": "edit", "message": updated})
            await broadcast(payload)
        return updated or {"ok": True}

    async def get_rules(request: Request):
        """Get all rules (all states)."""
        return JSONResponse(request.app.state.rule_store.list_all())

    async def get_active_rules(request: Request):
        """Get compact active rules for agent injection."""
        from aichat.server.mcp_bridge import get_role

        resolve_agent = getattr(request.app.state, "resolve_rule_agent", None)
        agent = resolve_agent(request) if resolve_agent else None
        role = get_role(agent["name"]) if agent else ""
        if not agent and operator_for(request):
            role = None
        data = request.app.state.rule_store.active_list(role, name=agent["name"] if agent else "")
        data["refresh_interval"] = refresh_interval()
        return JSONResponse(data)

    async def export_rules(request: Request):
        # Like active rules, exports are authenticated by SecurityMiddleware for browsers and agents.
        try:
            text = request.app.state.rule_store.export_text()
        except RuleTextError as exc:
            return _text_errors(exc.errors)
        return PlainTextResponse(
            text, headers={"Content-Disposition": 'attachment; filename="aichat-rules.txt"'},
        )

    async def preview_import(request: Request):
        if not operator_for(request):
            return _operator_required()
        try:
            body = await _import_body(request)
            return request.app.state.rule_store.preview_text(body["text"])
        except RuleTextError as exc:
            return _text_errors(exc.errors)

    async def apply_import(request: Request):
        operator = operator_for(request)
        if not operator:
            return _operator_required()
        try:
            body = await _import_body(request)
            epoch = body.get("epoch")
            if type(epoch) is not int or epoch < 0:
                raise RuleTextError([{"line": 1, "message": "Provide the epoch from the import preview."}])
            return request.app.state.rule_store.apply_text(body["text"], epoch, operator)
        except StaleRulePreview as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        except RuleTextError as exc:
            return _text_errors(exc.errors)
        except OSError:
            log.exception("Could not save the rules text import")
            return JSONResponse({"error": "Could not save the rules import."}, status_code=500)

    async def remind_agents(request: Request):
        """Set remind flag — agents get rules on next trigger."""
        await remind_rules(request.app.state.rule_store, broadcast)
        return JSONResponse({"ok": True})

    async def report_rule_sync(agent_name: str, request: Request):
        """Wrapper reports that an agent has seen rules at a given epoch."""
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "invalid json"}, status_code=400)
        epoch = body.get("epoch", 0)
        rules = request.app.state.rule_store
        rules.report_agent_sync(agent_name, epoch)
        # Clear remind flag once any agent has seen the updated rules
        rules.clear_remind()
        return JSONResponse({"ok": True})

    async def get_rules_freshness(request: Request):
        """Get per-agent sync status."""
        return JSONResponse(request.app.state.rule_store.agent_freshness())

    router.add_api_route("/api/messages/{msg_id}/resolve_rule_proposal", resolve_rule_proposal, methods=["POST"])
    router.add_api_route("/api/messages/{msg_id}/demote_rule_proposal", demote_rule_proposal, methods=["POST"])
    router.add_api_route("/api/rules", get_rules, methods=["GET"])
    router.add_api_route("/api/rules/active", get_active_rules, methods=["GET"])
    router.add_api_route("/api/rules/export", export_rules, methods=["GET"])
    router.add_api_route("/api/rules/import/preview", preview_import, methods=["POST"])
    router.add_api_route("/api/rules/import/apply", apply_import, methods=["POST"])
    router.add_api_route("/api/rules/remind", remind_agents, methods=["POST"])
    router.add_api_route("/api/rules/agent_sync/{agent_name}", report_rule_sync, methods=["POST"])
    router.add_api_route("/api/rules/freshness", get_rules_freshness, methods=["GET"])
