"""Render the plain-text and HTML alternatives for decision mail."""

from dataclasses import dataclass
from functools import lru_cache
from html import escape
import logging
import os
from pathlib import Path
import re
import stat
from urllib.parse import urlsplit

from dchatroom.mail.subjects import request_subject
from dchatroom.mail.template_markup import TemplateMarkupError, check_template_markup


_PROMPT = (
    "Tap Gmail’s Reply button and type the choice number (e.g. 1). "
    "Add a note below it if needed, or write your own answer."
)

_DECISION_TEMPLATE = Path(__file__).with_name("decision_email.html")
DECISION_TEMPLATE_FILENAME = _DECISION_TEMPLATE.name
_MAX_OVERRIDE_BYTES = 256 * 1024
REQUIRED_DECISION_HTML_FIELDS = ("question", "choices", "reference")
OPTIONAL_DECISION_HTML_FIELDS = ("room_context", "details", "attachments", "reply_prompt")
_REQUIRED_HTML_FIELDS = frozenset(REQUIRED_DECISION_HTML_FIELDS)
_ALLOWED_HTML_FIELDS = _REQUIRED_HTML_FIELDS.union(OPTIONAL_DECISION_HTML_FIELDS)
_HTML_FIELD = re.compile(r"\{\{\s*([a-z_]+)\s*\}\}")
_STYLE_ELEMENT = re.compile(r"<style\b[^>]*>.*?</style\s*>", re.IGNORECASE | re.DOTALL)
_DOCUMENT_MARKUP = re.compile(r"<!--.*?-->|<!doctype\s+html\b[^>]*>|<html(?:\s[^>]*|)>", re.IGNORECASE | re.DOTALL)
log = logging.getLogger(__name__)


def validate_decision_html(source: str) -> str:
    """Check the public placeholders before saving or rendering an HTML override."""
    if not isinstance(source, str):
        raise ValueError("Decision email HTML must be text")
    for match in _HTML_FIELD.finditer(source):
        if match[1] not in _ALLOWED_HTML_FIELDS:
            raise TemplateMarkupError(
                "Decision email HTML accepts only documented placeholders.",
                source.count("\n", 0, match.start()) + 1,
            )
    # Nested CSS rules can end with adjacent braces that aren't placeholders.
    remaining = _HTML_FIELD.sub("", _STYLE_ELEMENT.sub("", source))
    if "{{" in remaining or "}}" in remaining:
        raise ValueError("Decision email HTML accepts only documented placeholders.")
    fields = {field for segment in check_template_markup(source) for field in _HTML_FIELD.findall(segment)}
    missing = [field for field in REQUIRED_DECISION_HTML_FIELDS if field not in fields]
    if missing:
        placeholders = ", ".join("{{" + field + "}}" for field in missing)
        raise ValueError(f"Required placeholders missing from the email body: {placeholders}.")
    return source


@dataclass(frozen=True)
class DecisionTemplateCheck:
    state: str
    source: str | None = None
    saved_at: float | None = None
    message: str | None = None
    line: int | None = None


@lru_cache(maxsize=32)
def _warn_invalid_template(path, version):
    log.warning("Decision email HTML override is invalid or unreadable. Using the packaged template.")


def _is_plain_file(info):
    return (
        stat.S_ISREG(info.st_mode)
        and info.st_nlink == 1
        and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _file_version(info):
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size


def _open_override(name, flags):
    return os.open(name, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))


