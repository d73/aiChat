"""Exercise wrapper platform delegation without starting an agent."""

from contextlib import contextmanager
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import wrapper


class WrapperPlatformTests(unittest.TestCase):
    @contextmanager
    def launch_fixture(self, platform, bridge_env, *, tuning=None):
        backends = {
            name: SimpleNamespace(run_agent=Mock(), get_activity_checker=Mock())
            for name in ("wrapper_windows", "wrapper_unix", "wrapper_pty")
        }
        argv = ["wrapper.py", "worker", "--name", "requested", "--no-restart", "--", "--fixture"]
        config = {
            "server": {"port": 18400},
            "agents": {"worker": {
                "command": "fake-cli", "provider": "claude", "activity_profile": "kimi",
                "cwd": ".", "strip_env": ["STRIP_FIXTURE"],
                **(tuning or {}),
            }},
        }
        assignment = {"name": "registered", "token": "fixture-token", "base": "worker", "slot": 1}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with (
                patch.object(wrapper, "ROOT", root),
                patch.object(wrapper, "sys", SimpleNamespace(platform=platform, argv=argv, exit=sys.exit)),
                patch.dict(sys.modules, backends),
                patch.dict(os.environ, {"STRIP_FIXTURE": "value", **bridge_env}, clear=True),
                patch("config_loader.load_config", return_value=config),
                patch.object(wrapper, "_register_at_startup", return_value=assignment) as register,
                patch.object(wrapper.shutil, "which", return_value="fake-cli"),
                patch.object(wrapper.threading, "Thread"),
                patch("urllib.request.urlopen") as urlopen,
                patch("builtins.print"),
            ):
                yield root, backends, register, urlopen

    def test_entry_point_delegates_windows_unix_and_pty_arguments(self):
        bridge_env = {"TERMGRID_BRIDGE_PORT": "18401", "TERMGRID_BRIDGE_TOKEN": "fixture-bridge"}
        cases = (
            ("win32", {}, "wrapper_windows", {"enter_backend": "console_input", "inject_delay": 0.3}),
            ("darwin", {}, "wrapper_unix", {"enter_backend": "fixture", "inject_delay": 0.7}),
            ("linux", {}, "wrapper_unix", {}),
            ("win32", bridge_env, "wrapper_pty", {"enter_backend": "fixture", "inject_delay": 0.7}),
        )
        for platform, environment, selected, tuning in cases:
            with self.subTest(platform=platform, backend=selected):
                with self.launch_fixture(platform, environment, tuning=tuning) as (
                    root, backends, register, urlopen,
                ):
                    wrapper.main()

                register.assert_called_once_with(18400, "worker", None, "requested", role=None, color=None)
                urlopen.assert_called_once()
                request = urlopen.call_args.args[0]
                self.assertEqual(request.full_url, "http://127.0.0.1:18400/api/deregister/registered")
                self.assertEqual(request.get_method(), "POST")

                for name, backend in backends.items():
                    if name != selected:
                        backend.run_agent.assert_not_called()
                        backend.get_activity_checker.assert_not_called()

                backend = backends[selected]
                backend.run_agent.assert_called_once()
                kwargs = backend.run_agent.call_args.kwargs
                self.assertEqual(kwargs["command"], "fake-cli")
                self.assertEqual(kwargs["extra_args"], [
                    "--mcp-config", str(root / "data" / "provider-config" / "registered-mcp.json"), "--fixture",
                ])
                self.assertEqual(kwargs["queue_file"], root / "data" / "registered_queue.jsonl")
                self.assertEqual(kwargs["cwd"], ".")
                self.assertEqual(kwargs["agent"], "worker")
                self.assertTrue(kwargs["no_restart"])
                self.assertEqual(kwargs["env"], environment)
                self.assertEqual(kwargs["inject_env"], {})
                self.assertEqual(set(kwargs["strip_env"]), {"STRIP_FIXTURE", "CLAUDECODE"})
                self.assertEqual(kwargs["pid_holder"], [None])
                self.assertEqual(kwargs["inject_delay"], tuning.get("inject_delay", 0.3))
                self.assertTrue(callable(kwargs["start_watcher"]))
                expected_extras = {
                    "wrapper_windows": {"enter_backend"},
                    "wrapper_unix": {"session_name"},
                    "wrapper_pty": {"enter_backend", "set_activity_checker", "activity_agent", "trigger_flag"},
                }
                self.assertEqual(set(kwargs) - {
                    "command", "extra_args", "cwd", "env", "queue_file", "agent", "no_restart",
                    "start_watcher", "strip_env", "pid_holder", "inject_env", "inject_delay",
                }, expected_extras[selected])

                if platform == "win32":
                    self.assertEqual(kwargs["enter_backend"], tuning["enter_backend"])
                if selected == "wrapper_windows":
                    backend.get_activity_checker.assert_called_once_with(
                        kwargs["pid_holder"], agent_name="kimi", trigger_flag=[False],
                    )
                    self.assertIs(backend.get_activity_checker.call_args.args[0], kwargs["pid_holder"])
                elif selected == "wrapper_unix":
                    self.assertEqual(kwargs["session_name"], "agentchattr-registered")
                    backend.get_activity_checker.assert_called_once_with(
                        kwargs["session_name"], trigger_flag=[False], provider="claude", agent_name="kimi",
                    )
                else:
                    backend.get_activity_checker.assert_not_called()
                    self.assertEqual(kwargs["activity_agent"], "kimi")
                    self.assertEqual(kwargs["trigger_flag"], [False])
                    self.assertTrue(callable(kwargs["set_activity_checker"]))

    def test_incomplete_or_unsupported_bridge_never_delegates(self):
        cases = (
            ("win32", {"TERMGRID_BRIDGE_PORT": "18401"}),
            ("win32", {"TERMGRID_BRIDGE_TOKEN": "fixture-bridge"}),
            ("linux", {"TERMGRID_BRIDGE_PORT": "18401", "TERMGRID_BRIDGE_TOKEN": "fixture-bridge"}),
        )
        for platform, environment in cases:
            with self.subTest(platform=platform, bridge_fields=tuple(environment)):
                with self.launch_fixture(platform, environment) as (_, backends, register, _):
                    with self.assertRaisesRegex(RuntimeError, "Incomplete or unsupported termgrid PTY bridge"):
                        wrapper.main()

                register.assert_called_once()
                for backend in backends.values():
                    backend.run_agent.assert_not_called()
                    backend.get_activity_checker.assert_not_called()
