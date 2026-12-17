"""Preserve private configuration file access before writing contents."""

import hashlib
import os
import shutil
import stat
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path


def _windows_access(source, target, *, copy):
    if os.name != "nt":
        raise OSError("Windows file security is unavailable on this platform")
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
            if output.value is None:
                raise OSError("Windows returned an empty security descriptor")
            owner_group, _, dacl = output.value.partition("D:")
            flags, ace_start, aces = dacl.partition("(")
            return owner_group, flags.replace("AI", ""), ace_start + aces
        finally:
            release(output)

    source_descriptor = descriptor(source)
    expected = sddl(source_descriptor)
    if sddl(descriptor(target)) == expected:
        return
    if not copy:
        raise OSError(f"File access differs: {source} and {target}")
    flags, revision = wintypes.WORD(), wintypes.DWORD()
    if not control(source_descriptor, byref(flags), byref(revision)):
        raise WinError(get_last_error())
    inheritance = 0x80000000 if flags.value & 0x1000 else 0x20000000
    if not write(str(target), owner_group_dacl | inheritance, source_descriptor):
        raise WinError(get_last_error())
    if sddl(descriptor(target)) != expected:
        raise OSError(f"Could not preserve file access restrictions for {source}")


def _posix_access(path):
    info = path.stat()
    acl = None
    list_attrs = getattr(os, "listxattr", None)
    if list_attrs is not None and "system.posix_acl_access" in list_attrs(path):
        acl = getattr(os, "getxattr")(path, "system.posix_acl_access")
    return info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode), acl


def verify_access(source: Path, target: Path) -> None:
    """Require an existing file to have the same access as the source."""
    if os.name == "nt":
        _windows_access(source, target, copy=False)
    elif _posix_access(source) != _posix_access(target):
        raise OSError(f"File access differs: {source} and {target}")


def copy_access(source: Path, target: Path) -> None:
    """Apply and verify source access restrictions on an empty staging file."""
    if os.name == "nt":
        _windows_access(source, target, copy=True)
        return
    info = source.stat()
    current = target.stat()
    if (current.st_uid, current.st_gid) != (info.st_uid, info.st_gid):
        os.chown(target, info.st_uid, info.st_gid)
    shutil.copystat(source, target)
    verify_access(source, target)


@contextmanager
def installation_control_lock(root: Path):
    """Share the installation-wide Windows controller lock with credential writers."""
    path = root / "logs/server-control.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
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


@dataclass(frozen=True)
class CredentialVersion:
    metadata: tuple[int, ...]
    digest: bytes = field(repr=False)


def _metadata(info: os.stat_result) -> tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def credential_snapshot(path: Path) -> tuple[CredentialVersion, bytes]:
    """Read the bytes and version from one open file, checking that its path still names it."""
    before = _metadata(path.stat())
    with path.open("rb") as source:
        # On Windows fstat may report different identity fields from stat.
        opened = _metadata(os.fstat(source.fileno()))
        data = source.read()
        if _metadata(os.fstat(source.fileno())) != opened or _metadata(path.stat()) != before:
            raise OSError(f"Credential file changed while reading: {path}")
    return CredentialVersion(before, hashlib.sha256(data).digest()), data


def replace_credential(path: Path, contents: str, expected: CredentialVersion) -> None:
    """Stage a protected replacement after confirming the credential version."""
    if credential_snapshot(path)[0] != expected:
        raise OSError(f"Credential file changed while authorizing: {path}")
    staged = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", dir=path.parent, prefix=".credential-", suffix=".env",
            encoding="utf-8", newline="", delete=False,
        ) as output:
            staged = Path(output.name)
            copy_access(path, staged)
            output.write(contents)
            output.flush()
            os.fsync(output.fileno())
        verify_access(path, staged)
        if credential_snapshot(path)[0] != expected:
            raise OSError(f"Credential file changed while authorizing: {path}")
        os.replace(staged, path)
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)
