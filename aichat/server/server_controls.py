"""Local operator actions for the running aiChat process."""
import asyncio
import os
from pathlib import Path
import subprocess
import sys
import tempfile


class ServerControls:
    def __init__(self, server, root: Path, managed: bool):
        self.server = server
        self.root = root
        self.managed = managed
        self.busy = False
        self.controller = None

    @property
    def actions(self):
        if self.busy or self.server.should_exit:
            return []
        return ["restart", "shutdown"] if self.managed else ["shutdown"]

    async def request(self, action):
        if action not in self.actions:
            raise ValueError("Unavailable server action")
        self.busy = True
        try:
            if action == "restart":
                await self._prepare_restart()
            self.server.should_exit = True
        finally:
            self.busy = False

    async def _prepare_restart(self):
        if sys.platform != "win32":
            raise OSError("Restart requires the Windows controller")
        # The controller takes the checkout lock and verifies both listeners
        # before signaling that it is safe for this process to exit.
        powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        folder_root = self.root / "logs"
        folder_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=folder_root, prefix="restart-") as folder:
            self.controller = subprocess.Popen(
                [str(powershell), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                 "-File", str(self.root / "windows/server_ctl.ps1"), "restart",
                 "-GracefulPid", str(os.getpid()), "-ReadyDirectory", folder],
                cwd=self.root, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW,
            )
            for _ in range(200):
                if self.controller.poll() is not None:
                    raise OSError("Restart controller exited before handoff")
                if (Path(folder) / "ready").is_file():
                    return
                await asyncio.sleep(0.1)
            raise TimeoutError("Restart controller did not signal readiness")
