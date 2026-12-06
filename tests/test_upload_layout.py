"""Shared upload resolution for standalone callers and managed installs."""

import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from dchatroom.common.config_loader import apply_cli_overrides, load_config
from dchatroom.common.upload_layout import UploadLayoutError, resolve_upload_root


class UploadLayoutTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.install = self.root / "install"
        self.install.mkdir()
        self.legacy = self.install / "uploads"
        self.current = self.install / "data" / "uploads"
        pane = self.root / "pane"
        pane.mkdir()
        previous = Path.cwd()
        self.addCleanup(os.chdir, previous)
        os.chdir(pane)

    def test_default_paths_are_install_relative_when_no_data_override(self):
        self.assertEqual(resolve_upload_root({}, root=self.install), self.current)
        self.legacy.mkdir()
        self.assertEqual(resolve_upload_root({}, root=self.install), self.legacy)

    def test_new_only_resolves_to_the_instance_root(self):
        self.current.mkdir(parents=True)
        self.assertEqual(resolve_upload_root({}, root=self.install), self.current)

    def test_two_roots_require_an_explicit_choice(self):
        self.legacy.mkdir()
        self.current.mkdir(parents=True)
        with self.assertRaisesRegex(UploadLayoutError, "Both upload roots exist"):
            resolve_upload_root({}, root=self.install)

    def test_unreadable_current_root_does_not_fall_back(self):
        self.legacy.mkdir()
        self.current.mkdir(parents=True)
        scan = os.scandir

        def restricted(path):
            if path == self.current:
                raise PermissionError("fixture denies listing")
            return scan(path)

        with patch("dchatroom.common.upload_layout.os.scandir", side_effect=restricted):
            with self.assertRaisesRegex(PermissionError, "fixture denies listing"):
                resolve_upload_root({}, root=self.install)

    def test_explicit_override_keeps_caller_cwd_and_bypasses_default_layout(self):
        self.legacy.mkdir()
        self.current.mkdir(parents=True)
        config = {"images": {"upload_dir": "./elsewhere"}}
        self.assertEqual(resolve_upload_root(config, root=self.install), Path.cwd() / "elsewhere")

    def test_multiple_instances_keep_the_shared_legacy_root(self):
        self.legacy.mkdir()
        for instance in ("one", "two"):
            config = {"server": {"data_dir": str(self.install / instance)}}
            self.assertEqual(resolve_upload_root(config, root=self.install), self.legacy)

    def test_resolved_cli_and_environment_overrides_use_launch_directory(self):
        configuration = self.install / "config"
        configuration.mkdir()
        (configuration / "config.toml").write_text("[server]\nport = 8300\n", encoding="utf-8")
        for caller in (self.install, self.root / "pane"):
            os.chdir(caller)
            for source in ("env", "cli"):
                with self.subTest(caller=caller, source=source), patch.dict(os.environ, clear=True):
                    if source == "env":
                        os.environ["DCHATROOM_UPLOAD_DIR"] = "./env-uploads"
                        name = "env-uploads"
                    else:
                        apply_cli_overrides(["run.py", "--upload-dir", "./cli-uploads"])
                        name = "cli-uploads"
                    config = load_config(self.install)
                    self.assertEqual(resolve_upload_root(config, root=self.install), caller / name)

    def test_unreadable_legacy_root_does_not_fall_back(self):
        self.legacy.mkdir()
        self.current.mkdir(parents=True)
        scan = os.scandir

        def restricted(path):
            if path == self.legacy:
                raise PermissionError("fixture denies legacy listing")
            return scan(path)

        with patch("dchatroom.common.upload_layout.os.scandir", side_effect=restricted):
            with self.assertRaisesRegex(PermissionError, "fixture denies legacy listing"):
                resolve_upload_root({}, root=self.install)

    def test_stock_config_upgrade_preserves_caller_directory_uploads(self):
        config_dir = self.install / "config"
        config_dir.mkdir()
        shipped = Path(__file__).resolve().parents[1] / "config" / "config.toml"
        shutil.copyfile(shipped, config_dir / "config.toml")
        caller_uploads = Path.cwd() / "uploads"
        caller_uploads.mkdir()
        (caller_uploads / "fixture.png").write_bytes(b"old pane upload")
        with patch.dict(os.environ, clear=True):
            config = load_config(self.install)
        self.assertEqual(resolve_upload_root(config, root=self.install), caller_uploads)

    def test_conflicting_install_and_caller_legacy_roots_are_refused(self):
        self.legacy.mkdir()
        (Path.cwd() / "uploads").mkdir()
        with self.assertRaisesRegex(UploadLayoutError, "Multiple legacy upload roots"):
            resolve_upload_root({}, root=self.install)
