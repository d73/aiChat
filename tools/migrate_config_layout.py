#!/usr/bin/env python3
"""Plan, apply or roll back the phase-one configuration relocation."""

import argparse
import json
import os
import shutil
import stat
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

# Support direct invocation from outside the checkout.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dchatroom.common.atomic_io import atomic_write_text
from dchatroom.common.config_file_access import copy_access, verify_access
from dchatroom.common.config_loader import (
    CONFIG_FILES, DEFAULT_CONFIG, LAYOUT_MARKER, LAYOUT_VERSION, LOCAL_CONFIG,
    config_file, load_config, uses_new_config_layout,
)
from dchatroom.common.web_ports import WebPortError, WebPortStore
from dchatroom.paths import INSTALL_ROOT

BACKUP = Path("config/secrets/.layout-rollback")
INVENTORY = "inventory.json"

# Whether the legacy file existed and whether the tool owns the destination.
ABSENT = "no-legacy-file"
EXISTING = "matched-existing-file"
COPY = "copy-required"


def _status(root, relative):
    """Reject redirects and unexpected file types along migration paths."""
    current = root
    parts = Path(relative).parts
    for index, part in enumerate(parts, start=1):
        current /= part
        try:
            info = current.lstat()
        except FileNotFoundError:
            return None
        if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError(f"Migration path is a reparse point: {current}")
        expected = stat.S_ISREG if index == len(parts) else stat.S_ISDIR
        if not expected(info.st_mode):
            raise ValueError(f"Unexpected migration path type: {current}")
    return info


@contextmanager
def _control_lock(path):
    if os.name == "nt":
        # Match the Windows controller's FileShare.None.
        from ctypes import WinDLL, WinError, get_last_error, wintypes

        kernel = WinDLL("kernel32", use_last_error=True)
        open_file = kernel.CreateFileW
        open_file.argtypes = (
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
        )
        open_file.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = open_file(str(path), 0xC0000000, 0, None, 4, 0x80, None)
        if handle == wintypes.HANDLE(-1).value:
            raise WinError(get_last_error())
        try:
            yield
        finally:
            kernel.CloseHandle(handle)
    else:
        import fcntl

        with path.open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield



def _copy_verified(source, target, backup):
    target.parent.mkdir(exist_ok=True, parents=True)
    with tempfile.TemporaryDirectory(prefix="stage-", dir=backup) as directory:
        stage = Path(directory) / "copy"
        with source.open("rb") as input_file, stage.open("xb") as output:
            copy_access(source, stage)
            shutil.copyfileobj(input_file, output)
            output.flush()
            os.fsync(output.fileno())
        if source.read_bytes() != stage.read_bytes():
            raise OSError(f"Bytes changed while copying {source}")
        # A hard link publishes the verified temporary inode without replacing a file.
        # The staging name is discarded when the temporary directory closes.
        os.link(stage, target)


def _plan(root):
    plan = {}
    for relative in CONFIG_FILES:
        legacy = _status(root, relative)
        current = _status(root, Path("config") / relative)
        config_file(root, relative)
        if legacy is None:
            mode = ABSENT
        elif current is None:
            mode = COPY
        else:
            verify_access(root / relative, root / "config" / relative)
            mode = EXISTING
        plan[relative.as_posix()] = mode
    try:
        load_config(root)
    except ValueError as exc:
        default = config_file(root, DEFAULT_CONFIG)
        local = config_file(root, LOCAL_CONFIG)
        raise ValueError(f"Cannot load config from {default} and {local}: {exc}") from exc
    return plan


def _saved_plan(root):
    inventory = BACKUP / INVENTORY
    if _status(root, inventory) is None:
        raise ValueError(f"Rollback inventory is unavailable: {root / inventory}")
    found = json.loads((root / inventory).read_text(encoding="utf-8"))
    if (not isinstance(found, dict)
            or found.keys() != {path.as_posix() for path in CONFIG_FILES}
            or any(mode not in (ABSENT, EXISTING, COPY) for mode in found.values())):
        raise ValueError(f"Invalid rollback inventory: {root / inventory}")
    return found


def _verify_bytes(first, second):
    if first.read_bytes() != second.read_bytes():
        raise ValueError(f"File changed: {first}. Check against {second} before continuing.")


