"""Isolated Windows boundary checks for the direct interactive launcher."""

from contextlib import closing
import os
from pathlib import Path
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch


@unittest.skipUnless(os.name == "nt", "Windows native ownership tests")
class NativeOwnershipTests(unittest.TestCase):
    def test_listener_pid_creation_and_process_image_come_from_windows(self):
        from dchatroom.server.windows_launch_native import ProcessIdentity, listeners

        with closing(socket.socket()) as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            with ProcessIdentity(os.getpid()) as original, ProcessIdentity(os.getpid()) as reopened:
                self.assertEqual(listeners(listener.getsockname()[1]), {(os.getpid(), "127.0.0.1")})
                self.assertTrue(original.alive)
                self.assertEqual(original.created, reopened.created)
                self.assertIn(original.image, {Path(sys.executable).resolve(), Path(sys._base_executable).resolve()})

    def test_reservation_is_never_opened_after_the_os_owner_changes(self):
        from dchatroom.server import windows_start

        generation = {"pid": 121, "generation": "a" * 48, "tab": False}
        process = Mock(pid=121)
        with (
            patch.object(windows_start, "status", return_value=generation | {"reservation": "b" * 48}),
            patch.object(windows_start, "recheck", return_value=False),
            patch.object(windows_start.os, "startfile") as activate,
        ):
            with self.assertRaisesRegex(windows_start.LaunchError, "changed before browser activation"):
                windows_start.use_tab(8765, process, generation, loopback_only=True)
            activate.assert_not_called()

    def test_filter_keeps_config_but_drops_shell_credentials(self):
        from dchatroom.server.windows_start import child_environment

        with patch.dict(os.environ, {
            "DCHATROOM_PORT": "8765", "CODEX_API_KEY": "fixture", "PYTHONPATH": "fixture",
            "HTTP_PROXY": "https://fixture:fixture@example.invalid", "PIP_NO_INDEX": "1",
        }, clear=True):
            self.assertEqual(child_environment(), {"DCHATROOM_PORT": "8765", "PIP_NO_INDEX": "1"})


@unittest.skipUnless(
    os.name == "nt" and bool(os.environ.get("DCHATROOM_DIRECT_TEST_TEMP")),
    "Set DCHATROOM_DIRECT_TEST_TEMP to an isolated scratch directory",
)
class SharedLockTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory(dir=os.environ["DCHATROOM_DIRECT_TEST_TEMP"]))
        self.path = Path(directory) / ".dchatroom-server-control.lock"
        self.ready = Path(directory) / "ready"
        self.release = Path(directory) / "release"
        self.powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"

    def open_from_powershell(self, *, hold=False):
        script = """
$ErrorActionPreference = 'Stop'
try {
    $lock = [IO.File]::Open($env:DCHATROOM_TEST_LOCK, [IO.FileMode]::OpenOrCreate,
        [IO.FileAccess]::ReadWrite, [IO.FileShare]::None)
} catch [IO.IOException] { exit 13 }
try {
    if ($env:DCHATROOM_TEST_LOCK_HOLD -eq '1') {
        New-Item -Path $env:DCHATROOM_TEST_LOCK_READY -ItemType File | Out-Null
        $deadline = [datetime]::UtcNow.AddSeconds(15)
        while (-not (Test-Path -LiteralPath $env:DCHATROOM_TEST_LOCK_RELEASE)) {
            if ([datetime]::UtcNow -gt $deadline) { exit 14 }
            Start-Sleep -Milliseconds 25
        }
    }
} finally { $lock.Dispose() }
"""
        return subprocess.Popen(
            [str(self.powershell), "-NoProfile", "-NonInteractive", "-Command", script],
            env=os.environ | {
                "DCHATROOM_TEST_LOCK": str(self.path), "DCHATROOM_TEST_LOCK_HOLD": "1" if hold else "0",
                "DCHATROOM_TEST_LOCK_READY": str(self.ready), "DCHATROOM_TEST_LOCK_RELEASE": str(self.release),
            },
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )

    def test_python_and_powershell_exclude_each_other(self):
        import time

        from dchatroom.server.windows_launch_native import ControlBusy, checkout_lock

        with checkout_lock(self.path):
            with self.open_from_powershell() as child:
                self.assertEqual(child.wait(timeout=15), 13)
        with self.open_from_powershell(hold=True) as child:
            try:
                deadline = time.monotonic() + 10
                while not self.ready.exists():
                    self.assertIsNone(child.poll())
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.025)
                with self.assertRaises(ControlBusy):
                    with checkout_lock(self.path):
                        self.fail("Python acquired PowerShell's exclusive lock")
            finally:
                self.release.touch()
            self.assertEqual(child.wait(timeout=10), 0)
        with checkout_lock(self.path):
            pass

    def test_lock_is_not_inherited_even_when_inheritance_is_allowed(self):
        from dchatroom.server.windows_launch_native import checkout_lock

        with checkout_lock(self.path):
            child = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(4)"],
                close_fds=False, creationflags=subprocess.CREATE_NO_WINDOW,
            )
        try:
            self.assertIsNone(child.poll())
            with checkout_lock(self.path):
                self.assertIsNone(child.poll())
        finally:
            child.terminate()
            child.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
