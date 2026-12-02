import json
import tempfile
import unittest
from pathlib import Path

from dchatroom.server.store import MessageStore


class HistoryReadTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = root / "messages.jsonl"
        records = [
            {"id": 40, "text": "Legacy General"},
            {"id": 20, "channel": "ops", "text": "Ops one"},
            {
                "id": 30,
                "channel": "general",
                "text": "General pivot",
                "metadata": {"labels": []},
            },
            {"id": 10, "channel": "general", "text": "General late import"},
            {"id": 50, "channel": "ops", "text": "Ops two"},
            {"id": 60, "channel": "general", "text": "General new"},
            {"id": 70, "channel": "", "text": "Explicit empty channel"},
        ]
        path.write_text(
            "".join(json.dumps(record) + "\n" for record in records), encoding="utf-8"
        )
        self.store = MessageStore(str(path))

    def test_recent_windows_follow_log_position_and_keep_legacy_payload(self):
        recent = self.store.get_recent(4, channel="general")
        self.assertEqual([row["id"] for row in recent], [40, 30, 10, 60])
        self.assertNotIn("channel", recent[0])
        self.assertEqual(
            [row["id"] for row in self.store.get_recent(2, channel="general")], [10, 60]
        )
        self.assertEqual(
            [row["id"] for row in self.store.get_recent(-2, channel="general")],
            [10, 60],
        )
        self.assertEqual(
            [row["id"] for row in self.store.get_recent(0, channel="")],
            [40, 20, 30, 10, 50, 60, 70],
        )

    def test_id_bounds_keep_position_order_and_channel_scope(self):
        earlier, more = self.store.get_before(60, count=2, channel="general")
        self.assertEqual(([row["id"] for row in earlier], more), ([30, 10], True))
        earlier, more = self.store.get_before(50, count=0, channel="general")
        self.assertEqual(([row["id"] for row in earlier], more), ([10], True))
        self.assertEqual(self.store.get_before(40, channel="missing"), ([], False))

        self.assertEqual(
            [row["id"] for row in self.store.get_since(10, "general", limit=2)],
            [40, 30],
        )
        self.assertEqual(
            [row["id"] for row in self.store.get_since(10, "general")], [40, 30, 60]
        )
        self.assertEqual(
            [row["id"] for row in self.store.get_since(10, "")],
            [40, 20, 30, 50, 60, 70],
        )
        self.assertEqual(self.store.get_since(10, "general", limit=0), [])

    def test_context_orders_by_id_preserves_pivot_and_returns_fresh_neighbors(self):
        pivot = self.store.get_by_id(30)
        context = self.store.get_message_context(pivot, count=1)
        self.assertEqual([row["id"] for row in context], [10, 30, 40])
        self.assertIs(context[1], pivot)
        self.assertNotIn("channel", context[-1])
        context[0]["text"] = "Changed copy"
        pivot["metadata"]["labels"].append("caller label")
        copied_pivot = self.store.get_by_id(30)
        self.assertEqual(copied_pivot["metadata"]["labels"], [])
        self.assertEqual(
            self.store.get_message_context(copied_pivot, count=1)[0]["text"],
            "General late import",
        )

        empty_channel = {"id": 69, "channel": ""}
        self.assertEqual(
            [row["id"] for row in self.store.get_message_context(empty_channel)],
            [69, 70],
        )
