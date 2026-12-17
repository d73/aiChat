"""Verify the stored uploads of a decision before exposing them to a sender."""

from dataclasses import dataclass
from hashlib import sha256
from ipaddress import ip_address
import os
from pathlib import Path
import re
import stat
from urllib.parse import unquote, urlsplit

from aichat.common.attachment_storage import COPY_CHUNK_BYTES, UPLOAD_URL_PREFIX, upload_references
from aichat.common.email_client import MailAttachment

MAX_ATTACHMENTS = 4
MAX_BYTES = 10 * 1024 * 1024
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_PNG_UPLOAD = re.compile(r"[0-9a-f]{32}\.png", re.IGNORECASE)
_OPAQUE_NAME = re.compile(r"[0-9a-f]{32}", re.IGNORECASE)
_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
_PNG_NAME = re.compile(r"(?i)(?<![\w])([\w.-]+\.png)(?![\w])")
_QUOTED_PNG = re.compile(r"(?i)([`\"'])([^\r\n`\"']+\.png)\1")
_PNG_REFERENCE = re.compile(r"(?i)\b(?:the|this|that|a|an|attached)\s+PNGs?\b|\bPNGs?\s+attachments?\b")
_LINK = re.compile(r"https?://[^\s<>\"'`()[\]]+|(?<![\w:/\\])/uploads/[^\s<>\"'`()[\]]+", re.IGNORECASE)
_MARKDOWN_PNG_LINK = re.compile(r"!?\[[^\]\r\n]+\]\(((?:https?://|/uploads/)[^\s)]+\.png(?:[?#][^\s)]*)?)\)", re.IGNORECASE)


class AttachmentHold(ValueError):
    """A bounded reason suitable for the public delivery projection."""


@dataclass(frozen=True)
class VerifiedPng:
    path: str
    filename: str
    mime_type: str
    size: int
    sha256: str


def _display_name(value, msg_id, index, used):
    name = value.replace("\\", "/").rsplit("/", 1)[-1] if isinstance(value, str) else ""
    stem = name.rsplit(".", 1)[0] if "." in name else name
    stem = re.sub(r"[^a-zA-Z0-9._-]", "_", stem).strip("._-")[:76].rstrip("._-")
    filename = f"{stem}.png"
    reserved = re.fullmatch(rf"D{msg_id}-attachment-[0-9]+", stem, re.IGNORECASE)
    if not stem or reserved or _OPAQUE_NAME.fullmatch(stem) or filename.casefold() in used:
        filename = f"D{msg_id}-attachment-{index}.png"
    return filename


def _identity(info):
    return info.st_dev, info.st_ino


def _file_info(path, root):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or getattr(info, "st_file_attributes", 0) & _REPARSE_POINT
            or path.resolve(strict=True).parent != root):
        raise AttachmentHold("invalid")
    return info


def _read_png(path, root, remaining, *, capture=None):
    before = _file_info(path, root)
    if before.st_size > remaining:
        raise AttachmentHold("oversized")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        opened = os.fstat(stream.fileno())
        if _identity(opened) != _identity(before):
            raise AttachmentHold("unavailable")
        if opened.st_size > remaining:
            raise AttachmentHold("oversized")
        signature = stream.read(len(PNG_SIGNATURE))
        if signature != PNG_SIGNATURE:
            raise AttachmentHold("invalid")
        size = len(signature)
        digest = sha256(signature)
        if capture is not None:
            capture.append(signature)
        while chunk := stream.read(min(COPY_CHUNK_BYTES, remaining - size + 1)):
            size += len(chunk)
            if size > remaining:
                raise AttachmentHold("oversized")
            digest.update(chunk)
            if capture is not None:
                capture.append(chunk)
        after = os.fstat(stream.fileno())
        if (size != opened.st_size or size != after.st_size or after.st_mtime_ns != opened.st_mtime_ns
                or _identity(_file_info(path, root)) != _identity(opened)):
            raise AttachmentHold("unavailable")
    return size, digest.hexdigest()


