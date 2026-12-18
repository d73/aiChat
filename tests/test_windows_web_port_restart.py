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

from aichat.common.web_ports import WebPortStore, launch_scope, read_runtime


ROOT = Path(__file__).resolve().parents[1]
HIDDEN = getattr(subprocess, "CREATE_NO_WINDOW", 0)


@unittest.skipUnless(
    sys.platform == "win32" and os.environ.get("AICHAT_WEB_PORT_TEST_TEMP")
    and sys.prefix != sys.base_prefix,
    "set AICHAT_WEB_PORT_TEST_TEMP and run in the Windows project venv with CIM access",
)
class WindowsWebPortRestartTests(unittest.TestCase):
    def setUp(self):
        parent = os.environ["AICHAT_WEB_PORT_TEST_TEMP"]
        self.root = Path(self.enterContext(TemporaryDirectory(prefix="port-restart-", dir=parent))).resolve()
        shutil.copytree(ROOT / "scripts", self.root / "scripts")
        for name in ("aichat", "windows", "static", "patterns", "session_templates"):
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
        for action in ("start", "stop", "restart"):
            shutil.copy2(ROOT / f"{action}.bat", self.root)
        (self.root / "config").mkdir()
        (self.root / "config" / "config.toml").write_text(config, "utf-8")
        self.local = self.root / "config" / "config.local.toml"
        self.local.write_text('[operator]\nidentity = "Fixture"\n', "utf-8")
        self.env = {key: value for key, value in os.environ.items() if not key.startswith("AICHAT_")}
        self.store = WebPortStore(self.root)
        self.data_dir = self.root / "data"
        self.addCleanup(self.control, "stop", None)
        self.control("start")

    def test_controller_restart_countdown(self):
        from concurrent.futures import ThreadPoolExecutor

        token = self.token(self.old)
        with ThreadPoolExecutor(max_workers=1) as executor:
            with connect(f"ws://127.0.0.1:{self.old}/ws?token={token}", proxy=None, close_timeout=2) as ws:
                result = executor.submit(self.control, "restart")
                ticks = []
                while len(ticks) < 5:
                    frame = json.loads(ws.recv(timeout=20))
                    if frame["type"] == "restart_countdown":
                        ticks.append((frame["seconds"], time.monotonic()))
                self.assertEqual([value for value, _ in ticks], [5, 4, 3, 2, 1])
                self.assertGreater(ticks[-1][1] - ticks[0][1], 3.5)
            result.result(timeout=110)
        self.prove_running(self.old)

    def test_root_controls(self):
        for action in ("stop", "start", "restart", "stop"):
            result = subprocess.run(
                ["cmd.exe", "/d", "/c", action + ".bat", "--no-pause"],
                cwd=self.root, env=self.env, stdin=subprocess.DEVNULL, capture_output=True,
                text=True, errors="replace", creationflags=HIDDEN, timeout=110,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            if action != "stop":
                self.prove_running(self.old)
            else:
                with self.assertRaises(URLError):
                    self.request(self.old, "/")
        self.assertFalse(list(self.root.glob("*.lock")))

    def control(self, action, expected=0, *, rules_file=None):
        command = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                   "-File", str(self.root / "windows" / "server_ctl.ps1"), action]
        if rules_file is not None:
            command.extend(("-RulesFile", str(rules_file)))
        result = subprocess.run(
            command,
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
        with urlopen(request, timeout=25 if path == "/api/settings/server" else 3) as response:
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
        if not (self.root / "aichat" / "server" / "system_event_producers.py").is_file():
            return
        journal = self.data_dir / "messages.jsonl"
        actions = [json.loads(line).get("system_event", {}).get("action")
                   for line in journal.read_text("utf-8").splitlines()]
        self.assertEqual(actions.count("restart_requested"), 1, actions)

    def test_failed_restart_preparation_keeps_original_server(self):
        self.stage(self.old, self.new)
        previous = read_runtime(self.data_dir)["pid"]
        mode = self.store.path.stat().st_mode
        try:
            self.store.path.chmod(0o444)
            with self.assertRaises(HTTPError) as failure:
                self.request(self.old, "/api/settings/server", method="POST",
                             payload={"action": "restart"}, token=self.token(self.old))
            self.assertEqual(failure.exception.code, 503)
        finally:
            self.store.path.chmod(mode)
        self.assertNotIn("attempt", self.store.read())
        self.assertEqual(self.settings(self.old)["pending_port"], self.new)
        self.prove_running(self.old)
        self.assertEqual(read_runtime(self.data_dir)["pid"], previous)

        # A missing signal directory simulates a caller abandoning the handoff
        # after the attempt is durable but before the server receives ready.
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-File", str(self.root / "windows/server_ctl.ps1"), "restart",
             "-GracefulPid", str(previous), "-ReadyDirectory", str(self.root / "missing")],
            cwd=self.root, env=self.env, stdin=subprocess.DEVNULL, capture_output=True,
            creationflags=HIDDEN, timeout=90,
        )
        self.assertNotEqual(result.returncode, 0)
        state = self.store.read()
        self.assertNotIn("attempt", state)
        self.assertEqual(state["error"]["code"], "startup_failed")
        self.assertIsNone(self.settings(self.old)["pending_port"])
        self.prove_running(self.old)
        self.assertEqual(read_runtime(self.data_dir)["pid"], previous)

    def test_operator_restarts_then_shuts_down(self):
        def action(port, name):
            result = self.request(port, "/api/settings/server", method="POST",
                                  payload={"action": name}, token=self.token(port))
            self.assertTrue(json.loads(result)["accepted"])

        self.stage(self.old, self.new)
        action(self.old, "restart")
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            try:
                self.prove_running(self.new)
                if self.settings(self.new)["pending_port"] is None:
                    break
            except (OSError, AssertionError):
                pass
            time.sleep(0.5)
        else:
            self.fail("Restart did not commit the staged port")
        action(self.new, "shutdown")
        for _ in range(80):
            with socket.socket() as probe:
                probe.settimeout(0.25)
                if probe.connect_ex(("127.0.0.1", self.new)) != 0:
                    return
            time.sleep(0.25)
        self.fail("Shutdown did not close the web listener")

    def test_rules_snapshot_before_readiness_and_failed_start_preserves_saved_rules(self):
        fixture = (ROOT / "tests" / "fixtures" / "startup-rules-v1.txt").read_bytes()
        source = self.root / "rules & %NOT_EXPANDED% (! ^).txt"
        source.write_bytes(fixture)
        self.control("restart", rules_file=source)
        self.prove_running(self.old)
        self.assertEqual(fixture, self.request(self.old, "/api/rules/export", token=self.token(self.old)))
        pid = str(read_runtime(self.data_dir)["pid"])
        listeners = subprocess.check_output(["netstat.exe", "-ano", "-p", "tcp"], text=True, errors="replace",
                                            creationflags=HIDDEN, timeout=8)
        ports = {int(fields[1].rsplit(":", 1)[1]) for fields in map(str.split, listeners.splitlines())
                 if len(fields) == 5 and fields[3:] == ["LISTENING", pid]}
        self.assertEqual({self.old, self.mcp}, ports)
        previous = (self.data_dir / "rules.json").read_bytes()
        self.control("restart", rules_file=source)
        self.assertEqual(previous, (self.data_dir / "rules.json").read_bytes())

        token = self.token(self.old)
        payload = {"text": "#all A Rules panel edit.\n"}
        preview = self.request(self.old, "/api/rules/import/preview", token=token, method="POST", payload=payload)
        self.request(self.old, "/api/rules/import/apply", token=token, method="POST",
                     payload=dict(payload, epoch=json.loads(preview)["epoch"]))
        self.control("restart")
        self.assertEqual(payload["text"].encode(), self.request(
            self.old, "/api/rules/export", token=self.token(self.old),
        ))
        self.control("restart", rules_file=source)
        self.assertEqual(fixture, self.request(self.old, "/api/rules/export", token=self.token(self.old)))
        previous = (self.data_dir / "rules.json").read_bytes()
        source.write_text("invalid contents\n", "utf-8")
        self.assertIn("Startup rules text", self.control("restart", 1, rules_file=source).stderr)
        source.unlink()
        self.assertIn("missing or could not be read", self.control("start", 1, rules_file=source).stderr)
        self.assertEqual(previous, (self.data_dir / "rules.json").read_bytes())
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", self.old), timeout=1)

    def test_candidate_and_previous_port_retry_forward_the_same_literal_rules_path(self):
        source = self.root / "rules & %NOT_EXPANDED% (! ^).txt"
        source.write_bytes((ROOT / "tests" / "fixtures" / "startup-rules-v1.txt").read_bytes())
        self.stage(self.old, self.new)
        self.control("restart", rules_file=source)
        self.prove_running(self.new)
        self.assertEqual(source.read_bytes(), self.request(
            self.new, "/api/rules/export", token=self.token(self.new),
        ))
        source.write_text("#all Retried on the previous port.\n", "utf-8")
        self.stage(self.new, self.other)
        script = self.root / "scripts/run.py"
        arguments_log = self.root / "observed-rules-paths.jsonl"
        script.write_text(
            "import json as _test_json, sys as _test_sys\n"
            "if '--rules-file' in _test_sys.argv:\n"
            "    _test_candidate = '--web-port-candidate' in _test_sys.argv\n"
            "    _test_path = _test_sys.argv[_test_sys.argv.index('--rules-file') + 1]\n"
            f"    with open({str(arguments_log)!r}, 'a', encoding='utf-8') as _test_log:\n"
            "        _test_log.write(_test_json.dumps([_test_candidate, _test_path]) + '\\n')\n"
            "    if _test_candidate:\n"
            "        raise SystemExit('forced candidate failure')\n" + script.read_text("utf-8"),
            "utf-8",
        )
        self.control("restart", 1, rules_file=source)
        self.prove_running(self.new)
        self.assertEqual(source.read_bytes().replace(b"\r\n", b"\n"), self.request(
            self.new, "/api/rules/export", token=self.token(self.new),
        ))
        self.assertEqual([[True, str(source)], [False, str(source)]],
                         [json.loads(line) for line in arguments_log.read_text("utf-8").splitlines()])

    def test_interrupted_recovery_restarts_surviving_listener_with_requested_rules(self):
        source = self.root / "startup rules.txt"
        source.write_text("#leader Must be visible after recovery.\n", "utf-8")
        old_pid = read_runtime(self.data_dir)["pid"]
        self.stage(self.old, self.new)
        self.store.begin(self.old, old_pid, self.mcp, launch_scope(self.data_dir, "127.0.0.1"))
        self.control("restart", rules_file=source)
        self.prove_running(self.old)
        self.assertNotEqual(old_pid, read_runtime(self.data_dir)["pid"])
        self.assertEqual(source.read_bytes().replace(b"\r\n", b"\n"), self.request(
            self.old, "/api/rules/export", token=self.token(self.old),
        ))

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
        launcher = self.root / "scripts/run.py"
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
        with (self.root / ".aichat-server-control.lock").open("rb"):
            self.assertIn("lock", self.control("restart", 1).stderr)
        self.assertEqual(self.settings(self.old)["pending_port"], self.new)
        self.interrupted_restart(self.new, pause_before_bind=False)

        self.stage(self.old, self.other)
        self.interrupted_restart(self.other, pause_before_bind=True)

    def interrupted_restart(self, new, *, pause_before_bind):
        attempt = self.store.begin(self.old, read_runtime(self.data_dir)["pid"], self.mcp,
                                   launch_scope(self.data_dir, "127.0.0.1"))
        self.control("stop")
        launcher = self.root / "scripts/run.py"
        if pause_before_bind:
            source = launcher.read_text("utf-8")
            launcher.write_text(
                "import time as _test_time\n"
                "from aichat.common.web_ports import WebPortStore as _TestWebPortStore\n"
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
