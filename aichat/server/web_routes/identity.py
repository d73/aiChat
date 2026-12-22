"""Identity, wrapper registration, presence, and agent controls."""

import asyncio
import json
from collections.abc import Awaitable, Callable, Coroutine
import time
from dataclasses import dataclass, field
from logging import Logger
from re import Pattern

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from aichat.common.role_labels import configured_title_for_role, validate_role_label
from aichat.server.agents import AgentTrigger
from aichat.server.readiness import is_loopback_request
from aichat.server.registry import RuntimeRegistry, sanitize_chat_id
from aichat.server.store import MessageStore
from aichat.sessions.session_engine import SessionEngine


@dataclass
class IdentityHandlers:
    """Identity HTTP endpoints using the current services from the application."""

    get_registry: Callable[[], RuntimeRegistry | None]
    get_store: Callable[[], MessageStore]
    get_agents: Callable[[], AgentTrigger | None]
    get_session_engine: Callable[[], SessionEngine | None]
    get_event_loop: Callable[[], asyncio.AbstractEventLoop | None]
    get_username: Callable[[], str]
    extract_agent_token: Callable[[Request], str]
    resolve_authenticated_agent: Callable[[Request], dict | None]
    assign_startup_role: Callable[[str, str, str], bool]
    clear_agent_hat: Callable[[str], None]
    migrate_agent_last_channel: Callable[[str, str], None]
    broadcast: Callable[[str], Coroutine[object, object, None]]
    broadcast_status: Callable[[], Awaitable[None]]
    broadcast_settings: Callable[[], Awaitable[None]]
    hex_color_pattern: Pattern[str]
    logger: Logger
    operator_for: Callable[[Request], str | None] = lambda _request: None

    # In memory only. Registration retirement, expiry or a changed request invalidates answers.
    runtime_requests: dict = field(default_factory=dict)
    get_producers: Callable = lambda: None

    def update_runtime_request(self, agent, item):
        now = time.monotonic()
        for key, old in list(self.runtime_requests.items()):
            if old["expires"] <= now:
                del self.runtime_requests[key]
        uid = agent["identity_id"]
        if agent["state"] != "active" or not isinstance(item, dict):
            self.runtime_requests.pop(uid, None)
            return None
        keys = ("generation", "id", "kind", "detail", "choices")
        if (set(item) != set(keys) or not all(isinstance(item[k], str) and 0 < len(item[k]) <= 8192
                for k in keys[:-1]) or not isinstance(item["choices"], list)
                or not ((item["kind"] == "input" and not item["choices"]) or
                        (item["kind"] == "approval" and "Deny" in item["choices"] and
                         len(item["choices"]) <= 2 and all(c in ("Deny", "Allow once") for c in item["choices"])))):
            self.runtime_requests.pop(uid, None)
            return None
        record = self.runtime_requests.get(uid)
        if not record or record["item"] != item or record["epoch"] != agent.get("epoch"):
            record = {"item": item, "epoch": agent.get("epoch"), "claimed": False}
            self.runtime_requests[uid] = record
        record["expires"] = now + 10
        # A dropped heartbeat response must not strand a claimed request. The
        # runtime consumes each request ID once and stops advertising it.
        return record.get("answer")

    async def runtime_action(self, agent_name: str, request: Request):
        headers = {"Cache-Control": "no-store"}
        if self.operator_for(request) is None:
            return JSONResponse({"error": "Local operator required"}, status_code=403, headers=headers)
        try:
            body = await request.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            return JSONResponse({"error": "Invalid response"}, status_code=400)
        registry = self.get_registry()
        agent = registry.get_instance(agent_name) if registry else None
        record = self.runtime_requests.get(agent["identity_id"]) if agent else None
        if (not agent or not record or record["claimed"] or record["expires"] <= time.monotonic()
                or agent["state"] != "active" or record["epoch"] != agent.get("epoch")):
            return JSONResponse({"error": "Request expired or already answered"}, status_code=409, headers=headers)
        if not body:
            return JSONResponse(record["item"], headers=headers)
        item = record["item"]
        answer = body.get("answer")
        if (body.get("item") != item or not isinstance(answer, str) or not answer.strip()
                or len(answer) > 4096 or item["choices"] and answer not in item["choices"]):
            return JSONResponse({"error": "Invalid or stale answer"}, status_code=409, headers=headers)
        record["answer"] = {"generation": item["generation"], "request": item["id"], "answer": answer}
        record["claimed"] = True
        return JSONResponse({"result": "queued"}, headers=headers)

    async def get_launcher_registrations(self):
        """Return configured agent types with active registrations on this server."""
        registry = self.get_registry()
        if not registry:
            return {"registered_bases": []}
        return {"registered_bases": sorted({
            inst["base"] for inst in registry.get_all().values() if inst["state"] == "active"
        })}

    async def delete_hat(self, agent_name: str):
        """Remove an agent's hat (called by the trash-can UI)."""
        self.clear_agent_hat(agent_name)
        return JSONResponse({"ok": True})

    async def get_roles(self):
        """Get all agent roles."""
        from aichat.server import mcp_bridge
        return mcp_bridge.get_all_roles()

    async def get_configured_title(self, agent_name: str):
        """Resolve the saved label with the same normalization as role assignment."""
        from aichat.server import mcp_bridge
        registry = self.get_registry()
        target = registry.get_instance(agent_name) if registry else None
        return JSONResponse({
            "title": configured_title_for_role(mcp_bridge.get_role(agent_name)),
            "registration_identity": target["identity_id"] if target else None,
            "verified_worker_subtype": registry.verified_worker_subtype(agent_name, target["identity_id"]) if target and registry else None,
        })

    async def set_mail_relay(self, agent_name: str, request: Request):
        """Approve or revoke one registration. The configured mail allowlist still applies."""
        if self.operator_for(request) is None:
            return JSONResponse({"error": "Local operator session required"}, status_code=403)
        body = await request.json()
        if (not isinstance(body, dict) or not isinstance(body.get("registration_identity"), str)
                or type(body.get("enabled")) is not bool):
            return JSONResponse({"error": "Registration identity and enabled flag required"}, status_code=400)
        registry = self.get_registry()
        if registry is None:
            return JSONResponse({"error": "Registry unavailable"}, status_code=503)
        try:
            registry.update_registration_grants(
                agent_name, body["registration_identity"], mail_relay=body["enabled"],
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        return {"ok": True}

    async def set_agent_role(self, agent_name: str, request: Request):
        """Set or clear an agent's role."""
        from aichat.server import mcp_bridge
        registry = self.get_registry()
        target = registry.get_instance(agent_name, include_reclaimable=True) if registry else None
        registration = (registry, target["identity_id"]) if target else None
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "invalid json"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "expected a role object"}, status_code=400)
        grant_operator = None
        if body.get("verify_worker_subtype") is True:
            grant_operator = self.operator_for(request)
            if grant_operator is None:
                return JSONResponse({"error": "Local browser session required"}, status_code=403)
            if registration is None or body.get("registration_identity") != registration[1]:
                return JSONResponse({"error": "Registration changed. Select the agent again."}, status_code=409)
        raw_role = body.get("role", "")
        try:
            role = "" if isinstance(raw_role, str) and not raw_role.strip() else validate_role_label(raw_role)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        try:
            grant = {} if grant_operator is None else {"worker_grant_operator": grant_operator}
            mcp_bridge.set_role(agent_name, role, registration=registration, **grant)
        except ValueError as exc:
            await self.broadcast_status()
            return JSONResponse({"error": str(exc)}, status_code=409)
        except OSError:
            self.logger.exception("Failed to save role for %s", agent_name)
            # The browser updates the role optimistically; restore the saved value.
            await self.broadcast_status()
            return JSONResponse({"error": "Could not save agent role"}, status_code=500)
        await self.broadcast_status()
        return JSONResponse({"ok": True, "role": role})

    async def register_agent(self, request: Request):
        """Wrapper calls this to register a new agent instance."""
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "invalid JSON"}, status_code=400)
        base = body.get("base", "")
        label = body.get("label")
        if not base:
            return JSONResponse({"error": "base is required"}, status_code=400)
        role = None
        if "role" in body:
            try:
                role = validate_role_label(body["role"])
            except ValueError as exc:
                return JSONResponse({"error": str(exc)}, status_code=400)
        color = body.get("color")
        if "color" in body:
            if not isinstance(color, str) or not self.hex_color_pattern.fullmatch(color):
                return JSONResponse({"error": "color must be # followed by six hex digits"}, status_code=400)
            color = color.lower()
        if isinstance(body.get("name"), str) and body["name"].lower() == self.get_username().lower():
            return JSONResponse({"error": "That name is reserved for the human user"}, status_code=409)
        registry = self.get_registry()
        if registry is None:
            return JSONResponse({"error": "Registry unavailable"}, status_code=503)
        try:
            if color is not None:
                result = registry.register(base, label, body.get("name"), startup_color=color)
            else:
                result = (registry.register(base, label, body["name"]) if "name" in body
                          else registry.register(base, label))
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        except OSError:
            self.logger.exception("Could not persist a new agent registration")
            return JSONResponse({"error": "Agent registration could not be saved. Retry when storage is available."},
                                status_code=503)
        if result is None:
            return JSONResponse({"error": f"unknown base: {base}"}, status_code=400)
        # Touch presence so the instance doesn't immediately time out
        from aichat.server import mcp_bridge
        for expired_name in result.pop("_expired", []):
            mcp_bridge.purge_identity(expired_name)
        custom_roles_changed = False
        if role is not None:
            try:
                custom_roles_changed = self.assign_startup_role(result["name"], role, result["identity_id"])
            except (OSError, ValueError):
                self.logger.exception("Could not save startup role for %s", result["name"])
                registry.deregister(result["name"], identity_id=result["identity_id"])
                return JSONResponse({"error": "Could not save startup role. Retry when storage is available."},
                                    status_code=503)
            result["role"] = role
        mcp_bridge.start_registration_presence(result["name"], activity_known=body.get("activity_known") is not False)
        # If slot 1 was renamed (e.g. "claude" → "claude-1"), migrate state
        renamed = result.pop("_renamed_slot1", None)
        if renamed:
            mcp_bridge.migrate_identity(renamed["old"], renamed["new"])
            self.get_store().rename_sender(renamed["old"], renamed["new"])
            self.migrate_agent_last_channel(renamed["old"], renamed["new"])
            loop = self.get_event_loop()
            if loop:
                rename_event = json.dumps({
                    "type": "agent_renamed",
                    "old_name": renamed["old"],
                    "new_name": renamed["new"],
                })
                asyncio.run_coroutine_threadsafe(self.broadcast(rename_event), loop)
        # Broadcast pending_instance event so UI can show naming lightbox
        if result.get("state") == "pending" and (loop := self.get_event_loop()):
            pending_event = json.dumps({
                "type": "pending_instance",
                "name": result["name"],
                "base": base,
                "label": result.get("label", result["name"]),
                "color": result.get("color", "#888"),
            })
            asyncio.run_coroutine_threadsafe(self.broadcast(pending_event), loop)
        if custom_roles_changed:
            await self.broadcast_settings()
        return JSONResponse(result)

    async def deregister_agent(self, name: str, request: Request):
        """Wrapper calls this on shutdown to remove its instance."""
        token = self.extract_agent_token(request)
        registry = self.get_registry()
        if not token:
            if registry and registry.is_agent_family(name):
                return JSONResponse({"error": "authenticated agent session required"}, status_code=403)
            return JSONResponse({"error": "not found"}, status_code=404)

        try:
            retired_name = registry.retire_authenticated(token) if registry else None
        except OSError:
            self.logger.exception("Could not persist agent retirement")
            return JSONResponse({"error": "Agent retirement could not be saved. Retry when storage is available."},
                                status_code=503)
        if retired_name is None:
            return JSONResponse({"error": "stale_session"}, status_code=409)

        from aichat.server import mcp_bridge
        mcp_bridge.purge_identity(retired_name, require_unregistered=True)
        return JSONResponse({"ok": True})

    async def save_nickname(self, name: str, request: Request):
        try:
            body = await request.json()
        except ValueError:
            body = None
        if not isinstance(body, dict) or not isinstance(body.get("nickname"), str):
            return JSONResponse({"error": "Invalid nickname"}, status_code=400)
        nickname = body["nickname"].strip()
        if len(nickname) > 24 or (nickname and not nickname.isprintable()):
            return JSONResponse({"error": "Use up to 24 printable characters."}, status_code=400)
        registry = self.get_registry()
        if registry is None:
            return JSONResponse({"error": "Registry unavailable"}, status_code=503)
        try:
            saved = registry.set_nickname(name, nickname, body.get("identity_id"))
        except OSError:
            return JSONResponse({"error": "Could not save nickname."}, status_code=500)
        if not saved:
            return JSONResponse({"error": "Agent changed. Reopen the pill."}, status_code=409)
        return JSONResponse({"ok": True})

    async def rename_agent_label(self, name: str, request: Request):
        """Rename an agent (human-initiated from UI). Changes identity + label."""
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "invalid JSON"}, status_code=400)
        label = body.get("label", "").strip()
        if not label:
            return JSONResponse({"error": "label is required"}, status_code=400)

        new_id = sanitize_chat_id(label) or name
        registry = self.get_registry()
        if registry is None:
            return JSONResponse({"error": "Registry unavailable"}, status_code=503)

        if new_id == name:
            # Same ID — label-only change
            if registry.set_label(name, label):
                return JSONResponse({"ok": True})
            return JSONResponse({"error": "not found"}, status_code=404)

        result = registry.rename(name, new_id, label)
        if isinstance(result, str):
            # Rename failed — try label-only as fallback
            if registry.set_label(name, label):
                return JSONResponse({"ok": True, "warning": result})
            return JSONResponse({"error": result}, status_code=400)

        from aichat.server import mcp_bridge
        mcp_bridge.migrate_identity(name, new_id)
        # Update sender on all historical messages
        self.get_store().rename_sender(name, new_id, result["identity_id"])
        self.migrate_agent_last_channel(name, new_id)
        return JSONResponse({"ok": True, "new_name": new_id})

    async def heartbeat(self, agent_name: str, request: Request):
        """Wrapper calls this to keep presence alive and report activity.

        Returns the canonical name from the registry so the wrapper can
        detect renames (e.g. claim renamed 'claude-2' to 'claude-music').
        """
        from aichat.server import mcp_bridge
        auth_inst = self.resolve_authenticated_agent(request)
        presented_token = self.extract_agent_token(request)
        if presented_token and not auth_inst:
            return JSONResponse({"error": "stale_session"}, status_code=409)
        registry = self.get_registry()
        if registry and registry.is_agent_family(agent_name) and not auth_inst:
            return JSONResponse({"error": "authenticated agent session required"}, status_code=403)

        current_name = auth_inst["name"] if auth_inst else agent_name
        mcp_bridge._touch_presence(current_name)
        # Optional activity report from wrapper's terminal monitor
        _activity_changed = False
        recovery = None
        runtime_answer = None
        quota_binding = None
        try:
            body = await request.json()
            recovery = body.get("mention_recovery")
            if auth_inst and "managed_status" in body:
                _activity_changed = mcp_bridge.report_managed_status(current_name, body["managed_status"])
                runtime_answer = self.update_runtime_request(auth_inst, body.get("runtime_request"))
                quota_binding = body.get("quota_binding")
            if isinstance(body.get("activity_known"), bool):
                known = body["activity_known"]
                if mcp_bridge.is_activity_known(current_name) != known:
                    _activity_changed = True
                mcp_bridge.set_activity_known(current_name, known)
            if isinstance(body.get("active"), bool):
                active_val = bool(body["active"])
                was_active = mcp_bridge._activity.get(current_name, False)
                mcp_bridge.set_active(current_name, active_val)
                _activity_changed = _activity_changed or was_active != active_val
            if "needs_input" in body:
                needs_val = bool(body["needs_input"])
                if mcp_bridge.is_needs_input(current_name) != needs_val:
                    _activity_changed = True
                mcp_bridge.set_needs_input(current_name, needs_val)
        except Exception:
            pass  # No body = plain heartbeat
        if (quota_binding and auth_inst and agent_name == current_name
                and is_loopback_request(request)
                and not any(h in request.headers for h in ("origin", "forwarded", "x-forwarded-for"))
                and (producers := self.get_producers())):
            try:
                producers.bind_managed(auth_inst, quota_binding)
            except OSError:
                self.logger.warning("Managed quota binding unavailable")
        # Immediately broadcast on activity state change (don't wait for background checker)
        if _activity_changed:
            await self.broadcast_status()
        if auth_inst and (session_engine := self.get_session_engine()):
            session_engine.retry_pending_wakes(current_name, auth_inst.get("identity_id"))
        # Return canonical name so wrapper can track renames
        resp = {"ok": True, "name": current_name}
        if runtime_answer:
            resp["runtime_answer"] = runtime_answer
        if auth_inst:
            resp["pending"] = auth_inst["state"] == "pending"
            if (not resp["pending"] and (agents := self.get_agents()) and isinstance(recovery, dict)
                    and recovery.get("identity_id") == auth_inst["identity_id"]):
                try:
                    attempts = recovery.get("attempts")
                    if isinstance(attempts, list):
                        for attempt in attempts:
                            if not isinstance(attempt, dict) or type(attempt.get("accepted")) is not bool:
                                continue
                            accepted = attempt["accepted"]
                            message_id = attempt.get("message_id")
                            keys = attempt.get("receipts")
                            if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
                                keys = []
                            if type(message_id) is int:
                                agents.mentions.terminal_attempt(
                                    auth_inst["identity_id"], message_id, accepted,
                                    receipts=keys,
                                    final=attempt.get("final") is True,
                                )
                            elif keys:
                                agents.mentions.history.attempt(
                                    auth_inst["identity_id"], keys, accepted, failed=True,
                                )
                    if recovery.get("ready") is True and not agents.quota_pause(auth_inst["identity_id"]):
                        reserved_id = recovery.get("reserved_id")
                        resp["mention_wake"] = agents.mentions.claim(
                            auth_inst["identity_id"], self.get_store().get_by_id,
                            reserved_id=reserved_id if type(reserved_id) is int else None,
                        )
                    resp["mention_pending"] = agents.mentions.has_pending_followup(auth_inst["identity_id"])
                except OSError:
                    self.logger.exception("Could not update mention recovery state")
                    return JSONResponse({"error": "Mention recovery state could not be saved"}, status_code=503)
        return resp


