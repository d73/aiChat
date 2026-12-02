import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from dchatroom.sessions.session_store import SessionStore, validate_session_template


class SessionTemplateTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.builtins = self.root / "templates"
        self.builtins.mkdir()
        self.sessions = self.root / "sessions.json"
        self.custom = self.root / "custom_templates.json"

    def store(self):
        return SessionStore(str(self.sessions), str(self.builtins))

    def write_json(self, path, value):
        path.write_text(json.dumps(value), encoding="utf-8")

    def test_sorted_discovery_override_and_delete_match_reload(self):
        self.write_json(self.builtins / "z-last.json", {"id": "shared", "name": "Built-in"})
        self.write_json(self.builtins / "a-first.json", {"name": "First"})
        self.write_json(self.custom, [{"id": "shared", "name": "Custom"}, {"id": "only", "name": "Only"}])
        store = self.store()
        self.assertEqual(["a-first", "shared", "only"], [t["id"] for t in store.get_templates()])
        self.assertFalse(store.get_template("a-first")["is_custom"])
        self.assertFalse(store.delete_custom_template("a-first"))
        self.assertEqual("Custom", store.get_template("shared")["name"])

        draft = {"id": "shared", "name": "Révision"}
        saved = store.save_custom_template(draft)
        self.assertEqual({**draft, "is_custom": True}, saved)
        self.assertNotIn("is_custom", draft)
        self.assertEqual(["only", "shared"], [t["id"] for t in json.loads(self.custom.read_text("utf-8"))])
        self.assertEqual(saved, self.store().get_template("shared"))
        self.assertIn("Révision", self.custom.read_text("utf-8"))

        self.assertTrue(store.delete_custom_template("shared"))
        self.assertIsNone(store.get_template("shared"))
        self.assertEqual("Built-in", self.store().get_template("shared")["name"])

    def test_invalid_json_is_ignored_and_next_save_recovers(self):
        (self.builtins / "bad.json").write_text("{", encoding="utf-8")
        self.custom.write_text("[", encoding="utf-8")
        with self.assertLogs("dchatroom.sessions.session_store", level="WARNING") as logs:
            store = self.store()
        self.assertIn("Failed to load template bad.json", logs.output[0])
        self.assertIn("Failed to load custom templates", logs.output[1])
        self.assertEqual([], store.get_templates())
        saved = store.save_custom_template({"id": "new", "name": "New"})
        self.assertEqual([saved], self.store().get_templates())

    def test_failed_write_leaves_memory_and_disk_unchanged(self):
        store = self.store()
        saved = store.save_custom_template({"id": "one", "name": "Original"})
        prior_bytes = self.custom.read_bytes()
        with patch("dchatroom.sessions.session_store.atomic_write_text", side_effect=OSError("write failed")):
            with self.assertRaisesRegex(OSError, "write failed"):
                store.save_custom_template({"id": "one", "name": "Replacement"})
            with self.assertRaisesRegex(OSError, "write failed"):
                store.delete_custom_template("one")
        with self.assertRaises(KeyError):
            store.save_custom_template({"name": "Missing ID"})
        with self.assertRaises(TypeError):
            store.save_custom_template({"id": [], "name": "Unusable ID"})
        self.assertEqual(saved, store.get_template("one"))
        self.assertEqual(prior_bytes, self.custom.read_bytes())

    def test_validation_reports_errors_in_phase_order(self):
        template = {"roles": ["speaker"], "phases": [
            None,
            {"participants": ["outsider"], "prompt": "x" * 201},
            {"name": "Close", "participants": []},
        ]}
        self.assertEqual([
            "Missing or invalid 'name' (string required)",
            "Phase 1: must be an object",
            "Phase 2: missing 'name'",
            "Phase 2: participant 'outsider' not in roles list",
            "Phase 2: prompt too long (201 chars, max 200)",
            "Phase 3: 'participants' must be a non-empty array",
            "No phase marked as 'is_output: true'",
        ], validate_session_template(template))
