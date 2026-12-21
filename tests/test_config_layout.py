import csv
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import chdir, redirect_stderr
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from aichat.common import config_loader, role_labels
from aichat.common.config_file_access import installation_control_lock, verify_access
from aichat.common.subprocess_helpers import run_hidden
from aichat.mail import gmail
from aichat.wrappers.wrapper_api import _provider_key
from tools import build_release, gmail_auth, migrate_config_layout as migration

BASE = '[server]\nport = 8338\ndata_dir = "./data"\n[agents.base]\nlabel = "Base"\n'
LOCAL = (
    '[plugins.example]\npath = "plugins/example.py"\n'
    '[operator]\nuser = "operator"\n'
    '[job_approvals]\nleader_delegates = ["architect"]\n'
    '[role_groups]\nleaders = ["Architect", "Reviewer"]\n'
    '[agents.local]\nlabel = "Local"\n'
)
GMAIL_STUB = (
    "GMAIL_ADDRESS=fixture@example.test\nGMAIL_CLIENT_ID=dummy\n"
    "GMAIL_CLIENT_SECRET=dummy\nGMAIL_REFRESH_TOKEN=dummy\n"
)


class ConfigLayoutTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.pane = self.root / "pane"
        self.pane.mkdir()
        self.enterContext(patch.dict(os.environ, {
            name: "" for name, *_ in config_loader._ENV_OVERRIDES
        }))
        self.write("config.toml", BASE)

    def write(self, relative, contents):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents, encoding="utf-8", newline="")
        return path

    def test_legacy_new_and_conflicting_files(self):
        self.write("config/config.toml", BASE)
        for relative, payload in (
            ("config.local.toml", LOCAL),
            ("secrets/gmail.env", GMAIL_STUB),
            ("secrets/providers.env", "EXAMPLE_KEY=dummy\n"),
        ):
            with self.subTest(file=relative):
                old = self.write(relative, payload)
                new = self.root / "config" / relative
                with self.assertLogs(config_loader.__name__, level="WARNING"):
                    self.assertEqual(config_loader.config_file(self.root, Path(relative)), old)
                old.unlink()
                self.write(f"config/{relative}", payload)
                self.assertEqual(config_loader.config_file(self.root, Path(relative)), new)
                self.write(relative, "different")
                with self.assertRaisesRegex(ValueError, "Choose the authoritative copy"):
                    config_loader.load_config(self.root)
                old.unlink()
                new.unlink()

    def test_unreadable_or_invalid_new_file_never_uses_legacy(self):
        for relative in ("config.local.toml", "secrets/gmail.env", "secrets/providers.env"):
            with self.subTest(file=relative):
                self.write(relative, LOCAL if relative.endswith(".toml") else GMAIL_STUB)
                current = self.root / "config" / relative
                current.mkdir(parents=True)
                with self.assertRaises(OSError):
                    config_loader.load_config(self.root)
                current.rmdir()
        self.write("config/config.local.toml", "[invalid")
        with self.assertRaises(ValueError):
            config_loader.load_config(self.root)

    def test_invalid_marker_fails_closed(self):
        self.write("config.local.toml", LOCAL)
        self.write(config_loader.LAYOUT_MARKER, "unknown\n")
        with self.assertRaisesRegex(ValueError, "Invalid config authority marker"):
            config_loader.load_config(self.root)

    def test_cutover_and_retirement_preserve_precedence_and_disable_legacy(self):
        self.addCleanup(role_labels.configure_role_groups, None)
        self.write("config.local.toml", LOCAL)
        self.write("secrets/gmail.env", GMAIL_STUB)
        self.write("secrets/providers.env", "EXAMPLE_KEY=dummy\n")
        self.write("config/web-port.json", '{"active_port": 9338}')
        fixture = {"api_key_name": "EXAMPLE_KEY"}
        for cwd in (self.root, self.pane):
            with chdir(cwd), patch.dict(os.environ, {"AICHAT_DATA_DIR": "./instance"}):
                config = config_loader.load_config(self.root)
                self.assertEqual(config["server"]["data_dir"], str(cwd / "instance"))
                self.assertEqual(config["server"]["port"], 9338)
                self.assertEqual(config["plugins"]["example"]["path"], str(self.root / "plugins/example.py"))
                self.assertEqual(set(config["agents"]), {"base", "local"})
                self.assertEqual(config["operator"]["user"], "operator")
                self.assertEqual(config["job_approvals"]["leader_delegates"], ["architect"])
                role_labels.configure_role_groups(config["role_groups"])
                self.assertIn("Architect", role_labels.configured_role_titles())
                self.assertNotIn("Builder", role_labels.configured_role_titles())
                with patch.dict(os.environ, {"AICHAT_PORT": "9339"}):
                    self.assertEqual(config_loader.load_config(self.root)["server"]["port"], 9339)
                    config_loader.apply_cli_overrides(["--port=9340"])
                    self.assertEqual(config_loader.load_config(self.root)["server"]["port"], 9340)
                self.assertEqual(_provider_key(fixture, self.root), "dummy")
                if cwd == self.root:
                    self.assertIn("Would copy config.local.toml", "\n".join(migration.migrate(self.root)))
                    self.assertEqual(list((self.root / "config").iterdir()), [self.root / "config/web-port.json"])
                    migration.migrate(self.root, apply=True)
                    self.assertEqual(config_loader.load_config(self.root), config)
        shutil.rmtree(self.root / migration.BACKUP)
        with chdir(self.pane):
            (self.root / "config/config.local.toml").unlink()
            (self.root / "config/secrets/gmail.env").unlink()
            (self.root / "config/secrets/providers.env").unlink()
            self.assertNotIn("role_groups", config_loader.load_config(self.root))
            active_gmail_path = gmail.credential_path(self.root)
            self.assertEqual(active_gmail_path, self.root / "config/secrets/gmail.env")
            self.assertIsNone(gmail.load_credentials(active_gmail_path))
            with self.assertRaisesRegex(ValueError, "providers.env"):
                _provider_key(fixture, self.root)
            self.assertEqual(_provider_key({}, self.root), "")
            self.assertTrue((self.root / "config.local.toml").is_file())
            self.assertTrue((self.root / "secrets/gmail.env").is_file())
            self.assertTrue((self.root / "secrets/providers.env").is_file())

    def test_gmail_authorizer_and_adapter_choose_the_same_file(self):
        self.write("secrets/gmail.env", GMAIL_STUB)
        active = gmail.credential_path(self.root)
        with patch.object(gmail_auth, "_authorization_code", return_value=("fixture", "fixture")), \
                patch.object(gmail_auth, "_exchange", return_value="updated-stub"):
            self.assertEqual(gmail_auth.main(self.root), 0)
        self.assertEqual(gmail.load_credentials(active).refresh_token, "updated-stub")
        self.assertFalse((self.root / "config/secrets/gmail.env").exists())

    def test_interrupted_copy_collision_and_rollback(self):
        old = self.write("config.local.toml", LOCAL)
        link = os.link

        def interrupt(source, destination):
            if destination == self.root / "config/config.local.toml":
                raise OSError("simulated interruption")
            return link(source, destination)

        with patch.object(migration.os, "link", side_effect=interrupt):
            with self.assertRaisesRegex(RuntimeError, "simulated interruption"):
                migration.migrate(self.root, apply=True)
        self.assertFalse(config_loader.uses_new_config_layout(self.root))
        self.assertEqual(config_loader.load_config(self.root)["role_groups"]["leaders"],
                         ["Architect", "Reviewer"])
        collision = self.write("config/config.local.toml", "[operator]\nuser = 'changed'\n")
        with self.assertRaisesRegex(ValueError, "Conflicting config files"):
            migration.migrate(self.root, apply=True)
        self.assertIn("changed", collision.read_text(encoding="utf-8"))
        collision.unlink()
        migration.migrate(self.root, apply=True)
        self.assertEqual(old.read_bytes(), collision.read_bytes())
        migration.migrate(self.root, rollback=True)
        self.assertFalse(config_loader.uses_new_config_layout(self.root))
        self.assertFalse(collision.exists())
        self.assertEqual(old.read_bytes(),
                         (self.root / migration.BACKUP / "rolled-back/config.local.toml").read_bytes())

    def test_held_install_control_lock_stops_another_cutover(self):
        with installation_control_lock(self.root):
            with self.assertRaises(OSError):
                migration.migrate(self.root, apply=True)
        self.assertFalse((self.root / "config").exists())

    @unittest.skipUnless(os.name == "nt", "Windows access control lists")
    def test_cutover_copies_restricted_access(self):
        source = self.write("secrets/gmail.env", GMAIL_STUB)
        identity = run_hidden(["whoami", "/user", "/fo", "csv", "/nh"], check=True,
                              capture_output=True, text=True).stdout
        sid = next(csv.reader(identity.splitlines()))[1]
        run_hidden(["icacls", str(source), "/inheritance:r", "/grant:r", f"*{sid}:(F)"],
                   check=True, capture_output=True)
        migration.migrate(self.root, apply=True)

        def dacl(path):
            report = self.root / "acl.txt"
            run_hidden(["icacls", path.name, "/save", str(report)], cwd=path.parent,
                       check=True, capture_output=True)
            flags, ace_start, aces = report.read_text(encoding="utf-16-le").splitlines()[1].partition("(")
            return flags.replace("AI", ""), ace_start + aces

        self.assertEqual(dacl(source), dacl(self.root / "config/secrets/gmail.env"))
        self.assertEqual(dacl(source), dacl(self.root / migration.BACKUP / "originals/secrets/gmail.env"))

    @staticmethod
    def make_private(path):
        if os.name != "nt":
            path.chmod(0o600)
            return
        identity = run_hidden(["whoami", "/user", "/fo", "csv", "/nh"], check=True,
                              capture_output=True, text=True).stdout
        sid = next(csv.reader(identity.splitlines()))[1]
        run_hidden(["icacls", str(path), "/inheritance:r", "/grant:r", f"*{sid}:(F)"],
                   check=True, capture_output=True)

    def test_cutover_refuses_identical_files_with_broader_access(self):
        legacy = self.write("secrets/providers.env", "EXAMPLE_KEY=dummy\n")
        self.make_private(legacy)
        current = self.write("config/secrets/providers.env", legacy.read_text(encoding="utf-8"))
        if os.name == "nt":
            run_hidden(["icacls", str(current), "/grant", "*S-1-1-0:(R)"],
                       check=True, capture_output=True)
        else:
            current.chmod(0o644)
        with self.assertRaisesRegex(RuntimeError, "File access differs"):
            migration.migrate(self.root, apply=True)
        self.assertFalse(config_loader.uses_new_config_layout(self.root))
        self.assertEqual(legacy.read_bytes(), current.read_bytes())

    def test_gmail_auth_preserves_private_access_after_cutover(self):
        legacy = self.write("secrets/gmail.env", GMAIL_STUB)
        self.make_private(legacy)
        current_directory = self.root / "config/secrets"
        current_directory.mkdir(parents=True)
        if os.name == "nt":
            run_hidden(["icacls", str(current_directory), "/grant", "*S-1-1-0:(OI)(CI)(R)"],
                       check=True, capture_output=True)
        migration.migrate(self.root, apply=True)
        current = gmail.credential_path(self.root)
        with patch.object(gmail_auth, "_authorization_code", return_value=("fixture", "fixture")), \
                patch.object(gmail_auth, "_exchange", return_value="updated-stub"):
            self.assertEqual(gmail_auth.main(self.root), 0)
        self.assertEqual(gmail.load_credentials(current).refresh_token, "updated-stub")
        self.assertEqual(gmail.load_credentials(legacy).refresh_token, "dummy")
        verify_access(legacy, current)

    def test_gmail_auth_rejects_duplicate_files_before_oauth(self):
        legacy = self.write("secrets/gmail.env", GMAIL_STUB)
        current = self.write("config/secrets/gmail.env", GMAIL_STUB)
        original = legacy.read_bytes()
        error = StringIO()
        with patch.object(gmail_auth, "_authorization_code") as oauth, redirect_stderr(error):
            self.assertEqual(gmail_auth.main(self.root), 1)
        oauth.assert_not_called()
        self.assertIn("Choose one location or complete cutover", error.getvalue())
        self.assertEqual(legacy.read_bytes(), original)
        self.assertEqual(current.read_bytes(), original)
        config_loader.load_config(self.root)
        self.assertEqual(gmail.load_credentials(gmail.credential_path(self.root)).refresh_token, "dummy")

    def test_gmail_auth_aborts_when_credentials_change_during_oauth(self):
        legacy = self.write("secrets/gmail.env", GMAIL_STUB)
        current = self.root / "config/secrets/gmail.env"
        original = legacy.read_bytes()
        updated = GMAIL_STUB.replace("GMAIL_CLIENT_ID=dummy", "GMAIL_CLIENT_ID=operator-edit")

        def replace_legacy():
            replacement = self.write("secrets/.replacement.env", updated)
            replacement.replace(legacy)

        def apply_layout():
            migration.migrate(self.root, apply=True)

        def add_matching_copy():
            self.write("config/secrets/gmail.env", GMAIL_STUB)

        def drop_legacy():
            legacy.unlink()

        for action in (replace_legacy, add_matching_copy, drop_legacy, apply_layout):
            with self.subTest(action=action.__name__):
                def callback(*args):
                    action()
                    return "fixture", "fixture"

                error = StringIO()
                with patch.object(gmail_auth, "_authorization_code", side_effect=callback), \
                        patch.object(gmail_auth, "_exchange", return_value="obsolete-stub"), \
                        redirect_stderr(error):
                    self.assertEqual(gmail_auth.main(self.root), 1)
                self.assertIn("Retry authorization", error.getvalue())
                self.assertNotIn("obsolete-stub", error.getvalue())
                if action == replace_legacy:
                    self.assertEqual(legacy.read_bytes(), updated.encode())
                    self.write("secrets/gmail.env", GMAIL_STUB)
                elif action == drop_legacy:
                    self.assertFalse(legacy.exists())
                    self.write("secrets/gmail.env", GMAIL_STUB)
                else:
                    self.assertEqual(legacy.read_bytes(), original)
                    self.assertEqual(current.read_bytes(), original)
                    if action == add_matching_copy:
                        config_loader.load_config(self.root)
                        current.unlink()

    def test_gmail_auth_rechecks_duplicates_when_active_path_is_unchanged(self):
        current = self.write("config/secrets/gmail.env", GMAIL_STUB)

        def callback(*args):
            self.write("secrets/gmail.env", GMAIL_STUB)
            self.assertEqual(gmail.credential_path(self.root), current)
            return "fixture", "fixture"

        error = StringIO()
        with patch.object(gmail_auth, "_authorization_code", side_effect=callback), \
                patch.object(gmail_auth, "_exchange", return_value="obsolete-stub"), \
                redirect_stderr(error):
            self.assertEqual(gmail_auth.main(self.root), 1)
        self.assertIn("Retry authorization", error.getvalue())
        self.assertIn("complete cutover", error.getvalue())
        self.assertEqual(current.read_bytes(), (self.root / "secrets/gmail.env").read_bytes())
        self.assertEqual(gmail.load_credentials(current).refresh_token, "dummy")

    def test_rollback_refuses_deleted_or_edited_preexisting_copies(self):
        self.write("config.local.toml", LOCAL)
        self.write("secrets/gmail.env", GMAIL_STUB)
        override = self.write("config/config.local.toml", LOCAL)
        credential = self.write("config/secrets/gmail.env", GMAIL_STUB)
        migration.migrate(self.root, apply=True)
        for path, content in ((override, LOCAL), (credential, GMAIL_STUB)):
            with self.subTest(path=path):
                path.unlink()
                with self.assertRaisesRegex(ValueError, "Current file was removed"):
                    migration.migrate(self.root, rollback=True)
                self.assertTrue(config_loader.uses_new_config_layout(self.root))
                self.assertFalse(path.exists())
                self.write(path.relative_to(self.root), content)
        edited = LOCAL.replace('user = "operator"', 'user = "changed"')
        self.write("config/config.local.toml", edited)
        with self.assertRaisesRegex(ValueError, "File changed"):
            migration.migrate(self.root, rollback=True)
        self.assertTrue(config_loader.uses_new_config_layout(self.root))
        self.assertEqual(config_loader.load_config(self.root)["operator"]["user"], "changed")
        self.assertEqual(override.read_text(encoding="utf-8"), edited)
        self.assertEqual((self.root / "config.local.toml").read_text(encoding="utf-8"), LOCAL)

    def test_cutover_rejects_invalid_new_only_override(self):
        current = self.write("config/config.local.toml", "[malformed\n")
        with self.assertRaisesRegex(ValueError, r"config\.local\.toml: Expected"):
            migration.migrate(self.root, apply=True)
        self.assertFalse(config_loader.uses_new_config_layout(self.root))
        self.assertEqual(current.read_text(encoding="utf-8"), "[malformed\n")

    def test_shipped_api_config_and_provider_credential_examples_match(self):
        examples = build_release.ROOT / "config"
        local = (examples / "config.local.toml.example").read_text(encoding="utf-8")
        qwen = next(block for block in local.split("\n\n") if "# [agents.qwen]" in block)
        lines = qwen.splitlines()
        settings = lines[lines.index("# [agents.qwen]"):]
        activated = "\n".join(line.removeprefix("# ").removeprefix("# ") for line in settings)
        self.write("config/config.toml", BASE)
        (self.root / "config.toml").unlink()
        self.write("config/config.local.toml", activated + "\n")
        agent = config_loader.load_config(self.root)["agents"]["qwen"]

        template = (examples / "providers.env.example").read_text(encoding="utf-8")
        credentials = self.write("config/secrets/providers.env", template)
        name = agent["api_key_name"]
        self.assertIn(f"{name}=", template.splitlines())
        with self.assertRaisesRegex(ValueError, "Expected one non-empty provider key"):
            _provider_key(agent, self.root)

        credentials.write_text(template.replace(f"{name}=\n", f"{name}=dummy\n"), encoding="utf-8")
        self.assertEqual(_provider_key(agent, self.root), "dummy")

    def test_api_launchers_use_file_credentials_only(self):
        self.write("config/config.toml", BASE + (
            '[agents.example-provider]\nlabel = "Example provider"\ntype = "api"\n'
            'base_url = "https://provider.example.test/v1"\napi_key_name = "PROVIDER_API_KEY"\n'
        ))
        (self.root / "config.toml").unlink()
        self.write("scripts/wrapper_api.py", (
            "from pathlib import Path\n"
            "from unittest.mock import patch\n"
            "from aichat.wrappers import wrapper, wrapper_api\n"
            "wrapper_api.ROOT = Path(__file__).resolve().parents[1]\n"
            "with patch.object(wrapper, '_register_instance', "
            "side_effect=RuntimeError('reached registration fixture')):\n"
            "    wrapper_api.main()\n"
        ))
        project = build_release.ROOT
        commands = []
        if os.name == "nt":
            self.write("windows/ensure_venv.bat", f'@set "VENV_PY={sys.executable}"\n')
            self.write("windows/start_team.py", "")
            shutil.copyfile(project / "windows/start_api_agent.bat", self.root / "windows/start_api_agent.bat")
            commands.append(["cmd.exe", "/d", "/c", "windows\\start_api_agent.bat", "example-provider"])
            git = shutil.which("git")
            sh = Path(git).resolve().parents[1] / "bin/sh.exe" if git else None
            if sh is not None and not sh.is_file():
                sh = Path("C:/Program Files/Git/bin/sh.exe")
        else:
            sh = shutil.which("sh")
        if sh:
            executable = self.write(".venv/bin/python", (
                "#!/bin/sh\n"
                '[ "$1" = "-c" ] && exit 0\n'
                f'exec "{Path(sys.executable).as_posix()}" -B "$@"\n'
            ))
            executable.chmod(0o700)
            self.write("macos-linux/start.sh", "#!/bin/sh\nexit 0\n")
            shutil.copyfile(project / "macos-linux/start_api_agent.sh",
                            self.root / "macos-linux/start_api_agent.sh")
            commands.append([str(sh), "macos-linux/start_api_agent.sh", "example-provider"])
        self.assertTrue(commands)
        env = dict(os.environ, PYTHONPATH=str(project), PYTHONDONTWRITEBYTECODE="1")
        env.pop("PROVIDER_API_KEY", None)
        for command in commands:
            with self.subTest(launcher=command[-2]):
                providers = self.write("config/secrets/providers.env", "PROVIDER_API_KEY=dummy\n")
                success = run_hidden(command, cwd=self.root, env=env, input="", capture_output=True,
                                     text=True, timeout=20)
                self.assertIn("reached registration fixture", success.stdout + success.stderr)
                providers.unlink()
                error = run_hidden(command, cwd=self.root, env=env, input="", capture_output=True,
                                   text=True, timeout=20)
                self.assertIn(str(providers), error.stdout + error.stderr)
                self.assertNotIn("reached registration fixture", error.stdout + error.stderr)

    def test_interrupted_rollback_blocks_fresh_readers_until_retry(self):
        for interruption in ("config/secrets/gmail.env", config_loader.LAYOUT_MARKER):
            with self.subTest(interrupted_rename=interruption), \
                    tempfile.TemporaryDirectory(dir=self.root) as directory:
                root = Path(directory)
                (root / "config/secrets").mkdir(parents=True)
                (root / "secrets").mkdir()
                (root / "config/config.toml").write_text(BASE, encoding="utf-8")
                (root / "config.local.toml").write_text(LOCAL, encoding="utf-8")
                legacy_gmail = root / "secrets/gmail.env"
                legacy_gmail.write_text(GMAIL_STUB, encoding="utf-8")
                migration.migrate(root, apply=True)
                before = config_loader.load_config(root)
                self.assertEqual(before["role_groups"]["leaders"], ["Architect", "Reviewer"])
                rename = Path.rename

                def interrupt(path, destination):
                    if path == root / interruption:
                        raise PermissionError("simulated sharing violation")
                    return rename(path, destination)

                with patch.object(Path, "rename", interrupt):
                    with self.assertRaisesRegex(RuntimeError, "simulated sharing violation"):
                        migration.migrate(root, rollback=True)
                self.assertFalse((root / "config/config.local.toml").exists())
                self.assertEqual((root / "config/secrets/gmail.env").exists(),
                                 interruption == "config/secrets/gmail.env")
                self.assertEqual(config_loader.config_layout_state(root), "rollback")

                # Exercise separate processes from a pane, as a real start would.
                for module, expression in (
                    ("aichat.common.config_loader", "load_config"),
                    ("aichat.mail.gmail", "credential_path"),
                ):
                    probe = run_hidden(
                        [sys.executable, "-B", "-c",
                         f"import sys; from pathlib import Path; from {module} import {expression}; "
                         f"{expression}(Path(sys.argv[1]))", str(root)],
                        cwd=self.pane,
                        env=dict(os.environ, PYTHONPATH=str(build_release.ROOT)),
                        text=True, capture_output=True, timeout=15,
                    )
                    self.assertNotEqual(probe.returncode, 0)
                    self.assertIn("Config rollback is in progress", probe.stderr)

                migration.migrate(root, rollback=True)
                self.assertEqual(config_loader.config_layout_state(root), "legacy")
                self.assertEqual(config_loader.load_config(root), before)
                self.assertEqual(gmail.credential_path(root), legacy_gmail)
                self.assertEqual(gmail.load_credentials(legacy_gmail).refresh_token, "dummy")
                for name in ("config.local.toml", "secrets/gmail.env"):
                    self.assertEqual((root / name).read_bytes(),
                                     (root / migration.BACKUP / "rolled-back" / name).read_bytes())

    def test_release_lists_only_defaults_and_examples(self):
        release = set(build_release.DISTRIBUTION)
        self.assertEqual({name for name in release if name.startswith("config/")}, {
            "config/config.toml", "config/config.local.toml.example",
            "config/gmail.env.example", "config/providers.env.example",
        })
        self.assertTrue(all((build_release.ROOT / name).is_file() for name in release))
        self.assertIn("tools/migrate_config_layout.py", release)


if __name__ == "__main__":
    unittest.main()
