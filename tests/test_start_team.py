"""Regression coverage for update failures and duplicate-safe Windows startup."""
import asyncio
import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path, PureWindowsPath
from unittest.mock import Mock, call, patch
from urllib.error import HTTPError

from aichat.server import app
from windows import start_team as team

COMMANDS = {"codex": "C:/bin/codex.exe", "claude": "C:/bin/claude.exe",
            "antigravity": "C:/bin/agy.exe"}


class TeamLauncherTests(unittest.TestCase):
    def setUp(self):
        # Exercise the mocked Windows process calls on Unix runners too.
        if sys.platform != "win32":
            self.enterContext(patch.object(subprocess, "CREATE_NEW_CONSOLE", 0x10, create=True))
            self.enterContext(patch.object(subprocess, "CREATE_NO_WINDOW", 0x08000000, create=True))

    def test_process_detection_covers_wrappers_native_and_node_shims(self):
        processes = [
            {"Name": "python.exe", "CommandLine": 'python "C:/a path/wrapper.py" codex'},
            {"Name": "node.exe", "CommandLine": 'node "C:/npm/@anthropic-ai/claude-code/cli.js" --mcp-config "C:/aichat/data/provider-config/claude-mcp.json"'},
            {"Name": "python.exe", "CommandLine": 'python scripts/wrapper.py antigravity'},
        ]
        self.assertEqual(team.running_agents(processes, COMMANDS), set(COMMANDS))
        processes.append({"Name": "claude.exe"})
        self.assertEqual(team.running_agents(processes, COMMANDS), set(COMMANDS))

    def test_node_codex_and_claude_entry_points(self):
        processes = [{"Name": "node.exe", "CommandLine": 'node C:/npm/@openai/codex/bin/codex.js -c mcp_servers.aichat.url="http://localhost:8200/mcp"'},
                     {"Name": "node.exe", "CommandLine": 'node C:/npm/claude.js --mcp-config C:/aichat/data/claude.json'}]
        self.assertEqual(team.running_agents(processes, COMMANDS), {"codex", "claude"})

    def test_desktop_ide_and_unrelated_clis_do_not_block_team(self):
        processes = [
            {"Name": "Claude.exe", "CommandLine": 'C:/Programs/Claude/Claude.exe'},
            {"Name": "claude.exe", "CommandLine": 'claude.exe --ide --mcp-config C:/other/mcp.json'},
            {"Name": "codex.exe", "CommandLine": 'C:/Programs/OpenAI/Codex/bin/codex.exe'},
            {"Name": "codex.exe", "CommandLine": 'codex.exe -c mcp_servers.other.url=http://localhost:1234'},
            {"Name": "codex.exe", "CommandLine": 'codex.exe -c other.mcp_servers.aichat.url=http://localhost:1234'},
            {"Name": "agy.exe", "CommandLine": None},
            {"Name": "node.exe", "CommandLine": 'node C:/npm/@anthropic-ai/claude-code/cli.js'},
            {"Name": "node.exe", "CommandLine": 'node C:/npm/@openai/codex/bin/codex.js'},
        ]
        unrelated = set()
        self.assertEqual(team.running_agents(processes, COMMANDS, unrelated), set())
        self.assertEqual(unrelated, set(COMMANDS))

    def test_native_clis_require_explicit_chat_mcp_arguments(self):
        processes = [
            {"Name": "claude.exe", "CommandLine": 'claude.exe --mcp-config "C:\\a path\\dchatroom\\data\\provider-config\\claude-mcp.json"'},
            {"Name": "codex.exe", "CommandLine": 'codex.exe -c mcp_servers.aichat.url="http://127.0.0.1:1234/mcp"'},
            {"Name": "agy.exe", "CommandLine": 'agy.exe'},
        ]
        self.assertEqual(team.running_agents(processes, COMMANDS), {"claude", "codex"})

    def test_unrelated_warning_is_once_per_family_and_suppressed_for_team_child(self):
        processes = [{"Name": "claude.exe"}, {"Name": "Claude.exe"},
                     {"Name": "agy.exe"},
                     {"Name": "python.exe", "CommandLine": 'python scripts/wrapper.py antigravity'}]
        with patch.object(team, "process_inventory", return_value=processes), \
             contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(team.inspect_agents(COMMANDS), {"antigravity"})
        self.assertEqual(output.getvalue().count("will not block"), 1)
        self.assertIn("Claude", output.getvalue())
        self.assertNotIn("Agy", output.getvalue())

    def test_unrelated_sessions_allow_all_missing_team_wrappers_to_start(self):
        processes = [{"Name": "Claude.exe"}, {"Name": "codex.exe"}, {"Name": "agy.exe"}]
        started = []

        def launch(command, **kwargs):
            name = team.AGENTS[len(started)]
            started.append(name)
            processes.append({"Name": "python.exe", "CommandLine": f'python scripts/wrapper.py {name}'})
            return Mock(poll=lambda: None)

        with patch.object(team, "process_inventory", side_effect=lambda: list(processes)), \
             patch.object(team, "server_session_token", return_value="test-token"), \
             patch.object(team, "server_registrations", side_effect=lambda *_: set(started)), \
             patch.object(team.subprocess, "Popen", side_effect=launch), \
             patch.object(team.webbrowser, "open"), contextlib.redirect_stdout(io.StringIO()):
            team.start_team("http://127.0.0.1:8300", {}, COMMANDS)
            # A second run should reuse the wrappers, despite unrelated apps still running.
            team.start_team("http://127.0.0.1:8300", {}, COMMANDS)
        self.assertEqual(started, list(team.AGENTS))

    def test_ignores_shell_history_and_similar_agent_names(self):
        processes = [{"Name": "cmd.exe", "CommandLine": 'cmd /k python scripts/wrapper.py codex'},
                     {"Name": "python.exe", "CommandLine": 'python scripts/wrapper.py codex2'},
                     {"Name": "python.exe", "CommandLine": 'python notwrapper.py claude'}]
        self.assertEqual(team.running_agents(processes, COMMANDS), set())

    def test_codex_background_service_is_not_an_interactive_session(self):
        processes = [{"Name": "codex.exe", "CommandLine": '"C:/bin/codex.exe" app-server --port 100'},
                     {"Name": "codex.exe", "CommandLine": 'C:/packages/app-server-daemon/release/codex.exe'}]
        self.assertEqual(team.running_agents(processes, COMMANDS), set())

    def test_failed_child_stops_startup_instead_of_launching_more(self):
        with patch.object(team, "process_inventory", return_value=[]), \
             patch.object(team, "find_conemu", return_value=None), \
             patch.object(team, "server_registrations", return_value=set()), \
             patch.object(team, "server_session_token", return_value="test-token"), \
             patch.object(team.subprocess, "Popen", return_value=Mock(poll=lambda: 1)) as popen, \
             patch.object(team.webbrowser, "open") as browser:
            with self.assertRaisesRegex(RuntimeError, "Cannot confirm Codex startup"):
                team.start_team("http://127.0.0.1:8300", {}, COMMANDS)
        self.assertEqual(popen.call_count, 1)
        browser.assert_not_called()

    def test_inventory_failure_blocks_startup(self):
        with (
            patch.object(team.subprocess, "run", side_effect=subprocess.TimeoutExpired("cim", 20)) as run,
            patch.object(team, "server_session_token") as token,
            patch.object(team.subprocess, "Popen") as popen,
            patch.object(team.webbrowser, "open") as browser,
        ):
            with self.assertRaisesRegex(RuntimeError, "refusing"):
                team.start_team("http://127.0.0.1:8300", {}, COMMANDS)
        command = run.call_args.args[0]
        self.assertEqual(command[:-1], ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command"])
        self.assertEqual(command[-1], "$ErrorActionPreference='Stop'; Get-CimInstance Win32_Process | "
                                      "Select-Object ProcessId,Name,CommandLine | ConvertTo-Json -Compress")
        self.assertEqual(run.call_args.kwargs, {
            "capture_output": True, "text": True, "timeout": 20, "check": True,
            "creationflags": subprocess.CREATE_NO_WINDOW,
        })
        token.assert_not_called()
        popen.assert_not_called()
        browser.assert_not_called()

    def test_single_process_inventory_is_normalized(self):
        with patch.object(team.subprocess, "run", return_value=Mock(stdout='{"Name":"agy.exe"}')):
            self.assertEqual(team.process_inventory(), [{"Name": "agy.exe"}])

    def test_update_available_and_newer_installed_version(self):
        output = io.StringIO()
        with patch.object(team.subprocess, "run", return_value=Mock(stdout="codex-cli 1.2.3")) as run, \
             patch.object(team.platform, "machine", return_value="AMD64"), \
             patch.object(team, "read_json", side_effect=[{"tag_name": "rust-v1.3.0"}, {"tag_name": "v1.0.0"}]), \
             contextlib.redirect_stdout(output):
            team.check_updates(dict(list(COMMANDS.items())[:2]), {})
        self.assertIn("update available", output.getvalue())
        self.assertIn("up to date or newer", output.getvalue())
        self.assertEqual(run.call_args.kwargs, {
            "env": {}, "capture_output": True, "text": True, "timeout": 10, "check": True,
            "creationflags": subprocess.CREATE_NO_WINDOW,
        })

    def test_network_and_cli_failures_are_nonfatal(self):
        with patch.object(team.subprocess, "run", side_effect=[Mock(stdout="1.2.3"),
                subprocess.TimeoutExpired("claude", 10), Mock(stdout="1.2.3")]), \
             patch.object(team.platform, "machine", return_value="AMD64"), \
             patch.object(team, "read_json", side_effect=[OSError("offline"), {"version": "bad"}]), \
             contextlib.redirect_stdout(io.StringIO()) as output:
            team.check_updates(COMMANDS, {})
        self.assertEqual(output.getvalue().count("continuing"), 3)

    def test_repeated_launch_skips_all_live_agents(self):
        with patch.object(team, "process_inventory", return_value=[]), \
             patch.object(team, "server_registrations", return_value=set(COMMANDS)), \
             patch.object(team, "server_session_token", return_value="test-token"), \
             patch.object(team.subprocess, "Popen") as popen, \
             patch.object(team.webbrowser, "open"), contextlib.redirect_stdout(io.StringIO()):
            team.start_team("http://127.0.0.1:8300", {}, COMMANDS)
        popen.assert_not_called()

    def test_launches_missing_agent_and_waits_for_server_registration(self):
        existing = {"claude", "antigravity"}
        registered = [existing, existing, set(COMMANDS), set(COMMANDS), set(COMMANDS)]
        with (
            patch.object(team, "process_inventory", return_value=[]),
            patch.object(team, "find_conemu", return_value=None),
            patch.object(team, "server_session_token", return_value="test-token"),
            patch.object(team, "server_registrations", side_effect=registered) as status,
            patch.object(team.subprocess, "Popen", return_value=Mock(poll=lambda: None)) as popen,
            patch.object(team.time, "sleep") as sleep,
            patch.object(team.webbrowser, "open") as browser,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            team.start_team("http://127.0.0.1:8300", {}, COMMANDS)
        popen.assert_called_once()
        self.assertEqual(popen.call_args.kwargs, {
            "cwd": team.ROOT, "env": {}, "creationflags": subprocess.CREATE_NEW_CONSOLE,
        })
        self.assertEqual(status.call_count, 5)
        sleep.assert_called_once_with(1)
        browser.assert_called_once_with("http://127.0.0.1:8300")

    def test_agent_launch_commands_keep_quoted_paths_flags_and_window_modes(self):
        url = "http://127.0.0.1:8300"
        root = PureWindowsPath(r"C:\Team Room")
        python = r"C:\Python Env\python.exe"
        conemu = r"C:\Program Files\ConEmu\ConEmu64.exe"
        for terminal, env, shell in (
            (None, {}, "cmd.exe"),
            (conemu, {"COMSPEC": r"C:\Shell Tools\cmd.exe"}, r'"C:\Shell Tools\cmd.exe"'),
        ):
            with self.subTest(terminal=terminal):
                console = Mock()
                console.poll.return_value = None if terminal is None else 0
                registered = [set(), set(), {"codex"}, {"codex"},
                              {"codex", "claude"}, {"codex", "claude"}, set(COMMANDS)]
                with (
                    patch.object(team, "ROOT", root),
                    patch.object(team.sys, "executable", python),
                    patch.object(team, "process_inventory", return_value=[]),
                    patch.object(team, "find_conemu", return_value=terminal),
                    patch.object(team, "server_session_token", return_value="test-token"),
                    patch.object(team, "server_registrations", side_effect=registered),
                    patch.object(team.subprocess, "Popen", return_value=console) as popen,
                    patch.object(team.time, "sleep") as sleep,
                    patch.object(team.webbrowser, "open") as browser,
                    contextlib.redirect_stdout(io.StringIO()),
                ):
                    team.start_team(url, env, COMMANDS)

                expected = []
                for args, title in (
                    ("codex -- --no-daemon --approve-for-me", "Codex"),
                    ("claude", "Claude"),
                    ("antigravity", "Agy"),
                ):
                    command = f'{shell} /d /s /k ""{python}" "C:\\Team Room\\scripts\\wrapper.py" {args}"'
                    if terminal:
                        command = f'"{terminal}" -Single -run {command} -new_console:d:"C:/Team Room":t:"{title}"'
                    options = {} if terminal else {"creationflags": subprocess.CREATE_NEW_CONSOLE}
                    expected.append(call(command, cwd=root, env=env, **options))
                self.assertEqual(popen.call_args_list, expected)
                sleep.assert_called_once_with(1)
                browser.assert_called_once_with(url)
                if terminal:
                    console.poll.assert_not_called()
                else:
                    console.poll.assert_called_once_with()

    def test_starting_server_keeps_hidden_process_arguments_and_waits_for_readiness(self):
        url = "http://127.0.0.1:8300"
        env = {"PATH": "fixture"}
        with tempfile.TemporaryDirectory() as directory:
            data_dir = Path(directory) / "separate data"
            with (
                patch.object(team, "process_inventory", return_value=[]),
                patch.object(team, "server_session_token", side_effect=[None, "test-token"]) as ready,
                patch.object(team, "_server_listening", return_value=False),
                patch.object(team, "find_conemu", return_value=None),
                patch.object(team, "server_registrations", return_value=set(COMMANDS)),
                patch.object(team.subprocess, "Popen", return_value=Mock(poll=lambda: None)) as popen,
                patch.object(team.time, "sleep") as sleep,
                patch.object(team.webbrowser, "open") as browser,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                team.start_team(url, env, COMMANDS, data_dir=data_dir)

            popen.assert_called_once_with(
                [team.sys.executable, "-u", str(team.ROOT / "scripts/run.py"), "--capture-server-output", "team",
                 "--startup-error-log", str(data_dir / team.TEAM_OUTPUT)],
                cwd=team.ROOT, env=env, stdin=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW,
            )
        warning = ready.call_args.args[1]
        self.assertEqual(ready.call_args_list, [call(url, warning), call(url, warning)])
        sleep.assert_called_once_with(0.5)
        browser.assert_called_once_with(url)

    def test_team_launch_reports_only_serving_maintenance_degradation(self):
        healthy = {"service": "dchatroom", "ready": True}
        degraded = {**healthy, "degraded": ["data_maintenance"]}
        not_ready = {"service": "dchatroom", "ready": False, "pending": "registration"}
        url = "http://127.0.0.1:8300"
        for status, payload in ((200, healthy), (200, degraded), (503, not_ready)):
            with (
                self.subTest(payload=payload),
                patch.object(team, "AGENTS", ("codex",)),
                patch.object(team, "inspect_agents"),
                patch.object(team, "_server_listening", return_value=True),
                patch.object(team, "find_conemu", return_value=None),
                patch.object(team.http.client, "HTTPConnection") as connection,
                patch.object(team.urllib.request, "urlopen") as page,
                patch.object(team, "server_registrations", side_effect=[set(), {"codex"}]),
                patch.object(team.subprocess, "Popen") as popen,
                patch.object(team.webbrowser, "open"),
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(io.StringIO()) as visible_output,
            ):
                response = Mock(status=status)
                response.read.return_value = json.dumps(payload).encode()
                connection.return_value.getresponse.return_value = response
                page.return_value.__enter__.return_value.read.return_value = (
                    b'window.__SESSION_TOKEN__="' + b'a' * 64 + b'";'
                )

                def launch(*args, expected_degraded=payload == degraded, **kwargs):
                    if expected_degraded:
                        self.assertIn("Log and history cleanup is failing", visible_output.getvalue())
                    else:
                        self.assertEqual(visible_output.getvalue(), "")

                popen.side_effect = launch
                if status == 503:
                    with self.assertRaisesRegex(RuntimeError, "not ready for team startup"):
                        team.start_team(url, {}, COMMANDS)
                    popen.assert_not_called()
                    self.assertEqual(visible_output.getvalue(), "")
                else:
                    self.assertIs(team.start_team(url, {}, COMMANDS), payload == degraded)
                    popen.assert_called_once()

    def test_each_windows_launch_reports_repeated_degradation_once(self):
        url = "http://127.0.0.1:8300"
        response = Mock(status=200)
        response.read.return_value = b'{"service":"dchatroom","ready":true,"degraded":["data_maintenance"]}'
        with (
            patch.object(team.http.client, "HTTPConnection") as connection,
            contextlib.redirect_stderr(io.StringIO()) as visible_output,
        ):
            connection.return_value.getresponse.return_value = response
            for _ in range(2):
                warning = team.MaintenanceWarning()
                self.assertTrue(team._server_ready(url, warning))
                self.assertTrue(team._server_ready(url, warning))
                self.assertTrue(warning.shown)
        self.assertEqual(visible_output.getvalue().count("Log and history cleanup is failing"), 2)

    def test_pause_only_for_a_degraded_interactive_explorer_launch(self):
        for degraded, interactive, explorer, opt_out in (
            (True, True, True, False),
            (False, True, True, False),
            (True, False, True, False),
            (True, True, False, False),
            (True, True, True, True),
        ):
            with (
                self.subTest(degraded=degraded, interactive=interactive, explorer=explorer, opt_out=opt_out),
                patch.dict(team.os.environ, {"AICHAT_NO_PAUSE": str(int(opt_out))}),
                patch.object(team.sys, "stdin", Mock(isatty=Mock(return_value=interactive))),
                patch.object(team.sys, "stdout", Mock(isatty=lambda: True)),
                patch.object(team.sys, "stderr", Mock(isatty=lambda: True)),
                patch.object(team, "_is_explorer_team_launch", return_value=explorer) as from_explorer,
                patch("builtins.input") as acknowledge,
            ):
                team._pause_after_team_launch(degraded)
            if degraded and interactive and explorer and not opt_out:
                acknowledge.assert_called_once_with("Press Enter to close...")
            else:
                acknowledge.assert_not_called()
            self.assertEqual(from_explorer.called, degraded and interactive and not opt_out)

    def test_explorer_detection_requires_the_batch_as_its_direct_command(self):
        launcher = team.ROOT / "windows" / "start_team.bat"
        for command, result, expected in (
            (f'cmd.exe /c ""{launcher}" "', 0, True),
            (f'"C:\\Windows\\System32\\cmd.exe" /c "{launcher}"', 0, True),
            (f'cmd.exe /k "{launcher}"', 0, False),
            ('cmd.exe /c "C:\\Scripts\\automation.bat"', 0, False),
            (f'cmd.exe /c "{launcher}"', 1, False),
        ):
            with (
                self.subTest(command=command, result=result),
                patch.object(team, "run_hidden", return_value=Mock(returncode=result, stdout=command)) as run,
            ):
                self.assertIs(team._is_explorer_team_launch(), expected)
            self.assertIn("$parent.Name -ne 'explorer.exe'", run.call_args.args[0][-1])

    def test_team_refuses_existing_listener_without_app_readiness(self):
        url = "http://127.0.0.1:18400"
        with (
            patch.object(team, "process_inventory", return_value=[]),
            patch.object(team, "_server_ready", return_value=False),
            patch.object(team, "_server_listening", return_value=True),
            patch.object(team.urllib.request, "urlopen") as page,
            patch.object(team.subprocess, "Popen") as popen,
            self.assertRaisesRegex(RuntimeError, "not ready for team startup"),
        ):
            team.start_team(url, {}, COMMANDS)
        page.assert_not_called()
        popen.assert_not_called()

    def test_wrapper_server_waits_for_ready_after_control_returns_success(self):
        url = "http://127.0.0.1:18401"
        with (
            patch.dict(team.os.environ, {"AICHAT_PORT": "18400"}),
            patch.object(team, "_server_ready", side_effect=[False, False, True]) as ready,
            patch.object(team, "_server_listening", return_value=False) as listening,
            patch.object(team, "run_hidden", return_value=Mock(returncode=0)) as control,
            patch.object(team.time, "sleep") as sleep,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(team._ensure_wrapper_server(["--port", "18401", "--", "--port", "18402"]), 0)
            self.assertEqual(team.os.environ["AICHAT_PORT"], "18401")
        warning = ready.call_args.args[1]
        self.assertEqual(ready.call_args_list, [call(url, warning)] * 3)
        listening.assert_called_once_with(url)
        self.assertEqual(control.call_args.args[0][-1], "start")
        sleep.assert_called_once_with(0.5)

    def test_registration_probe_distinguishes_outages_from_permanent_errors(self):
        url = "http://127.0.0.1:8300"
        for error, expected in (
            (TimeoutError(), ConnectionError),
            (HTTPError(url, 503, "Unavailable", {}, None), ConnectionError),
            (HTTPError(url, 403, "Forbidden", {}, None), RuntimeError),
            (HTTPError(url, 404, "Not found", {}, None), RuntimeError),
        ):
            with (
                self.subTest(error=error),
                patch.object(team.urllib.request, "urlopen", side_effect=error),
                self.assertRaises(expected),
            ):
                team.server_registrations(url, "test-token")

    def test_transient_registration_probe_failure_is_retried_after_launch(self):
        existing = {"claude", "antigravity"}
        registered = [
            existing, ConnectionError("temporary timeout"),
            set(COMMANDS), set(COMMANDS), set(COMMANDS),
        ]
        with (
            patch.object(team, "process_inventory", return_value=[]),
            patch.object(team, "find_conemu", return_value=None),
            patch.object(team, "server_session_token", return_value="test-token"),
            patch.object(team, "server_registrations", side_effect=registered),
            patch.object(team.subprocess, "Popen", return_value=Mock(poll=lambda: None)) as popen,
            patch.object(team.time, "sleep") as sleep,
            patch.object(team.webbrowser, "open") as browser,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            team.start_team("http://127.0.0.1:8300", {}, COMMANDS)
        popen.assert_called_once()
        sleep.assert_called_once_with(1)
        browser.assert_called_once_with("http://127.0.0.1:8300")

    def test_visible_wrapper_that_does_not_register_cannot_report_success(self):
        wrapper = {"Name": "python.exe", "CommandLine": "python scripts/wrapper.py codex"}
        with (
            patch.object(team, "process_inventory", return_value=[wrapper]),
            patch.object(team, "find_conemu", return_value=None),
            patch.object(team, "server_session_token", return_value="test-token"),
            patch.object(team, "server_registrations", return_value={"claude", "antigravity"}),
            patch.object(team.time, "monotonic", side_effect=[0, 1, 16]),
            patch.object(team.time, "sleep"),
            patch.object(team.subprocess, "Popen", return_value=Mock(poll=lambda: None)) as popen,
            patch.object(team.webbrowser, "open") as browser,
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            with self.assertRaisesRegex(RuntimeError, "No registration was confirmed"):
                team.start_team("http://127.0.0.1:8300", {}, COMMANDS)
        popen.assert_called_once()
        self.assertNotIn("started and registered", output.getvalue())
        browser.assert_not_called()

    def test_registration_endpoint_reports_active_types_by_stored_base(self):
        with patch.object(app, "registry", Mock(**{"get_all.return_value": {
            "custom-id": {"base": "codex", "state": "active"},
            "codex-2": {"base": "codex", "state": "active"},
            "claude": {"base": "claude", "state": "pending"},
        }})):
            self.assertEqual(asyncio.run(app.get_launcher_registrations()),
                             {"registered_bases": ["codex"]})

    @unittest.skipUnless(sys.platform == "win32", "requires native msvcrt locking")
    def test_startup_lock_rejects_overlap_and_releases(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(team.tempfile, "gettempdir", return_value=folder):
            with team.startup_lock():
                with self.assertRaisesRegex(RuntimeError, "Another team launcher"):
                    with team.startup_lock():
                        self.fail("overlapping launcher acquired lock")
            with team.startup_lock():
                pass


if __name__ == "__main__":
    unittest.main()