def check_decision_template(template_path: Path) -> DecisionTemplateCheck:
    """Read the local override once and apply the same checks for startup, Verify, and mail."""
    original = None
    saved_at = None
    line = None
    try:
        try:
            original = template_path.lstat()
        except FileNotFoundError:
            return DecisionTemplateCheck("default")
        if not _is_plain_file(original):
            raise OSError("Expected a regular local file")
        saved_at = original.st_mtime
        with open(template_path, "rb", opener=_open_override) as stream:
            current = os.fstat(stream.fileno())
            if not _is_plain_file(current) or _file_version(current) != _file_version(original):
                raise OSError("Template changed before opening")
            data = stream.read(_MAX_OVERRIDE_BYTES + 1)
            if _file_version(os.fstat(stream.fileno())) != _file_version(original):
                raise OSError("Template changed while reading")
        if len(data) > _MAX_OVERRIDE_BYTES:
            raise ValueError("Decision email HTML exceeds 256 KiB.")
        source = validate_decision_html(data.decode("utf-8-sig"))
        return DecisionTemplateCheck("custom", source=source, saved_at=saved_at)
    except OSError:
        message = "Decision email HTML could not be read as a regular local file."
    except UnicodeDecodeError:
        message = "Decision email HTML must be saved as UTF-8."
    except TemplateMarkupError as error:
        message, line = str(error), error.line
    except ValueError as error:
        message = str(error)
    _warn_invalid_template(template_path, _file_version(original) if original else None)
    return DecisionTemplateCheck("invalid", saved_at=saved_at, message=message, line=line)


def _decision_html_template(template_path: Path | None) -> str:
    if template_path is not None:
        result = check_decision_template(template_path)
        if result.source is not None:
            return result.source
    return validate_decision_html(_DECISION_TEMPLATE.read_text(encoding="utf-8"))


def _subject_line(value: str) -> str:
    return " ".join(value.splitlines()).strip()


def _reply_subject(subject: str) -> str:
    if subject.lower().startswith("re:"):
        return subject
    return f"Re: {subject}"


def _email_html(content: str) -> str:
    """Wrap a legacy fragment or confirmation with the packaged email styles."""
    head = _DECISION_TEMPLATE.read_text(encoding="utf-8").partition("</head>")[0]
    return f'{head}</head><body><div class="dc-shell"><div class="dc-card">{content}</div></div></body></html>'


def _context(ctx: dict) -> str:
    room = _subject_line(ctx.get("room_title") or "") or "dChatroom"
    heading = f'{room} · #{_subject_line(ctx.get("channel") or "general")}'
    job_id = str(ctx.get("job_id", ""))
    if job_id.isascii() and job_id.isdecimal():
        heading += f" job {job_id}"
        title = _subject_line(ctx.get("job_title") or "")
        if title:
            heading += f" - {title}"
    return heading


def _context_card(heading: str, *, link: str = "", recap: str = "") -> str:
    link_row = f'<div class="dc-context-link-row">{link}</div>' if link else ""
    return (
        '<div class="dc-context">'
        f'<div class="dc-context-title">{escape(heading)}</div>'
        f'{link_row}{recap}</div>'
    )


def _desktop_link(ctx: dict) -> str:
    url = ctx.get("job_url") or ctx.get("url") or ""
    try:
        parsed_url = urlsplit(url)
        if parsed_url.scheme in {"http", "https"} and parsed_url.hostname:
            return f'<a href="{escape(url)}" class="dc-context-link">Open on desktop</a>'
    except ValueError:
        pass  # A malformed optional link must not prevent the message from rendering.
    return ""


def _footer(*lines: str) -> str:
    body = "\n".join(f"<div>{escape(line)}</div>" for line in lines)
    return f'<div class="dc-footer">{body}</div>'


