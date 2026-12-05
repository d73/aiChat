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
from dchatroom.common.config_loader import (
    CONFIG_FILES, LAYOUT_MARKER, LAYOUT_VERSION, config_file, uses_new_config_layout,
)
from dchatroom.common.web_ports import WebPortError, WebPortStore
from dchatroom.paths import INSTALL_ROOT

BACKUP = Path("config/secrets/.layout-rollback")
INVENTORY = "inventory.json"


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


def _copy_windows_access(source, target):
    from ctypes import WinDLL, WinError, byref, create_string_buffer, get_last_error, wintypes

    security = WinDLL("advapi32", use_last_error=True)
    read = security.GetFileSecurityW
    read.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
                     wintypes.LPDWORD)
    write = security.SetFileSecurityW
    write.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.LPVOID)
    control = security.GetSecurityDescriptorControl
    control.argtypes = (wintypes.LPVOID, wintypes.LPWORD, wintypes.LPDWORD)
    render = security.ConvertSecurityDescriptorToStringSecurityDescriptorW
    render.argtypes = (wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD,
                       wintypes.LPVOID,
                       wintypes.LPDWORD)
    release = WinDLL("kernel32", use_last_error=True).LocalFree
    release.argtypes = (wintypes.HLOCAL,)
    release.restype = wintypes.HLOCAL
    owner_group_dacl = 0x07

    def descriptor(path):
        size = wintypes.DWORD()
        read(str(path), owner_group_dacl, None, 0, byref(size))
        if get_last_error() != 122:  # ERROR_INSUFFICIENT_BUFFER
            raise WinError(get_last_error())
        buffer = create_string_buffer(size.value)
        if not read(str(path), owner_group_dacl, buffer, size, byref(size)):
            raise WinError(get_last_error())
        return buffer

    def sddl(buffer):
        output = wintypes.LPWSTR()
        if not render(buffer, 1, owner_group_dacl, byref(output), None):
            raise WinError(get_last_error())
        try:
            # AI records that Windows processed inheritance. Compare the actual
            # ACEs and protection flags, even when Windows drops that history.
            owner_group, _, dacl = output.value.partition("D:")
            flags, ace_start, aces = dacl.partition("(")
            return owner_group, flags.replace("AI", ""), ace_start + aces
        finally:
            release(output)

    source_descriptor = descriptor(source)
    expected = sddl(source_descriptor)
    if sddl(descriptor(target)) == expected:
        return
    flags, revision = wintypes.WORD(), wintypes.DWORD()
    if not control(source_descriptor, byref(flags), byref(revision)):
        raise WinError(get_last_error())
    inheritance = 0x80000000 if flags.value & 0x1000 else 0x20000000
    if not write(str(target), owner_group_dacl | inheritance, source_descriptor):
        raise WinError(get_last_error())
    if sddl(descriptor(target)) != expected:
        raise OSError(f"Could not preserve file access restrictions for {source}")


def _copy_access(source, target):
    if os.name == "nt":
        _copy_windows_access(source, target)
        return
    info = source.stat()
    current = target.stat()
    if (current.st_uid, current.st_gid) != (info.st_uid, info.st_gid):
        os.chown(target, info.st_uid, info.st_gid)
    shutil.copystat(source, target)
    if stat.S_IMODE(target.stat().st_mode) != stat.S_IMODE(info.st_mode):
        raise OSError(f"Could not preserve file access restrictions for {source}")


def _copy_verified(source, target, backup):
    target.parent.mkdir(exist_ok=True, parents=True)
    with tempfile.TemporaryDirectory(prefix="stage-", dir=backup) as directory:
        stage = Path(directory) / "copy"
        with source.open("rb") as input_file, stage.open("xb") as output:
            _copy_access(source, stage)
            shutil.copyfileobj(input_file, output)
            output.flush()
            os.fsync(output.fileno())
        if source.read_bytes() != stage.read_bytes():
            raise OSError(f"Bytes changed while copying {source}")
        # A hard link publishes the verified temporary inode without replacing a file.
        # The staging name is discarded when the temporary directory closes.
        os.link(stage, target)


def _plan(root):
    moves = []
    for relative in CONFIG_FILES:
        legacy = _status(root, relative)
        current = _status(root, Path("config") / relative)
        config_file(root, relative)
        if legacy is not None and current is None:
            moves.append(relative.as_posix())
    if _status(root, Path("config/config.toml")) is None and "config.toml" not in moves:
        raise ValueError(f"Missing default configuration under {root}")
    return moves


def _saved_plan(root):
    inventory = BACKUP / INVENTORY
    if _status(root, inventory) is None:
        raise ValueError(f"Rollback inventory is unavailable: {root / inventory}")
    found = json.loads((root / inventory).read_text(encoding="utf-8"))
    allowed = {path.as_posix() for path in CONFIG_FILES}
    if (not isinstance(found, list)
            or any(not isinstance(item, str) or item not in allowed for item in found)
            or len(set(found)) != len(found)):
        raise ValueError(f"Invalid rollback inventory: {root / inventory}")
    return found


def _verify_bytes(first, second):
    if first.read_bytes() != second.read_bytes():
        raise ValueError(f"File changed: {first}. Check against {second} before continuing.")


def _apply(root):
    backup = root / BACKUP
    if _status(root, BACKUP / "rolled-back-authority") is not None:
        raise ValueError(f"Retire the previous rollback inventory before a new cutover: {backup}")
    if _status(root, BACKUP / INVENTORY) is None:
        moves = _plan(root)
        backup.mkdir(mode=0o700, exist_ok=True, parents=True)
        atomic_write_text(backup / INVENTORY, json.dumps(moves, indent=2) + "\n")
    else:
        moves = _saved_plan(root)
        if set(_plan(root)) - set(moves):
            raise ValueError("New legacy files appeared after the cutover was planned.")
    for name in moves:
        relative = Path(name)
        saved = BACKUP / "originals" / relative
        published = BACKUP / "published" / relative
        current = Path("config") / relative
        if _status(root, saved) is None:
            _copy_verified(root / relative, root / saved, backup)
        _verify_bytes(root / relative, root / saved)
        if _status(root, published) is None:
            _copy_verified(root / saved, root / published, backup)
        if _status(root, current) is None:
            (root / current).parent.mkdir(exist_ok=True, parents=True)
            os.link(root / published, root / current)
        if not (root / current).samefile(root / published):
            raise ValueError(f"Cutover destination already exists: {root / current}")
        _verify_bytes(root / current, root / saved)
    if _plan(root):
        raise ValueError("Legacy config changed while copying. Stop writers and retry.")
    atomic_write_text(root / LAYOUT_MARKER, LAYOUT_VERSION)


def _rollback(root):
    backup = root / BACKUP
    moves = _saved_plan(root)
    for name in moves:
        relative = Path(name)
        saved = BACKUP / "originals" / relative
        if _status(root, saved) is None:
            raise ValueError(f"Missing rollback copy: {root / saved}")
        _verify_bytes(root / relative, root / saved)
        current = Path("config") / relative
        retired = BACKUP / "rolled-back" / relative
        if _status(root, current) is None:
            if _status(root, retired) is None:
                raise ValueError(f"Missing migrated file: {root / current}")
            _verify_bytes(root / retired, root / saved)
            continue
        if _status(root, retired) is not None:
            raise ValueError(f"Rollback destination already exists: {root / retired}")
        _verify_bytes(root / current, root / saved)
    for name in moves:
        current = root / "config" / name
        if current.is_file():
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
        return [f"Would copy {name} to config/{name}" for name in _plan(root)] + [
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
