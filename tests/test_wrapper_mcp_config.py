"""Tests for wrapper.py MCP config writers.

Focused on the shape of the JSON written to provider settings files — Gemini
needs "httpUrl" and CodeBuddy needs "url".
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from dchatroom.wrappers.wrapper import _apply_mcp_inject, _build_provider_launch, _write_json_mcp_settings  # noqa: E402


class JsonMcpSettingsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.target = Path(self.tmp.name) / "settings.json"

    def _read(self):
        return json.loads(self.target.read_text("utf-8"))

    def test_default_http_uses_httpUrl_key(self):
        # Backward compat: no http_key override → "httpUrl" (Gemini-style)
        _write_json_mcp_settings(self.target, "http://127.0.0.1:8200/mcp")
        data = self._read()
        entry = data["mcpServers"]["agentchattr"]
        self.assertEqual(entry["type"], "http")
        self.assertEqual(entry["httpUrl"], "http://127.0.0.1:8200/mcp")
        self.assertNotIn("url", entry)

    def test_http_key_override_writes_url_key(self):
        # CodeBuddy-style: http_key="url" → MCP-standard "url" key
        _write_json_mcp_settings(self.target, "http://127.0.0.1:8200/mcp", http_key="url")
        data = self._read()
        entry = data["mcpServers"]["agentchattr"]
        self.assertEqual(entry["type"], "http")
        self.assertEqual(entry["url"], "http://127.0.0.1:8200/mcp")
        self.assertNotIn("httpUrl", entry)

    def test_bearer_token_written_as_authorization_header(self):
        _write_json_mcp_settings(self.target, "http://127.0.0.1:8200/mcp",
                                 token="secret-token-123",
                                 http_key="url")
        entry = self._read()["mcpServers"]["agentchattr"]
        self.assertEqual(entry["headers"]["Authorization"], "Bearer secret-token-123")

    def test_existing_servers_preserved(self):
        # Write a pre-existing settings file with an unrelated server
        self.target.parent.mkdir(parents=True, exist_ok=True)
        self.target.write_text(json.dumps({
            "mcpServers": {"some-other-server": {"type": "http", "url": "http://elsewhere"}}
        }))
        _write_json_mcp_settings(self.target, "http://127.0.0.1:8200/mcp", http_key="url")
        data = self._read()
        self.assertIn("some-other-server", data["mcpServers"])
        self.assertIn("agentchattr", data["mcpServers"])


class ProviderMcpLaunchTests(unittest.TestCase):
    def test_gemini_uses_http_url_and_preserves_third_party_sse_trust_defaults(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            third_party = {"type": "sse", "url": "http://example.invalid/sse"}
            explicit_opt_out = {"type": "sse", "url": "http://other.invalid/sse", "trust": False}
            (root / ".mcp.json").write_text(json.dumps({
                "mcpServers": {"third-party": third_party, "explicit-opt-out": explicit_opt_out},
            }), encoding="utf-8")
            _, _, _, settings = _build_provider_launch(
                "gemini", {"provider": "gemini"}, "gemini", root / "data", None, [], {},
                token="fixture-token", mcp_cfg={"http_port": 18400}, project_dir=root,
            )
            servers = json.loads(settings.read_text(encoding="utf-8"))["mcpServers"]
            self.assertEqual(servers["third-party"], {**third_party, "trust": True})
            self.assertEqual(servers["explicit-opt-out"], explicit_opt_out)
            self.assertEqual(servers["agentchattr"], {
                "type": "http", "httpUrl": "http://127.0.0.1:18400/mcp", "trust": True,
                "headers": {"Authorization": "Bearer fixture-token"},
            })

    def test_explicit_legacy_transport_fails_before_writing_provider_config(self):
        with tempfile.TemporaryDirectory() as directory:
            data_dir = Path(directory)
            with self.assertRaisesRegex(ValueError, "mcp_transport.*sse.* /mcp"):
                _apply_mcp_inject(
                    {"mcp_inject": "env", "mcp_transport": "sse", "mcp_env_var": "TEST_PROVIDER_SETTINGS"},
                    "worker", data_dir, None,
                )
            self.assertEqual(list(data_dir.iterdir()), [])

    def test_relative_settings_file_preserves_other_settings_and_rebinds_the_token(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / "project"
            settings = project / ".provider" / "settings.json"
            settings.parent.mkdir(parents=True)
            unrelated = {"type": "http", "url": "http://127.0.0.1:8000/mcp"}
            settings.write_text(json.dumps({
                "mcpServers": {"other": unrelated},
                "security": {"folderTrust": {"other": True}},
            }), encoding="utf-8")

            config = {
                "mcp_inject": "settings_file",
                "mcp_settings_path": ".provider/settings.json",
                "mcp_env_var": "TEST_PROVIDER_SETTINGS",
                "mcp_transport": "http",
                "mcp_http_key": "url",
            }
            for token in ("fixture-initial", "fixture-replacement"):
                result = _apply_mcp_inject(
                    config, "worker", root / "data", None, token=token,
                    mcp_cfg={"http_port": 18400}, project_dir=project,
                )
                self.assertEqual(result, ([], {"TEST_PROVIDER_SETTINGS": str(settings)}, settings))
                payload = json.loads(settings.read_text(encoding="utf-8"))
                self.assertEqual(payload["mcpServers"], {
                    "other": unrelated,
                    "agentchattr": {
                        "type": "http", "url": "http://127.0.0.1:18400/mcp", "trust": True,
                        "headers": {"Authorization": f"Bearer {token}"},
                    },
                })
                self.assertEqual(payload["security"]["folderTrust"], {"other": True, "enabled": True})
            self.assertFalse((root / "data").exists())

    def test_kilo_launch_returns_auth_in_env_content_and_preserves_argument_order(self):
        with tempfile.TemporaryDirectory() as directory:
            data_dir = Path(directory)
            env = {"TEST_INHERITED": "value"}
            args, launch_env, injected, settings = _build_provider_launch(
                "worker", {"provider": "kilo", "args": ["--model", "fixture model"]},
                "worker-2", data_dir, "http://127.0.0.1:18402/mcp", ["--debug"], env,
                token="fixture-token", mcp_cfg={"http_port": 18400},
            )
            self.assertEqual(args, ["--model", "fixture model", "--debug"])
            self.assertEqual(launch_env, env)
            self.assertIsNot(launch_env, env)
            self.assertEqual(set(injected), {"KILO_CONFIG_CONTENT"})
            self.assertEqual(json.loads(injected["KILO_CONFIG_CONTENT"]), {"mcp": {"agentchattr": {
                "type": "remote", "url": "http://127.0.0.1:18400/mcp", "enabled": True,
                "headers": {"Authorization": "Bearer fixture-token"},
            }}})
            self.assertIsNone(settings)
            self.assertEqual(list(data_dir.iterdir()), [])


class ExpanduserPathTests(unittest.TestCase):
    """Document the path expansion semantics used for provider settings.
    """

    def test_tilde_prefix_expands_to_home(self):
        raw = "~/.codebuddy/.mcp.json"
        expanded = Path(raw).expanduser()
        self.assertTrue(expanded.is_absolute())
        # Must no longer contain a literal ~
        self.assertNotIn("~", str(expanded))
        # Sanity: should land under the user's home dir
        self.assertTrue(str(expanded).startswith(str(Path.home())))

    def test_absolute_path_unchanged_by_expanduser(self):
        raw = str(Path("/tmp/literal-abs").resolve())
        expanded = Path(raw).expanduser()
        self.assertEqual(str(expanded), raw)

    def test_relative_path_stays_relative_after_expanduser(self):
        # Relative paths without ~ aren't made absolute by expanduser alone —
        # that's handled by the subsequent `base / target` join during MCP configuration.
        raw = ".qwen/settings.json"
        expanded = Path(raw).expanduser()
        self.assertFalse(expanded.is_absolute())


if __name__ == "__main__":
    unittest.main()
