"""Exercise the offline aiChat migration against the pinned cross-repo fixture."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import tomlkit

from aichat.common.config_loader import load_config
from aichat.server.store import MessageStore
from aichat.wrappers.wrapper_mcp import _write_json_mcp_settings
from tools import migrate_mcp_settings as migration


FIXTURE_SHA256 = "cc7bc5e48a1ca9470cacf3da72cbed28eada571dbfe0531eb869e200e1e52689"
FIXTURE = os.environ.get("AICHAT_MIGRATION_FIXTURE")
ROOT = Path(__file__).resolve().parents[1]


class MigrateMcpSettingsTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.json_file = self.root / "client.json"
        self.toml_file = self.root / "config.toml"
        self.journal = self.root / "rollback.json"

    def test_preflight_conflict_prevents_any_write(self):
        self.json_file.write_text('{"mcpServers":{"former":{"url":"old"}}}', encoding="utf-8")
        self.toml_file.write_text(
            '[mcp_servers.former]\nurl = "old"\n[mcp_servers.aichat]\nurl = "other"\n',
            encoding="utf-8",
        )
        before = {path: path.read_bytes() for path in (self.json_file, self.toml_file)}
        with self.assertRaises(ValueError) as error:
            migration.migrate(list(before), self.journal, previous_name="former", action="apply")
        self.assertEqual(str(error.exception), str(self.toml_file))
        self.assertFalse(self.journal.exists())
        self.assertEqual({path: path.read_bytes() for path in before}, before)

    def test_generated_settings_stop_on_conflict_and_merge_equal_keys(self):
        self.json_file.write_text(
            '{"mcpServers":{"former":{"url":"old"},"aichat":{"url":"other"}}}', encoding="utf-8"
        )
        before = self.json_file.read_bytes()
        with self.assertRaises(ValueError) as error:
            migration.migrate([self.json_file], self.journal, previous_name="former", action="apply")
        self.assertEqual(str(error.exception), str(self.json_file))
        self.assertEqual(self.json_file.read_bytes(), before)
        both = {"url": "old", "trust": False}
        self.json_file.write_text(json.dumps({
            "mcpServers": {"former": both, "aichat": both, "other": {"command": "fixture"}},
            "security": {"folderTrust": {"enabled": False}},
        }), encoding="utf-8")
        migration.migrate([self.json_file], self.journal, previous_name="former", action="apply")
        _write_json_mcp_settings(self.json_file, "http://example.invalid/mcp")
        result = json.loads(self.json_file.read_bytes())
        self.assertEqual(set(result["mcpServers"]), {"other", "aichat"})
        self.assertFalse(result["mcpServers"]["aichat"]["trust"])
        self.assertFalse(result["security"]["folderTrust"]["enabled"])

    def test_toml_preserves_other_settings_and_comments(self):
        self.toml_file.write_bytes(
            b'# operator\r\n[mcp_servers."former"]\r\nurl = "fixture" # keep\r\n'
            b'[mcp_servers.other]\r\ncommand = "other" # separate\r\n'
        )
        before = self.toml_file.read_bytes()
        files = [self.toml_file]
        self.assertEqual(migration.migrate(files, self.journal, previous_name="former", action="plan"), files)
        self.assertFalse(self.journal.exists())
        migration.migrate(files, self.journal, previous_name="former", action="apply")
        result = self.toml_file.read_bytes()
        self.assertEqual(tomlkit.parse(result.decode())["mcp_servers"], {
            "aichat": {"url": "fixture"}, "other": {"command": "other"},
        })
        for comment in (b"# operator", b"# keep", b"# separate"):
            self.assertIn(comment, result)
        migration.migrate(files, self.journal, previous_name="former", action="rollback")
        self.assertEqual(self.toml_file.read_bytes(), before)


@unittest.skipUnless(FIXTURE, "Set AICHAT_MIGRATION_FIXTURE to the pinned shared synthetic fixture")
class SharedMigrationFixtureTests(unittest.TestCase):
    def test_rehearsal(self):
        fixture_bytes = Path(FIXTURE).read_bytes()
        self.assertEqual(hashlib.sha256(fixture_bytes).hexdigest(), FIXTURE_SHA256)
        fixture = json.loads(fixture_bytes)
        before = fixture["before"]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, content in before["files"].items():
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")
            files = [root / "clients/claude.json", root / "clients/codex.toml"]
            previous = next(iter(json.loads(files[0].read_bytes())["mcpServers"].keys() - {"other"}))
            original_clients = {path: path.read_bytes() for path in files}
            source = root / before["checkout"]
            linked = root / before["linkedWorktree"]
            target = root / "aiChat"
            journal = root / "rollback.json"
            self.git(source, "init", "--quiet")
            self.git(source, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                     "commit", "--quiet", "--allow-empty", "-m", "Fixture")
            self.git(source, "remote", "add", "origin", before["origin"])
            self.git(source, "remote", "set-url", "--push", "origin", before["origin"])
            self.git(source, "worktree", "add", "--quiet", "--detach", str(linked))
            head = self.git(source, "rev-parse", "HEAD")
            original_data = {path.relative_to(source): path.read_bytes()
                             for path in (source / "data").rglob("*") if path.is_file()}

            conflict = next(case for case in fixture["cases"] if case["name"] == "conflicting MCP keys")
            conflict_path = root / conflict["addTo"]
            settings = json.loads(original_clients[conflict_path])
            settings["mcpServers"].update(conflict["input"])
            conflict_path.write_text(json.dumps(settings), encoding="utf-8")
            conflicted = {path: path.read_bytes() for path in files}
            with self.assertRaises(ValueError) as error:
                migration.migrate(files, journal, previous_name=previous, action="apply")
            self.assertEqual(str(error.exception), str(conflict_path))
            self.assertEqual({path: path.read_bytes() for path in files}, conflicted)
            self.assertFalse(journal.exists())
            conflict_path.write_bytes(original_clients[conflict_path])

            writer = migration.write_settings

            def interrupt(path, text):
                if path == files[1]:
                    raise OSError("fixture interruption")
                writer(path, text)

            with patch.object(migration, "write_settings", side_effect=interrupt):
                with self.assertRaisesRegex(OSError, "fixture interruption"):
                    migration.migrate(files, journal, previous_name=previous, action="apply")
            self.assertNotEqual(files[0].read_bytes(), original_clients[files[0]])
            self.assertEqual(files[1].read_bytes(), original_clients[files[1]])
            self.assertEqual(migration.migrate(files, journal, previous_name=previous, action="apply"), [files[1]])
            self.assertEqual(migration.migrate(files, journal, previous_name=previous, action="apply"), [])
            old_json = json.loads(original_clients[files[0]])
            new_json = json.loads(files[0].read_bytes())
            self.assertEqual(new_json["mcpServers"]["aichat"], old_json["mcpServers"][previous])
            self.assertEqual(new_json["mcpServers"]["other"], old_json["mcpServers"]["other"])
            self.assertEqual(new_json["preferences"], old_json["preferences"])
            old_toml = tomlkit.parse(original_clients[files[1]].decode())["mcp_servers"]
            new_toml = tomlkit.parse(files[1].read_text(encoding="utf-8"))["mcp_servers"]
            self.assertEqual(new_toml["aichat"], old_toml[previous])
            self.assertEqual(new_toml["other"], old_toml["other"])
            self.assertNotIn(previous, new_toml)
            self.assertNotIn(previous, new_json["mcpServers"])

            source.rename(target)
            self.git(target, "worktree", "repair", str(linked))
            canonical_origin = before["origin"].rsplit("/", 1)[0] + "/aiChat.git"
            self.git(target, "remote", "set-url", "origin", canonical_origin)
            self.git(target, "remote", "set-url", "--push", "origin", canonical_origin)
            self.assertEqual(self.git(target, "remote", "get-url", "origin"), canonical_origin)
            self.assertEqual(self.git(linked, "remote", "get-url", "--push", "origin"), canonical_origin)
            self.assertEqual(self.git(target, "rev-parse", "HEAD"), head)
            self.assertEqual(self.git(linked, "rev-parse", "HEAD"), head)
            self.assertEqual({path: (target / path).read_bytes() for path in original_data}, original_data)

            for case in fixture["cases"]:
                if case["name"] == "canonical environment precedence":
                    with patch.dict(os.environ, case["input"], clear=True):
                        self.assertEqual(load_config(ROOT)["server"]["port"], int(case["expect"].split()[-1]))

            log = target / f"data/{previous}_log.jsonl"
            store = MessageStore(str(log))
            self.assertEqual(store.get_by_id(42)["text"], "synthetic room message")
            self.assertEqual(store.add("fixture", "after migration", channel="general")["id"], 43)
            # Isolate the test write from the rollback byte comparison.
            for path, content in original_data.items():
                (target / path).write_bytes(content)

            # Restore the path, both remotes, and every client byte.
            target.rename(source)
            self.git(source, "worktree", "repair", str(linked))
            for args in ((), ("--push",)):
                self.git(source, "remote", "set-url", *args, "origin", before["origin"])
                self.assertEqual(self.git(linked, "remote", "get-url", *args, "origin"), before["origin"])
            self.assertEqual(self.git(linked, "rev-parse", "HEAD"), head)
            migration.migrate(files, journal, previous_name=previous, action="rollback")
            self.assertEqual({path: path.read_bytes() for path in files}, original_clients)
            self.assertEqual({path: (source / path).read_bytes() for path in original_data}, original_data)

    def git(self, cwd, *args):
        return subprocess.check_output(
            ["git", "-C", str(cwd), *args], text=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).strip()
