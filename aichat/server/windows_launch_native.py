"""Win32 listener, process, and checkout-lock operations for the launcher."""

from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import hashlib
import os
from pathlib import Path
import socket
import subprocess
import sys


if sys.platform != "win32":
    raise ImportError("windows_launch_native only works on Windows")

DWORD = wintypes.DWORD
HANDLE = wintypes.HANDLE
BOOL = wintypes.BOOL
INVALID_HANDLE = ctypes.c_void_p(-1).value
SHARING_VIOLATION = 32
ALREADY_EXISTS = 183
INSUFFICIENT_BUFFER = 122
LISTENER_TABLE = 3
CREATE_NO_WINDOW = 0x08000000

_kernel = ctypes.WinDLL("kernel32", use_last_error=True)
_ip = ctypes.WinDLL("iphlpapi", use_last_error=True)
_shell = ctypes.WinDLL("shell32", use_last_error=True)


def _api(dll, name, result, *args):
    function = getattr(dll, name)
    function.restype = result
    function.argtypes = args
    return function


_create_file = _api(_kernel, "CreateFileW", HANDLE, wintypes.LPCWSTR, DWORD, DWORD,
                    ctypes.c_void_p, DWORD, DWORD, HANDLE)
_create_event = _api(_kernel, "CreateEventW", HANDLE, ctypes.c_void_p, BOOL, BOOL, wintypes.LPCWSTR)
_close = _api(_kernel, "CloseHandle", BOOL, HANDLE)
_open_process = _api(_kernel, "OpenProcess", HANDLE, DWORD, BOOL, DWORD)
_process_times = _api(_kernel, "GetProcessTimes", BOOL, HANDLE, *([ctypes.POINTER(wintypes.FILETIME)] * 4))
_wait = _api(_kernel, "WaitForSingleObject", DWORD, HANDLE, DWORD)
_process_image = _api(_kernel, "QueryFullProcessImageNameW", BOOL, HANDLE, DWORD,
                      wintypes.LPWSTR, ctypes.POINTER(DWORD))
_snapshot = _api(_kernel, "CreateToolhelp32Snapshot", HANDLE, DWORD, DWORD)
_local_free = _api(_kernel, "LocalFree", HANDLE, HANDLE)
_tcp_table = _api(_ip, "GetExtendedTcpTable", DWORD, ctypes.c_void_p, ctypes.POINTER(DWORD),
                  BOOL, DWORD, DWORD, DWORD)
_split_command = _api(_shell, "CommandLineToArgvW", ctypes.POINTER(wintypes.LPWSTR),
                      wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int))


class _ProcessEntry(ctypes.Structure):
    _fields_ = [
        ("size", DWORD), ("usage", DWORD), ("pid", DWORD), ("heap", ctypes.c_size_t),
        ("module", DWORD), ("threads", DWORD), ("parent", DWORD), ("priority", wintypes.LONG),
        ("flags", DWORD), ("executable", wintypes.WCHAR * 260),
    ]


_process_first = _api(_kernel, "Process32FirstW", BOOL, HANDLE, ctypes.POINTER(_ProcessEntry))
_process_next = _api(_kernel, "Process32NextW", BOOL, HANDLE, ctypes.POINTER(_ProcessEntry))


class _Tcp4Row(ctypes.Structure):
    _fields_ = [(name, DWORD) for name in ("state", "address", "port", "remote", "remote_port", "pid")]


class _Tcp6Row(ctypes.Structure):
    _fields_ = [
        ("address", ctypes.c_ubyte * 16), ("scope", DWORD), ("port", DWORD),
        ("remote", ctypes.c_ubyte * 16), ("remote_scope", DWORD), ("remote_port", DWORD),
        ("state", DWORD), ("pid", DWORD),
    ]


class ControlBusy(RuntimeError):
    """Another invocation holds the shared checkout lock."""


@contextmanager
def checkout_lock(path):
    # Same OPEN_ALWAYS and exclusive sharing as File.Open(..., FileShare.None).
    # NULL security attributes make the handle non-inheritable.
    handle = _create_file(str(path), 0xC0000000, 0, None, 4, 0x80, None)
    if handle == INVALID_HANDLE:
        error = ctypes.get_last_error()
        if error == SHARING_VIOLATION:
            raise ControlBusy from None
        raise ctypes.WinError(error)
    try:
        yield
    finally:
        _close(handle)


