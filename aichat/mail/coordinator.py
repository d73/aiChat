"""Schedule decision mail and reconcile delivery before retrying."""

from aichat.paths import config_dir
from dataclasses import replace
from contextlib import nullcontext
from functools import partial
from html import escape, unescape
import logging
import re
import secrets
import string
import threading
import time
from urllib.parse import urlencode

from aichat.server.job_capability import job_payload
from aichat.jobs.job_lifecycle import CLOSED, core_status
from aichat.mail.attachments import AttachmentHold, read_verified_pngs, resolve_decision_pngs
from aichat.mail.store import DecisionMailEntry, RETENTION_SECONDS, hash_choices
from aichat.mail.subjects import legacy_request_subject, request_subject
from aichat.mail.templates import DECISION_TEMPLATE_FILENAME
from aichat.mail.transport import SendNotAttempted
from aichat.common.mention_text import without_code

log = logging.getLogger(__name__)
ANSWER_DELAY = 30 * 60
SWEEP_INTERVAL = 24 * 60 * 60
PENDING_LABEL = "aiChat/Decision-Pending"
RESOLVED_LABEL = "aiChat/Decision-Resolved"


def _choices(message):
    if not message or message.get("type") != "decision":
        return None
    metadata = message.get("metadata")
    if not isinstance(metadata, dict) or metadata.keys() - {"choices", "resolved", "chosen"}:
        return None
    choices = metadata.get("choices")
    if metadata.get("resolved") or not isinstance(choices, list) or not choices:
        return None
    if any(not isinstance(choice, str) or not choice.strip() for choice in choices):
        return None
    return choices


def _mentions_operator(text, username):
    mention = rf"(?<![\w@])@{re.escape(username)}(?![\w-])"
    return bool(re.search(mention, without_code(text), re.IGNORECASE))


def _job_closed(job):
    return core_status(job.get("lifecycle", {}).get("core_id", job.get("status"))) == CLOSED


def _links(jobs):
    links = {}
    for job in jobs:
        for key in ("source_msg_id", "anchor_msg_id"):
            msg_id = job.get(key)
            if type(msg_id) is int:
                links.setdefault(msg_id, []).append(job)
    return links


def _linked_jobs(card, jobs):
    channel = card.get("channel", "general")
    link = {"message_id": card["id"], "message_uid": card.get("uid")}
    return [
        job for job in jobs if job.get("channel") == channel
        and (card["id"] in (job.get("source_msg_id"), job.get("anchor_msg_id"))
             or link in job.get("decision_cards", ()))
    ]


def record_chat_outcome(messages, jobs, card, evidence, *, resolve=True):
    guard = jobs.decision_answer_guard(card["id"]) if jobs else nullcontext(lambda _card: None)
    with guard as pending_owner:
        current = messages.get_by_id(card["id"])
        if not _choices(current) or current.get("uid") != card.get("uid") or pending_owner(current):
            return None
        return messages.record_decision_chat_outcome(card["id"], card["uid"], evidence, resolve=resolve)


def chat_mail_closed(card):
    return bool(card and card.get("decision_chat_resolution"))


def _fallback_render(ctx):
    question = ctx["question"]
    choices = "\n".join(f"{index}. {choice}" for index, choice in enumerate(ctx["choices"], 1))
    text = (
        f"{question}\n\n{choices}\n\n"
        "Tap Gmail’s Reply button and type the choice number (e.g. 1). "
        f"Add a note below it if needed, or write your own answer.\n\nRef: {ctx['token']}"
    )
    return ctx["subject"], text, f"<pre>{escape(text)}</pre>"


