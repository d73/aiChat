"""Exercise wrapper platform delegation without starting an agent."""

from contextlib import contextmanager
import io
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
import urllib.error
from unittest.mock import Mock, patch

from dchatroom.wrappers import wrapper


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
                patch.dict(sys.modules, {
                    f"dchatroom.wrappers.{name}": backend for name, backend in backends.items()
                }),
                patch.dict(os.environ, {"STRIP_FIXTURE": "value", **bridge_env}, clear=True),
                patch("dchatroom.common.config_loader.load_config", return_value=config),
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

    def test_invalid_bridge_fails_before_registration(self):
        cases = (
            ("win32", {"TERMGRID_BRIDGE_PORT": "18401"}, RuntimeError, "Incomplete or unsupported"),
            ("win32", {"TERMGRID_BRIDGE_TOKEN": "fixture-bridge"}, RuntimeError, "Incomplete or unsupported"),
            ("linux", {"TERMGRID_BRIDGE_PORT": "18401", "TERMGRID_BRIDGE_TOKEN": "fixture-bridge"},
             RuntimeError, "Incomplete or unsupported"),
            ("win32", {"TERMGRID_BRIDGE_PORT": "not-a-port", "TERMGRID_BRIDGE_TOKEN": "fixture-bridge"},
             ValueError, "invalid literal"),
            ("win32", {"TERMGRID_BRIDGE_PORT": "65536", "TERMGRID_BRIDGE_TOKEN": "fixture-bridge"},
             ValueError, "port must be between"),
        )
        for platform, environment, exception, message in cases:
            with self.subTest(platform=platform, bridge_fields=tuple(environment)):
                with self.launch_fixture(platform, environment) as (_, backends, register, urlopen):
                    with self.assertRaisesRegex(exception, message):
                        wrapper.main()

                register.assert_not_called()
                urlopen.assert_not_called()
                for backend in backends.values():
                    backend.run_agent.assert_not_called()
                    backend.get_activity_checker.assert_not_called()

    def test_missing_provider_fails_before_registration(self):
        with self.launch_fixture("win32", {}) as (_, _, register, urlopen):
            wrapper.shutil.which.return_value = None
            with self.assertRaises(SystemExit) as raised:
                wrapper.main()

        self.assertEqual(raised.exception.code, 1)
        register.assert_not_called()
        urlopen.assert_not_called()

    def test_proxy_start_rejection_releases_registration(self):
        proxy = Mock()
        proxy.start.return_value = False
        with (
            self.launch_fixture("win32", {}, tuning={"mcp_inject": "proxy_flag"}) as (
                _, backends, register, urlopen,
            ),
            patch("dchatroom.wrappers.mcp_proxy.McpIdentityProxy", return_value=proxy),
            self.assertRaises(SystemExit) as raised,
        ):
            wrapper.main()

        self.assertEqual(raised.exception.code, 1)
        register.assert_called_once()
        proxy.start.assert_called_once()
        proxy.stop.assert_not_called()
        backends["wrapper_windows"].run_agent.assert_not_called()
        urlopen.assert_called_once()
        self.assertEqual(urlopen.call_args.args[0].full_url, "http://127.0.0.1:18400/api/deregister/registered")

    def test_interactive_shutdown_stops_the_proxy_after_retry_is_exhausted(self):
        proxy = Mock(url="http://127.0.0.1:18402")
        with (
            self.launch_fixture("win32", {}, tuning={"mcp_inject": "proxy_flag"}) as (
                _, _, _, urlopen,
            ),
            patch("dchatroom.wrappers.mcp_proxy.McpIdentityProxy", return_value=proxy),
        ):
            def unavailable(*_args, **_kwargs):
                proxy.stop.assert_not_called()
                raise urllib.error.HTTPError("http://127.0.0.1", 503, "fixture", {}, io.BytesIO())

            urlopen.side_effect = unavailable
            wrapper.main()

        self.assertEqual(urlopen.call_count, 2)
        proxy.stop.assert_called_once()

    def test_pty_preparation_and_runner_errors_release_registration_and_proxy(self):
        env = {"TERMGRID_BRIDGE_PORT": "18401", "TERMGRID_BRIDGE_TOKEN": "fixture-bridge"}
        for stage in ("prepare", "run"):
            with self.subTest(stage=stage):
                proxy = Mock(url="http://127.0.0.1:18402")
                error = RuntimeError(stage)
                with (
                    self.launch_fixture("win32", env, tuning={"mcp_inject": "proxy_flag"}) as (
                        _, backends, register, urlopen,
                    ),
                    patch("dchatroom.wrappers.mcp_proxy.McpIdentityProxy", return_value=proxy),
                    patch.object(wrapper, "_prepare_platform_launch", wraps=wrapper._prepare_platform_launch) as prepare,
                ):
                    if stage == "prepare":
                        prepare.side_effect = error
                    else:
                        backends["wrapper_pty"].run_agent.side_effect = error
                        proxy.stop.side_effect = OSError("proxy cleanup error")
                    with self.assertRaises(RuntimeError) as raised:
                        wrapper.main()

                self.assertIs(raised.exception, error)
                register.assert_called_once()
                proxy.start.assert_called_once()
                proxy.stop.assert_called_once()
                urlopen.assert_called_once()
                request = urlopen.call_args.args[0]
                self.assertEqual(request.full_url, "http://127.0.0.1:18400/api/deregister/registered")
                self.assertEqual(request.get_header("Authorization"), "Bearer fixture-token")
