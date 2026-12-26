"""Bound, message-level Gmail cleanup for tracked decision requests."""

from dataclasses import replace
from math import isfinite
from uuid import uuid4

from aichat.jobs.job_lifecycle import CLOSED

from .coordinator import PENDING_LABEL, RESOLVED_LABEL, _job_closed, chat_mail_closed
from .replies import _new_lines
from .store import CleanupRequest, RETENTION_SECONDS, RelayTask

RELABEL_REQUEST = "relabel_request"
CLEANUP_KINDS = frozenset({"archive_request", "trash_request", RELABEL_REQUEST})
MAX_CLEANUP_ATTEMPTS = 3


class DecisionRequestCleanup:
    """Own cleanup metadata until the linked Job closes and cleanup settles or expires."""

    def __init__(self, store, jobs, messages, sender, clock):
        self.store = store
        self.jobs = jobs
        self.messages = messages
        self.sender = sender
        self.clock = clock

    @staticmethod
    def track(entry, message_id, thread_id):
        if entry.job_id is None or not entry.job_uid or not entry.message_uid:
            return None
        return CleanupRequest(
            message_id, thread_id, entry.msg_id, entry.message_uid, entry.job_id,
            entry.job_uid, entry.ref, entry.token,
            expected_subject=entry.expected_subject,
        )

    def for_entry(self, entry):
        return next((item for item in self.store.cleanup_requests()
                     if (item.msg_id, item.message_uid, item.job_uid)
                     == (entry.msg_id, entry.message_uid, entry.job_uid)), None)

    def acknowledgement(self, task, now):
        if not task.cleanup_message_id or task.outcome not in ("resolved", "resolved_with_note", "posted_reply"):
            return None
        request = self.store.get_cleanup_request(task.cleanup_message_id)
        if request is None or request.msg_id != task.msg_id or request.archive_at is not None:
            return None
        return replace(request, archive_at=now)

    def _job(self, request):
        if self.jobs is None:
            return None
        job = self.jobs.get(request.job_id)
        if job and job.get("uid") == request.job_uid and request.msg_id in (
            job.get("source_msg_id"), job.get("anchor_msg_id"),
        ):
            return job
        return None

    @staticmethod
    def _closure(job):
        if not _job_closed(job):
            return None
        for event in reversed(job.get("lifecycle_events", ())):
            if not isinstance(event, dict):
                continue
            before, after, at = event.get("before"), event.get("after"), event.get("time")
            if (
                isinstance(before, dict) and isinstance(after, dict)
                and before.get("core_id") != CLOSED and after.get("core_id") == CLOSED
                and (type(at) is int or type(at) is float) and isfinite(at)
            ):
                return at, job["lifecycle"]["version"]
        return None

    def _card_is_resolved(self, request):
        card = self.messages.get_by_id(request.msg_id)
        if not card or card.get("uid") != request.message_uid or card.get("type") != "decision":
            return False
        metadata = card.get("metadata")
        return (isinstance(metadata, dict) and metadata.get("resolved") is True
                and not metadata.get("closed_by_job") and not chat_mail_closed(card))

    def _action(self, request, job):
        if job is None:
            return None
        archive_until = None
        if request.archive_at is not None and not request.archive_done:
            archive_until = request.archive_at + RETENTION_SECONDS
        if _job_closed(job):
            closed = self._closure(job)
            if closed is None:
                return None
            at, version = closed
            close_until = at + RETENTION_SECONDS
            # A current card snapshot cannot prove it was resolved at this close.
            # Equal timestamps cannot establish ordering either.
            if request.resolved_at is not None and request.resolved_at < at:
                return "trash_request", close_until, version
            if archive_until is not None:
                return "archive_request", min(archive_until, close_until), None
        elif archive_until is not None:
            return "archive_request", archive_until, None
        return None

    def schedule(self, now):
        tasks = self.store.relay_tasks()
        pending_acks = {
            task.cleanup_message_id for task in tasks
            if task.kind == "confirm" and task.outcome == "posted_reply" and now < task.until
        }
        for request in self.store.cleanup_requests():
            job = self._job(request)
            if job is None:
                self.store.update_cleanup_request(request.message_id, None)
                continue
            action = self._action(request, job)
            if _job_closed(job):
                closed = self._closure(job)
                # Keep only a resolved request or one with a posted reply whose
                # acknowledgement can still make the request eligible to archive.
                waiting_for_ack = (
                    not request.archive_done and request.archive_at is None
                    and request.message_id in pending_acks
                )
                if (
                    closed is None or now >= closed[0] + RETENTION_SECONDS
                    or (action is None and not waiting_for_ack)
                    or (action is not None and now >= action[1])
                ):
                    self.store.update_cleanup_request(request.message_id, None)
                    continue
            elif request.resolved_at is None and self._card_is_resolved(request):
                # Take the timestamp after reading the card. If the Job closed
                # during that read, its earlier close cannot authorize Trash.
                request = replace(request, resolved_at=self.clock())
                self.store.update_cleanup_request(request.message_id, request)
            if action is None:
                continue
            kind, until, version = action
            if now >= until:
                self.store.update_cleanup_request(request.message_id, replace(request, archive_done=True))
            elif request.expected_subject is None:
                continue
            elif not any((task.kind, task.cleanup_message_id, task.cleanup_job_version)
                         == (kind, request.message_id, version) for task in tasks):
                self.store.put_relay_task(RelayTask(
                    uuid4().hex, kind, until, msg_id=request.msg_id,
                    cleanup_message_id=request.message_id, cleanup_job_version=version,
                ))

    def current(self, task, now):
        if task.kind == RELABEL_REQUEST:
            entry = self.store.get(task.msg_id)
            card = self.messages.get_by_id(task.msg_id)
            if (entry is None or not chat_mail_closed(card) or card.get("uid") != entry.message_uid
                    or entry.expires_at != task.until or now >= task.until
                    or not entry.expected_subject or not entry.thread_id or entry.emailed_at is None
                    or not entry.sent_message_ids or entry.sent_message_ids[0] != task.cleanup_message_id
                    or entry.outcome == "chat_mail_retired"):
                return None
            return CleanupRequest(
                entry.sent_message_ids[0], entry.thread_id, entry.msg_id, entry.message_uid,
                entry.job_id, entry.job_uid, entry.ref, entry.token, expected_subject=entry.expected_subject,
            )
        request = self.store.get_cleanup_request(task.cleanup_message_id)
        if request is None or request.expected_subject is None or task.msg_id != request.msg_id or now >= task.until:
            return None
        if self._action(request, self._job(request)) != (task.kind, task.until, task.cleanup_job_version):
            return None
        return request

    def claim(self, task, request):
        return {
            "message_id": request.message_id, "thread_id": request.thread_id,
            "expected_sender": self.sender, "expected_subject": request.expected_subject,
            "request_ref_line": f"Ref: {request.token}", "action": task.kind,
        }

    def finish(self, task, request):
        if task.kind == RELABEL_REQUEST:
            entry = self.store.get(request.msg_id)
            self.store.finish_relay_task(task.task_id, entry=replace(entry, outcome="chat_mail_retired"))
        elif task.kind == "trash_request":
            self.store.finish_relay_task(task.task_id, forget_cleanup=request.message_id)
        else:
            self.store.finish_relay_task(task.task_id, cleanup_request=replace(request, archive_done=True))

    def report(self, task, request, kind, payload, retry_delay):
        if payload.get("message_id") != request.message_id or payload.get("action") != task.kind:
            return {"ok": False, "error": "Gmail cleanup scope does not match the claim"}
        if kind == "cleanup_evidence":
            if task.searched:
                return {"ok": False, "error": "Cleanup evidence was already accepted for this claim"}
            sender = payload.get("sender")
            subject = payload.get("subject")
            plaintext = payload.get("plaintext")
            labels = payload.get("label_ids")
            if (payload.get("thread_id") != request.thread_id or not isinstance(labels, list) or "SENT" not in labels
                    or not isinstance(sender, str) or sender.casefold() != self.sender.casefold()
                    or request.expected_subject is None or subject != request.expected_subject
                    or not isinstance(plaintext, str) or len(plaintext.encode("utf-8")) > 16384
                    or f"Ref: {request.token}" not in _new_lines(plaintext, exact=True)):
                return {"ok": False, "error": "Gmail evidence does not match the tracked request"}
            trashed = "TRASH" in labels
            if task.kind != RELABEL_REQUEST and (
                trashed or (task.kind == "archive_request" and not {"INBOX", "UNREAD"}.intersection(labels))
            ):
                self.finish(task, request)
                return {"ok": True, "status": "already_applied"}
            self.store.put_relay_task(replace(task, searched=True))
            result = {"ok": True, "status": "authorized", "message_id": request.message_id, "action": task.kind}
            if task.kind == RELABEL_REQUEST:
                result.update(thread_id=request.thread_id, labels={"add": [RESOLVED_LABEL], "remove": [PENDING_LABEL]})
            return result
        status = payload.get("status")
        if status in ("not_found", "mismatch") or (status == "applied" and task.searched):
            self.finish(task, request)
        elif status == "retry":
            if task.cleanup_attempts >= MAX_CLEANUP_ATTEMPTS:
                self.finish(task, request)
            else:
                self.store.put_relay_task(replace(
                    task, owner=None, claim_id=None, lease_until=0, searched=False,
                    retry_at=self.clock() + retry_delay,
                ))
        else:
            return {"ok": False, "error": "Gmail cleanup has no verified action for this result"}
        return {"ok": True}
