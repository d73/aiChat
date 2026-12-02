import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

from dchatroom.server import app
from dchatroom.server import mcp_bridge
from dchatroom.server import server_runtime
from dchatroom.wrappers import wrapper_unix


class OpenPathTests(unittest.IsolatedAsyncioTestCase):
    async def test_platform_dispatch_for_files_and_directories(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            file = root / "file with spaces.txt"
            file.touch()
            for platform, file_command, directory_command in (
                ("win32", ["explorer", "/select,", str(file)], ["explorer", str(root)]),
                ("darwin", ["open", "-R", str(file)], ["open", str(root)]),
                ("linux", ["xdg-open", str(root)], ["xdg-open", str(root)]),
            ):
                with self.subTest(platform=platform), patch.object(app.sys, "platform", platform), \
                        patch("subprocess.Popen") as launch:
                    for path in (file, root):
                        response = await app.open_path({"path": str(path)})
                        self.assertEqual((response.status_code, json.loads(response.body)), (200, {"ok": True}))
                    self.assertEqual(launch.call_args_list, [call(file_command), call(directory_command)])

    async def test_validation_and_launch_error_responses(self):
        with tempfile.TemporaryDirectory() as directory, patch("subprocess.Popen") as launch:
            root = Path(directory).resolve()
            missing = root / "missing.txt"
            response = await app.open_path({})
            self.assertEqual((response.status_code, json.loads(response.body)), (400, {"error": "no path"}))
            response = await app.open_path({"path": str(missing)})
            self.assertEqual(response.status_code, 404)
            self.assertEqual(json.loads(response.body), {"error": "Path not found", "path": str(missing)})
            launch.assert_not_called()

            launch.side_effect = OSError("file manager unavailable")
            response = await app.open_path({"path": str(root)})
            self.assertEqual(response.status_code, 500)
            self.assertEqual(json.loads(response.body), {"error": "file manager unavailable", "path": str(root)})


class ProcessDispatchTests(unittest.TestCase):
    def test_git_probe_reads_stripped_stdout_with_hidden_flags_even_on_nonzero_exit(self):
        result = subprocess.CompletedProcess([], 1, stdout="  sample\n")
        with patch("subprocess.run", return_value=result) as run:
            self.assertEqual(app._git_probe("remote", "get-url", "origin"), "sample")
        run.assert_called_once_with(
            ["git", "remote", "get-url", "origin"],
            cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    def test_tmux_callers_keep_their_options_and_error_handling(self):
        with patch("subprocess.run", return_value=subprocess.CompletedProcess([], 1, stdout=b"")) as run:
            self.assertFalse(wrapper_unix._session_exists("sample"))
            self.assertIsNone(wrapper_unix._pane_id("sample"))
            run.side_effect = subprocess.TimeoutExpired("tmux", 2)
            check = wrapper_unix.get_activity_checker("sample", [True], pattern_store=Mock())
            self.assertTrue(check())
        self.assertEqual(run.call_args_list, [
            call(["tmux", "has-session", "-t", "sample"], capture_output=True),
            call(["tmux", "display-message", "-p", "-t", "sample", "#{pane_id}"],
                 capture_output=True, timeout=5.0),
            call(["tmux", "capture-pane", "-t", "sample", "-p"], capture_output=True, timeout=2),
        ])


class BackgroundLoopTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        # Configure real disposable stores, but capture both daemon targets for
        # synchronous tests so no production thread, server or timer starts.
        state_names = ("store", "rules", "summaries", "jobs", "schedules", "router",
                       "agents", "registry", "session_store", "session_engine", "job_watchdog", "config")
        self.enterContext(patch.multiple(app, **{name: getattr(app, name) for name in state_names}))
        self.maintain = self.enterContext(patch.object(app, "maintain"))
        self.dispatch = self.enterContext(patch.object(app, "_dispatch_due_schedules"))
        with (
            patch.object(app, "_install_security_middleware"),
            patch.object(app, "_load_settings"),
            patch.object(app, "_load_hats"),
            patch("dchatroom.server.idle_shutdown.from_config", return_value=Mock(grace_seconds=30)) as idle_factory,
            patch.object(server_runtime.threading, "Thread") as thread,
        ):
            app.configure({"server": {"data_dir": str(self.root)}})
        self.assertEqual(len(thread.call_args_list), 2)
        self.assertEqual(thread.return_value.start.call_count, 2)
        self.assertTrue(all(item.kwargs["daemon"] for item in thread.call_args_list))
        self.maintain.assert_called_once()
        self.maintain.reset_mock()
        self.background, self.scheduler = [item.kwargs["target"] for item in thread.call_args_list]
        self.idle = idle_factory.return_value

    def test_recovery_expiry_dispatch_and_shutdown_keep_their_order_and_cadence(self):
        flag = self.root / "sample_recovered"
        flag.write_text("sample\n", encoding="utf-8")
        self.idle.check.side_effect = [False, False, True]
        activity = {"sample": True}
        runner_clock = Mock()
        runner_clock.sleep.side_effect = [None, None, None, AssertionError("shutdown did not stop loop")]
        runner_clock.monotonic.side_effect = [100, 100, 3700, 3701, 7300]
        room_clock = Mock()
        room_clock.monotonic.side_effect = [100, 1000, 1001]
        operations = Mock()
        operations.attach_mock(self.maintain, "rotate")
        with (
            patch.object(server_runtime, "time", runner_clock),
            patch.object(app, "time", room_clock),
            patch.object(app, "_expire_crashed_agents", return_value=set()) as expire,
            patch.object(app, "_event_loop", None),
            patch.object(app, "_shutdown_hook", new_callable=Mock) as shutdown,
            patch.object(app, "ws_clients", set()),
            patch.object(app, "agents") as agents,
            patch.object(app.job_watchdog, "prune_receipts", side_effect=OSError("disk busy")) as prune,
            patch.object(app.job_watchdog, "tick", side_effect=[OSError("watchdog busy"), None]) as tick,
            patch.object(app.store, "add") as add,
            patch.object(mcp_bridge, "_presence", {"sample": 100}),
            patch.object(mcp_bridge, "_activity", activity),
            patch.object(mcp_bridge, "_activity_ts", {"sample": 100}),
            patch.object(mcp_bridge, "_renamed_from", set()),
            patch.object(mcp_bridge, "is_needs_input", return_value=False),
        ):
            agents.dispatch_proposal_writers.side_effect = [OSError("queue unavailable"), None]
            for name, operation in (
                ("prune", prune), ("expire", expire), ("proposals", agents.dispatch_proposal_writers),
                ("invitations", agents.dispatch_job_invitations), ("watchdog", tick), ("shutdown", shutdown),
            ):
                operations.attach_mock(operation, name)
            with self.assertLogs(app.log, "ERROR") as logs:
                self.background()

        self.assertEqual(runner_clock.sleep.call_args_list, [call(3)] * 3)
        self.assertEqual([item[0] for item in operations.mock_calls], [
            "expire", "proposals", "invitations", "watchdog",
            "rotate", "prune", "expire", "proposals", "invitations", "watchdog",
            "expire", "shutdown",
        ])
        self.assertEqual([record.getMessage() for record in logs.records], [
            "Could not dispatch pending proposal requests",
            "Active Job watchdog check failed",
            "Could not clean up acknowledged Job watchdog wakes",
        ])
        self.assertEqual(expire.call_args_list, [call(100), call(1000), call(1001)])
        self.assertFalse(flag.exists())
        self.assertEqual(add.call_count, 2)
        self.assertIn("sample interrupted", add.call_args_list[0].args[1])
        self.assertEqual(add.call_args_list[1].args, ("sample", "sample disconnected"))
        self.assertEqual(activity, {"sample": False})
        self.assertEqual(self.idle.check.call_args_list, [
            call(0, 1, 100, scheduled_work=False),
            call(0, 0, 1000, scheduled_work=False),
            call(0, 0, 1001, scheduled_work=False),
        ])
        self.assertEqual(agents.dispatch_job_invitations.call_args_list, [call(app.jobs)] * 2)
        shutdown.assert_called_once_with()

    def test_scheduler_polls_every_thirty_seconds_and_recovers_after_failure(self):
        clock = Mock()
        clock.sleep.side_effect = [None, None, StopIteration]
        self.dispatch.side_effect = [OSError("temporary"), None]
        with (
            patch.object(server_runtime, "time", clock),
            self.assertLogs(app.log, "ERROR"),
            self.assertRaises(StopIteration),
        ):
            self.scheduler()
        self.assertEqual(clock.sleep.call_args_list, [call(30)] * 3)
        self.assertEqual(self.dispatch.call_count, 2)
