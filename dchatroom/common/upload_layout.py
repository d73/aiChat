"""Resolve the attachment root consistently for HTTP and MCP."""

import json
import os
import stat
from dataclasses import dataclass
from pathlib import Path

from dchatroom.common.rotation import open_regular_file, regular_file
from dchatroom.paths import INSTALL_ROOT

AUTHORITY_PATH = Path("data") / ".uploads-authority.json"
BACKUP_PATH = Path("data") / ".uploads-layout-rollback"


class UploadLayoutError(ValueError):
    """The default upload layout is ambiguous or unavailable."""


@dataclass(frozen=True)
class UploadAuthority:
    data_root: Path
    state: str


def instance_data_root(config: dict, root: Path, caller_dir: Path) -> Path:
    configured = config.get("server", {}).get("data_dir")
    return (caller_dir / configured).resolve() if configured is not None else root / "data"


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
        backup = root / BACKUP_PATH
        try:
            backup.lstat()
        except FileNotFoundError:
            return None
        raise UploadLayoutError(f"Uploads authority record is missing with rollback data present: {path}") from None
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


def resolve_upload_root(
    config: dict, *, root: Path | None = None, caller_dir: Path | None = None,
) -> Path:
    """Respect explicit upload paths before selecting an installation default."""
    caller_dir = (caller_dir if caller_dir is not None else Path.cwd()).resolve()
    images = config.get("images", {})
    if "upload_dir" in images:
        return (caller_dir / images["upload_dir"]).resolve()

    root = (root if root is not None else INSTALL_ROOT).resolve()
    data_root = instance_data_root(config, root, caller_dir)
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

    # Older launches interpreted the shipped ./uploads path from their caller directory.
    caller_legacy = caller_dir / "uploads"
    legacy_candidates = dict.fromkeys((legacy, caller_legacy))
    existing = [candidate for candidate in legacy_candidates if readable_upload_directory(candidate)]
    if len(existing) > 1:
        raise UploadLayoutError(f"Multiple legacy upload roots exist: {legacy} and {caller_legacy}.")
    if not existing:
        readable_upload_directory(current)
        return current
    previous = existing[0]
    if previous != current and readable_upload_directory(current):
        raise UploadLayoutError(f"Both upload roots exist: {previous} and {current}.")
    return previous
