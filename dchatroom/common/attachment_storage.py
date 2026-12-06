"""Upload storage and attachment references shared by chat and Jobs."""

from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from dchatroom.common.upload_layout import resolve_upload_root

IMAGE_UPLOAD_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg"}
DEFAULT_IMAGE_LIMIT_MB = 10
COPY_CHUNK_BYTES = 64 * 1024
UPLOAD_URL_PREFIX = "/uploads/"


def upload_references(messages, *, strict=False):
    """Yield upload-relative URL paths from stored message attachments."""
    for message in messages:
        attachments = message.get("attachments")
        if attachments is None:
            continue
        if not isinstance(attachments, (list, tuple)):
            if strict:
                raise ValueError("Malformed attachment list")
            continue
        for attachment in attachments:
            url = attachment.get("url") if isinstance(attachment, dict) else None
            if isinstance(url, str) and url.startswith(UPLOAD_URL_PREFIX):
                yield url[len(UPLOAD_URL_PREFIX):]
            elif strict and not isinstance(url, str):
                raise ValueError("Malformed attachment URL")


def image_upload_limit(config: dict) -> tuple[float, int]:
    max_mb = config.get("images", {}).get("max_size_mb", DEFAULT_IMAGE_LIMIT_MB)
    return max_mb, int(max_mb * 1024 * 1024)


@dataclass(frozen=True)
class _PreparedImage:
    source: Path
    max_bytes: int
    size_error: str

    def check_size(self, size: int) -> None:
        if size > self.max_bytes:
            raise ValueError(self.size_error)


def _prepare_image(image_path: str, config: dict) -> _PreparedImage:
    source = Path(image_path)
    if not source.is_file():
        raise ValueError(f"Image not found: {image_path}")
    if source.suffix.lower() not in IMAGE_UPLOAD_EXTS:
        raise ValueError(f"Unsupported image type: {source.suffix}")

    max_mb, max_bytes = image_upload_limit(config)
    image = _PreparedImage(source, max_bytes, f"file too large (max {max_mb} MB)")
    image.check_size(source.stat().st_size)
    return image


def _write_image(image: _PreparedImage, destination: Path) -> None:
    created = False
    try:
        with image.source.open("rb") as incoming, destination.open("xb") as outgoing:
            created = True
            size = 0
            while chunk := incoming.read(min(COPY_CHUNK_BYTES, image.max_bytes - size + 1)):
                size += len(chunk)
                image.check_size(size)
                outgoing.write(chunk)
    except BaseException:
        if created:
            destination.unlink(missing_ok=True)
        raise


def copy_image_attachment(image_path: str, config: dict) -> tuple[dict, Path]:
    """Validate a local image, store a bounded copy, and return its reference."""
    image = _prepare_image(image_path, config)
    upload_dir = resolve_upload_root(config)
    upload_dir.mkdir(parents=True, exist_ok=True)
    destination = upload_dir / f"{uuid4().hex}{image.source.suffix}"
    _write_image(image, destination)
    return {"name": image.source.name, "url": f"{UPLOAD_URL_PREFIX}{destination.name}"}, destination
