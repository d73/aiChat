"""Jobs and related message HTTP routes."""

import json
import time
import traceback
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from dataclasses import dataclass

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from aichat.common.channel_names import SYSTEM_READ_ONLY, is_system_channel
from aichat.common.decision_cards import closed_decision_card

from aichat.jobs.job_reopen import ReopenConflict
from aichat.jobs.job_watchdog import JobWatchdog, WatchdogConflict
from aichat.jobs.jobs import (
    AssignmentConflict, DecisionReconciliationPending, JobPinConflict, InvalidJobReply, UnavailableJobReply, JobStore, WaitPermissionError,
    normalize_waiting_on,
)
from aichat.server.agents import AgentTrigger
from aichat.server.mcp_bridge import get_role
from aichat.server.registry import RuntimeRegistry
from aichat.server.store import MessageStore


@dataclass
class JobWriteHandlers:
    """Jobs endpoints with runtime dependencies supplied by the composition root."""

    get_store: Callable[[], MessageStore]
    get_jobs: Callable[[], JobStore | None]
    get_registry: Callable[[], RuntimeRegistry | None]
    get_agents: Callable[[], AgentTrigger]
    get_watchdog: Callable[[], JobWatchdog]
    get_username: Callable[[], str]
    operator_for: Callable[[Request], str | None]
    missing_job: Callable[..., JSONResponse]
    missing_message: Callable[..., JSONResponse]
    broadcast: Callable[[str], Awaitable[None]]
    on_operator_activity: Callable[[Request], Awaitable[None]] | None = None


    def _jobs(self) -> JobStore:
        jobs = self.get_jobs()
        if jobs is None:
            raise RuntimeError("JobStore is unavailable before configuration")
        return jobs

    async def demote_proposal(self, msg_id: int):
        """Demote a proposal-style message back to a regular chat message."""
        store = self.get_store()
        msg = store.get_by_id(msg_id)
        if msg and is_system_channel(msg.get("channel")):
            return JSONResponse({"error": SYSTEM_READ_ONLY}, status_code=403)
        if not msg:
            return self.missing_message(msg_id)
        msg_type = msg.get("type")
        if msg_type not in {"job_proposal", "session_draft"}:
            return JSONResponse({"error": "not a proposal"}, status_code=400)
        meta = msg.get("metadata", {})
        updated_fields = {"type": "chat", "metadata": {}}

        if msg_type == "job_proposal":
            body_text = meta.get("body", "")
            title = meta.get("title", "")
            plain_text = f"**{title}**\n\n{body_text}" if title else body_text or msg.get("text", "")
            updated_fields["text"] = plain_text
        else:
            tmpl = meta.get("template")
            errors = meta.get("errors", []) or []
            proposed_by = meta.get("proposed_by") or msg.get("sender", "system")
            parts = []

            if isinstance(tmpl, dict):
                name = str(tmpl.get("name", "")).strip()
                desc = str(tmpl.get("description", "")).strip()
                if name:
                    parts.append(f"**{name}**")
                if desc:
                    parts.append(desc)
                phases = tmpl.get("phases") or []
                if phases:
                    lines = []
                    for i, ph in enumerate(phases, 1):
                        ph_name = ph.get("name", f"Round {i}")
                        participants = ", ".join(ph.get("participants", []))
                        line = f"{i}. {ph_name}"
                        if participants:
                            line += f" -- {participants}"
                        prompt = (ph.get("prompt") or "").strip()
                        if prompt:
                            line += f"\n   {prompt}"
                        lines.append(line)
                    parts.append("\n".join(lines))
            else:
                label = str(msg.get("text", "")).strip() or "Session draft"
                parts.append(label)
                if errors:
                    parts.append("\n".join(f"- {e}" for e in errors))

            updated_fields["sender"] = proposed_by
            updated_fields["text"] = "\n\n".join(p for p in parts if p).strip()

        updated = store.update_message(msg_id, updated_fields)
        if updated:
            # Broadcast the updated message to all clients
            payload = json.dumps({"type": "edit", "message": updated})
            await self.broadcast(payload)
        return updated or {"ok": True}

    async def resolve_decision(self, msg_id: int, request: Request):
        """Resolve an inline decision card by recording the chosen option."""
        body = await request.json()
        return await self.resolve_decision_choice(msg_id, body.get("choice", ""), operator_request=request)

    async def resolve_decision_choice(
        self, msg_id: int, chosen: str, *, reply_note: str = "", reply_uid: str | None = None,
        from_decision_mail: bool = False, operator_request: Request | None = None,
    ):
        """Commit a choice and post its answer with an optional internal email note."""
        store = self.get_store()
        jobs = self.get_jobs()
        if not chosen:
            return JSONResponse({"error": "choice is required"}, status_code=400)
        # Atomic check + resolve under lock to prevent double-click race
        error = None
        channel = "general"
        sender = ""
        sender_identity = None
        guard = jobs.decision_answer_guard(msg_id) if jobs is not None else nullcontext(lambda _card: None)
        with guard as pending_owner, store._lock:
            position, msg = store._message_row(msg_id)
            if not msg:
                error = ("message not found", 404)
            elif is_system_channel(msg.get("channel")):
                error = (SYSTEM_READ_ONLY, 403)
            elif msg.get("type") != "decision":
                error = ("not a decision message", 400)
            else:
                meta = msg.get("metadata") or {}
                if not isinstance(meta, dict):
                    error = ("invalid decision metadata", 400)
                elif "job_reopen" in meta:
                    error = ("use the bound Job reopen decision endpoint", 409)
                elif meta.get("closed_by_job"):
                    return JSONResponse({"error": "decision closed by Job", "message": msg}, status_code=409)
                elif owner := pending_owner(msg):
                    return JSONResponse(
                        {"error": "decision closed by Job", "message": closed_decision_card(msg, owner)},
                        status_code=409,
                    )
                elif meta.keys() - {"choices", "resolved", "chosen"}:
                    error = ("this decision has no active handler", 409)
                elif meta.get("resolved"):
                    error = ("already resolved", 400)
                else:
                    valid_choices = meta.get("choices", [])
                    if valid_choices and chosen not in valid_choices:
                        error = (f"invalid choice. Valid: {valid_choices}", 400)
                    else:
                        previous = dict(msg)
                        meta = dict(meta)
                        meta["resolved"] = True
                        meta["chosen"] = chosen
                        msg["metadata"] = meta
                        channel = msg.get("channel", "general")
                        sender = msg.get("sender", "")
                        if msg.get("sender_kind") == "agent":
                            sender_identity = msg.get("sender_identity")
                        try:
                            store._save_message(position, msg)
                            store._rewrite()
                        except OSError as exc:
                            store._save_message(position, previous)
                            raise OSError(exc.errno, f"Could not save decision: {exc}", str(store._path.resolve())) from exc
        if error == ("message not found", 404):
            return self.missing_message(msg_id)
        if error:
            return JSONResponse({"error": error[0]}, status_code=error[1])
        # Post the chosen answer as a regular chat message tagged @sender
        username = self.get_username()
        metadata = None
        registry = self.get_registry()
        if sender_identity and registry:
            instance = registry.get_active_instance_by_identity(sender_identity)
            sender = instance["name"] if instance else ""
            metadata = {"decision_author_identity": sender_identity}
        reply_text = f"@{sender} {chosen}" if sender else chosen
        if reply_note:
            reply_text = f"{reply_text}\n\n{reply_note}"
        try:
            store.add(username, reply_text, reply_to=msg_id, channel=channel,
                      sender_kind="human", metadata=metadata, uid=reply_uid, once=reply_uid is not None,
                      _from_decision_mail=from_decision_mail)
        except Exception:
            if reply_uid is not None:
                raise
            traceback.print_exc()
        else:
            if operator_request is not None and self.on_operator_activity is not None:
                await self.on_operator_activity(operator_request)
        # Broadcast updated decision card so the UI swaps buttons to resolved state
        updated = store.get_by_id(msg_id)
        if updated:
            await self.broadcast(json.dumps({"type": "message_update", "message": updated}))
        return {"ok": True, "chosen": chosen}

    async def quota_handoff_action(self, job_id: int, request: Request):
        if self.operator_for(request) is None:
            return JSONResponse({"error": "Local browser session required"}, status_code=403)
        try:
            body = await request.json()
            if not isinstance(body, dict) or body.keys() != {"episode", "choice"}:
                raise ValueError("Supply the quota episode and choice.")
            job = self._jobs().quota_handoff_action(
                job_id, body["episode"], body["choice"], time.time(), is_operator=True,
            )
        except WaitPermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except AssignmentConflict as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        if job is None:
            return self.missing_job(job_id)
        self.get_agents().dispatch_job_invitations(self._jobs())
        return job

    async def update_handoff_policy(self, job_id: int, request: Request):
        if self.operator_for(request) is None:
            return JSONResponse({"error": "Local browser session required"}, status_code=403)
        try:
            body = await request.json()
            if not isinstance(body, dict) or body.keys() != {
                "job_uid", "expected_version", "expected_assignment_id", "handoff_policy",
            }:
                raise ValueError("Supply the Job UID, policy revision, assignment ID and handoff policy.")
            job = self._jobs().update_handoff_policy(
                job_id, body["job_uid"], body["expected_version"], body["handoff_policy"],
                expected_assignment_id=body["expected_assignment_id"], is_operator=True,
            )
        except AssignmentConflict as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        if job is None:
            return self.missing_job(job_id)
        return job

    def can_reassign(self, request: Request) -> bool:
        if self.operator_for(request) is not None:
            return True
        registry = self.get_registry()
        authorization = request.headers.get("authorization", "")
        token = (authorization[7:] if authorization.lower().startswith("bearer ")
                 else request.headers.get("x-agent-token", "")).strip()
        identity = registry.resolve_archive_leader(token) if registry else None
        if registry is None or identity is None:
            return False
        actor = registry.get_active_instance_by_identity(identity)
        return bool(actor and registry.has_active_leader_authority(
            actor["name"], identity, role=get_role(actor["name"]),
        ))

    async def update_job(self, job_id: int, request: Request):
        """Update a job's status, title, assignee, or waiting-on recipient."""
        jobs = self._jobs()
        body = await request.json()
        if not isinstance(body, dict):
            return JSONResponse({"error": "Expected a Job update object"}, status_code=400)
        if "assignee" in body:
            if not self.can_reassign(request):
                return JSONResponse({"error": "Only the operator or an active Leader can reassign a Job."},
                                    status_code=403)
            if not isinstance(body["assignee"], str):
                return JSONResponse({"error": "Assignee must be a string."}, status_code=400)
        if "wait_target" in body:
            if body.keys() != {"wait_target"}:
                return JSONResponse({"error": "wait_target must be the only Job update"}, status_code=400)
            if self.operator_for(request) is None:
                return JSONResponse({"error": "Local browser session required"}, status_code=403)
            try:
                result = jobs.set_wait_target(job_id, body["wait_target"], can_read=lambda job: True,
                                              is_operator=True)
            except AssignmentConflict as exc:
                return JSONResponse({"error": str(exc)}, status_code=409)
            except ValueError as exc:
                return JSONResponse({"error": str(exc)}, status_code=400)
            return result if result is not None else self.missing_job(job_id)
        waiting_on = None
        if "waiting_on" in body:
            try:
                waiting_on = normalize_waiting_on(body["waiting_on"])
            except ValueError as exc:
                return JSONResponse({"error": str(exc)}, status_code=400)
        result = None
        if "status" in body:
            result = jobs.update_status(job_id, body["status"])
            if result is None:
                return self.missing_job(job_id, "not found or invalid transition")
        if "title" in body:
            result = jobs.update_title(job_id, body["title"])
        if "assignee" in body:
            try:
                result = jobs.update_assignee(job_id, body["assignee"])
            except AssignmentConflict as exc:
                return JSONResponse({"error": str(exc)}, status_code=409)
        if "waiting_on" in body:
            try:
                result = jobs.update_waiting_on(job_id, waiting_on, is_operator=self.operator_for(request) is not None)
            except WaitPermissionError as exc:
                return JSONResponse({"error": str(exc)}, status_code=403)
        if result is None:
            return self.missing_job(job_id, "not found or invalid")
        return result

    async def apply_job_watchdog_action(self, job_id: int, request: Request):
        actor = self.operator_for(request)
        if actor is None:
            return JSONResponse({"error": "Local browser session required"}, status_code=403)
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse({"error": "Expected a watchdog action object"}, status_code=400)
        if not isinstance(body, dict) or body.get("action") not in ("snooze", "reping"):
            return JSONResponse({"error": "Invalid watchdog action"}, status_code=400)
        action, minutes = body["action"], body.get("minutes")
        if action == "snooze" and (type(minutes) is not int or minutes not in (15, 30, 60)):
            return JSONResponse({"error": "Snooze duration must be 15, 30, or 60 minutes"}, status_code=400)
        try:
            result = self.get_watchdog().action(job_id, action, minutes)
        except WatchdogConflict as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        if result is None:
            return self.missing_job(job_id)
        return result

    async def create_job_reopen_request(self, job_id: int, request: Request):
        jobs = self._jobs()
        store = self.get_store()
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse({"error": "Expected JSON for the reopen request"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "Expected a reopen request object"}, status_code=400)
        try:
            result = jobs.request_reopen(job_id, expected_uid=body.get("job_uid"),
                                         expected_version=body.get("expected_version"),
                                         requester="local-browser", reason=body.get("reason"))
        except ReopenConflict as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        reopen = result["request"]
        job = result["job"]
        card = store.add(
            "system", f"Job #{job_id} reopen request: {reopen['reason']}",
            msg_type="decision", channel=job["channel"], sender_kind="system",
            metadata={"choices": ["Approve", "Decline", "Needs clarification"],
                      "job_reopen": {"job_id": job_id, "job_uid": reopen["job_uid"],
                                     "expected_version": reopen["job_version"], "request_id": reopen["id"]}},
            uid=f"job-reopen-{reopen['id']}", once=True,
        )
        return {**result, "card_msg_id": card["id"]}

    async def decide_job_reopen_request(self, job_id: int, request_id: str, request: Request):
        jobs = self._jobs()
        actor = self.operator_for(request)
        if actor is None:
            return JSONResponse({"error": "Local browser session required"}, status_code=403)
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse({"error": "Expected JSON for the reopen decision"}, status_code=400)
        if not isinstance(body, dict) or body.get("decision") not in ("approve", "decline", "clarify"):
            return JSONResponse({"error": "Invalid reopen decision"}, status_code=400)
        try:
            result = jobs.decide_reopen(job_id, request_id, expected_uid=body.get("job_uid"),
                                        expected_version=body.get("expected_version"), actor=actor,
                                        role="owner", decision=body["decision"], source="local-browser")
        except ReopenConflict as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        return result

    async def reorder_jobs(self, request: Request):
        """Reorder jobs within a status group (globally, not per-channel)."""
        body = await request.json()
        status = body.get("status", "open")
        ordered_ids = body.get("ordered_ids", [])
        if not isinstance(ordered_ids, list) or len(ordered_ids) == 0:
            return JSONResponse({"error": "ordered_ids required"}, status_code=400)
        updated = self._jobs().reorder(status=status, ordered_ids=ordered_ids)
        return {"ok": True, "updated": len(updated)}

    async def post_job_message(self, job_id: int, request: Request):
        """Post a message to a job."""
        body = await request.json()
        text = body.get("text", "").strip()
        sender = body.get("sender", "user")
        attachments = body.get("attachments", [])
        if not text and not attachments:
            return JSONResponse({"error": "text or attachments required"}, status_code=400)
        msg_type = body.get("type", "chat")
        reply = {key: body[key] for key in ("reply_to", "reply_job_uid") if key in body}
        try:
            msg = await request.app.state.job_service.post_message(
                job_id, sender, text, attachments=attachments, msg_type=msg_type,
                verified_operator=msg_type == "chat" and self.operator_for(request) is not None,
                **({"reply": reply} if reply else {}),
            )
        except InvalidJobReply as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except UnavailableJobReply as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        if msg is None:
            return self.missing_job(job_id, "job not found")
        if msg_type == "chat" and self.on_operator_activity is not None:
            await self.on_operator_activity(request)
        return msg

    async def set_job_message_pin(self, job_id: int, msg_id: int, request: Request):
        """Set the pin state of one message in the identified Job."""
        if self.operator_for(request) is None:
            return JSONResponse({"error": "operator access required"}, status_code=403)
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse({"error": "invalid JSON"}, status_code=400)

        if msg_id < 0:
            return JSONResponse({"error": "invalid message id"}, status_code=400)
        if not isinstance(body, dict) or not isinstance(body.get("job_uid"), str) or not body["job_uid"]:
            return JSONResponse({"error": "job_uid is required"}, status_code=400)
        if "state" not in body or body["state"] not in (None, "todo", "done"):
            return JSONResponse({"error": "state must be todo, done, or null"}, status_code=400)

        try:
            target = self._jobs().set_message_pin(job_id, body["job_uid"], msg_id, body["state"])
        except JobPinConflict as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        if target is None:
            return JSONResponse({"error": "Job message not found"}, status_code=404)
        return target

    async def delete_job_message(self, job_id: int, msg_id: int, request: Request):
        """Soft-delete a message in a job thread."""
        if self.operator_for(request) is None:
            return JSONResponse({"error": "operator access required"}, status_code=403)
        result = self._jobs().delete_message(job_id, msg_id)
        if result is None:
            return self.missing_job(job_id)
        return {"ok": True, **result}

    async def resolve_job_message(self, job_id: int, msg_index: int, request: Request):
        """Resolve a suggestion message (accept/dismiss)."""
        body = await request.json()
        resolution = body.get("resolution", "dismissed")
        try:
            result = self._jobs().resolve_message(job_id, msg_index, resolution)
        except IndexError:
            return JSONResponse({"error": "invalid message index"}, status_code=400)
        if result is None:
            return self.missing_job(job_id)
        author_identity, channel = result
        if resolution == "accepted" and author_identity:
            self.get_agents().notify_suggestion_accepted(author_identity, channel, job_id)

        return {"ok": True, "resolution": resolution}

    async def delete_job(self, job_id: int, request: Request):
        """Delete or archive a job. ?permanent=true for real delete."""
        if self.operator_for(request) is None:
            return JSONResponse({"error": "operator access required"}, status_code=403)
        jobs = self._jobs()
        permanent = request.query_params.get("permanent", "").lower() == "true"
        if permanent:
            try:
                result = jobs.delete(job_id)
            except DecisionReconciliationPending as exc:
                return JSONResponse({"error": str(exc)}, status_code=503)
        else:
            result = jobs.update_status(job_id, "archived", cancel=True)
        if result is None:
            return self.missing_job(job_id)
        return result


