"""Verify the stored uploads of a decision before exposing them to a sender."""

from dataclasses import dataclass
from hashlib import sha256
import os
from pathlib import Path
import re
import stat

from dchatroom.common.attachment_storage import COPY_CHUNK_BYTES, UPLOAD_URL_PREFIX, upload_references

MAX_ATTACHMENTS = 4
MAX_BYTES = 10 * 1024 * 1024
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_PNG_UPLOAD = re.compile(r"[0-9a-f]{32}\.png", re.IGNORECASE)
_OPAQUE_NAME = re.compile(r"[0-9a-f]{32}", re.IGNORECASE)
_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)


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


def _read_png(path, root, remaining):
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
        while chunk := stream.read(min(COPY_CHUNK_BYTES, remaining - size + 1)):
            size += len(chunk)
            if size > remaining:
                raise AttachmentHold("oversized")
            digest.update(chunk)
        after = os.fstat(stream.fileno())
        if (size != opened.st_size or size != after.st_size or after.st_mtime_ns != opened.st_mtime_ns
                or _identity(_file_info(path, root)) != _identity(opened)):
            raise AttachmentHold("unavailable")
    return size, digest.hexdigest()


def verify_card_pngs(card: dict, uploads: Path) -> tuple[VerifiedPng, ...]:
    """Resolve only the exact card's server-owned PNG upload references."""
    records = card.get("attachments")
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