def render_decision_email(ctx: dict, *, template_path: Path | None = None,
                          template_source: str | None = None) -> tuple[str, str, str]:
    """Render subject, plain text and HTML for a decision request.

    Supply question, ordered choices and the coordinator's reply token. Add
    channel, username, room_title, job_id, job_title and job_url as available.
    Pass a previously frozen subject when retrying. attachment_names must come
    from verified uploads and lists the names delivered as MIME attachments.
    Pass template_source with fixed sample context to preview a proposed edit
    without reading or writing the operator's template file.

    Example context for an agent preparing a decision card::

        {"channel": "dashboard", "username": "Derek", "job_id": 83,
         "question": "@Derek Review `Preview.png` and choose the layout.",
         "choices": ["Use the stacked layout", "Keep the current layout"],
         "token": "D123-ABC123", "attachment_names": ["Preview.png"]}
    """
    subject = ctx.get("subject")
    if subject is None:
        subject = request_subject(ctx.get("channel", "general"), ctx["question"],
                                  ctx.get("username", "user"), ctx.get("job_id"))
    context = _context(ctx)
    question = ctx["question"]
    question_line, _, body_details = question.strip().partition("\n")
    extra_details = (ctx.get("details") or "").strip()
    details = "\n\n".join(part for part in (body_details.strip(), extra_details) if part)
    context_html = "".join(
        f'<p class="dc-details">{escape(paragraph)}</p>'
        for paragraph in re.split(r"\n[ \t]*\n", details) if paragraph.strip()
    )
    reference = f'Ref: {ctx["token"]}'
    names = ", ".join(_subject_line(name) for name in (ctx.get("attachment_names") or ()))
    attached = f"Attached: {names}" if names else ""
    attached_html = f'<div class="dc-attachments">{escape(attached)}</div>' if attached else ""

    text_choices = []
    html_choices = []
    for index, choice in enumerate(ctx["choices"], start=1):
        text_choices.append(f"{index}. {choice}")
        html_choices.append(
            '<li class="dc-choice"><table role="presentation" class="dc-choice-table"><tr>'
            f'<td class="dc-choice-index"><span class="dc-choice-num">{index}</span></td>'
            f'<td class="dc-choice-text">{escape(choice)}</td></tr></table></li>'
        )

    text_blocks = [context, f"Decision: {question}"]
    if extra_details:
        text_blocks.append(extra_details)
    if attached:
        text_blocks.append(attached)
    text_blocks.extend(("\n".join(text_choices), _PROMPT, reference))
    text = "\n\n".join(text_blocks)
    parts = {
        "room_context": _context_card(context, link=_desktop_link(ctx)),
        "question": escape(question_line),
        "details": context_html,
        "attachments": attached_html,
        "choices": "".join(html_choices),
        "reply_prompt": escape(_PROMPT),
        "reference": _footer(reference, "dChatroom Decision Mail"),
    }
    if template_source is not None and template_path is not None:
        raise ValueError("Supply a decision email template path or source")
    template = (_decision_html_template(template_path) if template_source is None
                else validate_decision_html(template_source))
    html = _HTML_FIELD.sub(lambda match: parts[match[1]], template)
    if not any(not match[0].startswith("<!--") for match in _DOCUMENT_MARKUP.finditer(template)):
        html = _email_html(html)
    return subject, text, html


def render_confirmation(ctx: dict) -> tuple[str, str, str]:
    """Render the result of processing a reply in the same email thread."""
    subject = _reply_subject(ctx["subject"])
    outcome = ctx["outcome"]
    if outcome in ("applied", "applied_with_note"):
        text = f'Applied: Option {ctx["choice_index"]} ("{ctx["choice_text"]}")'
        if outcome == "applied_with_note":
            text += " + posted your note"
        text += f' in #{ctx["channel"]}'
    elif outcome == "free_text":
        text = f'Posted your reply to #{ctx["channel"]} (decision left open for follow-up)'
    elif outcome in ("already_resolved", "expired"):
        text = "Already resolved in dChatroom — no changes made."
    else:
        raise ValueError(f"Unknown decision reply outcome: {outcome}")
    outcome_text = text
    context = _context(ctx)
    question = ctx.get("question")
    recap = (
        f'<div class="dc-recap"><strong>Decision:</strong> {escape(question)}</div>'
        if question is not None else ""
    )
    text = f"{outcome_text}\n\n{context}"
    if question is not None:
        text += f"\n\nDecision: {question}"
    markers = ctx.get("markers", ())
    if markers:
        text += "\n\n" + "\n".join(markers)
    html = _email_html(
        f'<div class="dc-confirmation">{escape(outcome_text)}</div>'
        + _context_card(context, link=_desktop_link(ctx), recap=recap)
        + (_footer(*markers) if markers else "")
    )
    return subject, text, html
