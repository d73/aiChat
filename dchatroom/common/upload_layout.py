"""Resolve the attachment root consistently for HTTP and MCP."""

import json
import os
import stat
from dataclasses import dataclass
from pathlib import Path

from dchatroom.common.rotation import open_regular_file, regular_file
from dchatroom.paths import INSTALL_ROOT

AUTHORITY_PATH = Path("data") / ".uploads-authority.json"


class UploadLayoutError(ValueError):
    """The default upload layout is ambiguous or unavailable."""


@dataclass(frozen=True)
class UploadAuthority:
    data_root: Path
    state: str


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


def read_authority(root: Path) -> UploadAuthority | None:
    """A malformed authority record must never reopen the legacy path."""
    path = root / AUTHORITY_PATH
    if not readable_upload_directory(path.parent):
        return None
    try:
        info = regular_file(path)
    except FileNotFoundError:
        return None
    try:
        with open_regular_file(path, info) as stream:
            record = json.load(stream)
        if (not isinstance(record, dict) or set(record) != {"version", "state", "data_root"}
                or type(record["version"]) is not int or record["version"] != 1
                or record["state"] not in ("legacy", "current")
                or not isinstance(record["data_root"], str)):
            raise ValueError("unexpected record")
        owner = Path(record["data_root"])
        if not owner.is_absolute() or owner != owner.resolve() or owner == root:
            raise ValueError("invalid data root")
    except (TypeError, ValueError) as error:
        raise UploadLayoutError(f"Invalid uploads authority record: {path}") from error
    return UploadAuthority(owner, record["state"])


def resolve_upload_root(config: dict, *, root: Path | None = None) -> Path:
    """Respect explicit upload paths before selecting an installation default."""
    images = config.get("images", {})
    if "upload_dir" in images:
        return Path(images["upload_dir"]).resolve()

    root = (root if root is not None else INSTALL_ROOT).resolve()
    data_root = instance_data_root(config, root)
    legacy = root / "uploads"
    current = data_root / "uploads"
    authority = read_authority(root)
    if authority is not None:
        if authority.data_root != data_root:
            raise UploadLayoutError(f"Default uploads belong to a different instance: {authority.data_root}")
        selected = current if authority.state == "current" else legacy
        if not readable_upload_directory(selected):
            raise UploadLayoutError(f"Authoritative upload directory is missing: {selected}")
        return selected

    old_exists = readable_upload_directory(legacy)
    current_exists = readable_upload_directory(current)
    if legacy != current and old_exists and current_exists:
        raise UploadLayoutError(f"Both upload roots exist: {legacy} and {current}.")
    return legacy if old_exists else current
