"""Exercise the web readiness route with isolated aiChat listeners."""

import asyncio
import errno
import io
import random
import json
import os
import socket
import subprocess
import sys
import sysconfig
import tempfile
import time
import unittest
from contextlib import ExitStack, closing, redirect_stderr
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from starlette.requests import Request

from aichat.server.readiness import McpReadiness
from aichat.wrappers.mcp_proxy import McpIdentityProxy

ROOT = Path(__file__).resolve().parents[1]
NOT_READY = {"service": "dchatroom", "ready": False}
READY = {"service": "dchatroom", "ready": True}
DEGRADED = {**READY, "degraded": ["data_maintenance"]}


def reserve_ports(stack, count):
    sockets = []
    for _ in range(count):
        listener = stack.enter_context(closing(socket.socket()))
        if sys.platform == "darwin":
            # The child takes over after these sockets close. Avoid the macOS
            # ephemeral range so outbound connections cannot take its ports.
            for port in random.sample(range(20000, 49000), 32):
                try:
                    listener.bind(("127.0.0.1", port))
                    break
                except OSError as exc:
                    if exc.errno != errno.EADDRINUSE:
                        raise
            else:
                raise RuntimeError("No available test listener port")
        else:
            listener.bind(("127.0.0.1", 0))
        sockets.append(listener)
    return sockets


def base_url(port):
    return f"http://127.0.0.1:{port}"


class LocalServerTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.client = self.enterContext(httpx.Client(trust_env=False, timeout=5))

    def start_server(self, name, web, http, *, before_run=""):
        log_path = self.temp / f"{name}.log"
        command = [sys.executable, "-u"]
        launcher = []
        bootstrap = ""
        if sys.platform == "win32" and sys.prefix != sys.base_prefix:
            # Launch Python directly so stopping it cannot leave a venv launcher child behind.
            command = [sys._base_executable, "-u"]
            bootstrap = "import site\nsite.addsitedir(sys.argv.pop(1))\n"
            launcher = [sysconfig.get_path("purelib")]
        if bootstrap or before_run:
            command += [
                "-c", "import runpy, sys\n" + bootstrap
                + "sys.argv.pop(0)\n" + before_run
                + "\nrunpy.run_path(sys.argv[0], run_name='__main__')", *launcher,
            ]
        with log_path.open("w", encoding="utf-8") as log:
            process = subprocess.Popen(
                [
                    *command, str(ROOT / "scripts/run.py"),
                    "--port", str(web), "--mcp-http-port", str(http),
                    "--data-dir", str(self.temp / name), "--upload-dir", str(self.temp / f"{name}-uploads"),
                ],
                cwd=ROOT, stdout=log, stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                env={**os.environ, "FORWARDED_ALLOW_IPS": "127.0.0.1"},
            )
        self.addCleanup(self.stop_server, process)
        return process, log_path

    @staticmethod
    def stop_server(process):
        if process.poll() is None:
            process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)

    def wait_for_readiness(self, port, server, status_code, pending=None, *, degraded=None):
        process, log_path = server
        deadline = time.monotonic() + 15
        response = None
        while time.monotonic() < deadline and process.poll() is None:
            try:
                response = self.client.get(f"{base_url(port)}/api/ready")
            except httpx.ConnectError:
                pass
            else:
                if response.status_code == status_code:
                    payload = response.json()
                    if payload.get("pending") == pending and payload.get("degraded") == degraded:
                        return response
            time.sleep(0.05)
        self.fail(f"Expected readiness HTTP {status_code}, last response {response}.\n"
                  f"{log_path.read_text(encoding='utf-8', errors='replace')}")


