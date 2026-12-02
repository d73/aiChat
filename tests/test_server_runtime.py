"""Exercise graceful idle exit through the normal server entry point."""

import re
import socket
import time
import unittest
from contextlib import ExitStack
from threading import Event
from unittest.mock import Mock, patch

from websockets.sync.client import connect

from dchatroom.server.server_runtime import start_background_runners
from tests.test_readiness import LocalServerTestCase, base_url, reserve_ports

_LOOPBACK_IDLE_CONFIG = """
from dchatroom.common import config_loader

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
            patch("dchatroom.server.server_runtime.threading.Thread", side_effect=make_thread),
            patch("dchatroom.server.server_runtime.time.monotonic", side_effect=lambda: now),
            patch("dchatroom.server.server_runtime.time.sleep", side_effect=sleep),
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


class ServerRuntimeTests(LocalServerTestCase):
    def test_idle_exit_releases_web_and_both_mcp_listeners(self):
        with ExitStack() as stack:
            ports = [sock.getsockname()[1] for sock in reserve_ports(stack, 3)]
        web, http, sse = ports
        server = self.start_server("idle-exit", web, http, sse, before_run=_LOOPBACK_IDLE_CONFIG)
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
