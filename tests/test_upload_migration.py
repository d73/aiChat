"""Failure and ownership checks for the phase-two operator tool."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from dchatroom.common.config_file_access import installation_control_lock, verify_access
from dchatroom.common.rotation import job_expiry_journal
from dchatroom.common.upload_layout import AUTHORITY_PATH, UploadLayoutError, resolve_upload_root
from tools import migrate_upload_layout as tool


class UploadMigrationTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.legacy = self.root / "uploads"
        self.legacy.mkdir()
        self.data = self.root / "data"
        self.data.mkdir()
        self.new = self.data / "uploads"
        self.config = {"server": {"data_dir": str(self.data)}}
        self.instances = [{"data_dir": str(self.data), "upload_dir": None, "launch_dir": str(self.root)}]
        self.original = self.legacy / "original.png"
        self.original.write_bytes(b"original")
        if os.name != "nt":
            self.original.chmod(0o640)

    def apply(self):
        return tool.migrate(self.root, self.instances, apply=True, writers_stopped=True)

    def rollback(self):
        return tool.migrate(self.root, self.instances, rollback=True, writers_stopped=True)

    def test_dry_run_then_cutover_and_rollback_carry_new_bytes(self):
        self.assertIn("Would copy 1", tool.migrate(self.root, self.instances))
        self.assertFalse(self.new.exists())
        self.assertFalse((self.root / AUTHORITY_PATH).exists())
        self.assertFalse((self.root / tool.BACKUP_PATH).exists())
        self.apply()
        root = resolve_upload_root(self.config, root=self.root)
        self.assertEqual(root, self.new)
        published = root / self.original.name
        backup_dir = self.root / tool.BACKUP_PATH
        self.assertFalse(backup_dir.is_relative_to(self.legacy) or backup_dir.is_relative_to(root))
        saved = backup_dir / "originals" / self.original.name
        self.assertEqual(published.read_bytes(), b"original")
        self.assertEqual(saved.read_bytes(), b"original")
        self.assertFalse(published.samefile(saved))
        verify_access(self.original, published)
        verify_access(self.original, saved)

        later = self.new / "later.png"
        later.write_bytes(b"created after cutover")
        self.rollback()
        self.assertEqual(resolve_upload_root(self.config, root=self.root), self.legacy)
        self.assertEqual(self.original.read_bytes(), b"original")
        restored = self.legacy / later.name
        self.assertEqual(restored.read_bytes(), b"created after cutover")
        verify_access(later, restored)

    def test_shared_and_explicit_legacy_ownership_remains_legacy(self):
        other = self.root / "second-data"
        other.mkdir()
        for override in (None, str(self.legacy)):
            with self.subTest(override=override):
                instances = [*self.instances, {"data_dir": str(other), "upload_dir": override, "launch_dir": str(self.root)}]
                with self.assertRaisesRegex(UploadLayoutError, "Multiple instances share"):
                    tool.migrate(self.root, instances, apply=True, writers_stopped=True)
                self.assertEqual(resolve_upload_root(self.config, root=self.root), self.legacy)
                self.assertFalse(self.new.exists())
        with self.assertRaisesRegex(UploadLayoutError, "Identify every instance"):
            tool.migrate(self.root, [], apply=True, writers_stopped=True)

    def test_pending_rotation_or_expiry_stops_with_originals_intact(self):
        archives = self.data / "archive"
        archives.mkdir()
        for journal in (self.data / ".jobs.json.rotation",
                        job_expiry_journal(archives / "jobs-20200101-20200101-000001.zip")):
            journal.write_text("still pending", encoding="utf-8")
            with self.assertRaisesRegex(UploadLayoutError, "pending (rotation|expiry)"):
                self.apply()
            self.assertEqual(self.original.read_bytes(), b"original")
            self.assertFalse(self.new.exists())
            journal.unlink()

    def test_old_tool_lock_blocks_migration_for_either_instance(self):
        other = self.root / "second-data"
        other.mkdir()
        with installation_control_lock(self.root):
            for root in (self.data, other):
                with self.assertRaises(OSError):
                    tool.migrate(self.root, [{"data_dir": str(root), "upload_dir": None, "launch_dir": str(self.root)}],
                                 apply=True, writers_stopped=True)

    def test_cutover_collision_never_replaces_a_destination(self):
        self.new.mkdir()
        existing = self.new / self.original.name
        existing.write_bytes(b"different file")
        with self.assertRaisesRegex(UploadLayoutError, "destination already exists"):
            self.apply()
        self.assertEqual(existing.read_bytes(), b"different file")
        self.assertEqual(self.original.read_bytes(), b"original")
        self.assertFalse((self.root / AUTHORITY_PATH).exists())

    def test_interrupted_copy_keeps_old_root_authoritative(self):
        copy = tool._copy_missing

        def interrupt(source, target, files, staging):
            if target == self.new:
                (target / "incomplete.png").write_bytes(b"partial")
                raise KeyboardInterrupt
            copy(source, target, files, staging)

        with patch.object(tool, "_copy_missing", side_effect=interrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.apply()
        self.assertEqual(resolve_upload_root(self.config, root=self.root), self.legacy)
        self.assertEqual(self.original.read_bytes(), b"original")
        self.assertFalse((self.legacy / "incomplete.png").exists())

    def _interrupt_publish(self, after):
        publish = tool._write_authority

        def interrupt(root, authority):
            if authority.state == "legacy" or after:
                publish(root, authority)
            if authority.state == "current":
                raise KeyboardInterrupt

        with patch.object(tool, "_write_authority", side_effect=interrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.apply()

    def test_interruption_immediately_before_publication_keeps_legacy(self):
        self._interrupt_publish(after=False)
        self.assertEqual(resolve_upload_root(self.config, root=self.root), self.legacy)
        self.assertEqual(self.original.read_bytes(), b"original")

    def test_interruption_immediately_after_publication_keeps_current(self):
        self._interrupt_publish(after=True)
        self.assertEqual(resolve_upload_root(self.config, root=self.root), self.new)
        self.assertEqual((self.new / self.original.name).read_bytes(), b"original")

    def test_rollback_collision_keeps_current_authority_and_does_not_copy_other_files(self):
        self.apply()
        collision = self.legacy / "later.png"
        collision.write_bytes(b"legacy conflict")
        (self.new / collision.name).write_bytes(b"new live upload")
        (self.new / "another.png").write_bytes(b"another live upload")
        with self.assertRaisesRegex(UploadLayoutError, "Rollback destination collision"):
            self.rollback()
        self.assertEqual(resolve_upload_root(self.config, root=self.root), self.new)
        self.assertEqual(collision.read_bytes(), b"legacy conflict")
        self.assertFalse((self.legacy / "another.png").exists())

    def test_explicit_overrides_are_isolated_and_invalid_authority_stops_defaults(self):
        explicit = self.root / "explicit"
        explicit.mkdir()
        self.apply()
        record = self.root / AUTHORITY_PATH
        record.write_text("{", encoding="utf-8")
        with self.assertRaisesRegex(UploadLayoutError, "Invalid uploads authority"):
            resolve_upload_root(self.config, root=self.root)
        config = {**self.config, "images": {"upload_dir": str(explicit)}}
        self.assertEqual(resolve_upload_root(config, root=self.root), explicit)

    def test_cli_dry_run_from_pane_with_copied_install_layout(self):
        config = self.root / "config"
        config.mkdir()
        shutil.copyfile(tool.INSTALL_ROOT / "config" / "config.toml", config / "config.toml")
        pane = self.root / "pane"
        pane.mkdir()
        inventory = pane / "instances.json"
        inventory.write_text(json.dumps(self.instances), encoding="utf-8")
        result = subprocess.run(
            [sys.executable, "-B", str(tool.INSTALL_ROOT / "tools" / "migrate_upload_layout.py"),
             "--root", str(self.root), "--instances", str(inventory)],
            cwd=pane, capture_output=True, text=True, timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=True,
        )
        self.assertIn("Would copy 1 uploads", result.stdout)
        self.assertFalse(self.new.exists())
        self.assertFalse((self.root / AUTHORITY_PATH).exists())

    def test_rollback_stops_if_a_deleted_legacy_copy_changed(self):
        self.apply()
        (self.new / self.original.name).unlink()
        self.original.write_bytes(b"unexpected change")
        with self.assertRaisesRegex(UploadLayoutError, "Rollback destination collision"):
            self.rollback()
        self.assertEqual(resolve_upload_root(self.config, root=self.root), self.new)
        self.assertEqual(self.original.read_bytes(), b"unexpected change")

    def test_interrupted_rollback_does_not_republish_deleted_file_on_retry(self):
        self.apply()
        (self.new / self.original.name).unlink()
        later = self.new / "later.png"
        later.write_bytes(b"created after cutover")
        with patch.object(tool, "_write_authority", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.rollback()
        self.assertEqual(resolve_upload_root(self.config, root=self.root), self.new)
        self.assertFalse(self.original.exists())
        self.rollback()
        self.assertEqual(resolve_upload_root(self.config, root=self.root), self.legacy)
        self.assertEqual({path.name for path in self.legacy.iterdir()}, {later.name})
