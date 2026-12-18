"""Scope emergency termination to the standalone Windows provider and its descendants."""
import ctypes
import secrets
import subprocess
import sys
from ctypes import wintypes

if sys.platform != "win32":
    raise ImportError("Provider jobs require Windows")

kernel = ctypes.WinDLL("kernel32", use_last_error=True)
kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel.OpenProcess.restype = wintypes.HANDLE
kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
kernel.CreateJobObjectW.restype = wintypes.HANDLE
kernel.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
kernel.CreateEventW.restype = wintypes.HANDLE
kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
kernel.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
kernel.SetEvent.argtypes = [wintypes.HANDLE]
kernel.CloseHandle.argtypes = [wintypes.HANDLE]

# The bootstrap inherits the interactive console but cannot launch the CLI
# until it belongs to this wrapper's private, non-inheritable job.
BOOT = """
import ctypes, subprocess, sys
k = ctypes.WinDLL("kernel32")
k.OpenEventW.restype = ctypes.c_void_p
event = k.OpenEventW(0x100000, False, sys.argv[1])
if not event or k.WaitForSingleObject(ctypes.c_void_p(event), 10000):
    sys.exit(1)
k.CloseHandle(ctypes.c_void_p(event))
sys.exit(subprocess.call(sys.argv[2:]))
"""


def checked(value):
    if not value:
        raise ctypes.WinError(ctypes.get_last_error())
    return value


class ProviderJob:
    def __init__(self, argv, cwd, env):
        name = "Local\\aiChat-" + secrets.token_hex(16)
        self.gate = checked(kernel.CreateEventW(None, True, False, name))
        self.handle = None
        try:
            self.handle = checked(kernel.CreateJobObjectW(None, None))
            self.process = subprocess.Popen([sys.executable, "-I", "-c", BOOT, name, *argv], cwd=cwd, env=env)
            try:
                process = checked(kernel.OpenProcess(0x100 | 0x1, False, self.process.pid))
                try:
                    checked(kernel.AssignProcessToJobObject(self.handle, process))
                finally:
                    kernel.CloseHandle(process)
                checked(kernel.SetEvent(self.gate))
            except BaseException:
                self.process.kill()
                self.process.wait()
                raise
        except BaseException:
            self.close()
            raise

    def terminate(self):
        checked(kernel.TerminateJobObject(self.handle, 130))
        self.process.wait(timeout=5)

    def close(self):
        if self.gate:
            kernel.CloseHandle(self.gate)
            self.gate = None
        if self.handle:
            kernel.CloseHandle(self.handle)
            self.handle = None
