"""Render the plain-text and HTML alternatives for decision mail."""

from html import escape
from urllib.parse import urlsplit


_PROMPT = (
    "Tap Gmail’s Reply button and type the choice number (e.g. 1). "
    "Add a note below it if needed, or write your own answer."
)
_SUBJECT_PREFIX = "[Decision Needed |"


def _subject_line(value: str) -> str:
    return " ".join(value.splitlines()).strip()


def _reply_subject(subject: str) -> str:
    if subject.lower().startswith("re:"):
        return subject
    return f"Re: {subject}"


def _email_html(content: str) -> str:
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '</head><body style="margin:0;background:#eef2f6;color:#182230;'
        'font:16px/1.5 Arial,sans-serif;overflow-wrap:anywhere">'
        '<div style="max-width:560px;margin:0 auto;padding:20px">'
        '<div style="padding:20px;background:#fff;border:1px solid #d6deea;border-radius:12px">'
        f'{content}</div></div></body></html>'
    )


def _context(ctx: dict) -> tuple[str, str]:
    room = _subject_line(ctx.get("room_title") or "") or "dChatroom"
    heading = f'{room} · #{_subject_line(ctx.get("channel") or "general")}'
    job_id = str(ctx.get("job_id", ""))
    if job_id.isascii() and job_id.isdecimal():
        return f"{heading} · Job #{job_id}", _subject_line(ctx.get("job_title") or "")
    return heading, ""


def _context_card(heading: str, title: str, *, link: str = "", recap: str = "") -> str:
    heading_html = escape(heading)
    if link:
        heading_html = f'<span style="margin-right:8px">{heading_html}</span>{link}'
    if title:
        title = f'<div style="margin-top:4px;font-weight:bold">{escape(title)}</div>'
    return (
        '<div style="margin:0 0 16px;padding:14px;background:#f6f8fa;'
        'border:1px solid #dce4ee;border-radius:8px">'
        f'<div style="font-size:14px;font-weight:bold;color:#4c3ddf">{heading_html}</div>'
        f'{title}{recap}</div>'
    )


def _desktop_link(ctx: dict) -> str:
    url = ctx.get("job_url") or ctx.get("url") or ""
    try:
        parsed_url = urlsplit(url)
        if parsed_url.scheme in {"http", "https"} and parsed_url.hostname:
            return (
                f'<a href="{escape(url)}" style="display:inline-block;'
                'color:#17437d">Open on desktop</a>'
            )
    except ValueError:
        pass  # A malformed optional link must not prevent the message from rendering.
    return ""


def _footer(*lines: str) -> str:
    body = "\n".join(f"<div>{escape(line)}</div>" for line in lines)
    return (
        '<div style="margin-top:16px;border-top:1px solid #d6deea;padding-top:12px;'
        f'color:#475569;font-size:13px">{body}</div>'
    )


def render_decision_email(ctx: dict) -> tuple[str, str, str]:
    """Render a request with numbered choices and its public reply reference."""
    title = _subject_line(ctx["subject"])
    ref = _subject_line(ctx["ref"])
    subject = title if title.startswith(_SUBJECT_PREFIX) else f"{_SUBJECT_PREFIX} {ref}] {title}"
    heading, job_title = _context(ctx)
    question = ctx["question"]
    reference = f'Ref: {ctx["token"]}'
    names = ", ".join(_subject_line(name) for name in (ctx.get("attachment_names") or ()))
    attached = f"Attached: {names}" if names else ""
    attached_html = (
        '<div style="margin:0 0 8px;padding:8px 12px;background:#eff6ff;color:#17437d;'
        'border:1px solid #93c5fd;border-left:4px solid #2563eb;border-radius:8px;'
        f'font-weight:bold">{escape(attached)}</div>'
        if attached else ""
    )

    text_choices = []
    html_choices = []
    for index, choice in enumerate(ctx["choices"], start=1):
        text_choices.append(f"{index}. {choice}")
        html_choices.append(
            '<li style="margin:8px 0;padding:10px 12px;background:#f8fafc;'
            'border:1px solid #d6deea;border-left:4px solid #2563eb;border-radius:8px">'
            '<table role="presentation" style="width:100%;table-layout:fixed;border-collapse:collapse">'
            '<tr><td style="width:36px;padding:0;vertical-align:top">'
            '<span style="display:inline-block;min-width:26px;padding:2px 0;text-align:center;'
            'background:#dbeafe;color:#17437d;border-radius:4px;font-size:14px;font-weight:bold">'
            f'{index}</span></td>'
            '<td style="padding:2px 0 0;vertical-align:top;word-wrap:break-word;overflow-wrap:anywhere">'
            f'{escape(choice)}</td></tr></table></li>'
        )

    context = "\n".join(filter(None, (heading, job_title)))
    text_blocks = [context, f"Decision: {question}"]
    if attached:
        text_blocks.append(attached)
    text_blocks.extend(("\n".join(text_choices), _PROMPT, reference))
    text = "\n\n".join(text_blocks)
    html = _email_html(
        _context_card(heading, job_title, link=_desktop_link(ctx))
        + '<div style="font-size:13px;font-weight:bold;color:#475569">Decision</div>'
        f'<p style="margin:4px 0 16px;font-size:18px;font-weight:bold;white-space:pre-wrap">{escape(question)}</p>'
        f'{attached_html}'
        '<table role="presentation" style="width:100%;border-collapse:collapse;font-size:13px;color:#475569">'
        '<tr><td style="padding:0 8px 0 0;font-weight:bold">CHOICES</td>'
        '<td style="padding:0;text-align:right">Reference list (reply with number)</td></tr></table>'
        f'<ol role="list" style="margin:0;padding:0;list-style:none">{"".join(html_choices)}</ol>'
        '<div style="margin-top:12px;padding:12px;background:#eff6ff;color:#17437d;'
        'border:1px solid #bfdbfe;border-radius:8px">'
        f'<strong>How to reply</strong><div>{_PROMPT}</div></div>'
        + _footer(reference, "dChatroom Decision Mail")
    )
    return subject, text, html


def render_confirmation(ctx: dict) -> tuple[str, str, str]:
    """Render the result of processing a reply in the same email thread."""
    subject = _reply_subject(_subject_line(ctx["subject"]))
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
    heading, job_title = _context(ctx)
    question = ctx.get("question")
    recap = (
        '<div style="margin-top:10px;border-top:1px solid #dce4ee;'
        f'padding-top:10px;white-space:pre-wrap"><strong>Decision:</strong> {escape(question)}</div>'
        if question is not None else ""
    )
    context = "\n".join(filter(None, (heading, job_title)))
    text = f"{outcome_text}\n\n{context}"
    if question is not None:
        text += f"\n\nDecision: {question}"
    markers = ctx.get("markers", ())
    if markers:
        text += "\n\n" + "\n".join(markers)
    html = _email_html(
        '<div style="margin:0 0 16px;padding:14px;background:#edfbf2;color:#155d38;'
        f'border:1px solid #86e7a4;border-radius:8px;font-weight:bold">{escape(outcome_text)}</div>'
        + _context_card(heading, job_title, recap=recap)
        + (_footer(*markers) if markers else "")
    )
    return subject, text, html
