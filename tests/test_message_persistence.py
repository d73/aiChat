import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from dchatroom.common.atomic_io import atomic_write_text
from dchatroom.server.store import MessageStore


class MessagePersistenceTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = root / "messages.jsonl"
        self.store = MessageStore(str(self.path))
        self.events = []
        self.store.on_log_status(
            lambda: self.events.append(("log", self.store.log_status()["error"]))
        )
        self.store.on_message(lambda row: self.events.append(("message", row)))

    def test_failed_append_notifies_then_rewrites_without_duplicate_records(self):
        first = self.store.add("worker", "first", uid="first")
        self.events.clear()
        with (
            patch("dchatroom.server.store.os.fsync", side_effect=OSError("append failed")),
            self.assertLogs("dchatroom.server.store", level="WARNING"),
        ):
            result = self.store.add("worker", "déjà", uid="second")
        second = self.store.get_by_uid("second")
        self.assertEqual(result, {**second, "persistence_error": "append failed"})
        self.assertEqual(self.events, [("log", "append failed"), ("message", second)])

        third = self.store.add("worker", "third", uid="third")
        self.assertEqual(self.events[-2:], [("log", None), ("message", third)])
        expected = [first, second, third]
        self.assertEqual(MessageStore(str(self.path)).get_recent(), expected)
        lines = [json.dumps(row, ensure_ascii=False) for row in expected]
        self.assertEqual(
            self.path.read_bytes(), ("\n".join(lines) + "\n").encode("utf-8")
        )

    def test_once_failure_rolls_back_index_and_retry_delivers_only_once(self):
        first = self.store.add("worker", "first", uid="first")
        previous = self.path.read_bytes()
        self.events.clear()
        with (
            patch("dchatroom.server.store.atomic_write_text", side_effect=OSError("replace failed")),
            self.assertRaisesRegex(OSError, "replace failed"),
        ):
            self.store.add("worker", "retry me", uid="once", once=True)
        self.assertIsNone(self.store.get_by_uid("once"))
        self.assertEqual(self.store.get_recent(), [first])
        self.assertEqual(self.events, [])
        self.assertEqual(self.path.read_bytes(), previous)

        added = self.store.add("worker", "retry me", uid="once", once=True)
        self.assertEqual(added["id"], first["id"] + 1)
        self.assertEqual(
            self.store.add("worker", "ignored", uid="once", once=True), added
        )
        self.assertEqual(self.events, [("message", added)])
        self.assertEqual(MessageStore(str(self.path)).get_recent(), [first, added])

    def test_update_failure_retains_disk_snapshot_and_save_order_on_retry(self):
        first = self.store.add("worker", "first")
        second = self.store.add("worker", "original")
        self.events.clear()
        writes = []
        marker = self.path.with_name(self.path.name + ".next-id")

        def fail_log_only(path, value):
            writes.append(path)
            if path == self.path:
                raise OSError("replace failed")
            atomic_write_text(path, value)

        with (
            patch("dchatroom.server.store.atomic_write_text", side_effect=fail_log_only),
            self.assertRaisesRegex(OSError, "replace failed"),
        ):
            self.store.update_message(second["id"], {"text": "updated"})
        self.assertEqual(writes, [marker, self.path])
        self.assertEqual(MessageStore(str(self.path)).get_recent(), [first, second])
        self.assertEqual(self.store.get_by_id(second["id"])["text"], "updated")
        self.assertEqual(self.events, [])

        updated = self.store.update_message(second["id"], {"reply_to": first["id"]})
        self.assertEqual(MessageStore(str(self.path)).get_recent(), [first, updated])