def decision_context(room_title, entry, message, jobs, *, fallback_channel="general"):
    context = {"room_title": room_title, "channel": fallback_channel}
    if (entry is None or message is None or message.get("type") != "decision"
            or message.get("uid") != entry.message_uid):
        return context
    context.update(channel=message.get("channel", fallback_channel), question=message["text"])
    if jobs is not None and entry.job_id is not None and entry.job_uid:
        job = jobs.get(entry.job_id) if jobs is not None else None
        if (job and job.get("uid") == entry.job_uid
                and entry.msg_id in (job.get("source_msg_id"), job.get("anchor_msg_id"))):
            context.update(job_id=entry.job_id, job_title=job.get("title"))
    return context


def render_email(ctx, *, template_path=None):
    try:
        from aichat.mail.templates import render_decision_email
    except ModuleNotFoundError as error:
        if error.name != "aichat.mail.templates":
            raise
        return _fallback_render(ctx)
    return render_decision_email(ctx, template_path=template_path)


def _unwired_reply(entry, message):
    raise NotImplementedError("Decision email reply handler is unavailable")


def repair_verified_questions(mail_store, messages, notify_message=lambda _message: None, *, msg_id=None):
    """Recover message markers from stored evidence without consulting the mailbox."""
    for updated in messages.mark_decisions_emailed(mail_store.verified_deliveries(msg_id)):
        notify_message(updated)


