"""Server actions require a local operator and a supported launch."""
import asyncio
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from starlette.testclient import TestClient

from aichat.server.server_controls import ServerControls
from aichat.server.web_routes.runtime import RuntimeHandlers, build_router


class ServerControlTests(unittest.TestCase):
    def setUp(self):
        self.server = SimpleNamespace(should_exit=False)
        self.controls = ServerControls(self.server, Path.cwd(), managed=True)
        self.controls._prepare_restart = AsyncMock()
        self.app = FastAPI()
        self.app.state.server_controls = self.controls
        handlers = RuntimeHandlers(
            get_registry=lambda: None, get_agents=lambda: None, get_router=lambda: None,
            get_room_settings=dict, get_ws_clients=list, get_build_version=str,
            is_operator=lambda request: request.headers.get("x-session-token") == "operator",
        )
        self.app.include_router(build_router(handlers))
        self.headers = {"x-session-token": "operator"}
        self.client = TestClient(self.app, client=("127.0.0.1", 1234))
        self.path = "/api/settings/server"

    def test_notice_watcher_shutdown_with_and_without_windows_task(self):
        async def exercise():
            with patch("sys.platform", "linux"):
                await self.controls.start_notices()
                self.assertIsNone(self.controls.watcher)
                await self.controls.stop_notices()
            with patch("sys.platform", "win32"):
                await self.controls.start_notices()
                watcher = self.controls.watcher
                self.assertIsNotNone(watcher)
                await self.controls.stop_notices()
                self.assertTrue(watcher.cancelled())
            self.assertFalse(self.server.should_exit)

        asyncio.run(exercise())

    def test_reject_unauthorized_and_remote_requests(self):
        remote = TestClient(self.app, client=("192.0.2.1", 1234))
        for client, headers in [(self.client, {}), (remote, self.headers)]:
            self.assertNotIn("server_controls", client.get("/api/settings", headers=headers).json())
            for action in ("restart", "shutdown"):
                self.assertEqual(client.post(self.path, headers=headers, json={"action": action}).status_code, 403)
        self.assertFalse(self.server.should_exit)
        self.controls._prepare_restart.assert_not_awaited()

    def test_only_supported_actions_and_only_once(self):
        self.client.headers.update(self.headers)
        for body in (None, {"action": "stop"}, {"action": "restart", "command": "ignored"}):
            self.assertEqual(self.client.post(self.path, json=body).status_code, 400)
        self.controls.managed = False
        self.assertEqual(self.client.get("/api/settings").json()["server_controls"], ["shutdown"])
        self.assertEqual(self.client.post(self.path, json={"action": "restart"}).status_code, 409)
        self.assertEqual(self.client.post(self.path, json={"action": "shutdown"}).status_code, 202)
        self.assertTrue(self.server.should_exit)
        self.assertEqual(self.client.post(self.path, json={"action": "shutdown"}).status_code, 409)
        self.controls._prepare_restart.assert_not_awaited()

    def test_non_windows_restart_fails_before_launch_even_if_marked_managed(self):
        controls = ServerControls(self.server, Path.cwd(), managed=True)
        with patch("sys.platform", "linux"), patch("subprocess.Popen") as launch:
            with self.assertRaisesRegex(OSError, "Windows controller"):
                asyncio.run(controls.request("restart"))
        launch.assert_not_called()
        self.assertFalse(self.server.should_exit)
        self.assertFalse(controls.busy)

    def test_restart_warns_after_handoff_and_before_exit(self):
        frames = []

        async def capture(frame):
            self.controls._prepare_restart.assert_awaited_once()
            self.assertFalse(self.server.should_exit)
            frames.append(frame)

        self.controls.broadcast = capture
        response = self.client.post(self.path, headers=self.headers, json={"action": "restart"})
        self.assertEqual(response.status_code, 202)
        self.assertTrue(self.server.should_exit)
        self.assertEqual([frame["seconds"] for frame in frames], [5, 4, 3, 2, 1])
        self.assertTrue(all(frame["type"] == "restart_countdown" for frame in frames))

    def test_restart_failure_leaves_server_available(self):
        self.controls._prepare_restart.side_effect = OSError("controller unavailable")
        with self.assertLogs("aichat.server.web_routes.runtime", level="ERROR"):
            response = self.client.post(self.path, headers=self.headers, json={"action": "restart"})
        self.assertEqual(response.status_code, 503)
        self.assertFalse(self.server.should_exit)
        self.assertFalse(self.controls.busy)
