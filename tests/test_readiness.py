"""Exercise the web readiness route with isolated AgentChattr listeners."""

import asyncio
import io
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
from mcp.client.sse import sse_client
from mcp.client.streamable_http import streamable_http_client
from starlette.requests import Request

from dchatroom.server.readiness import McpReadiness

ROOT = Path(__file__).resolve().parents[1]
NOT_READY = {"service": "agentchattr", "ready": False}
READY = {"service": "agentchattr", "ready": True}
DEGRADED = {**READY, "degraded": ["data_maintenance"]}


def reserve_ports(stack, count):
    sockets = []
    for _ in range(count):
        listener = stack.enter_context(closing(socket.socket()))
        listener.bind(("127.0.0.1", 0))
        sockets.append(listener)
    return sockets


def base_url(port):
    return f"http://127.0.0.1:{port}"


class LocalServerTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.client = self.enterContext(httpx.Client(trust_env=False, timeout=5))

    def start_server(self, name, web, http, sse, *, before_run=""):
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
                    *command, str(ROOT / "run.py"),
                    "--port", str(web), "--mcp-http-port", str(http), "--mcp-sse-port", str(sse),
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
    def test_ready_with_both_transports_and_loopback_only(self):
        with ExitStack() as stack:
            web, http, sse = [sock.getsockname()[1] for sock in reserve_ports(stack, 3)]
        server = self.start_server("ready", web, http, sse)
        response = self.wait_for_readiness(web, server, 200)
        self.assertEqual(response.json(), {"service": "agentchattr", "ready": True})
        self.assertEqual(response.headers["cache-control"], "no-store")
        nonloopback = self.client.get(f"{base_url(web)}/api/ready", headers={"X-Forwarded-For": "192.0.2.1"})
        self.assertEqual(nonloopback.status_code, 403)
        self.assertEqual(self.client.get(f"{base_url(web)}/api/status").status_code, 403)

        async def check_mcp_sessions():
            for transport in (
                streamable_http_client(f"{base_url(http)}/mcp"),
                sse_client(f"{base_url(sse)}/sse"),
            ):
                async with transport as (reader, writer, *_):
                    async with ClientSession(reader, writer) as session:
                        await session.initialize()
                        tools = await session.list_tools()
                        self.assertIn("chat_read", {tool.name for tool in tools.tools})

        async def check_with_deadline():
            async with asyncio.timeout(8):
                await check_mcp_sessions()

        asyncio.run(check_with_deadline())

    def test_rotation_journal_degrades_readiness_until_a_successful_retry(self):
        with ExitStack() as stack:
            web, http, sse = [sock.getsockname()[1] for sock in reserve_ports(stack, 3)]
        server = self.start_server(
            "degraded", web, http, sse, before_run="from dchatroom.server import app\napp.CHECK_INTERVAL = 0.1",
        )
        self.wait_for_readiness(web, server, 200)
        journal = self.temp / "degraded" / ".plugins.log.rotation"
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
        self.assertEqual(response.json(), {"service": "agentchattr", "ready": True})
        self.assertEqual(repaired.read_text(encoding="utf-8"), evidence)

    def test_wrong_instance_on_configured_sse_port(self):
        with ExitStack() as stack:
            web, http, sse, other_web, other_http = [sock.getsockname()[1] for sock in reserve_ports(stack, 5)]
        other = self.start_server("other", other_web, other_http, sse)
        self.wait_for_readiness(other_web, other, 200)
        server = self.start_server("wrong-sse", web, http, sse)
        response = self.wait_for_readiness(web, server, 503, "mcp_sse")
        self.assertEqual(response.json(), {**NOT_READY, "pending": "mcp_sse"})

    def test_unresponsive_listener_returns_503(self):
        with ExitStack() as stack:
            web, http, unresponsive = reserve_ports(stack, 3)
            web_port, http_port, unresponsive_port = [
                listener.getsockname()[1] for listener in (web, http, unresponsive)
            ]
            web.close()
            http.close()
            unresponsive.listen()
            server = self.start_server("unresponsive", web_port, unresponsive_port, http_port)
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
        from dchatroom.server import app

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
                self.assertEqual(await McpReadiness(port, port).pending_component(), "mcp_http")
