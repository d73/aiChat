"""Exercise graceful idle exit through the normal server entry point."""

from contextlib import ExitStack
import re
import socket
import time

from websockets.sync.client import connect

from tests.test_readiness import LocalServerTestCase, base_url, reserve_ports


_LOOPBACK_IDLE_CONFIG = """
import config_loader

load_config = config_loader.load_config

def loopback_idle_config(root=None):
    config = load_config(root)
    config["server"].update(host="127.0.0.1", allow_lan=False,
                            auto_shutdown=True, idle_shutdown_seconds=0)
    return config

config_loader.load_config = loopback_idle_config
"""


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
