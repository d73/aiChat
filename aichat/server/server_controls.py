"""Local operator actions for the running aiChat process."""
import asyncio
from contextlib import suppress
import os
from pathlib import Path
import subprocess
import sys
import tempfile


class ServerControls:
    def __init__(self, server, root: Path, managed: bool, *, broadcast=None):
        self.server = server
        self.root = root
        self.managed = managed
        self.busy = False
        self.controller = None
        self.broadcast = broadcast
        self.notice = root / "logs" / f"restart-notice-{os.getpid()}"
        self.watcher: asyncio.Task[None] | None = None

    async def countdown(self):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 5
        for seconds in range(5, 0, -1):
            if self.broadcast:
                await self.broadcast({"type": "restart_countdown", "title": "aiChat", "seconds": seconds})
            await asyncio.sleep(max(0, deadline - (seconds - 1) - loop.time()))

    async def start_notices(self):
        if sys.platform == "win32":
            self.watcher = asyncio.create_task(self._watch_controller())

    async def stop_notices(self):
        if self.watcher:
            self.watcher.cancel()
            with suppress(asyncio.CancelledError):
                await self.watcher

    async def _watch_controller(self):
        # The external controller owns its lock and rechecks process identity.
        # The marker can only display a warning, never initiate a shutdown.
        while True:
            await asyncio.sleep(0.25)
            if not self.notice.is_file():
                continue
            await self.countdown()
            with suppress(OSError):
                self.notice.unlink(missing_ok=True)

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
                await self.countdown()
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
