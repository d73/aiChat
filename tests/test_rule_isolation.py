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
