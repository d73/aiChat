"""Tests for DCHATROOM_* env var overrides in config_loader.

These tests exercise load_config() directly (not through run.py) because
wrappers also call load_config(), and the core guarantee is that the
same env vars produce the same config regardless of entry point.
"""

import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from dchatroom.common import config_loader, role_labels  # noqa: E402


ENV_VARS = [
    "DCHATROOM_DATA_DIR",
    "DCHATROOM_PORT",
    "DCHATROOM_MCP_HTTP_PORT",
    "DCHATROOM_UPLOAD_DIR",
]


class ConfigOverrideTests(unittest.TestCase):
    def setUp(self):
        # Snapshot and clear all override env vars so tests don't interfere.
        self._saved = {k: os.environ.get(k) for k in ENV_VARS}
        for k in ENV_VARS:
            os.environ.pop(k, None)

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_no_env_vars_uses_config_toml_values(self):
        config = config_loader.load_config(ROOT)
        self.assertEqual(config["server"]["port"], 8338)
        self.assertEqual(config["server"]["data_dir"], "./data")
        self.assertEqual(config["mcp"]["http_port"], 8238)
        self.assertNotIn("sse_port", config["mcp"])

    def test_role_groups_are_local_and_validate_normalized_labels(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "config.toml").write_text('[role_groups]\nleaders = ["Ignored"]\n', encoding="utf-8")
        self.assertNotIn("role_groups", config_loader.load_config(root))
        local = root / "config.local.toml"
        leaders = ["Orchestrator", "Architect", "Reviewer", "Security Lead", "UX Lead"]
        local.write_text(f'[role_groups]\nleaders = {leaders!r}\nworkers = ["Builder", "QA"]\n',
                         encoding="utf-8")
        self.assertEqual(config_loader.load_config(root)["role_groups"],
                         {"leaders": leaders, "workers": ["Builder", "QA"]})
        for contents in (
            'role_groups = true',
            '[role_groups]\nleaders = "Reviewer"',
            '[role_groups]\nleaders = ["Reviewer"]\nworkers = [" Ｒｅｖｉｅｗｅｒ "]',
            '[role_groups]\nleaders = ["All"]',
            '[role_groups]\nworkers = ["leader"]',
            '[role_groups]\nguests = ["Observer"]',
        ):
            with self.subTest(contents=contents):
                local.write_text(contents, encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "role_groups"):
                    config_loader.load_config(root)

    def test_builtin_group_parity_preserves_exact_mention_alias(self):
        role_labels.configure_role_groups({})
        self.addCleanup(role_labels.configure_role_groups, None)
        for role, expected_group in (
            ("Leader", ("leaders", "Leaders")),
            ("Ｌｅａｄｅｒ", ("leaders", "Leaders")),
            ("Worker", ("workers", "Workers")),
            ("Ｗｏｒｋｅｒ", ("workers", "Workers")),
        ):
            with self.subTest(role=role):
                exact = role_labels.mention_role(role)
                memberships = role_labels.role_memberships(role)
                self.assertEqual(memberships, tuple(dict.fromkeys((exact, expected_group))))
                self.assertEqual(role_labels.rule_audience(role), (expected_group[0],))
                self.assertEqual(role_labels.matches_leader_grant(role, None), expected_group[0] == "leaders")

    def test_saved_custom_labels_cannot_claim_reserved_group_mentions(self):
        role_labels.configure_role_groups({"leaders": ["Reviewer"], "workers": ["QA"]})
        self.addCleanup(role_labels.configure_role_groups, None)
        for role, reserved_alias in (("-Leaders-", "leaders"), ("-Workers-", "workers")):
            with self.subTest(role=role):
                self.assertEqual(role_labels.mention_role(role)[0], reserved_alias)
                self.assertEqual(role_labels.role_memberships(role), ())
                self.assertEqual(role_labels.rule_audience(role), (role.casefold(),))
                self.assertFalse(role_labels.is_leader_role(role))

    def test_role_group_startup_log_identifies_the_effective_mapping(self):
        self.addCleanup(role_labels.configure_role_groups, None)

        def recorded_policy(settings):
            with self.assertLogs(role_labels.role_audit_log, level="INFO") as logs:
                role_labels.configure_role_groups(settings)
            message, digest = logs.records[0].getMessage().removesuffix(")").split(" (sha256=")
            policy = message.removeprefix("Effective role groups: ")
            self.assertEqual(digest, hashlib.sha256(policy.encode("utf-8")).hexdigest())
            return json.loads(policy), digest

        original, original_digest = recorded_policy({"leaders": ["Reviewer", "Architect"], "workers": ["QA"]})
        equivalent, equivalent_digest = recorded_policy({"workers": ["QA"], "leaders": ["architect", " Ｒｅｖｉｅｗｅｒ "]})
        moved, moved_digest = recorded_policy({"leaders": ["Architect", "QA"], "workers": ["Reviewer"]})
        self.assertEqual(original, {
            "leader": "leaders", "leaders": "leaders", "worker": "workers", "workers": "workers",
            "reviewer": "leaders", "architect": "leaders", "qa": "workers",
        })
        self.assertEqual(equivalent, original)
        self.assertEqual(equivalent_digest, original_digest)
        self.assertEqual(moved["reviewer"], "workers")
        self.assertNotEqual(moved_digest, original_digest)

    def test_port_resolution_with_partial_config(self):
        self.assertEqual(config_loader.configured_port({}), 8338)
        self.assertEqual(config_loader.configured_port({}, "mcp", "http_port"), 8238)

        os.environ["DCHATROOM_PORT"] = "8310"
        self.assertEqual(config_loader.configured_port({}), 8310)
        self.assertEqual(config_loader.configured_port({"server": {"port": 8311}}), 8311)

    def test_port_env_var_overrides_config(self):
        os.environ["DCHATROOM_PORT"] = "8310"
        config = config_loader.load_config(ROOT)
        self.assertEqual(config["server"]["port"], 8310)

    def test_local_decision_email_merges_supported_keys_only(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        base = root / "config.toml"
        local = root / "config.local.toml"
        base.write_text("[decision_email]\nenabled = false\n[server]\nport = 8338\n", encoding="utf-8")
        self.assertEqual(config_loader.load_config(root)["decision_email"], {"enabled": False})

        local.write_text(
            '[decision_email]\nrecipient = "owner@example.test"\ngmail_leaders = ["test-leader"]\n'
            'reply_from = "reply@example.test"\ngmail_html_only_leaders = ["test-leader"]\n'
            'gmail_attachment_leaders = ["test-leader"]\n'
            'reply_check_seconds = 60\nreply_check_max_age_seconds = 43200\nunknown = true\n[server]\nport = 9999\n',
            encoding="utf-8",
        )
        config = config_loader.load_config(root)
        self.assertEqual(config["decision_email"], {
            "enabled": False, "recipient": "owner@example.test", "reply_from": "reply@example.test",
            "gmail_leaders": ["test-leader"], "gmail_html_only_leaders": ["test-leader"],
            "gmail_attachment_leaders": ["test-leader"],
            "reply_check_seconds": 60,
            "reply_check_max_age_seconds": 43200,
        })
        self.assertEqual(config["server"], {"port": 8338})

        local.write_text("[decision_email]\nenabled = true\n", encoding="utf-8")
        self.assertEqual(config_loader.load_config(root)["decision_email"], {"enabled": True})

        local.write_text("decision_email = true\n", encoding="utf-8")
        self.assertEqual(config_loader.load_config(root)["decision_email"], {"enabled": False})

    def test_web_ui_url_uses_one_ipv4_origin_and_keeps_the_port(self):
        for host in ("localhost", "127.0.0.1", "0.0.0.0"):
            with self.subTest(host=host):
                self.assertEqual(config_loader.web_ui_url(host, 8310), "http://127.0.0.1:8310")
        self.assertEqual(config_loader.web_ui_url("::1", 8310), "http://[::1]:8310")

    def test_mcp_http_env_var_overrides_config(self):
        os.environ["DCHATROOM_MCP_HTTP_PORT"] = "8210"
        config = config_loader.load_config(ROOT)
        self.assertEqual(config["mcp"]["http_port"], 8210)

    def test_data_dir_absolute_path_preserved(self):
        abs_path = str(Path("/tmp/test-dchatroom").resolve())
        os.environ["DCHATROOM_DATA_DIR"] = abs_path
        config = config_loader.load_config(ROOT)
        self.assertEqual(config["server"]["data_dir"], abs_path)

    def test_data_dir_relative_path_resolves_to_cwd(self):
        # Relative path should resolve against CWD, not the dChatroom install
        os.environ["DCHATROOM_DATA_DIR"] = "./my-project-data"
        config = config_loader.load_config(ROOT)
        expected = str((Path.cwd() / "my-project-data").resolve())
        self.assertEqual(config["server"]["data_dir"], expected)

    def test_upload_dir_relative_path_resolves_to_cwd(self):
        os.environ["DCHATROOM_UPLOAD_DIR"] = "./my-uploads"
        config = config_loader.load_config(ROOT)
        expected = str((Path.cwd() / "my-uploads").resolve())
        self.assertEqual(config["images"]["upload_dir"], expected)

    def test_empty_env_var_does_not_override(self):
        os.environ["DCHATROOM_PORT"] = ""
        config = config_loader.load_config(ROOT)
        # Empty value is ignored, default stays
        self.assertEqual(config["server"]["port"], 8338)

    def test_invalid_int_env_var_warns_and_keeps_default(self):
        os.environ["DCHATROOM_PORT"] = "not-a-number"
        config = config_loader.load_config(ROOT)
        self.assertEqual(config["server"]["port"], 8338)

    def test_all_overrides_applied_together(self):
        abs_data = str(Path("/tmp/proj-a/.dchatroom").resolve())
        abs_uploads = str(Path("/tmp/proj-a/uploads").resolve())
        os.environ["DCHATROOM_DATA_DIR"] = abs_data
        os.environ["DCHATROOM_PORT"] = "8310"
        os.environ["DCHATROOM_MCP_HTTP_PORT"] = "8210"
        os.environ["DCHATROOM_UPLOAD_DIR"] = abs_uploads
        config = config_loader.load_config(ROOT)
        self.assertEqual(config["server"]["data_dir"], abs_data)
        self.assertEqual(config["server"]["port"], 8310)
        self.assertEqual(config["mcp"]["http_port"], 8210)
        self.assertEqual(config["images"]["upload_dir"], abs_uploads)

    def test_agents_section_unchanged_by_overrides(self):
        os.environ["DCHATROOM_PORT"] = "8310"
        config = config_loader.load_config(ROOT)
        # Agent definitions must be untouched by path/port overrides
        self.assertIn("claude", config["agents"])
        self.assertEqual(config["agents"]["claude"]["command"], "claude")


class CliOverrideExtractionTests(unittest.TestCase):
    """apply_cli_overrides() extracts CLI flags into env vars.

    This is the shared helper used by run.py, wrapper.py, and wrapper_api.py
    so the same flags produce the same config regardless of entry point.
    """

    def setUp(self):
        self._saved = {k: os.environ.get(k) for k in ENV_VARS}
        for k in ENV_VARS:
            os.environ.pop(k, None)

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_space_separated_flags_set_env_vars(self):
        argv = ["run.py", "--port", "8310", "--data-dir", "./foo"]
        config_loader.apply_cli_overrides(argv)
        self.assertEqual(os.environ["DCHATROOM_PORT"], "8310")
        self.assertEqual(os.environ["DCHATROOM_DATA_DIR"], "./foo")

    def test_equals_form_flags_set_env_vars(self):
        argv = ["run.py", "--port=8310", "--data-dir=./foo"]
        config_loader.apply_cli_overrides(argv)
        self.assertEqual(os.environ["DCHATROOM_PORT"], "8310")
        self.assertEqual(os.environ["DCHATROOM_DATA_DIR"], "./foo")

    def test_missing_flags_do_not_touch_env(self):
        argv = ["run.py"]
        config_loader.apply_cli_overrides(argv)
        for env in ENV_VARS:
            self.assertNotIn(env, os.environ)

    def test_overrides_flow_through_to_load_config(self):
        argv = ["run.py", "--port", "8315", "--mcp-http-port", "8215"]
        config_loader.apply_cli_overrides(argv)
        config = config_loader.load_config(ROOT)
        self.assertEqual(config["server"]["port"], 8315)
        self.assertEqual(config["mcp"]["http_port"], 8215)

    def test_all_current_flags_extracted(self):
        argv = [
            "run.py",
            "--data-dir", "/tmp/proj",
            "--port", "8310",
            "--mcp-http-port", "8210",
            "--upload-dir", "/tmp/proj-uploads",
        ]
        config_loader.apply_cli_overrides(argv)
        self.assertEqual(os.environ["DCHATROOM_DATA_DIR"], "/tmp/proj")
        self.assertEqual(os.environ["DCHATROOM_PORT"], "8310")
        self.assertEqual(os.environ["DCHATROOM_MCP_HTTP_PORT"], "8210")
        self.assertEqual(os.environ["DCHATROOM_UPLOAD_DIR"], "/tmp/proj-uploads")

    def test_pass_through_separator_ignores_later_flags(self):
        # `-- --port 9999` belongs to the agent CLI, not dchatroom.
        # Flags AFTER `--` must NOT leak into the env.
        argv = [
            "wrapper.py", "claude",
            "--port", "8310",
            "--",
            "--port", "9999",
            "--data-dir", "/agent-arg",
        ]
        config_loader.apply_cli_overrides(argv)
        self.assertEqual(os.environ["DCHATROOM_PORT"], "8310")
        self.assertNotIn("DCHATROOM_DATA_DIR", os.environ)

    def test_pass_through_alone_ignores_everything(self):
        # If dchatroom flags appear ONLY after `--`, none are applied.
        argv = [
            "wrapper.py", "claude",
            "--",
            "--port", "9999",
            "--data-dir", "/agent-arg",
        ]
        config_loader.apply_cli_overrides(argv)
        self.assertNotIn("DCHATROOM_PORT", os.environ)
        self.assertNotIn("DCHATROOM_DATA_DIR", os.environ)


if __name__ == "__main__":
    unittest.main()
