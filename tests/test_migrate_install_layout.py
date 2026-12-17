import hashlib
import json
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from tools import migrate_install_layout as layout


class LayoutTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        data = self.root / "data"
        data.mkdir()
        self.history = data / "former_log.jsonl"
        self.history.write_bytes(b'{"id":1}\n')
        (data / "former_log.jsonl.next-id").write_bytes(b"44")
        (data / "settings.json").write_bytes(b"{}")
        (data / "archive").mkdir()
        self.archive = data / "archive/jobs-20260101-20260102-000001.zip"
        with zipfile.ZipFile(self.archive, "w") as z:
            z.writestr("jobs.json", b"[]")
            z.writestr("manifest.json", json.dumps(dict(
                kind="jobs", member="jobs.json", product="former", rotation_version=1,
                sha256=hashlib.sha256(b"[]").hexdigest())))

    def test_roundtrip(self):
        before = self.archive.read_bytes()
        self.assertEqual(len(layout.migrate(self.root, "former")), 4)
        self.assertFalse((self.root / "config").exists())
        layout.migrate(self.root, "former", "apply")
        self.assertFalse(self.history.exists())
        self.assertEqual((self.root / "data/messages.jsonl.next-id").read_bytes(), b"44")
        layout.archive(self.archive, "aichat")
        layout.migrate(self.root, "former", "rollback")
        self.assertEqual(self.archive.read_bytes(), before)
        self.assertEqual(self.history.read_bytes(), b'{"id":1}\n')
        self.assertFalse((self.root / "config/settings.json").exists())

    def test_partial_publish(self):
        real = Path.unlink

        def fail(path, *args, **kwargs):
            if path == self.history:
                raise OSError("interrupted")
            return real(path, *args, **kwargs)

        with patch.object(Path, "unlink", fail), self.assertRaises(OSError):
            layout.migrate(self.root, "former", "apply")
        self.assertTrue((self.root / layout.BACKUP / "pending").exists())
        layout.migrate(self.root, "former", "rollback")
        self.assertTrue(self.history.exists())
        self.assertFalse((self.root / "data/messages.jsonl").exists())

    def test_changed_destination(self):
        layout.migrate(self.root, "former", "apply")
        (self.root / "config/settings.json").write_bytes(b"edited")
        with self.assertRaises(ValueError):
            layout.migrate(self.root, "former", "rollback")
        self.assertFalse(self.history.exists())

    def test_busy(self):
        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            server.listen()
            (self.root / "data/web-port-runtime.json").write_text(
                json.dumps({"port": server.getsockname()[1]}))
            with self.assertRaises(ValueError):
                layout.migrate(self.root, "former", "apply")

    def test_conflicts(self):
        for name in ("../outside", "wrong"):
            with self.assertRaises(ValueError):
                layout.migrate(self.root, name, "apply")
        (self.root / "data/messages.jsonl").touch()
        with self.assertRaises(ValueError):
            layout.migrate(self.root, "former", "apply")
        self.assertTrue(self.history.exists())
