import tempfile
import unittest
from pathlib import Path

from aichat.server.rules import RuleStore


class RuleIsolationTests(unittest.TestCase):
    def test_callers_and_callbacks_cannot_mutate_live_rules(self):
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / "rules.json")
            store = RuleStore(path)
            observed = []
            store.on_change(lambda _, rule: rule["roles"].clear())
            store.on_change(lambda _, rule: observed.append(rule["roles"][:]))
            proposed = store.propose("Test", "codex", roles=["Architect"])
            key = proposed["id"]
            expected = RuleStore(path).get(key)
            assert expected is not None
            self.assertEqual(observed, [expected["roles"]])
            for snapshot in (proposed, store.get(key), store.list_all()[0]):
                assert snapshot is not None
                snapshot["roles"].clear()
                snapshot["text"] = "changed"
                self.assertEqual(store.get(key), expected)
            for changed in (store.activate(key), store.edit(key, text="Edited")):
                assert changed is not None
                changed["roles"].clear()
            self.assertEqual(store.get(key), RuleStore(path).get(key))

    def test_encoding_failure_does_not_publish_or_consume_an_id(self):
        with tempfile.TemporaryDirectory() as folder:
            store = RuleStore(str(Path(folder) / "rules.json"))
            with self.assertRaises(UnicodeEncodeError):
                store.propose("\ud800", "codex", initial_status="active")
            self.assertEqual((store.epoch, store.list_all()), (0, []))
            rule = store.propose("valid", "codex", initial_status="active")
            self.assertEqual(rule["id"], 1)
            with self.assertRaises(UnicodeEncodeError):
                store.edit(1, text="\ud800")
            self.assertEqual((store.epoch, store.get(1)), (1, rule))
