"""Jobs and Job proposal HTTP routes."""

import json
import logging
import time
import traceback
import uuid
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from dataclasses import dataclass

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from dchatroom.common.channel_names import SYSTEM_READ_ONLY, is_system_channel
from dchatroom.common.decision_cards import closed_decision_card, ordinary_decision

from dchatroom.jobs.job_reopen import ReopenConflict
from dchatroom.jobs.job_watchdog import JobWatchdog, WatchdogConflict
from dchatroom.jobs.jobs import (
    AssignmentConflict, DecisionReconciliationPending, JobStore, WaitPermissionError, normalize_waiting_on,
)
from dchatroom.server.agents import AgentTrigger, PROPOSAL_WRITER_BASES
from dchatroom.server.registry import RuntimeRegistry
from dchatroom.server.store import MessageStore


log = logging.getLogger(__name__)


def job_source_message(store, msg_id):
    message = store.get_by_id(msg_id) if type(msg_id) is int and msg_id >= 0 else None
    return message if message is not None and not is_system_channel(message.get("channel")) else None


@dataclass
class JobWriteHandlers:
    """Jobs endpoints with runtime dependencies supplied by the composition root."""

    get_store: Callable[[], MessageStore]
    get_jobs: Callable[[], JobStore]
    get_registry: Callable[[], RuntimeRegistry | None]
    get_agents: Callable[[], AgentTrigger]
    get_watchdog: Callable[[], JobWatchdog]
    get_username: Callable[[], str]
    operator_for: Callable[[Request], str | None]
    missing_job: Callable[..., JSONResponse]
    missing_message: Callable[..., JSONResponse]
    broadcast: Callable[[str], Awaitable[None]]
    on_operator_activity: Callable[[Request], Awaitable[None]] | None = None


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

    async def request_job_proposal(self, request: Request):
        """Request a proposal from one instance of the chosen writer type."""
        store = self.get_store()
        body = await request.json()
        if not isinstance(body, dict) or body.get("writer_base") not in PROPOSAL_WRITER_BASES:
            return JSONResponse({"error": "unknown proposal writer type"}, status_code=400)
        source_id = body.get("source_msg_id")
        source = job_source_message(store, source_id)
        if not source:
            return self.missing_message(source_id, "source message not found")
        channel = source.get("channel", "general")
        prompt = (
            f"use mcp to read #{channel} - you're mentioned, take appropriate action and respond "
            f"- conversion request: read message #{source_id} and call chat_propose_job "
            f"with channel={channel!r}, source_msg_id={source_id}, title (max 80 chars) "
            "and body (max 500 chars)."
        )
        try:
            dispatched = self.get_agents().queue_proposal_writer(
                base=body["writer_base"], channel=channel, prompt=prompt, source_msg_id=source_id,
            )
        except OSError:
            log.exception("Could not queue proposal for message %s", source_id)
            return JSONResponse({"error": "could not queue proposal request"}, status_code=503)
        return {"status": "dispatched" if dispatched else "queued"}

    def _get_source_job(self, source):
        jobs = self.get_jobs()
        store = self.get_store()
        source_id = source["id"]
        job = jobs.get_for_source(source_id)
        if job is not None:
            return job

        # Read legacy links only from a stored direct anchor or a proposal's
        # explicit source reference. A bare proposal-card ID has no source link.
        channel = source.get("channel", "general")
        for job in jobs.list_all(channel=channel):
            if job.get("source_msg_id") is not None:
                continue
            anchor = job_source_message(store, job.get("anchor_msg_id"))
            if anchor is None or anchor.get("channel", "general") != channel:
                continue
            if anchor.get("type") == "job_proposal":
                metadata = anchor.get("metadata") or {}
                if metadata.get("source_msg_uid", source["uid"]) != source["uid"]:
                    continue
                saved_source = metadata.get("source_msg_id")
            else:
                saved_source = anchor["id"]
            if type(saved_source) is int and saved_source == source_id:
                return jobs.bind_existing_source(job["id"], job["uid"], source_id)
        return None

    def _post_job_breadcrumb(self, job):
        store = self.get_store()
        store.add(job["created_by"], f"Job created: {job['title']}", msg_type="job_created",
                  channel=job["channel"], metadata={"job_id": job["id"]}, sender_kind="human")

    async def create_job(self, request: Request):
        """Create a new job."""
        store = self.get_store()
        jobs = self.get_jobs()
        registry = self.get_registry()
        body = await request.json()
        title = body.get("title", "").strip()
        if not title:
            return JSONResponse({"error": "title required"}, status_code=400)
        job_type = body.get("type", "job")
        channel = body.get("channel", "general")
        created_by = body.get("created_by", "user")
        anchor_msg_id = body.get("anchor_msg_id")
        if is_system_channel(channel) or (type(anchor_msg_id) is int and store.is_system_message(anchor_msg_id)):
            return JSONResponse({"error": SYSTEM_READ_ONLY}, status_code=403)
        handoff_policy = body.get("handoff_policy")
        if "handoff_policy" in body and self.operator_for(request) is None:
            return JSONResponse({"error": "Local browser session required"}, status_code=403)
        assignee = body.get("assignee", "")
        job_body = body.get("body", "")
        anchor = job_source_message(store, anchor_msg_id)
        proposal = anchor if isinstance(anchor, dict) and anchor.get("type") == "job_proposal" else None
        if proposal and proposal.get("channel", "general") != channel:
            return JSONResponse({"error": "proposal is in a different channel"}, status_code=409)
        meta = dict(proposal.get("metadata") or {}) if proposal else {}
        if proposal:
            author_identity = proposal.get("sender_identity")
            if author_identity:
                writer = registry.get_active_instance_by_identity(author_identity) if registry else None
                assignee = writer["name"] if writer else ""
            else:
                assignee = proposal.get("sender", "")
        if meta.get("status") == "accepted":
            linked_id = meta.get("job_id")
            existing = jobs.get(linked_id) if type(linked_id) is int else None
            if existing is not None and existing["uid"] == meta.get("job_uid"):
                return existing
            existing = jobs.get_for_proposal(anchor_msg_id)
            if existing is not None:
                return existing
            return JSONResponse({"error": "the proposal's Job was already accepted"}, status_code=409)

        source = None
        if proposal and "source_msg_id" in meta:
            source = job_source_message(store, meta["source_msg_id"])
            if (source is None or source.get("channel", "general") != channel
                    or meta.get("source_msg_uid", source["uid"]) != source["uid"]):
                return JSONResponse({"error": "proposal source message not found in this channel"}, status_code=409)
        candidate_uid = str(uuid.uuid4())
        decision_cards = []
        for card in (source, anchor):
            if ordinary_decision(card):
                if self.operator_for(request) is None:
                    return JSONResponse({"error": "Local browser session required"}, status_code=403)
                if (card is anchor and body.get("anchor_msg_uid", card["uid"]) != card["uid"]):
                    return JSONResponse({"error": "Decision card anchor is stale"}, status_code=409)
                link = {"message_id": card["id"], "message_uid": card["uid"]}
                if link not in decision_cards:
                    decision_cards.append(link)
        result = self._get_source_job(source) if source else None
        if result is None:
            try:
                result = jobs.create(
                    title=title, job_type=job_type, channel=channel,
                    created_by=created_by, anchor_msg_id=anchor_msg_id,
                    assignee=assignee, body=job_body, uid=candidate_uid,
                    from_proposal=bool(proposal),
                    source_msg_id=source["id"] if source else None,
                    proposal_author=proposal.get("sender") if proposal else None,
                    proposal_author_identity=proposal.get("sender_identity") if proposal else None,
                    decision_cards=decision_cards,
                    handoff_policy=handoff_policy,
                )
            except AssignmentConflict as exc:
                return JSONResponse({"error": str(exc)}, status_code=409)
            except ValueError as exc:
                return JSONResponse({"error": str(exc)}, status_code=400)
        updated_msg = None
        if proposal:
            meta.update(status="accepted", job_id=result["id"], job_uid=result["uid"])
            updated_msg = store.update_message(anchor_msg_id, {"metadata": meta})
        if result["uid"] == candidate_uid:
            self._post_job_breadcrumb(result)
        if updated_msg:
            await self.broadcast(json.dumps({"type": "edit", "message": updated_msg}))
        return result

    async def quota_handoff_action(self, job_id: int, request: Request):
        if self.operator_for(request) is None:
            return JSONResponse({"error": "Local browser session required"}, status_code=403)
        try:
            body = await request.json()
            if not isinstance(body, dict) or body.keys() != {"episode", "choice"}:
                raise ValueError("Supply the quota episode and choice.")
            job = self.get_jobs().quota_handoff_action(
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
        self.get_agents().dispatch_job_invitations(self.get_jobs())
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
            job = self.get_jobs().update_handoff_policy(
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

    async def update_job(self, job_id: int, request: Request):
        """Update a job's status, title, assignee, or waiting-on recipient."""
        jobs = self.get_jobs()
        body = await request.json()
        if "wait_target" in body:
            if not isinstance(body, dict) or body.keys() != {"wait_target"}:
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
        jobs = self.get_jobs()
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
        jobs = self.get_jobs()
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
        updated = self.get_jobs().reorder(status=status, ordered_ids=ordered_ids)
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
        msg = await request.app.state.job_service.post_message(
            job_id, sender, text, attachments=attachments, msg_type=msg_type,
            verified_operator=msg_type == "chat" and self.operator_for(request) is not None,
        )
        if msg is None:
            return self.missing_job(job_id, "job not found")
        if msg_type == "chat" and self.on_operator_activity is not None:
            await self.on_operator_activity(request)
        return msg

    async def delete_job_message(self, job_id: int, msg_id: int):
        """Soft-delete a message in a job thread."""
        result = self.get_jobs().delete_message(job_id, msg_id)
        if result is None:
            return self.missing_job(job_id)
        return {"ok": True, **result}

    async def resolve_job_message(self, job_id: int, msg_index: int, request: Request):
        """Resolve a suggestion message (accept/dismiss)."""
        body = await request.json()
        resolution = body.get("resolution", "dismissed")
        try:
            result = self.get_jobs().resolve_message(job_id, msg_index, resolution)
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
        jobs = self.get_jobs()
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
    router.add_api_route("/api/jobs/proposal-requests", handlers.request_job_proposal, methods=["POST"])
    router.add_api_route("/api/jobs", handlers.create_job, methods=["POST"])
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
    router.add_api_route("/api/jobs/{job_id}/messages/{msg_id}", handlers.delete_job_message, methods=["DELETE"])
    router.add_api_route(
        "/api/jobs/{job_id}/messages/{msg_index}/resolve",
        handlers.resolve_job_message,
        methods=["POST"],
    )
    router.add_api_route("/api/jobs/{job_id}", handlers.delete_job, methods=["DELETE"])
    return router
