#!/usr/bin/env python3
"""Plan, apply or roll back the default upload relocation with writers stopped."""

import argparse
import hashlib
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from aichat.common.atomic_io import atomic_write_text
from aichat.common.config_file_access import copy_access, installation_control_lock, verify_access
from aichat.common.rotation import (
    SERVER_LOGS, archive_entries, check_archive_unchanged, open_regular_file, regular_file, rotation_pending,
)
from aichat.common.upload_layout import (
    AUTHORITY_PATH, BACKUP_PATH, UploadAuthority, UploadLayoutError, read_authority, readable_upload_directory,
    resolve_upload_root,
)
from aichat.common.web_ports import WebPortError, WebPortStore
from aichat.paths import INSTALL_ROOT

INVENTORY = "inventory.json"


def _absolute(value):
    if not isinstance(value, str) or not Path(value).is_absolute():
        raise UploadLayoutError("Inventory paths must be effective absolute paths.")
    return Path(value).resolve()


def _overlaps(left, right):
    return left.is_relative_to(right) or right.is_relative_to(left)


def _owner(root, instances):
    if not isinstance(instances, list) or not instances:
        raise UploadLayoutError("Identify every instance using this installation before migrating.")
    legacy = root / "uploads"
    seen = {}
    for row in instances:
        required = {"data_dir", "upload_dir"}
        if not isinstance(row, dict) or not required <= row.keys() <= required | {"launch_dir"}:
            raise UploadLayoutError("Each instance needs a data_dir and an upload_dir (null for the default).")
        data = _absolute(row["data_dir"])
        explicit = None if row["upload_dir"] is None else _absolute(row["upload_dir"])
        launch_dir = _absolute(row["launch_dir"]) if "launch_dir" in row else None
        if explicit is None and (launch_dir is None or not readable_upload_directory(launch_dir)):
            raise UploadLayoutError(f"Default instance needs a readable absolute launch_dir: {data}")
        if data in seen or not readable_upload_directory(data):
            raise UploadLayoutError(f"Unclear instance ownership: {data}")
        seen[data] = (explicit, launch_dir)

    owners = [data for data, (explicit, _) in seen.items() if explicit is None or explicit == legacy]
    if len(owners) > 1:
        raise UploadLayoutError(f"Multiple instances share {legacy}. Keep the shared upload root.")
    if len(owners) != 1 or seen[owners[0]][0] is not None:
        raise UploadLayoutError("No sole default instance owns the legacy upload root.")

    owner = owners[0]
    target = owner / "uploads"
    backup = root / BACKUP_PATH
    if owner == root or _overlaps(target, legacy) or _overlaps(target, backup):
        raise UploadLayoutError("Legacy, destination and rollback directories must be separate.")
    for explicit, _ in seen.values():
        if explicit is not None and any(_overlaps(explicit, item) for item in
                                        (legacy, target, backup, root / AUTHORITY_PATH)):
            raise UploadLayoutError(f"Explicit upload root overlaps migration paths: {explicit}")
    return owner, seen[owner][1]


def _require_no_journals(data_root):
    from aichat.paths import logs_dir
    sources = (data_root / "dchatroom_log.jsonl", data_root / "jobs.json",
               *(logs_dir(data_root) / name for name in SERVER_LOGS))
    if any(rotation_pending(path) for path in sources):
        raise UploadLayoutError("Complete pending rotation recovery at the active upload root before migrating.")
    if any(path.name.startswith(".") and path.name.endswith(".expiry.json")
           for path in archive_entries(data_root / "archive")):
        raise UploadLayoutError("Complete pending expiry recovery at the active upload root before migrating.")


def _file_digest(path):
    original = regular_file(path)
    with open_regular_file(path, original) as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    check_archive_unchanged(path, original)
    return digest


def _entries(directory):
    if not readable_upload_directory(directory):
        raise UploadLayoutError(f"Missing upload directory: {directory}")
    return {path.name: _file_digest(path) for path in sorted(directory.iterdir())}


def _sync_directory(directory):
    if os.name != "nt":
        descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def _publish_file(source, destination, expected, staging):
    temporary = None
    try:
        original = regular_file(source)
        with open_regular_file(source, original) as incoming, tempfile.NamedTemporaryFile(
            mode="wb", dir=staging, prefix=".upload-", delete=False
        ) as outgoing:
            temporary = Path(outgoing.name)
            copy_access(source, temporary)
            shutil.copyfileobj(incoming, outgoing)
            outgoing.flush()
            os.fsync(outgoing.fileno())
        check_archive_unchanged(source, original)
        if _file_digest(temporary) != expected or _file_digest(source) != expected:
            raise UploadLayoutError(f"File changed during copy: {source}")
        verify_access(source, temporary)
        # Publish without replacing an existing path on Windows or POSIX.
        os.link(temporary, destination)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _copy_missing(source, target, files, staging):
    for name, digest in files.items():
        path = target / name
        try:
            actual = _file_digest(path)
        except FileNotFoundError:
            _publish_file(source / name, path, digest, staging)
            actual = _file_digest(path)
        if actual != digest or _file_digest(source / name) != digest:
            raise UploadLayoutError(f"Upload collision or changed file: {path}")
        verify_access(source / name, path)
    _sync_directory(target)


def _write_authority(root, authority):
    path = root / AUTHORITY_PATH
    atomic_write_text(path, json.dumps({
        "version": 1, "state": authority.state, "data_root": str(authority.data_root),
    }) + "\n")
    _sync_directory(path.parent)


