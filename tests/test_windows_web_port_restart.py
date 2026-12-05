"""Opt-in real Windows controller coverage on a disposable checkout and ports."""

from contextlib import ExitStack, closing
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from websockets.sync.client import connect

from dchatroom.common.web_ports import WebPortStore, launch_scope, read_runtime


ROOT = Path(__file__).resolve().parents[1]
HIDDEN = getattr(subprocess, "CREATE_NO_WINDOW", 0)


@unittest.skipUnless(
    sys.platform == "win32" and os.environ.get("DCHATROOM_WEB_PORT_TEST_TEMP")
    and sys.prefix != sys.base_prefix,
    "set DCHATROOM_WEB_PORT_TEST_TEMP and run in the Windows project venv with CIM access",
)
class WindowsWebPortRestartTests(unittest.TestCase):
    def setUp(self):
        parent = os.environ["DCHATROOM_WEB_PORT_TEST_TEMP"]
        self.root = Path(self.enterContext(TemporaryDirectory(prefix="port-restart-", dir=parent))).resolve()
        for name in ("run.py", "VERSION"):
            shutil.copy2(ROOT / name, self.root / name)
        for name in ("dchatroom", "windows", "static", "patterns", "session_templates"):
            shutil.copytree(ROOT / name, self.root / name, ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(sys.prefix, self.root / ".venv", ignore=shutil.ignore_patterns("__pycache__"))
        with ExitStack() as stack:
            ports = [stack.enter_context(closing(socket.socket())) for _ in range(4)]
            for listener in ports:
                listener.bind(("127.0.0.1", 0))
            self.old, self.mcp, self.new, self.other = [listener.getsockname()[1] for listener in ports]
        config = (ROOT / "config" / "config.toml").read_text("utf-8")
        config = re.sub(r"(?m)^port\s*=.*$", f"port = {self.old}", config)
        config = re.sub(r"(?m)^http_port\s*=.*$", f"http_port = {self.mcp}", config)
        config = re.sub(r"(?m)^allow_lan\s*=.*$", "allow_lan = false", config)
        config = re.sub(r"(?m)^auto_shutdown\s*=.*$", "auto_shutdown = false", config)
        (self.root / "config.toml").write_text(config, "utf-8")
        self.local = self.root / "config.local.toml"
        self.local.write_text('[operator]\nidentity = "Fixture"\n', "utf-8")
        self.env = {key: value for key, value in os.environ.items() if not key.startswith("DCHATROOM_")}
        self.store = WebPortStore(self.root)
        self.data_dir = self.root / "data"
        self.addCleanup(self.control, "stop", None)
        self.control("start")

    def control(self, action, expected=0):
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-File", str(self.root / "windows" / "server_ctl.ps1"), action],
            cwd=self.root, env=self.env, stdin=subprocess.DEVNULL, capture_output=True,
            text=True, errors="replace", creationflags=HIDDEN, timeout=110,
        )
        if expected is not None:
            self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result

    def request(self, port, path, *, token=None, method="GET", payload=None, host=None, origin=None):
        headers = {}
        if token is not None:
            headers["X-Session-Token"] = token
        if host is not None:
            headers["Host"] = host
        if origin is not None:
            headers["Origin"] = origin
        body = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload).encode()
        request = Request(f"http://127.0.0.1:{port}{path}", data=body, headers=headers, method=method)
        with urlopen(request, timeout=3) as response:
            return response.read()

    def token(self, port):
        page = self.request(port, "/").decode()
        return re.search(r'window\.__SESSION_TOKEN__="([0-9a-f]+)"', page)[1]

    def stage(self, current, requested):
        token = self.token(current)
        body = self.request(current, "/api/settings/web-port", method="PATCH",
                            payload={"port": requested}, token=token)
        return json.loads(body)["web_port"]

    def settings(self, port):
        payload = self.request(port, "/api/settings", token=self.token(port))
        return json.loads(payload)["web_port"]

    def prove_running(self, port):
        self.assertTrue(json.loads(self.request(port, "/api/ready", host=f"127.0.0.1:{port}"))["ready"])
        with socket.create_connection(("127.0.0.1", self.mcp), timeout=3):
            self.assertEqual(read_runtime(self.data_dir)["mcp_port"], self.mcp)

    def check_restart_events(self):
        if not (self.root / "dchatroom" / "server" / "system_event_producers.py").is_file():
            return
        journal = self.data_dir / "dchatroom_log.jsonl"
        actions = [json.loads(line).get("system_event", {}).get("action")
                   for line in journal.read_text("utf-8").splitlines()]
        self.assertEqual(actions.count("restart_requested"), 1, actions)

    def test_stages_syncs_then_switches_with_unchanged_mcp_and_local_config(self):
        original = self.local.read_bytes()
        token = self.token(self.old)
        with connect(f"ws://127.0.0.1:{self.old}/ws?token={token}", proxy=None, close_timeout=2) as ws:
            self.assertTrue(self.stage(self.old, self.new)["editable"])
            for _ in range(30):
                frame = json.loads(ws.recv(timeout=5))
                if frame["type"] == "settings" and frame["data"]["web_port"]["pending_port"] == self.new:
                    break
            else:
                self.fail("The new pending port was not broadcast.")
        self.assertEqual(self.settings(self.old)["pending_port"], self.new)
        self.prove_running(self.old)
        self.control("restart")
        self.prove_running(self.new)
        self.assertIsNone(self.settings(self.new)["pending_port"])
        self.assertEqual(self.store.read(), {"active_port": self.new})
        self.assertEqual(self.local.read_bytes(), original)
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", self.old), timeout=1)
        with self.assertRaises(HTTPError) as blocked:
            self.request(self.new, "/api/ready", host=f"127.0.0.1:{self.old}")
        self.assertEqual(blocked.exception.code, 403)
        with self.assertRaises(HTTPError) as blocked:
            self.request(self.new, "/api/ready", origin=f"http://127.0.0.1:{self.old}")
        self.assertEqual(blocked.exception.code, 403)
        self.check_restart_events()

    def test_occupied_target_and_real_failed_candidate_restore_previous_port(self):
        self.stage(self.old, self.new)
        with closing(socket.socket()) as obstruction:
            obstruction.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            obstruction.bind(("127.0.0.1", self.new))
            obstruction.listen()
            self.control("restart", 1)
        self.prove_running(self.old)
        self.assertEqual(self.settings(self.old)["error"], {"code": "port_in_use", "attempted_port": self.new})
        self.stage(self.old, self.other)
        launcher = self.root / "run.py"
        source = launcher.read_text("utf-8")
        launcher.write_text(
            'import socket as _test_socket, sys as _test_sys\n'
            'if "--web-port-candidate" in _test_sys.argv:\n'
            '    _test_port = int(_test_sys.argv[_test_sys.argv.index("--web-port-candidate") + 1])\n'
            '    _test_socket_hold = _test_socket.socket()\n'
            '    _test_socket_hold.setsockopt(_test_socket.SOL_SOCKET, _test_socket.SO_EXCLUSIVEADDRUSE, 1)\n'
            '    _test_socket_hold.bind(("127.0.0.1", _test_port))\n'
            '    _test_socket_hold.listen()\n' + source, "utf-8",
        )
        old_pid = read_runtime(self.data_dir)["pid"]
        self.control("restart", 1)
        self.prove_running(self.old)
        self.assertNotEqual(read_runtime(self.data_dir)["pid"], old_pid)
        error = self.settings(self.old)["error"]
        self.assertEqual(error["attempted_port"], self.other)
        self.assertIn(error["code"], {"port_in_use", "startup_failed"})
        self.assertIsNone(self.settings(self.old)["pending_port"])
        self.assertNotIn("attempt", self.store.read())
        self.check_restart_events()

    def test_controller_lock_and_interrupted_ready_candidate_recover_old_port(self):
        self.stage(self.old, self.new)
        with (self.root / ".dchatroom-server-control.lock").open("rb"):
            self.assertIn("lock", self.control("restart", 1).stderr)
        self.assertEqual(self.settings(self.old)["pending_port"], self.new)
        self.interrupted_restart(self.new, pause_before_bind=False)

        self.stage(self.old, self.other)
        self.interrupted_restart(self.other, pause_before_bind=True)

    def interrupted_restart(self, new, *, pause_before_bind):
        attempt = self.store.begin(self.old, read_runtime(self.data_dir)["pid"], self.mcp,
                                   launch_scope(self.data_dir, "127.0.0.1"))
        self.control("stop")
        launcher = self.root / "run.py"
        if pause_before_bind:
            source = launcher.read_text("utf-8")
            launcher.write_text(
                "import time as _test_time\n"
                "from dchatroom.common.web_ports import WebPortStore as _TestWebPortStore\n"
                "_test_claim = _TestWebPortStore.claim_candidate\n"
                "def _test_claim_then_pause(self, *args):\n"
                "    _test_claim(self, *args)\n"
                "    _test_time.sleep(30)\n"
                "_TestWebPortStore.claim_candidate = _test_claim_then_pause\n" + source, "utf-8",
            )
        candidate = subprocess.Popen(
            [str(self.root / ".venv" / "Scripts" / "python.exe"), str(launcher),
             "--managed-windows-port", "--web-port-candidate", str(new), "--web-port-attempt", attempt["id"]],
            cwd=self.root, env=self.env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, creationflags=HIDDEN,
        )
        self.addCleanup(self.stop_candidate, candidate)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if pause_before_bind and self.store.read()["attempt"].get("candidate_pid"):
                break
            if not pause_before_bind:
                try:
                    self.prove_running(new)
                    break
                except (URLError, OSError):
                    pass
            time.sleep(0.1)
        else:
            self.fail("The uncommitted candidate did not reach the requested startup phase.")
        if pause_before_bind:
            with self.assertRaises(OSError):
                socket.create_connection(("127.0.0.1", new), timeout=0.5)
        self.control("start")
        self.prove_running(self.old)
        self.assertEqual(self.settings(self.old)["error"], {"code": "startup_failed", "attempted_port": new})
        self.assertNotIn("attempt", self.store.read())

    def stop_candidate(self, candidate):
        if candidate.poll() is None:
            subprocess.run(["taskkill", "/PID", str(candidate.pid), "/T", "/F"], creationflags=HIDDEN,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        candidate.wait(timeout=8)
