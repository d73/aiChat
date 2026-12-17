"""Schedule identity-bound decision mail work without opening a mailbox."""

from dataclasses import asdict, replace
from hashlib import sha256
import logging
import re
import threading
from contextlib import nullcontext
from uuid import uuid4

from .attachments import AttachmentHold
from .coordinator import DecisionMailCoordinator, _choices, chat_mail_closed
from .request_cleanup import CLEANUP_KINDS, MAX_CLEANUP_ATTEMPTS, RELABEL_REQUEST, DecisionRequestCleanup
from .replies import DECISION_PENDING, DECISION_RESOLVED, _new_lines, _render_confirmation, matches_reply
from .store import RETENTION_SECONDS, RelayTask
from .subjects import confirmation_subject, legacy_prefix, legacy_request_subject, native_subject_matches, safe_received_subject
from .transport import InboundMessage

log = logging.getLogger(__name__)
LEASE_SECONDS = 5 * 60
FAST_CHECK_SECONDS = 5 * 60
SLOW_CHECK_SECONDS = 15 * 60
FIRST_HOUR = 60 * 60
ON_DEMAND_CHECK_SECONDS = 5 * 60
_ON_DEMAND_CHECK_PREFIX = "on-demand-"
MAX_RECONCILE_MISSES = 3
KNOWN_IDS_LIMIT = 80
_ID = re.compile(r"[a-zA-Z0-9._~-]{1,256}")
_CONFIRM = re.compile(r"aiChat-Confirm: D[0-9]+")


def _error(message):
    return {"ok": False, "error": message}


def _valid_id(value):
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def _new_task(kind, until, **fields):
    return RelayTask(uuid4().hex, kind, until, **fields)


def _check_claim_issued(task):
    # Earlier versions minted unprefixed claim IDs when dispatching a check.
    return bool(task.claim_id and task.claim_id.startswith("check-"))