@contextmanager
def interactive_marker(lock_path):
    # Classification only. This event never substitutes for the checkout lock.
    normalized = os.path.normcase(str(lock_path.resolve()))
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    handle = _create_event(None, False, False, f"Local\\dchatroom-interactive-{digest}")
    already_running = ctypes.get_last_error() == ALREADY_EXISTS
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield already_running
    finally:
        _close(handle)


def _rows(family, row_type):
    size = DWORD(4096)
    for _ in range(4):
        buffer = ctypes.create_string_buffer(size.value)
        result = _tcp_table(buffer, ctypes.byref(size), False, family, LISTENER_TABLE, 0)
        if result == INSUFFICIENT_BUFFER:
            continue
        if result:
            raise ctypes.WinError(result)
        count = DWORD.from_buffer(buffer).value
        offset = ctypes.sizeof(DWORD)
        if offset + count * ctypes.sizeof(row_type) > len(buffer):
            raise OSError("Invalid Windows TCP table.")
        return list((row_type * count).from_buffer_copy(buffer, offset))
    raise OSError("Windows TCP table changed repeatedly.")


def listeners(port):
    result = set()
    for family, row_type in ((socket.AF_INET, _Tcp4Row), (socket.AF_INET6, _Tcp6Row)):
        for row in _rows(family, row_type):
            if socket.ntohs(row.port & 0xFFFF) != port:
                continue
            raw = row.address.to_bytes(4, "little") if family == socket.AF_INET else bytes(row.address)
            result.add((row.pid, socket.inet_ntop(family, raw)))
    return result


def process_parents():
    handle = _snapshot(2, 0)
    if handle == INVALID_HANDLE:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        entry = _ProcessEntry()
        entry.size = ctypes.sizeof(entry)
        parents = {}
        more = _process_first(handle, ctypes.byref(entry))
        if not more:
            raise ctypes.WinError(ctypes.get_last_error())
        while more:
            parents[entry.pid] = entry.parent
            more = _process_next(handle, ctypes.byref(entry))
        return parents
    finally:
        _close(handle)


class ProcessIdentity:
    def __init__(self, pid):
        self.pid = pid
        self.handle = _open_process(0x101000, False, pid)  # SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        times = [wintypes.FILETIME() for _ in range(4)]
        if not _process_times(self.handle, *(ctypes.byref(value) for value in times)):
            error = ctypes.get_last_error()
            self.close()
            raise ctypes.WinError(error)
        self.created = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime

    @property
    def alive(self):
        return _wait(self.handle, 0) == 258  # WAIT_TIMEOUT

    @property
    def image(self):
        buffer = ctypes.create_unicode_buffer(32768)
        size = DWORD(len(buffer))
        if not _process_image(self.handle, 0, buffer, ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        return Path(buffer.value).resolve()

    def close(self):
        _close(self.handle)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def is_descendant(pid, root_pid):
    parents = process_parents()
    for _ in range(8):
        if pid == root_pid:
            return True
        pid = parents.get(pid)
        if not pid:
            return False
    return False


def _command_args(command):
    count = ctypes.c_int()
    args = _split_command(command, ctypes.byref(count))
    if not args:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return [args[index] for index in range(count.value)]
    finally:
        _local_free(ctypes.cast(args, HANDLE))


def is_checkout_server(process, root):
    # Cold starts prove checkout identity using the retained handle of the exact
    # child we spawned. A pre-existing listener needs its own command-line proof.
    import json
    import re

    system = Path(os.environ["SystemRoot"])
    powershell = system / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    command = (
        "$ErrorActionPreference='Stop'; [Console]::OutputEncoding=[Text.Encoding]::UTF8; "
        f"Get-CimInstance Win32_Process -Filter 'ProcessId={process.pid}' | "
        "Select-Object -ExpandProperty CommandLine | ConvertTo-Json -Compress"
    )
    result = subprocess.run(
        [str(powershell), "-NoProfile", "-NonInteractive", "-Command", command],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
        text=True, encoding="utf-8", timeout=5, creationflags=CREATE_NO_WINDOW,
    )
    if result.returncode or not result.stdout.strip() or not process.alive:
        return False
    raw = json.loads(result.stdout)
    if type(raw) is not str or not raw:
        return False
    args = _command_args(raw)
    if not args or not re.fullmatch(r"pythonw?(?:[0-9.]+)?(?:\.exe)?", Path(args[0]).name, re.IGNORECASE):
        return False
    for token in args[1:]:
        if token in ("-u", "-B"):
            continue
        if token.startswith("-"):
            return False
        script = Path(token)
        return script.is_absolute() and script.resolve() == (root / "scripts/run.py").resolve()
    return False
