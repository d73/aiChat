"""Resolve the attachment root consistently for HTTP and MCP."""

import os
import stat
from pathlib import Path

from dchatroom.paths import INSTALL_ROOT


class UploadLayoutError(ValueError):
    """The default upload layout is ambiguous or unavailable."""


def instance_data_root(config: dict, root: Path) -> Path:
    configured = config.get("server", {}).get("data_dir")
    return Path(configured).resolve() if configured is not None else root / "data"


def readable_upload_directory(path: Path) -> bool:
    """Distinguish a missing directory from an unreadable or redirected one."""
    try:
        entry = path.lstat()
    except FileNotFoundError:
        return False
    if (not stat.S_ISDIR(entry.st_mode)
            or getattr(entry, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise UploadLayoutError(f"Expected a plain upload directory: {path}")
    # A stat can succeed even when the process cannot list the directory.
    with os.scandir(path) as entries:
        next(entries, None)
    return True


def resolve_upload_root(config: dict, *, root: Path | None = None) -> Path:
    """Respect explicit upload paths before selecting an installation default."""
    images = config.get("images", {})
    if "upload_dir" in images:
        return Path(images["upload_dir"]).resolve()

    root = (root if root is not None else INSTALL_ROOT).resolve()
    legacy = root / "uploads"
    current = instance_data_root(config, root) / "uploads"
    old_exists = readable_upload_directory(legacy)
    current_exists = readable_upload_directory(current)
    if legacy != current and old_exists and current_exists:
        raise UploadLayoutError(f"Both upload roots exist: {legacy} and {current}.")
    return legacy if old_exists else current