class ReadinessTests(LocalServerTestCase):
    def test_streamable_http_ready_and_loopback_only(self):
        with ExitStack() as stack:
            web, http = [sock.getsockname()[1] for sock in reserve_ports(stack, 2)]
        server = self.start_server("ready", web, http)
        response = self.wait_for_readiness(web, server, 200)
        self.assertEqual(response.json(), {"service": "dchatroom", "ready": True})
        self.assertEqual(response.headers["cache-control"], "no-store")
        nonloopback = self.client.get(f"{base_url(web)}/api/ready", headers={"X-Forwarded-For": "192.0.2.1"})
        self.assertEqual(nonloopback.status_code, 403)
        self.assertEqual(self.client.get(f"{base_url(web)}/api/status").status_code, 403)

        proxy = McpIdentityProxy(base_url(http), "/mcp", "codex", "")
        self.assertTrue(proxy.start())
        self.addCleanup(proxy.stop)

        async def check_mcp_sessions():
            for url in (base_url(http), proxy.url):
                async with asyncio.timeout(8), streamable_http_client(f"{url}/mcp") as (reader, writer, get_id):
                    async with ClientSession(reader, writer) as session:
                        initialized = await session.initialize()
                        self.assertEqual(initialized.serverInfo.name, "aichat")
                        self.assertIsNone(get_id())
                        tools = await session.list_tools()
                        self.assertIsNone(get_id())
                        self.assertIn("chat_read", {tool.name for tool in tools.tools})

        asyncio.run(check_mcp_sessions())

    def test_only_web_and_streamable_http_listen(self):
        with ExitStack() as stack:
            web, http = [sock.getsockname()[1] for sock in reserve_ports(stack, 2)]
        listeners = self.temp / "listeners.txt"
        before_run = f"""
from pathlib import Path
from uvicorn import Server

original_startup = Server.startup

async def record_startup(server, *args, **kwargs):
    await original_startup(server, *args, **kwargs)
    with Path({str(listeners)!r}).open("a", encoding="utf-8") as log:
        for listener in server.servers:
            for sock in listener.sockets:
                print(sock.getsockname()[1], file=log)

Server.startup = record_startup
"""
        server = self.start_server("single-mcp", web, http, before_run=before_run)
        self.wait_for_readiness(web, server, 200)
        listening_ports = {int(port) for port in listeners.read_text(encoding="utf-8").splitlines()}
        self.assertEqual(listening_ports, {web, http})
        self.assertEqual(self.client.get(f"{base_url(http)}/sse").status_code, 404)
        self.assertEqual(self.client.post(f"{base_url(http)}/messages/").status_code, 404)

    def test_rotation_journal_degrades_readiness_until_a_successful_retry(self):
        with ExitStack() as stack:
            web, http = [sock.getsockname()[1] for sock in reserve_ports(stack, 2)]
        server = self.start_server(
            "degraded", web, http, before_run="from aichat.server import app\napp.CHECK_INTERVAL = 0.1",
        )
        self.wait_for_readiness(web, server, 200)
        journal = self.temp / "degraded" / "logs/.plugins.log.rotation"
        evidence = "malformed journal with private fixture data"
        journal.write_text(evidence, encoding="utf-8")

        response = self.wait_for_readiness(web, server, 200, degraded=DEGRADED["degraded"])
        self.assertEqual(response.json(), DEGRADED)
        for _ in range(3):
            response = self.client.get(f"{base_url(web)}/api/ready")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), DEGRADED)
            self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(journal.read_text(encoding="utf-8"), evidence)

        repaired = journal.rename(self.temp / "preserved-rotation-journal")
        response = self.wait_for_readiness(web, server, 200)
        self.assertEqual(response.json(), {"service": "dchatroom", "ready": True})
        self.assertEqual(repaired.read_text(encoding="utf-8"), evidence)

    def test_wrong_instance_on_configured_http_port(self):
        with ExitStack() as stack:
            web, other_web, http = [sock.getsockname()[1] for sock in reserve_ports(stack, 3)]
        other = self.start_server("other", other_web, http)
        self.wait_for_readiness(other_web, other, 200)
        server = self.start_server("wrong-instance", web, http)
        response = self.wait_for_readiness(web, server, 503, "mcp_http")
        self.assertEqual(response.json(), {**NOT_READY, "pending": "mcp_http"})

    def test_missing_listener_returns_503(self):
        with ExitStack() as stack:
            web, http = [sock.getsockname()[1] for sock in reserve_ports(stack, 2)]
        server = self.start_server(
            "missing", web, http,
            before_run="from aichat.server import mcp_bridge\nmcp_bridge.run_http_server = lambda *args: None",
        )
        response = self.wait_for_readiness(web, server, 503, "mcp_http")
        self.assertEqual(response.json(), {**NOT_READY, "pending": "mcp_http"})

    def test_unresponsive_listener_returns_503(self):
        with ExitStack() as stack:
            web, unresponsive = reserve_ports(stack, 2)
            web_port, unresponsive_port = [listener.getsockname()[1] for listener in (web, unresponsive)]
            web.close()
            unresponsive.listen()
            server = self.start_server("unresponsive", web_port, unresponsive_port)
            response = self.wait_for_readiness(web_port, server, 503, "mcp_http")
            self.assertEqual(response.json(), {**NOT_READY, "pending": "mcp_http"})


