"""Jobs and related message HTTP routes."""

import json
import time
import traceback
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from dataclasses import dataclass
from functools import partial

from fastapi import APIRouter, Depends, HTTPException, Request
from aichat.server.job_capability import DISABLED, job_payload
from fastapi.responses import JSONResponse

from aichat.common.channel_names import SYSTEM_READ_ONLY, is_system_channel
from aichat.common.decision_cards import DecisionRejected

from aichat.jobs.workflow import actions
from aichat.jobs.job_reopen import ReopenConflict
from aichat.jobs.job_watchdog import JobWatchdog, WatchdogConflict
from aichat.jobs.inspector import InspectionViewer
from aichat.jobs.gateway import BrowserActor, JobGateway, SetWaitingOn, SetWaitTarget
from aichat.jobs.jobs import (
    AssignmentConflict, DecisionReconciliationPending, JobPinConflict, InvalidJobReply, UnavailableJobReply, JobStore, WaitPermissionError,
    normalize_waiting_on,
)
from aichat.server.agents import AgentTrigger
from aichat.server.registry import RuntimeRegistry
from aichat.server.store import MessageStore
from aichat.server.http_errors import error_response, json_object, operator_required


@dataclass
class JobWriteHandlers:
    """Jobs endpoints with runtime dependencies supplied by the composition root."""

    get_store: Callable[[], MessageStore]
    get_jobs: Callable[[], JobGateway | JobStore | None]
    get_registry: Callable[[], RuntimeRegistry | None]
    get_agents: Callable[[], AgentTrigger]
    get_watchdog: Callable[[], JobWatchdog]
    get_username: Callable[[], str]
    operator_for: Callable[[Request], str | None]
    missing_job: Callable[..., JSONResponse]
    missing_message: Callable[..., JSONResponse]
    broadcast: Callable[[str], Awaitable[None]]
    on_operator_activity: Callable[[Request], Awaitable[None]] | None = None


    async def create_workflow_job(self, request: Request):
        body = await json_object(request)
        if body and ("channel" not in body or {"created_by", "anchor_msg_id", "source_msg_id"} & body.keys()):
            return error_response("Legacy direct creation is unavailable", 405)
        actor = self.operator_for(request)
        if not actor:
            return operator_required()
        if not body or not all(isinstance(body.get(k), str) and body[k].strip() for k in ("title", "channel")):
            return error_response("Title and channel required", 400)
        channel = body["channel"].strip()
        assignee = body.get("assignee", "")
        if not isinstance(assignee, str):
            return error_response("Invalid assignee", 400)
        tags = body.get("tags", [])
        if not isinstance(tags, list):
            return error_response("Expected a list of tags", 400)
        options = dict(workflow=body.get("workflow", "standard"), reviewer=body.get("reviewer"), tags=tags)
        try:
            policy = getattr(request.app.state, "job_customization", None)
            if policy is not None:
                options.update(policy.creation(channel, tags) or {})
            return request.app.state.job_gateway.create_job(
                title=body["title"], job_type="job", channel=channel, created_by=actor,
                assignee=assignee.strip(), **options)
        except ValueError as exc:
            return error_response(str(exc), 400)

    async def review_job(self, job_id: int, request: Request):
        actor = self.operator_for(request)
        gateway = request.app.state.job_gateway
        if request.method == "GET":
            job = gateway.get_job(job_id)
            if not job:
                return self.missing_job(job_id)
            return {**job["workflow"], "actions": actions(job, actor, can_close=bool(actor))}
        if not actor:
            return operator_required()
        body = await json_object(request)
        if not body:
            return error_response("Review action required", 400)
        try:
            result = gateway.review(job_id, job_uid=body.get("job_uid"), actor=actor,
                                    expected_version=body.get("expected_version"),
                                    action=body.get("action"), note=body.get("note", ""))
        except PermissionError as exc:
            return error_response(str(exc), 403)
        except ValueError as exc:
            return error_response(str(exc), 409)
        return result or self.missing_job(job_id)

    async def demote_proposal(self, msg_id: int):
        """Demote a proposal-style message back to a regular chat message."""
        store = self.get_store()
        msg = store.get_by_id(msg_id)
        if msg and is_system_channel(msg.get("channel")):
            return error_response(SYSTEM_READ_ONLY, 403)
        if not msg:
            return self.missing_message(msg_id)
        msg_type = msg.get("type")
        if msg_type not in {"job_proposal", "session_draft"}:
            return error_response("not a proposal", 400)
        meta = msg.get("metadata", {})
        updated_fields = {"type": "chat", "metadata": {}}

        if msg_type == "job_proposal" and self.get_jobs() is None:
            return error_response(DISABLED, 403)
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
        if self.operator_for(request) is None:
            return error_response("Local operator session required", 403)
        if not getattr(request.app.state, "jobs_enabled", True) and job_payload(body):
            return error_response(DISABLED, 403)
        return await self.resolve_decision_choice(msg_id, body.get("choice", ""), operator_request=request)

    async def resolve_decision_choice(
        self, msg_id: int, chosen: str, *, reply_note: str = "", reply_uid: str | None = None,
        from_decision_mail: bool = False, operator_request: Request | None = None,
    ):
        """Commit a choice and post its answer with an optional internal email note."""
        store = self.get_store()
        jobs = self.get_jobs()
        if jobs is None and job_payload(store.get_by_id(msg_id)):
            return error_response(DISABLED, 403)
        if not chosen:
            return error_response("choice is required", 400)
        guard = jobs.decision_answer_guard(msg_id) if jobs is not None else nullcontext(lambda _card: None)
        with guard as pending_owner:
            try:
                msg = store.answer_decision(msg_id, chosen, pending_owner)
            except DecisionRejected as exc:
                payload = {"error": str(exc)}
                if exc.card is not None:
                    payload["message"] = exc.card
                return JSONResponse(payload, status_code=409 if exc.conflict else 400)
            except PermissionError as exc:
                return error_response(str(exc), 403)
        if not msg:
            return self.missing_message(msg_id)
        channel = msg.get("channel", "general")
        sender = msg.get("sender", "")
        sender_identity = msg.get("sender_identity") if msg.get("sender_kind") == "agent" else None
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
            return operator_required()
        try:
            body = await request.json()
            if not isinstance(body, dict) or body.keys() != {"episode", "choice"}:
                raise ValueError("Supply the quota episode and choice.")
            job = request.app.state.job_gateway.quota_handoff_action(
                job_id, body["episode"], body["choice"], time.time(), is_operator=True,
            )
        except WaitPermissionError as exc:
            return error_response(str(exc), 403)
        except AssignmentConflict as exc:
            return error_response(str(exc), 409)
        except ValueError as exc:
            return error_response(str(exc), 400)
        if job is None:
            return self.missing_job(job_id)
        self.get_agents().dispatch_job_invitations(request.app.state.job_gateway)
        return job

    async def update_handoff_policy(self, job_id: int, request: Request):
        if self.operator_for(request) is None:
            return operator_required()
        try:
            body = await request.json()
            if not isinstance(body, dict) or body.keys() != {
                "job_uid", "expected_version", "expected_assignment_id", "handoff_policy",
            }:
                raise ValueError("Supply the Job UID, policy revision, assignment ID and handoff policy.")
            job = request.app.state.job_gateway.update_handoff_policy(
                job_id, body["job_uid"], body["expected_version"], body["handoff_policy"],
                expected_assignment_id=body["expected_assignment_id"], is_operator=True,
            )
        except AssignmentConflict as exc:
            return error_response(str(exc), 409)
        except ValueError as exc:
            return error_response(str(exc), 400)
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
        return bool(registry and registry.active_peer_for_token(token))

    async def update_job(self, job_id: int, request: Request):
        """Update a job's status, title, assignee, or waiting-on recipient."""
        gateway = request.app.state.job_gateway
        body = await request.json()
        if not isinstance(body, dict):
            return error_response("Expected a Job update object", 400)
        if "workflow" in body or "reviewer" in body:
            return error_response("Existing Jobs keep their workflow", 409)
        if "assignee" in body:
            if not self.can_reassign(request):
                return JSONResponse({"error": "Only the operator or an active peer can reassign a Job."},
                                    status_code=403)
            if not isinstance(body["assignee"], str):
                return error_response("Assignee must be a string.", 400)
        if "wait_target" in body:
            if body.keys() != {"wait_target"}:
                return error_response("wait_target must be the only Job update", 400)
            if self.operator_for(request) is None:
                return operator_required()
            try:
                result = request.app.state.job_gateway.set_wait_target(SetWaitTarget(
                    job_id, body["wait_target"], BrowserActor(is_operator=True), can_read=lambda job: True))
            except AssignmentConflict as exc:
                return error_response(str(exc), 409)
            except ValueError as exc:
                return error_response(str(exc), 400)
            return result if result is not None else self.missing_job(job_id)
        waiting_on = None
        if "waiting_on" in body:
            try:
                waiting_on = normalize_waiting_on(body["waiting_on"])
            except ValueError as exc:
                return error_response(str(exc), 400)
        result = None
        if "status" in body:
            if self.operator_for(request) is None:
                return error_response("Local operator session required", 403)
            try:
                result = request.app.state.job_gateway.update_status(job_id, body["status"])
            except ValueError as exc:
                return error_response(str(exc), 409)
            if result is None:
                return self.missing_job(job_id, "not found or invalid transition")
        if "title" in body:
            result = gateway.update_title(job_id, body["title"])
        if "assignee" in body:
            try:
                result = request.app.state.job_gateway.update_assignee(job_id, body["assignee"])
            except ValueError as exc:
                return error_response(str(exc), 409)
        if "waiting_on" in body:
            try:
                result = request.app.state.job_gateway.set_waiting_on(SetWaitingOn(
                    job_id, waiting_on, BrowserActor(is_operator=self.operator_for(request) is not None)))
            except WaitPermissionError as exc:
                return error_response(str(exc), 403)
        if result is None:
            return self.missing_job(job_id, "not found or invalid")
        return result

    async def apply_job_watchdog_action(self, job_id: int, request: Request):
        actor = self.operator_for(request)
        if actor is None:
            return operator_required()
        body = await json_object(request)
        if body is None:
            return error_response("Expected a watchdog action object", 400)
        if body.get("action") not in ("snooze", "reping"):
            return error_response("Invalid watchdog action", 400)
        action, minutes = body["action"], body.get("minutes")
        if action == "snooze" and (type(minutes) is not int or minutes not in (15, 30, 60)):
            return error_response("Snooze duration must be 15, 30, or 60 minutes", 400)
        try:
            result = self.get_watchdog().action(job_id, action, minutes)
        except WatchdogConflict as exc:
            return error_response(str(exc), 409)
        if result is None:
            return self.missing_job(job_id)
        return result

    async def create_job_reopen_request(self, job_id: int, request: Request):
        gateway = request.app.state.job_gateway
        store = self.get_store()
        body = await json_object(request)
        if body is None:
            return error_response("Expected JSON for the reopen request", 400)
        try:
            result = gateway.request_reopen(job_id, expected_uid=body.get("job_uid"),
                                         expected_version=body.get("expected_version"),
                                         requester="local-browser", reason=body.get("reason"))
        except ReopenConflict as exc:
            return error_response(str(exc), 409)
        except ValueError as exc:
            return error_response(str(exc), 400)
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
        gateway = request.app.state.job_gateway
        actor = self.operator_for(request)
        if actor is None:
            return operator_required()
        body = await json_object(request)
        if body is None:
            return error_response("Expected JSON for the reopen decision", 400)
        if body.get("decision") not in ("approve", "decline", "clarify"):
            return error_response("Invalid reopen decision", 400)
        try:
            result = gateway.decide_reopen(job_id, request_id, expected_uid=body.get("job_uid"),
                                        expected_version=body.get("expected_version"), actor=actor,
                                        role="owner", decision=body["decision"], source="local-browser")
        except ReopenConflict as exc:
            return error_response(str(exc), 409)
        return result

    async def reorder_jobs(self, request: Request):
        """Reorder jobs within a status group (globally, not per-channel)."""
        body = await request.json()
        status = body.get("status", "open")
        ordered_ids = body.get("ordered_ids", [])
        if not isinstance(ordered_ids, list) or len(ordered_ids) == 0:
            return error_response("ordered_ids required", 400)
        updated = request.app.state.job_gateway.reorder(status=status, ordered_ids=ordered_ids)
        return {"ok": True, "updated": len(updated)}

    async def post_job_message(self, job_id: int, request: Request):
        """Post a message to a job."""
        body = await request.json()
        text = body.get("text", "").strip()
        sender = body.get("sender", "user")
        attachments = body.get("attachments", [])
        if not text and not attachments:
            return error_response("text or attachments required", 400)
        msg_type = body.get("type", "chat")
        reply = {key: body[key] for key in ("reply_to", "reply_job_uid") if key in body}
        try:
            msg = await request.app.state.job_gateway.post_message(
                job_id, sender, text, attachments=attachments, msg_type=msg_type,
                verified_operator=msg_type == "chat" and self.operator_for(request) is not None,
                **({"reply": reply} if reply else {}),
            )
        except InvalidJobReply as exc:
            return error_response(str(exc), 400)
        except UnavailableJobReply as exc:
            return error_response(str(exc), 409)
        if msg is None:
            return self.missing_job(job_id, "job not found")
        if msg_type == "chat" and self.on_operator_activity is not None:
            await self.on_operator_activity(request)
        return msg

    async def set_job_message_pin(self, job_id: int, msg_id: int, request: Request):
        """Set the pin state of one message in the identified Job."""
        if self.operator_for(request) is None:
            return error_response("operator access required", 403)
        try:
            body = await request.json()
        except ValueError:
            return error_response("invalid JSON", 400)

        if msg_id < 0:
            return error_response("invalid message id", 400)
        if not isinstance(body, dict) or not isinstance(body.get("job_uid"), str) or not body["job_uid"]:
            return error_response("job_uid is required", 400)
        if "state" not in body or body["state"] not in (None, "todo", "done"):
            return error_response("state must be todo, done, or null", 400)

        try:
            target = request.app.state.job_gateway.set_message_pin(job_id, body["job_uid"], msg_id, body["state"])
        except JobPinConflict as exc:
            return error_response(str(exc), 409)
        if target is None:
            return error_response("Job message not found", 404)
        return target

    async def delete_job_message(self, job_id: int, msg_id: int, request: Request):
        """Soft-delete a message in a job thread."""
        if self.operator_for(request) is None:
            return error_response("operator access required", 403)
        result = request.app.state.job_gateway.delete_message(job_id, msg_id)
        if result is None:
            return self.missing_job(job_id)
        return {"ok": True, **result}

    async def resolve_job_message(self, job_id: int, msg_index: int, request: Request):
        """Resolve a suggestion message (accept/dismiss)."""
        body = await request.json()
        resolution = body.get("resolution", "dismissed")
        try:
            result = request.app.state.job_gateway.resolve_message(job_id, msg_index, resolution)
        except IndexError:
            return error_response("invalid message index", 400)
        if result is None:
            return self.missing_job(job_id)
        author_identity, channel = result
        if resolution == "accepted" and author_identity:
            self.get_agents().notify_suggestion_accepted(author_identity, channel, job_id)

        return {"ok": True, "resolution": resolution}

    async def delete_job(self, job_id: int, request: Request):
        """Delete or archive a job. ?permanent=true for real delete."""
        if self.operator_for(request) is None:
            return error_response("operator access required", 403)
        gateway = request.app.state.job_gateway
        permanent = request.query_params.get("permanent", "").lower() == "true"
        if permanent:
            try:
                result = gateway.delete(job_id)
            except DecisionReconciliationPending as exc:
                return error_response(str(exc), 503)
        else:
            try:
                result = gateway.update_status(job_id, "archived", cancel=True)
            except ValueError as exc:
                return error_response(str(exc), 409)
        if result is None:
            return self.missing_job(job_id)
        return result