def _check_apply(root, owner, launch_dir):
    authority = read_authority(root)
    if authority is not None:
        raise UploadLayoutError("An upload authority record already exists. Reconcile it before another cutover.")
    legacy = root / "uploads"
    target = owner / "uploads"
    backup = root / BACKUP_PATH
    for path in (target, backup):
        if os.path.lexists(path):
            raise UploadLayoutError(f"Cutover destination already exists: {path}")
    config = {"server": {"data_dir": str(owner)}}
    if resolve_upload_root(config, root=root, caller_dir=launch_dir) != legacy:
        raise UploadLayoutError("Only the installation's legacy upload root can be migrated by this tool.")
    _require_no_journals(owner)
    return _entries(legacy)


def _apply(root, owner, launch_dir):
    files = _check_apply(root, owner, launch_dir)
    legacy = root / "uploads"
    target = owner / "uploads"
    backup = root / BACKUP_PATH
    originals = backup / "originals"
    backup.parent.mkdir(exist_ok=True)
    backup.mkdir(mode=0o700, exist_ok=False)
    originals.mkdir(mode=0o700)
    _copy_missing(legacy, originals, files, backup)
    if _entries(legacy) != files or _entries(originals) != files:
        raise UploadLayoutError("Original upload inventory changed during cutover.")
    atomic_write_text(backup / INVENTORY, json.dumps({"data_root": str(owner), "files": files}, indent=2) + "\n")
    _sync_directory(backup)

    _write_authority(root, UploadAuthority(owner, "legacy"))
    target.mkdir(mode=0o700, exist_ok=False)
    with tempfile.TemporaryDirectory(prefix=".uploads-stage-", dir=owner) as staging:
        _copy_missing(originals, target, files, Path(staging))
    copy_access(legacy, target)
    if _entries(target) != files or _entries(legacy) != files:
        raise UploadLayoutError("Upload directory changed before publication.")
    _sync_directory(target)
    _sync_directory(owner)
    _write_authority(root, UploadAuthority(owner, "current"))


def _read_inventory(root, owner):
    backup = root / BACKUP_PATH
    if not readable_upload_directory(backup):
        raise UploadLayoutError("Upload rollback inventory is unavailable.")
    path = backup / INVENTORY
    with open_regular_file(path, regular_file(path)) as stream:
        inventory = json.load(stream)
    if (not isinstance(inventory, dict) or inventory.get("data_root") != str(owner)
            or inventory.get("files") != _entries(backup / "originals")):
        raise UploadLayoutError("Upload rollback inventory does not match the preserved originals.")
    return inventory["files"]


def _rollback(root, owner):
    authority = read_authority(root)
    if authority != UploadAuthority(owner, "current"):
        raise UploadLayoutError("This instance does not have an active upload cutover.")
    _require_no_journals(owner)
    legacy = root / "uploads"
    current = owner / "uploads"
    originals = root / BACKUP_PATH / "originals"
    original_files = _read_inventory(root, owner)
    current_files = _entries(current)
    old_files = _entries(legacy) if readable_upload_directory(legacy) else {}
    removed = old_files.keys() - current_files.keys()
    for name, digest in old_files.items():
        if name in current_files:
            source, expected = current, current_files[name]
        else:
            source, expected = originals, original_files.get(name)
        if digest != expected:
            raise UploadLayoutError(f"Rollback destination collision: {legacy / name}")
        verify_access(source / name, legacy / name)

    legacy.mkdir(mode=0o700, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".uploads-stage-", dir=root) as staging:
        _copy_missing(current, legacy, current_files, Path(staging))
    # Keep deletions and expiries from the authoritative root. Remove only
    # verified legacy duplicates; the preserved originals remain offline.
    for name in sorted(removed):
        path = legacy / name
        original = originals / name
        if _file_digest(path) != original_files[name] or _file_digest(original) != original_files[name]:
            raise UploadLayoutError(f"Retained upload changed during rollback: {path}")
        verify_access(original, path)
        path.unlink()
    if _entries(legacy) != current_files or _entries(current) != current_files:
        raise UploadLayoutError("Upload directory changed during rollback.")
    copy_access(current, legacy)
    _sync_directory(legacy)
    _sync_directory(root)
    _write_authority(root, UploadAuthority(owner, "legacy"))


def migrate(root, instances, *, apply=False, rollback=False, writers_stopped=False):
    root = root.resolve(strict=True)
    owner, launch_dir = _owner(root, instances)
    if not apply and not rollback:
        files = _check_apply(root, owner, launch_dir)
        return f"Would copy {len(files)} uploads to {owner / 'uploads'}. No files were written."
    if not writers_stopped:
        raise UploadLayoutError("Stop every writer before applying or rolling back the upload layout.")
    with installation_control_lock(root):
        if WebPortStore(root).read().get("attempt"):
            raise UploadLayoutError("Finish the web-port transition before migrating uploads.")
        if rollback:
            _rollback(root, owner)
            return f"Restored legacy authority at {root / 'uploads'}."
        _apply(root, owner, launch_dir)
        return f"Published uploads at {owner / 'uploads'}. Rollback inventory: {root / BACKUP_PATH / INVENTORY}"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=INSTALL_ROOT)
    parser.add_argument("--instances", type=Path, required=True, help="JSON inventory of every effective instance root.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--rollback", action="store_true")
    parser.add_argument("--writers-stopped", action="store_true")
    args = parser.parse_args()
    try:
        with args.instances.open(encoding="utf-8") as stream:
            instances = json.load(stream)
        print(migrate(args.root, instances, apply=args.apply, rollback=args.rollback,
                      writers_stopped=args.writers_stopped))
    except (OSError, ValueError, RuntimeError, WebPortError) as error:
        print(f"Upload layout operation failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
