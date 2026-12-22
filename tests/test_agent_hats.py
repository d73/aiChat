import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aichat.server.agent_hats import AgentHats


class AgentHatTests(unittest.TestCase):
    def test_snapshots_and_failed_writes_do_not_change_saved_hats(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        hats = AgentHats(lambda: root / "hats.json")
        self.assertIsNotNone(hats.set("Alice", "invalid"))
        self.assertIsNone(hats.set("Alice", "<svg/>"))
        hats.snapshot().clear()
        with patch("aichat.server.agent_hats.atomic_write_text", side_effect=OSError):
            with self.assertRaises(OSError):
                hats.clear("alice")
        self.assertEqual(hats.snapshot(), {"alice": "<svg/>"})
        hats.load()
        self.assertEqual(hats.snapshot(), {"alice": "<svg/>"})
        self.assertTrue(hats.clear("ALICE"))
        self.assertFalse(hats.clear("alice"))
        hats.load()
        self.assertEqual(hats.snapshot(), {})