def build_router(handlers: JobWriteHandlers, *, missing_job: Callable[[int, str], JSONResponse]) -> APIRouter:
    def require_enabled(request: Request):
        if not getattr(request.app.state, "jobs_enabled", True):
            raise HTTPException(status_code=403, detail=DISABLED)

    router = APIRouter()
    add_job_route = partial(router.add_api_route, dependencies=[Depends(require_enabled)])

    async def delivery_events(request: Request, kind: str = "", state: str = "", cursor: str | None = None):
        # Browser access is room-wide, as for get_jobs. Never accept a caller-supplied viewer.
        try:
            return request.app.state.job_gateway.delivery_events(
                can_read=lambda job: True, kind=kind, state=state, cursor=cursor)
        except ValueError:
            raise HTTPException(status_code=409, detail="Refresh events") from None

    async def delivery_event(event_id: str, request: Request):
        event = request.app.state.job_gateway.delivery_events(can_read=lambda job: True, event_id=event_id)
        if event is None:
            raise HTTPException(status_code=404, detail="Event unavailable")
        return event

    async def get_jobs(request: Request, channel: str = "", status: str = ""):
        """List jobs, optionally filtered."""
        return request.app.state.job_gateway.list_jobs(channel, status)

    async def get_job(job_id: int, request: Request):
        job = request.app.state.job_gateway.get_job(job_id)
        if job is None:
            return missing_job(job_id, "Job not found")
        return job

    async def inspect_job(job_id: int, request: Request, cursor: str | None = None):
        # SecurityMiddleware authenticates the room session for all Jobs reads.
        # As with list_jobs, every Job in this room is visible to that session.
        operator = handlers.operator_for(request)
        viewer = InspectionViewer(
            key=f"browser:operator:{operator}" if operator is not None else "browser:reader",
            can_read=lambda job: True, is_operator=operator is not None, agent=None, is_peer=False,
        )
        try:
            snapshot = request.app.state.job_gateway.inspect_job(job_id, viewer=viewer, cursor=cursor)
        except ValueError:
            return error_response("Refresh the Job inspector", 409)
        if snapshot is None:
            return error_response("Job unavailable", 404)
        return snapshot

    async def get_job_messages(job_id: int, request: Request):
        """Get all messages in a job."""
        messages = request.app.state.job_service.get_messages(job_id)
        if messages is None:
            return missing_job(job_id, "not found")
        return messages

    add_job_route("/api/jobs/{job_id}/inspect", inspect_job, methods=["GET"])
    add_job_route("/api/jobs", handlers.create_workflow_job, methods=["POST"])
    add_job_route("/api/jobs/{job_id}/review", handlers.review_job, methods=["GET", "POST"])
    add_job_route("/api/jobs", get_jobs, methods=["GET"])
    add_job_route("/api/jobs/events", delivery_events, methods=["GET"])
    add_job_route("/api/jobs/events/{event_id}", delivery_event, methods=["GET"])
    add_job_route("/api/jobs/{job_id}", get_job, methods=["GET"])
    add_job_route("/api/jobs/{job_id}", handlers.update_job, methods=["PATCH"])
    add_job_route("/api/jobs/{job_id}/handoff-policy", handlers.update_handoff_policy, methods=["PUT"])
    add_job_route("/api/jobs/{job_id}/quota-handoff", handlers.quota_handoff_action, methods=["POST"])
    add_job_route("/api/jobs/{job_id}/watchdog/actions", handlers.apply_job_watchdog_action, methods=["POST"])
    add_job_route("/api/jobs/{job_id}/reopen-requests", handlers.create_job_reopen_request, methods=["POST"])
    add_job_route(
        "/api/jobs/{job_id}/reopen-requests/{request_id}/decision",
        handlers.decide_job_reopen_request,
        methods=["POST"],
    )
    add_job_route("/api/jobs/reorder", handlers.reorder_jobs, methods=["POST"])
    add_job_route("/api/jobs/{job_id}/messages", get_job_messages, methods=["GET"])
    add_job_route("/api/jobs/{job_id}/messages", handlers.post_job_message, methods=["POST"])
    add_job_route(
        "/api/jobs/{job_id}/messages/{msg_id}/pin", handlers.set_job_message_pin, methods=["PUT"],
    )
    add_job_route("/api/jobs/{job_id}/messages/{msg_id}", handlers.delete_job_message, methods=["DELETE"])
    add_job_route(
        "/api/jobs/{job_id}/messages/{msg_index}/resolve",
        handlers.resolve_job_message,
        methods=["POST"],
    )
    add_job_route("/api/jobs/{job_id}", handlers.delete_job, methods=["DELETE"])
    router.add_api_route("/api/messages/{msg_id}/demote", handlers.demote_proposal, methods=["POST"])
    router.add_api_route("/api/messages/{msg_id}/resolve_decision", handlers.resolve_decision, methods=["POST"])
    return router
