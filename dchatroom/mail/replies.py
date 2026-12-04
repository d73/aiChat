"""Interpret replies to active decision emails and route them to dChatroom."""

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import TYPE_CHECKING

from .coordinator import decision_context

if TYPE_CHECKING:
    from .store import DecisionMailEntry
    from .transport import InboundMessage

_DELIMITERS = frozenset(".):-–—")
DECISION_PENDING = "dChatroom/Decision-Pending"
DECISION_RESOLVED = "dChatroom/Decision-Resolved"
log = logging.getLogger(__name__)

_NUMBER = re.compile(r"[0-9]+")
_QUOTE_HEADER = re.compile(r"^On\b.+\bwrote:\s*$", re.IGNORECASE)
_REF_LINE = re.compile(r"\s*Ref:[ \t]*D[0-9]+-[a-zA-Z0-9_-]+\s*", re.IGNORECASE)
_MOBILE_SIGNATURE = re.compile(r"^Sent from (?:my\b.+|Gmail Mobile|Mail for Windows)$", re.IGNORECASE)


@dataclass(frozen=True)
class Choice:
    choice: str
    index: int = field(default=0, kw_only=True, compare=False)


@dataclass(frozen=True)
class ChoiceWithNote(Choice):
    note: str


@dataclass(frozen=True)
class FreeText:
    text: str


@dataclass(frozen=True)
class ReplyOutcome:
    kind: str
    channel: str
    choice: str | None = None
    choice_index: int | None = None

    @property
    def resolved(self):
        return self.kind in ("resolved", "resolved_with_note")