def build_router(handlers: JobWriteHandlers, *, missing_job: Callable[[int, str], JSONResponse]) -> APIRouter:
    router = APIRouter()

    async def get_jobs(request: Request, channel: str = "", status: str = ""):
        """List jobs, optionally filtered."""
        return request.app.state.job_service.list_jobs(channel, status)

    async def get_job(job_id: int, request: Request):
        job = request.app.state.job_service.get_job(job_id)
        if job is None:
            return missing_job(job_id, "Job not found")
        return job

    async def get_job_messages(job_id: int, request: Request):
        """Get all messages in a job."""
        messages = request.app.state.job_service.get_messages(job_id)
        if messages is None:
            return missing_job(job_id, "not found")
        return messages

    router.add_api_route("/api/jobs", get_jobs, methods=["GET"])
    router.add_api_route("/api/messages/{msg_id}/demote", handlers.demote_proposal, methods=["POST"])
    router.add_api_route("/api/messages/{msg_id}/resolve_decision", handlers.resolve_decision, methods=["POST"])
    router.add_api_route("/api/jobs/{job_id}", get_job, methods=["GET"])
    router.add_api_route("/api/jobs/{job_id}", handlers.update_job, methods=["PATCH"])
    router.add_api_route("/api/jobs/{job_id}/handoff-policy", handlers.update_handoff_policy, methods=["PUT"])
    router.add_api_route("/api/jobs/{job_id}/quota-handoff", handlers.quota_handoff_action, methods=["POST"])
    router.add_api_route("/api/jobs/{job_id}/watchdog/actions", handlers.apply_job_watchdog_action, methods=["POST"])
    router.add_api_route("/api/jobs/{job_id}/reopen-requests", handlers.create_job_reopen_request, methods=["POST"])
    router.add_api_route(
        "/api/jobs/{job_id}/reopen-requests/{request_id}/decision",
        handlers.decide_job_reopen_request,
        methods=["POST"],
    )
    router.add_api_route("/api/jobs/reorder", handlers.reorder_jobs, methods=["POST"])
    router.add_api_route("/api/jobs/{job_id}/messages", get_job_messages, methods=["GET"])
    router.add_api_route("/api/jobs/{job_id}/messages", handlers.post_job_message, methods=["POST"])
    router.add_api_route(
        "/api/jobs/{job_id}/messages/{msg_id}/pin", handlers.set_job_message_pin, methods=["PUT"],
    )
    router.add_api_route("/api/jobs/{job_id}/messages/{msg_id}", handlers.delete_job_message, methods=["DELETE"])
    router.add_api_route(
        "/api/jobs/{job_id}/messages/{msg_index}/resolve",
        handlers.resolve_job_message,
        methods=["POST"],
    )
    router.add_api_route("/api/jobs/{job_id}", handlers.delete_job, methods=["DELETE"])
    return router
