"""Render the plain-text and HTML alternatives for decision mail."""

from html import escape
from urllib.parse import quote, urlsplit


_PROMPT = "Reply with a choice number, add a note if needed, or write your own answer."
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
        'font:16px/1.5 Arial,sans-serif">'
        '<div style="max-width:560px;margin:0 auto;padding:20px">'
        '<div style="padding:20px;background:#fff;border:1px solid #d6deea;border-radius:12px">'
        f'{content}</div></div></body></html>'
    )


def render_decision_email(ctx: dict) -> tuple[str, str, str]:
    """Render a request with numbered reply links and its public reply reference."""
    title = _subject_line(ctx["subject"])
    ref = _subject_line(ctx["ref"])
    subject = title if title.startswith(_SUBJECT_PREFIX) else f"{_SUBJECT_PREFIX} {ref}] {title}"
    context = f'#{ctx["channel"]}'
    job_id = str(ctx.get("job_id", ""))
    if job_id.isascii() and job_id.isdecimal():
        context += f" · Job #{job_id}"
    question = ctx["question"]
    reference = f'Ref: {ctx["token"]}'
    recipient = quote(ctx["reply_to"], safe="@")
    reply_subject = quote(_reply_subject(subject), safe="")
    desktop_url = ctx.get("job_url") or ctx.get("url") or ""
    desktop_link = ""
    try:
        parsed_url = urlsplit(desktop_url)
        if parsed_url.scheme in {"http", "https"} and parsed_url.hostname:
            desktop_link = (
                f' <a href="{escape(desktop_url)}" style="color:#17437d">Open on desktop</a>'
            )
    except ValueError:
        pass  # A malformed optional link must not prevent the message from rendering.

    text_choices = []
    html_choices = []
    for index, choice in enumerate(ctx["choices"], start=1):
        label = f"{index}. {choice}"
        text_choices.append(label)
        body = quote(f"{index}\n\n{reference}", safe="")
        href = escape(f"mailto:{recipient}?subject={reply_subject}&body={body}")
        html_choices.append(
            f'<a href="{href}" style="display:block;margin:8px 0;padding:12px;'
            'border:1px solid #b8cced;border-radius:8px;background:#eff6ff;'
            'color:#17437d;text-decoration:underline">'
            f'{escape(label)}</a>'
        )

    text = "\n\n".join((context, question, "\n".join(text_choices), _PROMPT, reference))
    html = _email_html(
        f'<div style="color:#475569;font-size:14px">{escape(context)}{desktop_link}</div>'
        f'<p style="font-size:18px;font-weight:bold;white-space:pre-wrap">{escape(question)}</p>'
        f'{"".join(html_choices)}'
        f'<p style="padding:12px;background:#f1f5f9;border-radius:8px">{_PROMPT}</p>'
        '<div style="border-top:1px solid #d6deea;padding-top:12px;color:#475569;font-size:13px">'
        f'<div>{escape(reference)}</div>\n<div>dChatroom Decision Mail</div></div>'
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
    return subject, text, _email_html(f'<p style="margin:0">{escape(text)}</p>')