class _ReplyHTML(HTMLParser):
    """Extract visible new text from a Gmail HTML reply."""

    _VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link",
             "meta", "param", "source", "track", "wbr"}
    _BREAKS = {"br", "div", "hr", "li", "p", "tr"}
    _SKIP_TAGS = {"blockquote", "head", "script", "style"}
    _SKIP_CLASSES = {"gmail_quote", "gmail_quote_container", "gmail_attr", "gmail_signature"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self._hidden: list[str] = []
        self.parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        classes = set((dict(attrs).get("class") or "").split())
        if self._hidden or tag in self._SKIP_TAGS or classes & self._SKIP_CLASSES:
            if tag not in self._VOID:
                self._hidden.append(tag)
        elif tag in self._BREAKS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if self._hidden:
            if tag in self._hidden:
                while self._hidden.pop() != tag:
                    pass
        elif tag in self._BREAKS:
            self.parts.append("\n")

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in self._VOID:
            self.handle_endtag(tag)

    def handle_data(self, data):
        if not self._hidden:
            self.parts.append(data)


def _new_lines(text: str, *, exact=False) -> list[str]:
    lines = []
    pending_header = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        content = raw_line if exact else raw_line.rstrip()
        if line in {"--", "-----Original Message-----"} or _MOBILE_SIGNATURE.fullmatch(line):
            break
        if line.startswith(">"):
            continue
        if not pending_header and line.lower().startswith("on "):
            pending_header.append(content)
        elif pending_header and line:
            pending_header.append(content)
        else:
            lines.extend(pending_header)
            pending_header.clear()
            lines.append(content)
        if pending_header and _QUOTE_HEADER.fullmatch(" ".join(line.strip() for line in pending_header)):
            return lines
        if len(pending_header) >= 3:
            lines.extend(pending_header)
            pending_header.clear()
    return [*lines, *pending_header]


def _message_lines(message: "InboundMessage") -> list[str]:
    if message.text.strip():
        return _new_lines(message.text)
    if message.html:
        parser = _ReplyHTML()
        parser.feed(message.html)
        parser.close()
        return _new_lines("".join(parser.parts))
    return []


def _split_choice(first: str, choices) -> tuple[int, str] | None:
    folded = first.casefold()
    exact = [index for index, choice in enumerate(choices) if choice.strip().casefold() == folded]
    numeric = _NUMBER.match(first)
    if numeric:
        digits = numeric[0]
        after = first[len(digits):].lstrip()
        if not after or after[0] in _DELIMITERS:
            # Bound the conversion even for arbitrary text copied into the first line.
            significant = digits.lstrip("0")
            if significant and len(significant) <= len(str(len(choices))):
                index = int(significant) - 1
                if index < len(choices):
                    if not after and any(candidate != index for candidate in exact):
                        return None
                    if not exact or exact == [index]:
                        return index, after[1:].strip()
    if len(exact) == 1:
        return exact[0], ""
    if exact:
        return None

    matches = []
    for index, choice in enumerate(choices):
        prefix = choice.strip().casefold()
        if prefix and folded.startswith(prefix):
            # Split on the original string so folded Unicode cannot shift the note.
            for separator, character in enumerate(first):
                if character in _DELIMITERS and first[:separator].strip().casefold() == prefix:
                    matches.append((separator, index))
                    break
    if matches:
        longest = max(separator for separator, _ in matches)
        winners = [index for separator, index in matches if separator == longest]
        if len(winners) == 1:
            return winners[0], first[longest + 1:].strip()
    return None


def _parse_lines(lines: list[str], choices) -> Choice | ChoiceWithNote | FreeText:
    body = "\n".join(line for line in lines if not _REF_LINE.fullmatch(line)).strip()
    if not body:
        return FreeText("")
    first, _, rest = body.partition("\n")
    match = _split_choice(first, choices)
    if match is None:
        return FreeText(body)
    index, inline_note = match
    choice = choices[index]
    note = "\n".join(part for part in (inline_note, rest.strip()) if part)
    return ChoiceWithNote(choice, note, index=index) if note else Choice(choice, index=index)


def parse_reply(text: str, choices) -> Choice | ChoiceWithNote | FreeText:
    """Parse the first new line as an exact choice or retain it as a comment."""
    return _parse_lines(_new_lines(text), choices)


def matches_reply(entry: "DecisionMailEntry", message: "InboundMessage") -> bool:
    """Accept only an active thread or an exact reference in newly written text."""
    if message.message_id in entry.sent_message_ids or message.message_id in entry.processed_inbound_ids:
        return False
    if entry.thread_id and message.thread_id == entry.thread_id:
        return True
    if not entry.token:
        return False
    ref = re.compile(rf"\b(?i:Ref):[ \t]*{re.escape(entry.token)}(?![\w-])")
    return any(ref.search(line) for line in _message_lines(message))


def _render_confirmation(ctx):
    try:
        from .templates import render_confirmation
    except ModuleNotFoundError as exc:
        if exc.name != f"{__package__}.templates":
            raise
    else:
        return render_confirmation(ctx)

    subject = ctx["subject"]
    if not subject.casefold().startswith("re:"):
        subject = f"Re: {subject}"
    outcome = ctx["outcome"]
    if outcome == "already_resolved":
        text = "Already resolved in dChatroom. No changes made."
    elif outcome == "free_text":
        text = f"Posted your reply to #{ctx['channel']}. The decision is still open for follow-up."
    else:
        text = f'Applied option {ctx["choice_index"]} ("{ctx["choice_text"]}") in #{ctx["channel"]}.'
        if outcome == "applied_with_note":
            text += " Posted your note."
    if ctx.get("markers"):
        text += "\n\n" + "\n".join(ctx["markers"])
    return subject, text, None


def bind_decision_resolver(resolve_choice, get_event_loop, messages):
    """Call the shared resolver from the coordinator's worker thread."""
    def resolve(msg_id: int, choice: str, *, reply_note: str, reply_uid: str) -> bool:
        loop = get_event_loop()
        if loop is None or not loop.is_running():
            raise RuntimeError("Decision resolver event loop is unavailable")
        result = asyncio.run_coroutine_threadsafe(
            resolve_choice(msg_id, choice, reply_note=reply_note, reply_uid=reply_uid, from_decision_mail=True),
            loop,
        )
        try:
            response = result.result(timeout=15)
        except TimeoutError:
            result.cancel()
            card = messages.get_by_id(msg_id)
            answer = messages.get_by_uid(reply_uid)
            metadata = card.get("metadata", {}) if card else {}
            if (answer and answer.get("reply_to") == msg_id and isinstance(metadata, dict)
                    and metadata.get("resolved") and metadata.get("chosen") == choice):
                return True
            raise
        return isinstance(response, dict) and response.get("ok") is True

    return resolve


class ReplyHandler:
    """Handle a matched reply on the coordinator's synchronous worker."""

    def __init__(
        self, *, transport, messages, address, username, resolve_choice,
        scope_current=None, resolve_asker=None, clock=time.time, jobs=None, get_room_title=lambda: "dChatroom",
    ):
        self.transport = transport
        self.messages = messages
        self.address = address
        self.username = username
        self.resolve_choice = resolve_choice
        self.scope_current = scope_current
        self.resolve_asker = resolve_asker
        self.clock = clock
        self.jobs = jobs
        self.get_room_title = get_room_title

    def _post(self, entry, card, message, text, *, mention=False):
        identity = card.get("sender_identity") if card.get("sender_kind") == "agent" else None
        metadata = {"decision_author_identity": identity} if mention and identity else None
        if mention:
            asker = self.resolve_asker(card) if self.resolve_asker else card.get("sender")
            if asker:
                text = f"@{asker} {text}"
        self.messages.add(
            self.username(), text, reply_to=entry.msg_id, channel=card.get("channel", "general"),
            sender_kind="human", metadata=metadata, uid=f"decision-email-reply-{message.message_id}",
            once=True, _from_decision_mail=True,
        )

    def _confirm(self, entry, message, kind, *, channel, choice=None, choice_index=None):
        outcomes = {
            "resolved": "applied", "resolved_with_note": "applied_with_note",
            "posted_reply": "free_text", "already_resolved": "already_resolved",
        }
        card = self.messages.get_by_id(entry.msg_id)
        subject, text, html = _render_confirmation({
            **decision_context(self.get_room_title(), entry, card, self.jobs, fallback_channel=channel),
            "outcome": outcomes[kind],
            "ref": entry.ref,
            "subject": message.subject,
            "choice_text": choice,
            "choice_index": choice_index,
        })
        self.transport.send(
            self.address, subject, text, html, thread_id=message.thread_id,
            in_reply_to=message.rfc_message_id or message.message_id,
        )

    def _finish(self, entry, message, kind, *, channel, choice=None, choice_index=None):
        # A confirmation or label failure must not replay a posted comment or
        # obscure a resolution that the browser's resolver already committed.
        try:
            self._confirm(entry, message, kind, channel=channel, choice=choice, choice_index=choice_index)
        except Exception:
            log.warning("Decision mail confirmation failed for card %s", entry.msg_id)
        if kind in {"resolved", "resolved_with_note"} and entry.thread_id:
            try:
                self.transport.set_labels(entry.thread_id, [DECISION_RESOLVED], [DECISION_PENDING])
            except Exception:
                log.warning("Decision mail labels could not be updated for card %s", entry.msg_id)

    def handle_reply(self, entry: "DecisionMailEntry", message: "InboundMessage") -> bool:
        outcome = self.apply_reply(entry, message)
        if outcome is None:
            return False
        self._finish(
            entry, message, outcome.kind, channel=outcome.channel,
            choice=outcome.choice, choice_index=outcome.choice_index,
        )
        return outcome.resolved

    def _closed_by_job(self, entry, card):
        if card and card["uid"] == entry.message_uid:
            metadata = card.get("metadata")
            if isinstance(metadata, dict) and metadata.get("closed_by_job"):
                return True
        return self.jobs is not None and self.jobs.is_decision_closed_by_job(entry.msg_id, entry.message_uid)

    def apply_reply(self, entry: "DecisionMailEntry", message: "InboundMessage") -> ReplyOutcome | None:
        from .store import hash_choices

        if message.sender.casefold() != self.address.casefold() or not matches_reply(entry, message):
            return None
        card = self.messages.get_by_id(entry.msg_id)
        if self._closed_by_job(entry, card):
            return None
        channel = card.get("channel", "general") if card else "general"
        metadata = (card.get("metadata") or {}) if card and card.get("type") == "decision" else {}
        valid_metadata = isinstance(metadata, dict) and not metadata.keys() - {"choices", "resolved", "chosen"}
        choices = metadata.get("choices") if valid_metadata else None
        if (not choices or metadata.get("resolved") or self.clock() >= entry.expires_at
                or card.get("uid") != entry.message_uid
                or hash_choices(choices) != entry.choices_hash
                or (self.scope_current is None and entry.job_id is not None)
                or (self.scope_current is not None and not self.scope_current(entry))):
            return ReplyOutcome("already_resolved", channel)

        parsed = _parse_lines(_message_lines(message), choices)
        if isinstance(parsed, FreeText):
            if parsed.text:
                self._post(entry, card, message, parsed.text, mention=True)
                return ReplyOutcome("posted_reply", channel)
            return None
        note = parsed.note if isinstance(parsed, ChoiceWithNote) else ""
        reply_uid = f"decision-email-reply-{message.message_id}"
        if not self.resolve_choice(entry.msg_id, parsed.choice, reply_note=note, reply_uid=reply_uid):
            if self._closed_by_job(entry, self.messages.get_by_id(entry.msg_id)):
                return None
            return ReplyOutcome("already_resolved", channel)
        outcome = "resolved_with_note" if note else "resolved"
        return ReplyOutcome(outcome, channel, parsed.choice, parsed.index + 1)
