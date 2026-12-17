"""Exercise the shared local web policy with isolated fixtures."""

import re
import unittest
from contextlib import ExitStack
from unittest.mock import patch

from fastapi import FastAPI, WebSocket
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from aichat.server import security
from aichat.server.web_socket import WebSocketTransport
from test_readiness import LocalServerTestCase, base_url, reserve_ports


PORT = 8338
LOCAL_IP = "192.168.1.181"
LOCAL_IPS = frozenset({"127.0.0.1", "::1", LOCAL_IP})


class WebSecurityPolicyTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(security, "_local_ips", return_value=LOCAL_IPS))

    def test_readiness_rejects_nonloopback_before_interface_discovery(self):
        web = FastAPI()
        web.add_middleware(
            security.SecurityMiddleware, port=PORT, session_token="fixture",
            resolve_agent=lambda _: None, ready_path="/api/ready", plugin_asset_prefix="/plugins/",
        )

        @web.get("/api/ready")
        async def ready():
            return {"ready": True}

        for host in ("192.0.2.1", LOCAL_IP, "::ffff:192.0.2.1"):
            with self.subTest(host=host), TestClient(
                web, base_url=f"http://127.0.0.1:{PORT}", client=(host, 1234),
            ) as client, patch.object(security, "_local_ips", return_value=LOCAL_IPS) as discovery:
                self.assertEqual(client.get("/api/ready").status_code, 403)
                discovery.assert_not_called()

    def test_only_local_clients(self):
        for ip in ("127.0.0.1", "127.0.0.5", "::1", "::ffff:127.0.0.1", LOCAL_IP, "localhost"):
            self.assertTrue(security.is_local_client(ip), ip)
        for ip in ("192.168.1.50", "10.0.0.5", "", None):
            self.assertFalse(security.is_local_client(ip), ip)

    def test_host_address_and_port(self):
        for host in ("localhost", "127.0.0.5", "[::1]", "[0:0:0:0:0:0:0:1]", LOCAL_IP):
            self.assertTrue(security.host_allowed(f"{host}:{PORT}", PORT), host)
        for host in ("unapproved.invalid:8338", "localhost:8339", "localhost", "::1:8338", "[127.0.0.1]:8338", None):
            self.assertFalse(security.host_allowed(host, PORT), host)
        self.assertTrue(security.host_allowed("localhost", 80))

    def test_origin_must_be_own_http_host_and_port(self):
        for host in ("localhost", "127.0.0.1", "[::1]", LOCAL_IP):
            self.assertTrue(security.origin_allowed(f"http://{host}:{PORT}", PORT))
        for origin in ("http://unapproved.invalid:8338", "http://localhost:8339",
                       "https://localhost:8338", "null", ""):
            self.assertFalse(security.origin_allowed(origin, PORT), origin)

    def test_exact_nonempty_token(self):
        self.assertTrue(security.token_matches("fixture", "fixture"))
        self.assertFalse(security.token_matches("Fixture", "fixture"))
        self.assertFalse(security.token_matches("", "fixture"))
        self.assertFalse(security.token_matches(None, "fixture"))
        self.assertFalse(security.token_matches("", ""))

    def test_websocket_admits_only_the_local_host_origin_peer_and_token(self):
        web = FastAPI()
        clients = set()
        transport = WebSocketTransport(lambda: clients)

        @web.websocket("/ws")
        async def endpoint(socket: WebSocket):
            async with transport.connection(socket, session_token="fixture", port=PORT) as accepted:
                if accepted:
                    await socket.send_text("connected")

        for host in ("localhost", "127.0.0.1", "[::1]", LOCAL_IP):
            with self.subTest(host=host), TestClient(
                web, base_url=f"http://{host}:{PORT}", client=("127.0.0.1", 50300),
            ) as client, client.websocket_connect(
                f"ws://{host}:{PORT}/ws?token=fixture", headers={"Origin": f"http://{host}:{PORT}"},
            ) as socket:
                self.assertEqual(socket.receive_text(), "connected")

        for peer, headers, token in (
            ("127.0.0.1", {"Host": "unapproved.invalid:8338"}, "fixture"),
            ("127.0.0.1", {"Host": "localhost:8339"}, "fixture"),
            ("127.0.0.1", {"Origin": "http://unapproved.invalid:8338"}, "fixture"),
            ("127.0.0.1", {"Origin": ""}, "fixture"),
            ("192.0.2.2", {}, "fixture"),
            ("127.0.0.1", {}, "wrong-token"),
        ):
            with self.subTest(peer=peer, headers=headers), TestClient(
                web, base_url=f"http://127.0.0.1:{PORT}", client=(peer, 50300),
            ) as client, client.websocket_connect(f"ws://127.0.0.1:{PORT}/ws?token={token}", headers=headers) as socket:
                with self.assertRaises(WebSocketDisconnect) as rejected:
                    socket.receive_text()
                self.assertEqual(rejected.exception.code, 4003)
        self.assertEqual(clients, set())


class WebSecurityHttpTests(LocalServerTestCase):
    def test_index_public_assets_and_api_require_an_approved_host(self):
        with ExitStack() as stack:
            web_port, mcp_port = [sock.getsockname()[1] for sock in reserve_ports(stack, 2)]
        server = self.start_server(
            "web-security", web_port, mcp_port,
            before_run=f"from aichat.server import security\nsecurity._local_ips = lambda: {LOCAL_IPS!r}",
        )
        self.wait_for_readiness(web_port, server, 200)
        origin = base_url(web_port)
        index = self.client.get(origin)
        match = re.search(r'window\.__SESSION_TOKEN__="([^"]+)"', index.text)
        self.assertIsNotNone(match)
        browser = {"X-Session-Token": match[1]}
        uploads = self.temp / "web-security-uploads"
        uploads.mkdir(exist_ok=True)
        (uploads / "fixture.png").write_bytes(b"image fixture")

        for path in ("/", "/api/messages", "/api/roles", "/api/ready", "/static/index.html",
                     "/uploads/fixture.png", "/plugin-assets/fixture/ui.js"):
            with self.subTest(path=path):
                response = self.client.get(origin + path, headers={
                    **browser, "Host": f"unapproved.invalid:{web_port}",
                })
                self.assertEqual(response.status_code, 403)
                self.assertNotIn("__SESSION_TOKEN__", response.text)

        self.assertEqual(self.client.get(origin, headers={"Host": f"localhost:{web_port}"}).status_code, 200)
        self.assertEqual(self.client.get(origin, headers={"Host": f"{LOCAL_IP}:{web_port}"}).status_code, 200)
        self.assertEqual(self.client.get(origin, headers={"Host": f"localhost:{mcp_port}"}).status_code, 403)
        self.assertEqual(self.client.get(origin + "/api/messages", headers=browser).status_code, 200)
        self.assertEqual(self.client.get(origin + "/uploads/fixture.png").content, b"image fixture")

        nonlocal_peer = {"X-Forwarded-For": "192.0.2.2"}
        index = self.client.get(origin, headers=nonlocal_peer)
        self.assertEqual(index.status_code, 200)
        self.assertNotIn("__SESSION_TOKEN__", index.text)
        self.assertEqual(
            self.client.get(origin + "/api/messages", headers={**browser, **nonlocal_peer}).status_code, 403,
        )