def verify_card_pngs(card: dict, uploads: Path) -> tuple[VerifiedPng, ...]:
    """Resolve only the exact card's server-owned PNG upload references."""
    records: list[dict] | None = card.get("attachments")
    if records is None or records == []:
        return ()
    if not isinstance(records, list):
        raise AttachmentHold("invalid")
    if len(records) > MAX_ATTACHMENTS:
        raise AttachmentHold("oversized")
    try:
        references = list(upload_references([card], strict=True))
    except ValueError:
        raise AttachmentHold("invalid") from None
    if (len(references) != len(records) or not all(map(_PNG_UPLOAD.fullmatch, references))
            or len({name.casefold() for name in references}) != len(references)):
        raise AttachmentHold("invalid")
    verified = []
    names = set()
    remaining = MAX_BYTES
    try:
        root = uploads.resolve(strict=True)
        for index, (record, reference) in enumerate(zip(records, references), 1):
            path = root / reference
            if (record.get("url") != UPLOAD_URL_PREFIX + reference or record.get("kind", "image") != "image"
                    or record.get("media_type", "image/png") != "image/png"):
                raise AttachmentHold("invalid")
            if "file_path" in record and (
                not isinstance(record["file_path"], str) or Path(record["file_path"]) != path
            ):
                raise AttachmentHold("invalid")
            size, digest = _read_png(path, root, remaining)
            if "size" in record and (type(record["size"]) is not int or record["size"] != size):
                raise AttachmentHold("invalid")
            if "sha256" in record and record["sha256"] != digest:
                raise AttachmentHold("invalid")
            filename = _display_name(record.get("name"), card["id"], index, names)
            names.add(filename.casefold())
            verified.append(VerifiedPng(str(path), filename, "image/png", size, digest))
            remaining -= size
    except (OSError, RuntimeError):
        raise AttachmentHold("unavailable") from None
    return tuple(verified)


def _host_key(host):
    if host == "localhost":
        return "loopback"
    try:
        if ip_address(host).is_loopback:
            return "loopback"
    except ValueError:
        pass
    return host


def _room_url(parts, origin):
    if not parts.netloc:
        return not parts.scheme
    if not origin or parts.username is not None or parts.password is not None:
        return False
    try:
        base = urlsplit(origin)
        default_port = 443 if parts.scheme == "https" else 80
        return (parts.scheme == base.scheme and _host_key(parts.hostname) == _host_key(base.hostname)
                and (parts.port or default_port) == (base.port or default_port))
    except ValueError:
        return False


def resolve_decision_pngs(card, text, uploads, *, room_origin=None):
    """Resolve only stored attachments and explicit links into the room's upload namespace."""
    text = _MARKDOWN_PNG_LINK.sub(r"\1", text)
    records: list[dict] | None = card.get("attachments")
    if records is not None and (not isinstance(records, list) or not all(isinstance(record, dict) for record in records)):
        raise AttachmentHold("invalid")
    records = list(records) if records is not None else []
    seen_urls = {record["url"].casefold() for record in records if isinstance(record.get("url"), str)}
    for match in _LINK.finditer(text):
        try:
            parts = urlsplit(match[0].rstrip(".,;:"))
        except ValueError:
            continue
        path = unquote(parts.path)
        if not path.startswith(UPLOAD_URL_PREFIX) or not path.casefold().endswith(".png") or not _room_url(parts, room_origin):
            continue
        reference = path.removeprefix(UPLOAD_URL_PREFIX)
        if _PNG_UPLOAD.fullmatch(reference) is None:
            raise AttachmentHold("invalid")
        if path.casefold() not in seen_urls:
            records.append({"url": path})
            seen_urls.add(path.casefold())
    combined = {**card, "attachments": records}
    verified = verify_card_pngs(combined, uploads)
    require_png_references(text, combined, verified)
    return verified


def require_png_references(text, card, verified):
    """Match body references to verified card uploads without reading any body path."""
    known = set()
    for record, attachment in zip(card.get("attachments") or (), verified):
        for name in (record.get("name"), Path(attachment.path).name, attachment.filename):
            if isinstance(name, str) and name.casefold().endswith(".png"):
                known.add(name.replace("\\", "/").rsplit("/", 1)[-1].casefold())
    remaining = unquote(_LINK.sub(" ", text)).casefold()
    for match in _QUOTED_PNG.finditer(remaining):
        leaf = match[2].replace("\\", "/").rsplit("/", 1)[-1]
        if leaf not in known:
            raise AttachmentHold("unavailable")
    remaining = _QUOTED_PNG.sub(" ", remaining)
    for name in sorted(known, key=len, reverse=True):
        remaining = re.sub(rf"(?<![\w.-]){re.escape(name)}(?![\w])", " ", remaining)
    if _PNG_NAME.search(remaining) or (not verified and _PNG_REFERENCE.search(remaining)):
        raise AttachmentHold("unavailable")


def read_verified_pngs(verified, uploads):
    """Materialize exactly the already verified files for a regular MIME attachment."""
    if not verified:
        return ()
    attachments = []
    try:
        root = uploads.resolve(strict=True)
        for item in verified:
            chunks = []
            size, digest = _read_png(Path(item.path), root, item.size, capture=chunks)
            if (size, digest) != (item.size, item.sha256):
                raise AttachmentHold("unavailable")
            attachments.append(MailAttachment(item.filename, b"".join(chunks), item.mime_type))
    except (OSError, RuntimeError):
        raise AttachmentHold("unavailable") from None
    return tuple(attachments)
