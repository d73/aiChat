"""Exercise isolated room state, operator checks and a disposable provider tree."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aichat.common.emergency import Brake


class Emergency(unittest.IsolatedAsyncioTestCase):
    async def test_operator_and_room_scope(self):
        from aichat.server.app import Application
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, LOCALAPPDATA=root):
            app = SimpleNamespace(config={"server": {"port": 3456}}, _browser_operator=lambda req: None)
            req = SimpleNamespace(method="POST", json=AsyncMock(return_value={"action": "stop", "tokens": {}}))
            self.assertEqual((await Application.emergency(app, req)).status_code, 403)
            app._browser_operator = lambda req: "operator"
            result = json.loads((await Application.emergency(app, req)).body)
            brake = Brake(3456)
            self.assertTrue(brake.held())
            self.assertFalse(Brake(3457).held())
            req.json.return_value = {"action": "resume", **result}
            await Application.emergency(app, req)
            self.assertFalse(brake.held())

    @unittest.skipUnless(sys.platform == "win32", "Windows Job Object")
    def test_windows_tree(self):
        import ctypes
        import time
        from ctypes import wintypes

        from aichat.wrappers.windows_job import ProviderJob
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        with tempfile.TemporaryDirectory() as root:
            marker = Path(root) / "pid"
            code = ("import sys, subprocess, pathlib, time; "
                    "p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(15)']); "
                    "pathlib.Path('pid').write_text(str(p.pid)); time.sleep(15)")
            job = ProviderJob([sys.executable, "-c", code], root, os.environ.copy())
            child = None
            try:
                for _ in range(100):
                    if marker.exists() and marker.stat().st_size:
                        break
                    time.sleep(.05)
                child = kernel.OpenProcess(0x100000, False, int(marker.read_text()))
                self.assertTrue(child)
                self.assertEqual(kernel.WaitForSingleObject(child, 0), 258)
                job.terminate()
                self.assertEqual(kernel.WaitForSingleObject(child, 3000), 0)
            finally:
                if child:
                    kernel.CloseHandle(child)
                if job.process.poll() is None:
                    job.terminate()
                job.close()