class LauncherReadinessTests(unittest.TestCase):
    def test_unix_probe_warns_and_allows_startup_only_when_service_is_ready(self):
        unix_script = (ROOT / "macos-linux" / "start.sh").read_text(encoding="utf-8")
        _, embedded_python = unix_script.split("<<'PYTHON'\n", 1)
        unix_probe = compile(embedded_python.split("\nPYTHON\n", 1)[0], "start.sh probe", "exec")
        for status, body, expected_exit in (
            (200, DEGRADED, 0),
            (200, READY, 0),
            (503, {**NOT_READY, "pending": "mcp_http"}, 1),
        ):
            with (
                self.subTest(body=body),
                patch("http.client.HTTPConnection") as connection,
                patch.object(sys, "argv", ["-", "8300"]),
                redirect_stderr(io.StringIO()) as visible_output,
                self.assertRaises(SystemExit) as exit_status,
            ):
                response = Mock(status=status)
                response.read.return_value = json.dumps(body).encode()
                connection.return_value.getresponse.return_value = response
                exec(unix_probe, {})  # noqa: S102 - checked-in launcher probe
            self.assertEqual(exit_status.exception.code, expected_exit)
            if body == DEGRADED:
                self.assertIn("Log and history cleanup is failing", visible_output.getvalue())
            else:
                self.assertEqual(visible_output.getvalue(), "")


class ReadinessPrecedenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_maintenance_degradation_does_not_override_registration_or_mcp(self):
        from aichat.server import app

        mcp = Mock(pending_component=AsyncMock(return_value="mcp_http"))
        maintenance = Mock()
        maintenance.is_set.return_value = True
        application = Mock()
        application.state.mcp_readiness = mcp
        application.state.maintenance_failed = maintenance
        request = Request({"type": "http", "client": ("127.0.0.1", 8300), "app": application})
        with patch.object(app, "registry", None):
            response = await app.service_ready(request)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(json.loads(response.body), {**NOT_READY, "pending": "registration"})
        mcp.pending_component.assert_not_awaited()
        with patch.object(app, "registry", Mock()):
            response = await app.service_ready(request)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(json.loads(response.body), {**NOT_READY, "pending": "mcp_http"})


class ProbeDeadlineTests(unittest.IsolatedAsyncioTestCase):
    async def test_silent_listener_has_a_deadline(self):
        async def stall(reader, writer):
            try:
                await reader.read()
            finally:
                writer.close()

        async with await asyncio.start_server(stall, "127.0.0.1", 0) as listener:
            port = listener.sockets[0].getsockname()[1]
            async with asyncio.timeout(3):
                self.assertEqual(await McpReadiness(port).pending_component(), "mcp_http")