class DecisionMailCoordinator:
    def __init__(
        self, store, messages, jobs, transport, *, recipient, get_username, is_away,
        notify, clock=time.time, renderer=render_email, handle_reply=None, matches_reply=None,
        desktop_origin=None, get_room_title=lambda: "aiChat", notify_message=lambda _message: None,
        record_event=lambda *_args, **_fields: None,
    ):
        if (handle_reply is None) != (matches_reply is None):
            raise ValueError("Decision email replies require both a handler and a matcher")
        self.store = store
        self.messages = messages
        self.jobs = jobs
        self.transport = transport
        self.recipient = recipient
        self.get_username = get_username
        self.is_away = is_away
        self.notify = notify
        self.notify_message = notify_message
        self.record_event = record_event
        self.clock = clock
        self.renderer = (partial(render_email, template_path=config_dir(store.path.parent) / DECISION_TEMPLATE_FILENAME)
                         if renderer is render_email else renderer)
        self.handle_reply = handle_reply or _unwired_reply
        self.matches_reply = matches_reply
        self.desktop_origin = desktop_origin
        self.get_room_title = get_room_title
        self._next_sweep = 0

    def scope_is_current(self, entry, now=None):
        now = self.clock() if now is None else now
        if now >= entry.expires_at:
            return False
        message = self.messages.get_by_id(entry.msg_id)
        choices = _choices(message)
        if not choices or message.get("uid") != entry.message_uid or hash_choices(choices) != entry.choices_hash:
            return False
        if entry.job_id is None:
            return True
        if self.jobs is None:
            return False
        job = self.jobs.get(entry.job_id)
        return bool(
            job and job.get("uid") == entry.job_uid and not _job_closed(job)
            and job.get("lifecycle", {}).get("version") == entry.job_version
            and entry.msg_id in (job.get("source_msg_id"), job.get("anchor_msg_id"))
        )

    def _observe_chat_answer(self, card, jobs):
        if not _choices(card):
            return
        channel = card.get("channel", "general")
        replies = self.messages.operator_chat_after(card["id"], channel=channel)
        for reply in replies:
            if reply.get("reply_to") == card["id"]:
                self._record_chat_answer(card, message_id=reply["id"])
                return
        for job in _linked_jobs(card, jobs):
            for reply in self.jobs.get_messages(job["id"]) or ():
                if (reply.get("verified_operator") is True and not reply.get("deleted")
                        and reply.get("type", "chat") == "chat"
                        and reply.get("timestamp", 0) > card["timestamp"]):
                    self._record_chat_answer(card, message_id=reply["id"], job_id=job["id"])
                    return
        if card.get("decision_mail_suppression") or not card.get("sender"):
            return
        next_reply = next((reply for reply in replies if reply.get("channel", "general") == channel), None)
        if (next_reply and next_reply.get("reply_to") is None
                and _mentions_operator(next_reply.get("text", ""), card["sender"])):
            record_chat_outcome(
                self.messages, self.jobs, card,
                {"message_id": next_reply["id"], "channel": channel}, resolve=False,
            )

    def _record_chat_answer(self, card, **reference):
        updated = record_chat_outcome(
            self.messages, self.jobs, card, {"outcome": "Answered in chat", **reference},
        )
        if updated:
            self.notify_message(updated)

    def send_scope_is_current(self, entry, now=None):
        now = self.clock() if now is None else now
        card = self.messages.get_by_id(entry.msg_id)
        if card and _choices(card):
            self._observe_chat_answer(card, self.jobs.list_all() if self.jobs is not None else [])
        card = self.messages.get_by_id(entry.msg_id)
        return not (card and card.get("decision_mail_suppression")) and self.scope_is_current(entry, now)

    def tick(self, *, should_stop=lambda: False):
        now = self.clock()
        enabled_at = self.store.ensure_enabled(now)
        try:
            if self.matches_reply is not None and self.store.cursor is None:
                _, cursor = self.transport.fetch_since(None)
                self.store.set_cursor(cursor)
            self._deliver(now, enabled_at, should_stop)
            if self.matches_reply is not None and not should_stop():
                self._poll(now, should_stop)
        finally:
            self._prune(now)

    def _prune(self, now):
        # Repair before discarding evidence. A failed history write leaves
        # the receipt intact for the next pass or restart.
        repair_verified_questions(self.store, self.messages, self.notify_message)
        for entry in self.store.entries():
            if self.jobs is None and entry.job_id is not None:
                continue
            message = self.messages.get_by_id(entry.msg_id)
            job = self.jobs.get(entry.job_id) if entry.job_id is not None else None
            unavailable_job = entry.job_id is not None and (
                not job or job.get("uid") != entry.job_uid or _job_closed(job)
            )
            metadata = (message or {}).get("metadata") or {}
            resolved = isinstance(metadata, dict) and metadata.get("resolved")
            suppressed_unsent = bool(message and message.get("decision_mail_suppression")
                                     and entry.emailed_at is None and not entry.send_pending)
            if (now < entry.expires_at and message and message.get("uid") == entry.message_uid
                    and chat_mail_closed(message) and entry.outcome != "chat_mail_retired"
                    and (entry.emailed_at is not None or entry.send_pending)):
                self._retire_chat_email(entry, now)
                continue
            if now >= entry.expires_at or not message or unavailable_job or resolved or suppressed_unsent:
                self.store.remove(entry.msg_id, now=now)
                if entry.emailed_at is not None or entry.outcome == "send_uncertain":
                    self._notify(entry.msg_id)
        if now >= self._next_sweep:
            self.messages.prune_decision_chat_evidence(now - RETENTION_SECONDS)
            for msg_id in self.store.prune_retired(now):
                self._notify(msg_id)
            self._next_sweep = now + SWEEP_INTERVAL

    def _retire_chat_email(self, entry, now):
        try:
            if entry.send_pending:
                sent = self.transport.find_sent(entry.token)
                if sent is None:
                    return
                entry = replace(entry, emailed_at=now, thread_id=sent.thread_id,
                                sent_message_ids=(sent.message_id,), send_pending=False, pending_label=False)
                self.store.put(entry)
            self.transport.set_labels(entry.thread_id, [RESOLVED_LABEL], [PENDING_LABEL])
        except Exception as error:
            log.warning("Decision %s resolved label update failed (%s)", entry.ref, type(error).__name__)
            return
        self.store.remove(entry.msg_id, now=now)
        self._notify(entry.msg_id)

    def _notify(self, msg_id):
        try:
            repair_verified_questions(self.store, self.messages, self.notify_message, msg_id=msg_id)
        except OSError:
            # The Gmail report is already committed. Recheck the local marker
            # on the next pass instead of treating the accepted send as failed.
            log.warning("Decision %s delivery marker write failed; will retry", msg_id)
        state = self.store.delivery_state().get(
            str(msg_id), {"status": None, "emailed_at": None, "resolved_at": None},
        )
        self.notify({"msg_id": msg_id, **state})

    def _record_mail_event(self, receipt, action, *, operation=None):
        if not receipt.message_uid:
            return
        suffix = operation or action
        self.record_event(f"decision:{receipt.message_uid}:{suffix}", category="decision_mail",
                          action=action, actor="decision_mail", decision_id=receipt.msg_id,
                          job_id=receipt.job_id)

    def _poll(self, now, should_stop):
        matches_reply = self.matches_reply
        if matches_reply is None:
            return
        inbound, cursor = self.transport.fetch_since(self.store.cursor)
        entries = self.store.entries()
        for message in inbound:
            if should_stop():
                return
            if self.store.seen_mail(message.message_id):
                continue
            matches = [
                entry for entry in entries if entry.thread_id
                and self.store.get(entry.msg_id) is not None
                and matches_reply(entry, message)
            ]
            if len(matches) != 1:
                continue
            entry = self.store.get(matches[0].msg_id)
            current = self.scope_is_current(entry, now)
            resolved = self.handle_reply(entry, message)
            entry = replace(
                entry, processed_inbound_ids=(*entry.processed_inbound_ids, message.message_id),
                updated_at=now,
            )
            if resolved and current:
                self.store.resolve(entry, now)
                self._record_mail_event(entry, "resolved")
                self._notify(entry.msg_id)
            else:
                self.store.put(entry)
        # A reply can arrive before an uncertain outgoing send is discoverable.
        # Replay this batch until reconciliation; processed IDs protect other decisions.
        if not inbound or not any(entry.send_pending for entry in entries):
            self.store.set_cursor(cursor)

    def _deliver(self, now, enabled_at, should_stop):
        username = self.get_username()
        away = self.is_away()
        cutoff = now - RETENTION_SECONDS
        messages = self.messages.decision_messages_since(cutoff)
        if not messages:
            return
        jobs = self.jobs.list_all() if self.jobs is not None else []
        links = _links(jobs)
        retired = self.store.retired_ids()
        for message in messages:
            if self.jobs is None and job_payload(message):
                continue
            if should_stop():
                return
            choices = _choices(message)
            msg_id = message["id"]
            if not choices or msg_id in retired:
                continue
            self._observe_chat_answer(message, jobs)
            message = self.messages.get_by_id(msg_id)
            choices = _choices(message)
            if not choices or message.get("decision_mail_suppression"):
                continue
            entry = self.store.get(msg_id)
            if entry is None:
                if message["timestamp"] <= enabled_at:
                    continue
                if not away and now - message["timestamp"] < ANSWER_DELAY:
                    continue
                related = links.get(msg_id, [])
                eligible = [
                    job for job in related if not _job_closed(job)
                    and (job.get("waiting_on") or "").casefold() == username.casefold()
                ]
                if eligible:
                    job = eligible[0]
                elif _mentions_operator(message["text"], username):
                    job = next((job for job in related if not _job_closed(job)), None)
                    if related and job is None:
                        continue
                else:
                    continue
                entry = self._prepare(message, choices, job, now)
            if self.send_scope_is_current(entry):
                self._send(entry, message, choices, now)

    def _prepare(self, message, choices, job, now):
        msg_id = message["id"]
        ref = f"D{msg_id}"
        nonce = "".join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(6))
        entry = DecisionMailEntry(
            msg_id=msg_id, message_uid=message.get("uid"),
            job_id=job["id"] if job else None, job_uid=job["uid"] if job else None,
            job_version=job.get("lifecycle", {}).get("version") if job else None,
            choices_hash=hash_choices(choices), ref=ref, token=f"{ref}-{nonce}",
            created_at=now, updated_at=now, expires_at=message["timestamp"] + RETENTION_SECONDS,
        )
        context = self._email_context(entry, message)
        entry = replace(entry, expected_subject=request_subject(
            context["channel"], message["text"], self.get_username(), context.get("job_id"),
        ))
        self.store.put(entry)
        return entry

    def _send(self, entry, message, choices, now):
        if entry.emailed_at is None:
            if entry.send_pending:
                result = self.transport.find_sent(entry.token)
                if result is None:
                    return
            else:
                if entry.expected_subject is None:
                    entry = replace(entry, expected_subject=legacy_request_subject(entry.ref, message["text"]))
                try:
                    (subject, text, html), files = self._prepare_request(entry, message, choices)
                    attachments = read_verified_pngs(files, self.messages.upload_dir)
                except AttachmentHold as error:
                    if self.store.set_attachment_hold(entry.msg_id, str(error)):
                        self._notify(entry.msg_id)
                    return
                if subject != entry.expected_subject:
                    raise ValueError("Decision mail renderer changed the frozen subject")
                if self.store.set_attachment_hold(entry.msg_id, None):
                    self._notify(entry.msg_id)
                entry = replace(entry, send_pending=True, updated_at=now)
                self.store.put(entry)
                try:
                    options = {"attachments": attachments} if attachments else {}
                    result = self.transport.send(self.recipient, subject, text, html, **options)
                except SendNotAttempted:
                    self.store.put(replace(entry, send_pending=False))
                    return
                except Exception as error:
                    log.warning("Decision %s send outcome is uncertain (%s)", entry.ref, type(error).__name__)
                    return
            entry = replace(
                entry, sent_message_ids=(result.message_id,), thread_id=result.thread_id,
                emailed_at=now, send_pending=False, pending_label=True, updated_at=now,
            )
            self.store.put(entry)
            self._record_mail_event(entry, "sent")
            self._notify(entry.msg_id)
        if entry.pending_label:
            try:
                self.transport.set_labels(entry.thread_id, [PENDING_LABEL], [])
            except Exception as error:
                log.warning("Decision %s pending label update failed (%s)", entry.ref, type(error).__name__)
                return
            self.store.put(replace(entry, pending_label=False))

    def _email_context(self, entry, message, *, fallback_channel="general"):
        return decision_context(
            self.get_room_title(), entry, message, self.jobs, fallback_channel=fallback_channel,
        )

    def _prepare_request(self, entry, message, choices):
        def resolve(rendered):
            body = "\n".join((message["text"], rendered[1], unescape(rendered[2] or "")))
            return resolve_decision_pngs(message, body, self.messages.upload_dir, room_origin=self.desktop_origin)

        tentative = self._render_request(entry, message, choices)
        files = resolve(tentative)
        if files:
            tentative = self._render_request(entry, message, choices, attachment_names=[item.filename for item in files])
            if resolve(tentative) != files:
                raise AttachmentHold("unavailable")
        return tentative, files

    def _render_request(self, entry, message, choices, *, attachment_names=None):
        question = message["text"]
        context = {
            **self._email_context(entry, message),
            "ref": entry.ref, "token": entry.token, "question": question, "choices": choices,
            "reply_to": self.recipient, "subject": entry.expected_subject or legacy_request_subject(entry.ref, question),
        }
        if self.desktop_origin and "job_id" in context:
            query = urlencode({"job": context["job_id"]})
            context["job_url"] = f"{self.desktop_origin}/?{query}"
        if attachment_names:
            context["attachment_names"] = attachment_names
        return self.renderer(context)


class DecisionMailRunner:
    def __init__(self, coordinator, *, interval=3):
        self.coordinator = coordinator
        self.interval = interval
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="decision-mail", daemon=True)

    def start(self):
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread.ident is not None:
            self._thread.join()

    def _run(self):
        while not self._stop.is_set():
            try:
                self.coordinator.tick(should_stop=self._stop.is_set)
            except Exception as error:
                log.error("Decision mail check failed (%s)", type(error).__name__)
            self._stop.wait(self.interval)
