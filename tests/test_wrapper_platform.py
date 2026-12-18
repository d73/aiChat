"""Exercise wrapper platform delegation without starting an agent."""

from contextlib import chdir, contextmanager
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
import urllib.error
from unittest.mock import Mock, patch

from aichat.wrappers import wrapper


class WrapperPlatformTests(unittest.TestCase):
    def test_inherit_cwd_after_separator_is_forwarded_to_the_provider(self):
        args, extra = wrapper._parse_wrapper_args(["worker"], ["worker", "--", "--inherit-cwd"])
        self.assertFalse(args.inherit_cwd)
        self.assertEqual(extra, ["--inherit-cwd"])

    @contextmanager
    def launch_fixture(self, platform, bridge_env, *, tuning=None):
        backends = {
            name: SimpleNamespace(run_agent=Mock(), get_activity_checker=Mock())
            for name in ("wrapper_windows", "wrapper_unix")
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
                    f"aichat.wrappers.{name}": backend for name, backend in backends.items()
                }),
                patch.dict(os.environ, {"STRIP_FIXTURE": "value", **bridge_env}, clear=True),
                patch("aichat.common.config_loader.load_config", return_value=config),
                patch.object(wrapper, "_register_at_startup", return_value=assignment) as register,
                patch.object(wrapper.shutil, "which", return_value="fake-cli"),
                patch.object(wrapper.threading, "Thread"),
                patch("urllib.request.urlopen") as urlopen,
                patch("builtins.print"),
            ):
                yield root, backends, register, urlopen

    def test_entry_point_delegates_windows_and_unix_arguments(self):
        cases = (
            ("win32", {}, "wrapper_windows", {"enter_backend": "console_input", "inject_delay": 0.3}),
            ("darwin", {}, "wrapper_unix", {"enter_backend": "fixture", "inject_delay": 0.7}),
            ("linux", {}, "wrapper_unix", {}),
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
                    "--mcp-config", str(root / "config" / "provider-config" / "registered-mcp.json"), "--fixture",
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
                }
                self.assertEqual(set(kwargs) - {
                    "command", "extra_args", "cwd", "env", "queue_file", "agent", "no_restart", "room_port",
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
                    self.assertEqual(kwargs["session_name"], "aichat-registered")
                    backend.get_activity_checker.assert_called_once_with(
                        kwargs["session_name"], trigger_flag=[False], provider="claude", agent_name="kimi",
                    )

    def test_inherited_cwd_keeps_two_instances_in_their_own_projects(self):
        cases = (
            ("win32", {}, "wrapper_windows"),
            ("darwin", {}, "wrapper_unix"),
            ("linux", {}, "wrapper_unix"),
        )
        for platform, environment, selected in cases:
            with self.subTest(platform=platform, backend=selected):
                with self.launch_fixture(platform, environment) as (root, backends, register, _):
                    runner = backends[selected].run_agent
                    for slot, name in enumerate(("first", "second"), start=1):
                        project = root / f"{name} project"
                        project.mkdir()
                        (project / ".mcp.json").write_text(json.dumps({
                            "mcpServers": {
                                name: {"command": "fixture-mcp"},
                                "aichat": {"url": "https://fixture.invalid"},
                            },
                        }), encoding="utf-8")
                        register.return_value = {
                            "name": name, "token": f"fixture-{name}", "base": "worker", "slot": slot,
                        }
                        wrapper.sys.argv[:] = [
                            "wrapper.py", "worker", "--name", name, "--inherit-cwd", "--", "--fixture",
                        ]
                        with chdir(project):
                            wrapper.main()

                        launch = runner.call_args.kwargs
                        self.assertEqual(launch["cwd"], project.resolve())
                        self.assertEqual(launch["queue_file"], root / "data" / f"{name}_queue.jsonl")
                        config_path = root / "config" / "provider-config" / f"{name}-mcp.json"
                        self.assertEqual(launch["extra_args"], ["--mcp-config", str(config_path), "--fixture"])
                        servers = json.loads(config_path.read_text("utf-8"))["mcpServers"]
                        self.assertEqual(set(servers), {name, "aichat"})
                        self.assertEqual(servers["aichat"]["headers"], {
                            "Authorization": f"Bearer fixture-{name}",
                        })

                    first_config = root / "config" / "provider-config" / "first-mcp.json"
                    self.assertIn("first", json.loads(first_config.read_text("utf-8"))["mcpServers"])

    def test_inherited_cwd_is_reused_when_project_settings_are_rewritten(self):
        tuning = {
            "provider": "gemini",
            "mcp_inject": "settings_file",
            "mcp_settings_path": ".fixture/settings.json",
        }
        with self.launch_fixture("win32", {}, tuning=tuning) as (root, backends, _, urlopen):
            project = root / "pane project"
            project.mkdir()
            trust_path = root / "trust.json"
            settings_path = project / ".fixture" / "settings.json"

            def run(**launch):
                self.assertEqual(launch["cwd"], project.resolve())
                self.assertTrue(settings_path.is_file())
                heartbeat = wrapper.threading.Thread.call_args_list[0].kwargs["target"]
                urlopen.side_effect = [
                    urllib.error.HTTPError("http://127.0.0.1", 409, "fixture", {}, io.BytesIO()),
                    Mock(),
                ]
                with (
                    chdir(root),
                    patch.object(wrapper, "_register_instance", return_value={
                        "name": "registered", "token": "fixture-replacement",
                    }),
                    patch.object(wrapper.time, "sleep", side_effect=InterruptedError),
                    self.assertRaises(InterruptedError),
                ):
                    heartbeat()

            backends["wrapper_windows"].run_agent.side_effect = run
            wrapper.sys.argv.insert(4, "--inherit-cwd")
            with chdir(project), patch.dict(os.environ, {"GEMINI_CLI_TRUSTED_FOLDERS_PATH": str(trust_path)}):
                wrapper.main()

            self.assertFalse((root / ".fixture").exists())
            self.assertEqual(json.loads(trust_path.read_text("utf-8")), {str(project.resolve()): "TRUST_FOLDER"})
            servers = json.loads(settings_path.read_text("utf-8"))["mcpServers"]
            self.assertEqual(servers["aichat"]["headers"], {
                "Authorization": "Bearer fixture-replacement",
            })

    def test_invalid_bridge_fails_before_registration(self):
        cases = (
            ("win32", {"TERMGRID_BRIDGE_PORT": "", "TERMGRID_BRIDGE_TOKEN": ""}, RuntimeError,
             "Incomplete or unsupported"),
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
            patch("aichat.wrappers.mcp_proxy.McpIdentityProxy", return_value=proxy),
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
            patch("aichat.wrappers.mcp_proxy.McpIdentityProxy", return_value=proxy),
        ):
            def unavailable(*_args, **_kwargs):
                proxy.stop.assert_not_called()
                raise urllib.error.HTTPError("http://127.0.0.1", 503, "fixture", {}, io.BytesIO())

            urlopen.side_effect = unavailable
            wrapper.main()

        self.assertEqual(urlopen.call_count, 2)
        proxy.stop.assert_called_once()

    def test_termgrid_uses_only_authenticated_managed_runner(self):
        env = {"TERMGRID_BRIDGE_PORT": "18401", "TERMGRID_BRIDGE_TOKEN": "fixture-bridge"}
        config = {"server": {"port": 18400}, "agents": {"claude": {"command": "claude"}}}
        with (
            self.launch_fixture("win32", env) as (_, backends, register, _),
            patch("aichat.common.config_loader.load_config", return_value=config),
            patch("aichat.wrappers.mcp_proxy.McpIdentityProxy", return_value=Mock(url="http://127.0.0.1:18402")),
            patch("aichat.wrappers.managed.run_managed") as run,
            patch.object(wrapper, "_prepare_platform_launch") as standalone,
        ):
            wrapper.sys.argv = ["wrapper.py", "claude", "--managed-runtime", "--inherit-cwd"]
            wrapper.main()
            register.assert_called_once()
            run.assert_called_once()
            standalone.assert_not_called()
            for backend in backends.values():
                backend.run_agent.assert_not_called()

    def test_manual_launch_inside_termgrid_shell_is_standalone(self):
        with self.launch_fixture("win32", {"TERMGRID_PANE_ID": "shell-1"}) as (_, backends, register, _):
            wrapper.main()
            register.assert_called_once()
            backends["wrapper_windows"].run_agent.assert_called_once()

    def test_termgrid_cannot_fall_back_to_standalone(self):
        env = {"TERMGRID_BRIDGE_PORT": "18401", "TERMGRID_BRIDGE_TOKEN": "fixture-bridge"}
        for environment, flag in ((env, False), ({}, True)):
            with self.launch_fixture("win32", environment) as (_, backends, register, _):
                if flag:
                    wrapper.sys.argv.insert(2, "--managed-runtime")
                with self.assertRaisesRegex(ValueError, "managed protocol"):
                    wrapper.main()
                register.assert_not_called()
                for backend in backends.values():
                    backend.run_agent.assert_not_called()

    def test_runner_errors_release_registration_and_proxy(self):
        env = {}
        for stage in ("prepare", "run"):
            with self.subTest(stage=stage):
                proxy = Mock(url="http://127.0.0.1:18402")
                error = RuntimeError(stage)
                with (
                    self.launch_fixture("win32", env, tuning={"mcp_inject": "proxy_flag"}) as (
                        _, backends, register, urlopen,
                    ),
                    patch("aichat.wrappers.mcp_proxy.McpIdentityProxy", return_value=proxy),
                    patch.object(wrapper, "_prepare_platform_launch", wraps=wrapper._prepare_platform_launch) as prepare,
                ):
                    if stage == "prepare":
                        prepare.side_effect = error
                    else:
                        backends["wrapper_windows"].run_agent.side_effect = error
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