class DecisionMailRelayCoordinator(DecisionMailCoordinator):
    def __init__(
        self, store, messages, jobs, *, select_leader, wake_leader, apply_reply, reply_from=None,
        select_cleanup_leader=lambda: None, allows_cleanup=lambda _identity: False,
        select_attachment_leader=lambda: None, allows_attachments=lambda _identity: False,
        reply_check_seconds: int | None = None, reply_check_max_age_seconds: int | None = None, **kwargs,
    ):
        super().__init__(store, messages, jobs, None, **kwargs)
        self.reply_from = self.recipient if reply_from is None else reply_from
        self.reply_check_seconds = reply_check_seconds
        self.reply_check_max_age_seconds = reply_check_max_age_seconds
        self.select_leader = select_leader
        self.wake_leader = wake_leader
        self.apply_reply = apply_reply
        self._relay_lock = threading.Lock()
        self._last_on_demand_check = None
        self.select_cleanup_leader = select_cleanup_leader
        self.allows_cleanup = allows_cleanup
        self.select_attachment_leader = select_attachment_leader
        self.allows_attachments = allows_attachments
        self._attachment_claims = {}
        self.cleanup = DecisionRequestCleanup(store, jobs, messages, self.reply_from, self.clock)

    def tick(self, *, should_stop=lambda: False):
        with self._relay_lock:
            now = self.clock()
            enabled_at = self.store.ensure_enabled(now)
            self._prune(now)
            self._deliver(now, enabled_at, should_stop)
            self._schedule_check(now)
            self.cleanup.schedule(now)
            for task in self.store.relay_tasks():
                if should_stop():
                    break
                if not self._task_current(task, now):
                    self.store.finish_relay_task(task.task_id)
                elif (task.kind == "check"
                        and (task.lease_until <= now or not _check_claim_issued(task))
                        and not self._check_targets(now, task.target_ids)):
                    self.store.finish_relay_task(task.task_id)
                elif (task.lease_until <= now or self._needs_attachment_snapshot(task)) and task.retry_at <= now:
                    if task.kind in CLEANUP_KINDS and task.cleanup_attempts >= MAX_CLEANUP_ATTEMPTS:
                        request = self.cleanup.current(task, now)
                        if request is None:
                            self.store.finish_relay_task(task.task_id)
                        else:
                            self.cleanup.finish(task, request)
                    else:
                        self._dispatch(task, now)
            active_claims = {task.claim_id for task in self.store.relay_tasks()}
            self._attachment_claims = {
                claim_id: files for claim_id, files in self._attachment_claims.items() if claim_id in active_claims
            }

    def _prune(self, now):
        super()._prune(now)
        for msg_id in self.store.attachment_holds():
            entry = self.store.get(msg_id)
            if entry is None or not self.scope_is_current(entry, now):
                self._set_attachment_hold(msg_id, None)

    def _set_attachment_hold(self, msg_id, reason):
        if self.store.set_attachment_hold(msg_id, reason):
            self._notify(msg_id)

    def _retire_chat_email(self, entry, now):
        tasks = self.store.relay_tasks()
        if entry.send_pending and any(
            task.kind == "send" and task.msg_id == entry.msg_id and task.attempted_claim for task in tasks
        ):
            # Preserve an already authorized send's evidence so it can be relabeled after reconciliation.
            return
        if not entry.thread_id or not entry.sent_message_ids or not entry.expected_subject:
            self.store.remove(entry.msg_id, now=now)
            self._notify(entry.msg_id)
            return
        if not any(task.kind == RELABEL_REQUEST and task.msg_id == entry.msg_id for task in tasks):
            self.store.put_relay_task(_new_task(
                RELABEL_REQUEST, entry.expires_at, msg_id=entry.msg_id, cleanup_message_id=entry.sent_message_ids[0],
            ))

    def _needs_attachment_snapshot(self, task):
        # A server restart cannot let a sender reuse a lease whose local
        # file snapshot was lost. A fresh dispatch mints a different claim ID.
        return (
            task.kind == "send" and task.attempted_claim is None
            and task.claim_id not in self._attachment_claims
        )

    def _hold_send(self, task, reason):
        if task.claim_id is not None:
            self.store.put_relay_task(replace(task, owner=None, claim_id=None, lease_until=0, searched=False))
            self._attachment_claims.pop(task.claim_id, None)
        self._set_attachment_hold(task.msg_id, reason)

    def _send(self, entry, message, choices, now):
        if entry.emailed_at is not None or entry.outcome == "send_uncertain":
            return
        if any(task.kind == "send" and task.msg_id == entry.msg_id for task in self.store.relay_tasks()):
            return
        task = _new_task(
            "send", entry.expires_at, msg_id=entry.msg_id,
            attempted_claim="legacy" if entry.send_pending else None,
        )
        self.store.put_relay_task(task)

    def _within_reply_check_window(self, entry, now):
        return (self.reply_check_max_age_seconds is None
                or (entry.emailed_at is not None and now < entry.emailed_at + self.reply_check_max_age_seconds))

    def _check_targets(self, now, target_ids=None):
        return [
            entry for entry in self.store.entries()
            if entry.thread_id and entry.emailed_at is not None
            and (target_ids is None or entry.msg_id in target_ids)
            and self._within_reply_check_window(entry, now)
            and self.scope_is_current(entry, now)
        ]

    def _pending_check(self):
        return next((task for task in self.store.relay_tasks() if task.kind == "check"), None)

    def _queue_check(self, entries, *, on_demand=False):
        # Keep the origin in the persisted task ID so finishing a manual check
        # after restart still leaves the automatic check clock alone.
        prefix = _ON_DEMAND_CHECK_PREFIX if on_demand else ""
        task = RelayTask(prefix + uuid4().hex, "check", max(entry.expires_at for entry in entries),
                         target_ids=tuple(entry.msg_id for entry in entries))
        self.store.put_relay_task(task)
        return task

    def check_replies_now(self, is_authorized):
        """Queue one check for normal dispatch, or return the check already pending."""
        with self._relay_lock:
            if not is_authorized():
                return None
            now = self.clock()
            entries = self._check_targets(now)
            if not entries:
                return {"ok": True, "status": "nothing_to_check"}
            pending = self._pending_check()
            if pending is not None:
                count = len(set(pending.target_ids).intersection(entry.msg_id for entry in entries))
                claim_active = _check_claim_issued(pending) and now < min(pending.lease_until, pending.until)
                if count or claim_active:
                    return {"ok": True, "task_id": pending.task_id, "eligible_count": count}
            if self._last_on_demand_check is not None:
                next_allowed = self._last_on_demand_check + ON_DEMAND_CHECK_SECONDS
                if now < next_allowed:
                    return {"ok": False, "error": "Reply check rate limit reached.",
                            "next_allowed_at": next_allowed}
            if pending is not None:
                # The old task has no reachable target or valid issued claim.
                # Retiring it must not move the automatic reply-check clock.
                self.store.finish_relay_task(pending.task_id)
            task = self._queue_check(entries, on_demand=True)
            self._last_on_demand_check = now
            return {"ok": True, "task_id": task.task_id, "eligible_count": len(entries)}

    def _schedule_check(self, now):
        if self._pending_check() is not None:
            return
        entries = self._check_targets(now)
        if not entries:
            return
        oldest = min(entry.emailed_at for entry in entries)
        checked = self.store.relay_checked_at
        last = oldest if checked is None else max(oldest, checked)
        delay = self.reply_check_seconds
        if delay is None:
            delay = FAST_CHECK_SECONDS if last - oldest < FIRST_HOUR else SLOW_CHECK_SECONDS
        if now - last >= delay:
            self._queue_check(entries)

    def _task_current(self, task, now):
        if now >= task.until:
            return False
        if task.kind in CLEANUP_KINDS:
            return self.cleanup.current(task, now) is not None
        if task.kind == "confirm":
            return True
        if task.kind == "check":
            # A browser click may resolve a card between claim and report.
            return any(self.store.get(msg_id) for msg_id in task.target_ids)
        entry = self.store.get(task.msg_id)
        if entry is not None and task.kind == "send":
            card = self.messages.get_by_id(entry.msg_id)
            attempted = bool(task.attempted_claim and entry.send_pending)
            if attempted and chat_mail_closed(card) and card.get("uid") == entry.message_uid:
                return True
            if not attempted and card and card.get("decision_mail_suppression"):
                return False
        return entry is not None and self.scope_is_current(entry, now)

    def _dispatch(self, task, now):
        cleanup = task.kind in CLEANUP_KINDS
        initial = task.kind == "send" and task.attempted_claim is None
        files = ()
        if initial:
            card = self.messages.get_by_id(task.msg_id)
            entry = self.store.get(task.msg_id)
            choices = _choices(card)
            if entry is None or not choices:
                return
            try:
                _, files = self._prepare_request(entry, card, choices)
            except AttachmentHold as error:
                self._hold_send(task, str(error))
                return
        if files:
            owner = self.select_attachment_leader()
            if owner is None or not self.allows_attachments(owner):
                self._hold_send(task, "no_capable_leader")
                return
        else:
            owner = self.select_cleanup_leader() if cleanup else self.select_leader()
        if owner is None or (cleanup and not self.allows_cleanup(owner)):
            return
        task = replace(
            task, owner=owner, claim_id=None if task.kind == "check" else uuid4().hex,
            lease_until=now + LEASE_SECONDS, searched=False,
            cleanup_attempts=task.cleanup_attempts + int(cleanup),
        )
        self.store.put_relay_task(task)
        if initial:
            self._attachment_claims[task.claim_id] = files
            self._set_attachment_hold(task.msg_id, None)
        # The lease is durable before the wake. Exceptions leave it in place
        # because a wake may already have reached the selected leader.
        if task.kind == "check" and not self._check_targets(self.clock(), task.target_ids):
            self.store.finish_relay_task(task.task_id)
            return
        try:
            self.wake_leader(owner, task.task_id)
        except Exception as error:
            log.warning("Decision mail wake failed (%s)", type(error).__name__)

    def _lookup(self, identity, value, *, claim=False):
        if not identity or not value:
            return None
        now = self.clock()
        for task in self.store.relay_tasks():
            key = task.claim_id if claim else task.task_id
            if key == value and task.owner == identity and now < task.lease_until and self._task_current(task, now):
                if task.kind not in CLEANUP_KINDS or self.allows_cleanup(identity):
                    return task
        return None

    def claim(self, identity_id, task_id):
        with self._relay_lock:
            task = self._lookup(identity_id, task_id)
            if task is None:
                return _error("Task is unavailable for this leader")
            result = {
                "ok": True, "task_id": task.task_id, "claim_id": task.claim_id,
                "kind": task.kind, "expires_at": min(task.lease_until, task.until),
            }
            if task.kind == "check":
                now = self.clock()
                targets = self._check_targets(now, task.target_ids)
                if now >= result["expires_at"]:
                    return _error("Task is unavailable for this leader")
                if not targets:
                    return _error("No decision email replies are eligible for this check")
                if not _check_claim_issued(task):
                    # Freeze the authorized targets for this lease. A later
                    # claim can return fewer without invalidating results from
                    # the first successful claim.
                    task = replace(
                        task, claim_id=f"check-{uuid4().hex}",
                        target_ids=tuple(entry.msg_id for entry in targets),
                    )
                    self.store.put_relay_task(task)
                    result["claim_id"] = task.claim_id
                result["expected_sender"] = self.reply_from
                result["targets"] = [{
                    "thread_id": entry.thread_id, "token": entry.token,
                    "expected_subject": entry.expected_subject,
                    "known_message_ids": list(
                        (entry.sent_message_ids + entry.processed_inbound_ids)[-KNOWN_IDS_LIMIT:],
                    ),
                } for entry in targets]
                return result
            if task.kind in CLEANUP_KINDS:
                request = self.cleanup.current(task, self.clock())
                if request is None:
                    return _error("Gmail cleanup is no longer current")
                return {**result, **self.cleanup.claim(task, request)}
            entry = self.store.get(task.msg_id) if task.kind == "send" else None
            if task.kind == "send" and entry is None:
                return _error("Decision request is no longer available")
            marker = self._marker(task, entry)
            thread_id = entry.thread_id if entry is not None else task.reply_thread_id
            labels = {"add": [], "remove": []}
            if task.kind == "send":
                if not chat_mail_closed(self.messages.get_by_id(task.msg_id)):
                    labels["add"] = [DECISION_PENDING]
            elif task.outcome in ("resolved", "resolved_with_note"):
                labels = {"add": [DECISION_RESOLVED], "remove": [DECISION_PENDING]}
            result.update({
                "thread_id": thread_id, "sent_marker": marker, "labels": labels,
                "label_thread_id": task.label_thread_id, "expected_sender": self.reply_from,
            })
            if entry is not None and entry.sent_message_ids:
                result["expected_message_id"] = entry.sent_message_ids[0]
            if task.attempted_claim is not None:
                result["expected_subject"] = self._expected_subject(task, entry)
                if entry is not None and entry.expected_subject is None:
                    result["legacy_subject_prefix"] = legacy_prefix(entry.ref)
                return {**result, "kind": "reconcile", "target_kind": task.kind}
            files = ()
            if entry is not None:
                card = self.messages.get_by_id(task.msg_id)
                files = self._verify_snapshot(task, card, identity_id)
                if files is None:
                    return _error("Decision attachments are no longer available for this claim")
                choices = _choices(card)
                if not choices:
                    return _error("Decision changed before it could be rendered")
                if entry.expected_subject is None:
                    entry = replace(entry, expected_subject=legacy_request_subject(entry.ref, card["text"]))
                    self.store.put(entry)
                rendered = self._render_request(entry, card, choices, attachment_names=[item.filename for item in files])
            else:
                rendered = self._render_confirmation_task(task, marker)
            if rendered is None:
                return _error("Decision changed before it could be rendered")
            subject, text, html = rendered
            if subject != self._expected_subject(task, entry):
                return _error("Decision mail renderer changed the frozen subject")
            if files:
                result["attachments"] = [asdict(item) for item in files]
            guard = nullcontext(True)
            if entry is not None:
                if not self.send_scope_is_current(entry):
                    return _error("Decision was answered before a send claim could be issued")
                guard = self.messages.decision_send_guard(entry.msg_id, entry.message_uid)
            with guard as open_for_send:
                if not open_for_send:
                    return _error("Decision was answered before a send claim could be issued")
                return {
                    **result, "to": self.recipient, "subject": subject, "text": text, "html": html,
                    "expected_subject": subject,
                    "reply_message_id": task.reply_message_id,
                }

    @staticmethod
    def _marker(task, entry):
        if task.kind == "send":
            return f"Ref: {entry.token}"
        digest = sha256(task.reply_message_id.encode("utf-8")).hexdigest()
        return f"aiChat-Receipt: D{task.msg_id}-{digest}"

    def _verify_snapshot(self, task, card, identity):
        snapshot = self._attachment_claims.get(task.claim_id)
        entry = self.store.get(task.msg_id)
        choices = _choices(card)
        if snapshot is None or entry is None or not choices:
            return None
        if snapshot and not self.allows_attachments(identity):
            self._hold_send(task, "no_capable_leader")
            return None
        try:
            _, current = self._prepare_request(entry, card, choices)
        except AttachmentHold as error:
            self._hold_send(task, str(error))
            return None
        latest = self.messages.get_by_id(task.msg_id)
        now = self.clock()
        entry = self.store.get(task.msg_id)
        if now >= task.lease_until or entry is None or not self.scope_is_current(entry, now) or latest is None:
            return None
        if snapshot and not self.allows_attachments(identity):
            self._hold_send(task, "no_capable_leader")
            return None
        if (current != snapshot or latest.get("attachments") != card.get("attachments")
                or latest.get("text") != card.get("text")):
            self._hold_send(task, "unavailable")
            return None
        return snapshot

    def _render_confirmation_task(self, task, marker):
        outcomes = {
            "resolved": "applied", "resolved_with_note": "applied_with_note",
            "posted_reply": "free_text", "already_resolved": "already_resolved",
        }
        source = self.store.confirmation_source(task.msg_id)
        card = self.messages.get_by_id(source.msg_id) if source else None
        context = self._email_context(source, card, fallback_channel=task.channel)
        # The Gmail connector cannot set custom headers. Identical markers in
        # both alternatives keep our own outgoing messages recognizable.
        return _render_confirmation({
            **context,
            "outcome": outcomes[task.outcome], "ref": f"D{task.msg_id}", "subject": task.subject,
            "choice_text": task.choice, "choice_index": task.choice_index,
            "markers": (marker, f"aiChat-Confirm: D{task.msg_id}"),
        })

    def start_send(self, identity_id, claim_id):
        with self._relay_lock:
            task = self._lookup(identity_id, claim_id, claim=True)
            if task is None or task.kind not in ("send", "confirm") or not task.searched or task.attempted_claim is not None:
                return _error("Send is unavailable for this claim")
            entry = None
            guard = nullcontext(True)
            if task.kind == "send":
                card = self.messages.get_by_id(task.msg_id)
                if self._verify_snapshot(task, card, identity_id) is None:
                    return _error("Decision attachments are no longer available for this claim")
                entry = self.store.get(task.msg_id)
                if entry.expected_subject is None:
                    return _error("Request subject has not been frozen for this claim")
                if not self.send_scope_is_current(entry):
                    return _error("Decision was answered before send could start")
                guard = self.messages.decision_send_guard(entry.msg_id, entry.message_uid)
                entry = replace(entry, send_pending=True, updated_at=self.clock())
            with guard as open_for_send:
                if not open_for_send:
                    return _error("Decision was answered before send could start")
                self.store.put_relay_task(replace(task, attempted_claim=claim_id), entry=entry)
            self._attachment_claims.pop(claim_id, None)
            return {"ok": True}

    def report(self, identity_id, claim_id, kind, payload):
        if not isinstance(payload, dict):
            return _error("Invalid report")
        with self._relay_lock:
            task = self._lookup(identity_id, claim_id, claim=True)
            if task is None:
                return _error("Claim is unavailable for this leader")
            if task.kind in CLEANUP_KINDS:
                if kind not in ("cleanup_evidence", "cleanup_result"):
                    return _error("Report kind does not match this cleanup claim")
                request = self.cleanup.current(task, self.clock())
                if request is None:
                    return _error("Gmail cleanup is no longer current")
                result = self.cleanup.report(task, request, kind, payload, LEASE_SECONDS)
                if result.get("ok") and (
                    result.get("status") == "already_applied"
                    or (kind == "cleanup_result" and payload.get("status") == "applied")
                ):
                    self._record_mail_event(request, "cleaned_up", operation=task.kind)
                return result
            if kind == "not_found" and task.kind != "check":
                return self._not_found(task)
            if kind in ("sent", "found_sent") and task.kind != "check":
                return self._report_sent(task, kind, payload)
            if kind == "replies" and task.kind == "check":
                if self.reply_check_max_age_seconds is not None and not _check_claim_issued(task):
                    return _error("Check must be claimed before reporting replies")
                return self._report_replies(task, payload.get("replies"))
            return _error("Report kind does not match this claim")

    def _not_found(self, task):
        if task.attempted_claim == task.claim_id:
            return _error("Send has already started for this claim")
        if task.attempted_claim is None:
            self.store.put_relay_task(replace(task, searched=True))
            return {"ok": True}
        misses = task.reconcile_misses + 1
        now = self.clock()
        if misses >= MAX_RECONCILE_MISSES:
            entry = None
            if task.kind == "send":
                entry = replace(self.store.get(task.msg_id), outcome="send_uncertain", updated_at=now)
            self.store.finish_relay_task(task.task_id, entry=entry)
            if entry is not None:
                self._notify(entry.msg_id)
        else:
            # Five minutes after the first miss, then ten, so all three
            # negative searches span at least fifteen minutes.
            self.store.put_relay_task(replace(
                task, owner=None, claim_id=None, lease_until=0, searched=False,
                retry_at=now + misses * FAST_CHECK_SECONDS, reconcile_misses=misses,
            ))
        return {"ok": True}

    def _report_sent(self, task, kind, payload):
        message_id = payload.get("message_id")
        thread_id = payload.get("thread_id")
        if not _valid_id(message_id) or not _valid_id(thread_id):
            return _error("Invalid Gmail identifiers")
        entry = self.store.get(task.msg_id) if task.kind == "send" else None
        if task.kind == "send" and entry is None:
            return _error("Decision request is no longer available")
        expected_thread = entry.thread_id if entry is not None else task.reply_thread_id
        if expected_thread is not None and expected_thread != thread_id:
            return _error("Wrong Gmail thread")
        if entry is not None and entry.sent_message_ids and entry.sent_message_ids[0] != message_id:
            return _error("Wrong Gmail request message")
        if self.store.seen_mail(message_id):
            return _error("Gmail message is already tracked")
        if kind == "sent" and task.attempted_claim != task.claim_id:
            return _error("Send was not started by this claim")
        if kind == "found_sent":
            if not self._sent_evidence(task, payload, entry):
                return _error("Sent result does not match the claim")
            subject = payload["subject"]
            expected = self._expected_subject(task, entry)
            subject_matches = subject == expected if expected is not None else (
                entry is not None and subject.startswith(legacy_prefix(entry.ref))
            )
            if not subject_matches:
                if entry is not None:
                    entry = replace(entry, send_pending=True, outcome="send_uncertain", updated_at=self.clock())
                self.store.finish_relay_task(task.task_id, entry=entry)
                if entry is not None:
                    self._notify(entry.msg_id)
                return _error("Sent evidence has a conflicting subject")
            if entry is not None and entry.expected_subject is None:
                entry = replace(entry, expected_subject=subject)
        now = self.clock()
        if entry is not None:
            entry = replace(
                entry, thread_id=thread_id, sent_message_ids=(message_id,),
                emailed_at=now, send_pending=False, pending_label=False, updated_at=now,
            )
        else:
            active = self.store.get(task.msg_id)
            if active is not None:
                entry = replace(active, sent_message_ids=(*active.sent_message_ids, message_id), updated_at=now)
        request = (
            self.cleanup.track(entry, message_id, thread_id) if task.kind == "send"
            else self.cleanup.acknowledgement(task, now)
        )
        self.store.finish_relay_task(
            task.task_id, entry=entry, sent_id=message_id, expires_at=now + RETENTION_SECONDS,
            cleanup_request=request,
        )
        if task.kind == "send" and entry is not None:
            self._record_mail_event(entry, "sent")
            self._notify(entry.msg_id)
        return {"ok": True}

    @staticmethod
    def _expected_subject(task, entry):
        return entry.expected_subject if entry is not None else confirmation_subject(task.subject)

    def _sent_evidence(self, task, payload, entry):
        labels = payload.get("label_ids")
        subject = payload.get("subject")
        plaintext = payload.get("plaintext")
        sender = payload.get("sender")
        if (not isinstance(labels, list) or "SENT" not in labels or not isinstance(plaintext, str)
                or not isinstance(sender, str) or sender.casefold() != self.reply_from.casefold()
                or safe_received_subject(subject) is None):
            return False
        lines = _new_lines(plaintext, exact=True)
        if self._marker(task, entry) not in lines:
            return False
        if task.kind == "send":
            return payload.get("is_first") is True
        return f"aiChat-Confirm: D{task.msg_id}" in lines

    @staticmethod
    def _valid_replies(records):
        if not isinstance(records, list) or len(records) > 20:
            return False
        size = 0
        for record in records:
            if not isinstance(record, dict) or not all(
                _valid_id(record.get(field)) for field in ("message_id", "thread_id")
            ):
                return False
            if not all(isinstance(record.get(field), str) for field in ("sender", "subject", "plaintext")):
                return False
            labels = record.get("label_ids")
            if not isinstance(labels, list) or any(not isinstance(label, str) for label in labels):
                return False
            length = len(record["plaintext"].encode("utf-8", errors="replace"))
            if length > 16 * 1024:
                return False
            size += length
        return size <= 64 * 1024

    def _report_replies(self, task, records):
        if not self._valid_replies(records):
            return _error("Invalid Gmail reply batch")
        for record in records:
            if self.clock() >= task.lease_until:
                return _error("Claim expired during processing")
            self._apply_record(task, record)
        checked_at = None if task.task_id.startswith(_ON_DEMAND_CHECK_PREFIX) else self.clock()
        self.store.finish_relay_task(task.task_id, checked_at=checked_at)
        return {"ok": True}

    def _apply_record(self, task, record):
        if "SENT" not in record["label_ids"] or record["sender"].casefold() != self.reply_from.casefold():
            return
        subject = safe_received_subject(record["subject"])
        if subject is None:
            return
        message = InboundMessage(
            record["message_id"], record["thread_id"], record["sender"],
            record["subject"], record["plaintext"],
        )
        if self.store.seen_mail(message.message_id):
            return
        lines = [line.strip() for line in _new_lines(message.text)]
        if any(_CONFIRM.fullmatch(line) for line in lines):
            return
        matches = []
        for msg_id in task.target_ids:
            entry = self.store.get(msg_id)
            if entry is None or not matches_reply(entry, message):
                continue
            own_subject = (
                subject == entry.expected_subject if entry.expected_subject is not None
                else subject.startswith(legacy_prefix(entry.ref))
            )
            if own_subject and f"Ref: {entry.token}" in lines:
                return
            if (message.thread_id == entry.thread_id and entry.expected_subject is not None
                    and not native_subject_matches(subject, entry.expected_subject)):
                return
            matches.append(entry)
        if len(matches) != 1:
            return
        entry = matches[0]
        outcome = self.apply_reply(entry, message)
        now = self.clock()
        entry = replace(
            entry, processed_inbound_ids=(*entry.processed_inbound_ids, message.message_id), updated_at=now,
        )
        if outcome is None:
            self.store.put(entry)
            return
        confirmation = _new_task(
            "confirm", now + RETENTION_SECONDS, msg_id=entry.msg_id, reply_message_id=message.message_id,
            reply_thread_id=message.thread_id, label_thread_id=entry.thread_id, outcome=outcome.kind,
            subject=subject,
            channel=outcome.channel, choice=outcome.choice, choice_index=outcome.choice_index,
        )
        request = self.cleanup.for_entry(entry)
        if request is not None:
            confirmation = replace(confirmation, cleanup_message_id=request.message_id)
            if outcome.resolved and request.resolved_at is None:
                request = replace(request, resolved_at=now)
        self.store.settle_relay_reply(
            entry, confirmation, resolved_at=now if outcome.resolved else None, cleanup_request=request,
        )
        if outcome.resolved:
            self._record_mail_event(entry, "resolved")
            self._notify(entry.msg_id)