def _apply(root):
    backup = root / BACKUP
    if _status(root, BACKUP / "rolled-back-authority") is not None:
        raise ValueError(f"Retire the previous rollback inventory before a new cutover: {backup}")
    observed = _plan(root)
    if _status(root, BACKUP / INVENTORY) is None:
        plan = observed
        backup.mkdir(mode=0o700, exist_ok=True, parents=True)
        atomic_write_text(backup / INVENTORY, json.dumps(plan, indent=2) + "\n")
    else:
        plan = _saved_plan(root)
    for name, mode in plan.items():
        if mode != observed[name] and not (mode == COPY and observed[name] == EXISTING):
            raise ValueError(f"Config paths changed since the cutover was planned: {root / name}")
        if mode == ABSENT:
            continue
        relative = Path(name)
        saved = BACKUP / "originals" / relative
        current = Path("config") / relative
        if _status(root, saved) is None:
            _copy_verified(root / relative, root / saved, backup)
        _verify_bytes(root / relative, root / saved)
        verify_access(root / relative, root / saved)
        if mode == COPY:
            published = BACKUP / "published" / relative
            if _status(root, published) is None:
                _copy_verified(root / saved, root / published, backup)
            if _status(root, current) is None:
                (root / current).parent.mkdir(exist_ok=True, parents=True)
                os.link(root / published, root / current)
            if not (root / current).samefile(root / published):
                raise ValueError(f"Cutover destination already exists: {root / current}")
        _verify_bytes(root / current, root / saved)
        verify_access(root / saved, root / current)
    after = _plan(root)
    if any(after[name] != (ABSENT if mode == ABSENT else EXISTING)
           for name, mode in plan.items()):
        raise ValueError("Config paths changed while copying. Stop writers and retry.")
    atomic_write_text(root / LAYOUT_MARKER, LAYOUT_VERSION)


def _rollback(root):
    backup = root / BACKUP
    plan = _saved_plan(root)
    for name, mode in plan.items():
        relative = Path(name)
        if mode == ABSENT:
            if _status(root, relative) is not None:
                raise ValueError(f"Legacy file appeared after cutover: {root / relative}. Reconcile before rollback.")
            continue
        saved = BACKUP / "originals" / relative
        if _status(root, saved) is None:
            raise ValueError(f"Missing rollback copy: {root / saved}")
        _verify_bytes(root / relative, root / saved)
        verify_access(root / relative, root / saved)
        current = Path("config") / relative
        retired = BACKUP / "rolled-back" / relative
        if _status(root, current) is None:
            if mode == EXISTING or _status(root, retired) is None:
                raise ValueError(f"Current file was removed: {root / current}. Reconcile before rollback.")
            _verify_bytes(root / retired, root / saved)
            verify_access(root / retired, root / saved)
            continue
        if _status(root, retired) is not None:
            raise ValueError(f"Rollback destination already exists: {root / retired}")
        _verify_bytes(root / current, root / saved)
        verify_access(root / current, root / saved)
    for name, mode in plan.items():
        current = root / "config" / name
        if mode == COPY and current.is_file():
            retired = backup / "rolled-back" / name
            retired.parent.mkdir(exist_ok=True, parents=True)
            current.rename(retired)
    (root / LAYOUT_MARKER).rename(backup / "rolled-back-authority")


def migrate(root: Path, *, apply=False, rollback=False):
    root = root.resolve(strict=True)
    _status(root, LAYOUT_MARKER)
    active = uses_new_config_layout(root)
    if not apply and not rollback:
        if active:
            return ["The config/ layout is already authoritative."]
        return [f"Would copy {name} to config/{name}" for name, mode in _plan(root).items() if mode == COPY] + [
            "Would record the rollback inventory and make config/ authoritative."
        ]

    ports = WebPortStore(root)
    with _control_lock(root / ".dchatroom-server-control.lock"), ports._locked():
        if ports.read().get("attempt"):
            raise ValueError("Finish the web-port restart transaction before changing config layout.")
        active = uses_new_config_layout(root)
        # WebPortStore's lock converts OSErrors from its body into port errors.
        # Keep migration I/O errors attached to their own operation and path.
        try:
            if rollback:
                if not active:
                    raise ValueError("The config/ layout is not active.")
                _rollback(root)
                return [f"Restored pre-cutover path selection. Preserved files in {root / BACKUP}"]
            if active:
                return ["The config/ layout is already authoritative."]
            _apply(root)
            return [f"Made config/ authoritative. Rollback inventory: {root / BACKUP / INVENTORY}"]
        except OSError as exc:
            raise RuntimeError(str(exc)) from exc


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=INSTALL_ROOT)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--apply", action="store_true", help="Copy and verify with all writers stopped.")
    action.add_argument("--rollback", action="store_true", help="Restore the original layout with writers stopped.")
    args = parser.parse_args()
    try:
        for line in migrate(args.root, apply=args.apply, rollback=args.rollback):
            print(line)
    except (OSError, RuntimeError, ValueError, WebPortError) as exc:
        print(f"Config layout operation failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
