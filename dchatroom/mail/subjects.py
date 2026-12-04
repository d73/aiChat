"""Build request subjects and compare Gmail conversation evidence."""

import re
import unicodedata

SUBJECT_LIMIT = 100
SUMMARY_LIMIT = 60
_MARKDOWN_LINK = re.compile(r"!?\[([^\]]*)\](?:\([^)]*\)|\[[^\]]*\])")
_LINK_TARGET = re.compile(r"(?:https?://|/uploads/)\S+", re.IGNORECASE)
_LEADING_MARKUP = re.compile(r"^\s*(?:(?:#{1,6}|[>*+-]|\d+[.)])\s+)+")
_INLINE_MARKUP = re.compile(r"(?<!\w)(\*{1,3}|_{1,3}|~{2}|`+)(?=\S)(.+?)(?<=\S)\1(?!\w)")
_REPLY = re.compile(r"^(?i:re):[ \t]*")


def _plain(value):
    return " ".join("".join(
        " " if char.isspace() or unicodedata.category(char).startswith("C") else char
        for char in value
    ).split())


def _clip(value, limit):
    if len(value) <= limit or value[limit].isspace():
        return value[:limit].rstrip()
    clipped = value[:limit].rstrip()
    before_word, _, _ = clipped.rpartition(" ")
    return before_word if len(before_word) >= limit // 2 else clipped


def request_subject(channel, question, username, job_id=None):
    mention = re.compile(rf"(?<![\w@])@{re.escape(username)}(?![\w-])", re.IGNORECASE)
    summary = ""
    for line in question.splitlines():
        line = _MARKDOWN_LINK.sub(r"\1", _plain(line))
        line = _LINK_TARGET.sub("", line)
        line = _LEADING_MARKUP.sub("", mention.sub("", line))
        line = " ".join(_INLINE_MARKUP.sub(r"\2", line).split()).strip(" :–—-")
        if any(char.isalnum() for char in line):
            summary = line
            break
    prefix = f"#{_clip(_plain(channel), 35) or 'general'}"
    if job_id is not None:
        prefix += f" job {job_id}"
    return f"{prefix} - {_clip(summary or 'Decision', min(SUMMARY_LIMIT, SUBJECT_LIMIT - len(prefix) - 3))}"


def legacy_prefix(ref):
    return f"[Decision Needed | {ref}] "


def legacy_request_subject(ref, question):
    title = question.strip().splitlines()[0][:60].rstrip() if question.strip() else "dChatroom decision"
    return legacy_prefix(ref) + _plain(title)


def native_subject_matches(subject, expected):
    return subject == expected or _REPLY.sub("", subject, count=1) == expected


def reply_subject(subject):
    return subject if _REPLY.match(subject) else f"Re: {subject}"


def confirmation_subject(subject):
    return reply_subject(" ".join((subject or "").splitlines()).strip())


def safe_received_subject(subject):
    if (not isinstance(subject, str) or len(subject.splitlines()) != 1
            or any(unicodedata.category(char).startswith("C") for char in subject)):
        return None
    return subject if subject and subject == subject.strip() else None
