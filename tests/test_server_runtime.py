"""Exercise graceful idle exit through the normal server entry point."""

import re
import socket
import sys
import time
import unittest
from contextlib import ExitStack
from threading import Event
from unittest.mock import Mock, patch

from httpx import ASGITransport, AsyncClient
from websockets.sync.client import connect

from aichat.server.server_runtime import start_background_runners
from tests.test_readiness import LocalServerTestCase, base_url, reserve_ports

_LOOPBACK_IDLE_CONFIG = """
from aichat.common import config_loader

load_config = config_loader.load_config

def loopback_idle_config(root=None):
    config = load_config(root)
    config["server"].update(host="127.0.0.1", allow_lan=False,
                            auto_shutdown=True, idle_shutdown_seconds=0)
    return config

config_loader.load_config = loopback_idle_config
"""


class BackgroundMaintenanceTests(unittest.TestCase):
    def test_failed_maintenance_keeps_room_ticks_running_and_retries_later(self):
        targets = []
        calls = []
        logger = Mock()
        maintenance_failed = Event()
        now = 0.0

        def sleep(seconds):
            nonlocal now
            now += seconds

        def maintain_data():
            calls.append(("maintenance", now))
            if now == 90:
                raise RuntimeError("sensitive fixture contents")

        def check_room():
            if now >= 90:
                calls.append(("room", now))
                self.assertEqual(maintenance_failed.is_set(), now < 150)
            return now < 150

        def make_thread(*, target, daemon):
            targets.append(target)
            return Mock()

        with (
            patch("aichat.server.server_runtime.threading.Thread", side_effect=make_thread),
            patch("aichat.server.server_runtime.time.monotonic", side_effect=lambda: now),
            patch("aichat.server.server_runtime.time.sleep", side_effect=sleep),
        ):
            start_background_runners(
                check_room=check_room, dispatch_schedules=Mock(), maintain_data=maintain_data,
                maintenance_interval=90, maintenance_failed=maintenance_failed, logger=logger,
            )
            targets[0]()

        self.assertEqual(calls[:3], [("maintenance", 90), ("room", 90), ("room", 93)])
        self.assertEqual(calls[-2:], [("maintenance", 150), ("room", 150)])
        self.assertEqual([tick for operation, tick in calls if operation == "maintenance"], [90, 150])
        logger.error.assert_called_once_with(
            "Background data maintenance failed (%s); retry in %g s", "RuntimeError", 60.0,
        )


class RuntimeRouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_routes_read_replaced_runtime_state(self):
        from aichat.server import app

        transport = ASGITransport(app=app.app)
        async with AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            for title, paused, count in (("First room", False, 0), ("Second room", True, 1)):
                with self.subTest(title=title):
                    settings = {"title": title, "channels": ["general", title]}
                    agents = Mock()
                    agents.get_status.return_value = {"agents": [title]}
                    router = Mock()
                    router.is_paused.side_effect = lambda channel: paused and channel == title
                    with patch.multiple(
                        app, room_settings=settings, ws_clients=set(range(count)), agents=agents, router=router,
                    ):
                        expected_settings = {**settings, "away": app._away_state.payload(), "quota_handoff_editable": False}
                        for path, expected in (
                            ("/api/settings", expected_settings),
                            ("/api/status", {"agents": [title], "paused": paused}),
                            ("/api/browser-clients", {"count": count}),
                        ):
                            response = await client.get(path, headers={"X-Session-Token": app.session_token})
                            self.assertEqual((response.status_code, response.json()), (200, expected))


class ServerRuntimeTests(LocalServerTestCase):
    def test_idle_exit_releases_web_and_mcp_listeners(self):
        with ExitStack() as stack:
            ports = [sock.getsockname()[1] for sock in reserve_ports(stack, 2)]
        web, http = ports
        server = self.start_server("idle-exit", web, http, before_run=_LOOPBACK_IDLE_CONFIG)
        self.wait_for_readiness(web, server, 200)
        process, _ = server

        # Cover a poll before the first browser connects: the idle timer is unarmed.
        time.sleep(4)
        self.assertIsNone(process.poll())

        page = self.client.get(base_url(web))
        match = re.search(r'window\.__SESSION_TOKEN__="([0-9a-f]{64})"', page.text)
        self.assertIsNotNone(match)
        with socket.create_connection(("127.0.0.1", web), timeout=5) as tcp:
            with connect(f"ws://127.0.0.1:{web}/ws?token={match[1]}", sock=tcp, open_timeout=5):
                # The room must see the browser during a poll to arm idle shutdown.
                time.sleep(4)
                self.assertIsNone(process.poll())

        self.assertEqual(process.wait(timeout=12), 0)
        for port in ports:
            with socket.socket() as probe:
                probe.settimeout(1)
                self.assertNotEqual(probe.connect_ex(("127.0.0.1", port)), 0)


class DtuShutdownTests(LocalServerTestCase):
    @unittest.skipUnless(sys.platform == "win32", "Windows DTU launcher")
    def test_stalled_download_does_not_block_room_exit(self):
        import json
        import shutil
        from pathlib import Path

        home = self.temp / "room"
        (home / "config").mkdir(parents=True)
        (home / "logs").mkdir()
        uploads = home / "data/uploads"
        uploads.mkdir(parents=True)
        shutil.copyfile(Path(__file__).resolve().parents[1] / "config/config.toml", home / "config/config.toml")
        (home / "config/settings.json").write_text("{}")
        (uploads / "slow.bin").write_bytes(bytes(16 * 1024 * 1024))
        setup = f"""
import os
os.environ.update(DTU_CHAT_ID="team-12345678901234567890", DTU_CHAT_TEAM="Test", DTU_CHAT_HOME={str(home)!r},
                  AICHAT_DATA_DIR={str(home / "data")!r}, AICHAT_UPLOAD_DIR={str(uploads)!r})
sys.argv[1:] = ["--dtu"]
"""
        server = self.start_server("dtu", 0, 0, before_run=setup)
        process, _ = server
        runtime = home / "logs/web-port-runtime.json"
        deadline = time.monotonic() + 15
        while not runtime.exists() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(.05)
        port = json.loads(runtime.read_bytes())["port"]
        self.wait_for_readiness(port, server, 200)
        page = self.client.get(base_url(port))
        token = re.search(r'window\.__SESSION_TOKEN__="([0-9a-f]{64})"', page.text)[1]
        with socket.socket() as slow:
            slow.settimeout(5)
            slow.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024)
            slow.connect(("127.0.0.1", port))
            slow.sendall((f"GET /uploads/slow.bin HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                          f"X-Session-Token: {token}\r\n\r\n").encode())
            self.assertIn(b"200 OK", slow.recv(32))
            response = self.client.post(f"{base_url(port)}/api/settings/server", json={"action": "shutdown"},
                                        headers={"X-Session-Token": token})
            self.assertEqual(response.status_code, 202)
            self.assertEqual(process.wait(timeout=7), 0)