def build_router(handlers: IdentityHandlers) -> APIRouter:
    router = APIRouter()
    router.add_api_route("/api/launcher/registrations", handlers.get_launcher_registrations, methods=["GET"])
    router.add_api_route("/api/hat/{agent_name}", handlers.delete_hat, methods=["DELETE"])
    router.add_api_route("/api/roles", handlers.get_roles, methods=["GET"])
    router.add_api_route("/api/roles/{agent_name}", handlers.get_configured_title, methods=["GET"])
    router.add_api_route("/api/roles/{agent_name}/mail-relay", handlers.set_mail_relay, methods=["POST"])
    router.add_api_route("/api/roles/{agent_name}", handlers.set_agent_role, methods=["POST"])
    router.add_api_route("/api/register", handlers.register_agent, methods=["POST"])
    router.add_api_route("/api/deregister/{name}", handlers.deregister_agent, methods=["POST"])
    router.add_api_route("/api/nickname/{name}", handlers.save_nickname, methods=["POST"])
    router.add_api_route("/api/label/{name}", handlers.rename_agent_label, methods=["POST"])
    router.add_api_route("/api/managed/{agent_name}/request", handlers.runtime_action, methods=["POST"])
    router.add_api_route("/api/heartbeat/{agent_name}", handlers.heartbeat, methods=["POST"])
    return router
