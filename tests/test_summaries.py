import io
import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from parity.http_ws_fixtures import web_server

from dchatroom.server import mcp_bridge
from dchatroom.server.store import MessageStore
from dchatroom.server.summaries import MAX_CHARS, SummaryStore


class SummaryStoreTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(
            self.enterContext(tempfile.TemporaryDirectory(prefix="summaries-"))
        )
        self.path = self.root / "data" / "summaries.json"
        self.store = SummaryStore(self.path)

    def test_existing_layout_and_empty_records_survive_loading(self):
        original = b'{"general": {}, "planning": {"text": "", "legacy": true}}\n'
        self.path.write_bytes(original)
        loaded = SummaryStore(self.path)

        self.assertIsNone(loaded.get("general"))
        self.assertIsNone(loaded.get("missing"))
        self.assertEqual(loaded.get("planning"), {"text": "", "legacy": True})
        self.assertEqual(loaded.get_all(), json.loads(original))
        self.assertEqual(self.path.read_bytes(), original)

    def test_trim_limit_and_channel_isolation_across_restart(self):
        self.assertIsNone(self.store.write("general", " \n\t ", "worker"))
        self.assertIsNone(self.store.write("general", "x" * (MAX_CHARS + 1), "worker"))
        self.assertFalse(self.store.delete("missing"))
        self.assertFalse(self.path.exists())
        general = self.store.write(
            "general",
            " " + "é" * MAX_CHARS + "\n",
            "worker",
            7,
            uid="general-id",
            updated_at=0,
        )
        planning = self.store.write(
            "planning", "Next steps", "worker", uid="planning-id"
        )

        self.assertEqual(
            general,
            {
                "uid": "general-id",
                "text": "é" * MAX_CHARS,
                "author": "worker",
                "updated_at": 0,
                "message_id": 7,
            },
        )
        self.assertIn("é", self.path.read_text(encoding="utf-8"))
        snapshot = SummaryStore(self.path)
        copy = snapshot.get("general")
        copy["text"] = "outside edit"
        all_entries = snapshot.get_all()
        all_entries["planning"]["text"] = "outside edit"
        self.assertEqual(snapshot.get_all(), {"general": general, "planning": planning})
        self.assertTrue(snapshot.delete("general"))
        self.assertEqual(SummaryStore(self.path).get_all(), {"planning": planning})

    def test_concurrent_channels_have_matching_memory_and_disk(self):
        channels = [f"channel-{i}" for i in range(12)]
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(
                pool.map(
                    lambda channel: self.store.write(channel, channel, "worker"),
                    channels,
                )
            )
        self.assertEqual(set(self.store.get_all()), set(channels))
        self.assertEqual(SummaryStore(self.path).get_all(), self.store.get_all())

    def test_save_errors_propagate_and_release_the_lock(self):
        self.store.write("general", "saved", "worker")
        before = self.path.read_bytes()
        with patch(
            "dchatroom.server.summaries.atomic_write_text", side_effect=PermissionError("locked")
        ):
            with self.assertRaisesRegex(PermissionError, "locked"):
                self.store.write("general", "updated", "worker")
            self.assertEqual(self.store.get("general")["text"], "updated")
            with self.assertRaisesRegex(PermissionError, "locked"):
                self.store.delete("general")
        self.assertIsNone(self.store.get("general"))
        self.assertEqual(self.path.read_bytes(), before)
        self.store.write("general", "retry", "worker")
        self.assertEqual(SummaryStore(self.path).get("general")["text"], "retry")

    def test_mcp_summary_entry_point_tracks_channel_message(self):
        messages = MessageStore(self.root / "messages.jsonl")
        planning = messages.add("worker", "Planning input", channel="planning")
        messages.add("worker", "General input", channel="general")
        with patch.multiple(
            mcp_bridge, summaries=self.store, store=messages, registry=None
        ):
            write = mcp_bridge.chat_summary(
                "write", "worker", "  Notes  ", channel=" planning "
            )
            self.assertEqual(write, "Summary for #planning updated (5 chars).")
            record = json.loads(
                mcp_bridge.chat_summary("read", "worker", channel="planning")
            )
            self.assertEqual(record, self.store.get("planning"))
            self.assertEqual(record["message_id"], planning["id"])
            self.assertIsNone(
                json.loads(mcp_bridge.chat_summary("read", "worker"))["text"]
            )
            self.assertEqual(
                mcp_bridge.chat_summary("write", "worker", "  ", channel="planning"),
                "Error: text is required.",
            )
            self.assertEqual(
                mcp_bridge.chat_summary(
                    "write", "worker", "x" * (MAX_CHARS + 1), channel="planning"
                ),
                "Error: summary too long (max 1000 characters).",
            )
        timeline = messages.get_recent(2, channel="planning")
        self.assertEqual(
            (timeline[-1]["text"], timeline[-1]["type"]), ("Notes", "summary")
        )

    def test_http_full_archive_round_trip_preserves_summary_records(self):
        self.store.write(
            "general", "General", "worker", uid="general-id", updated_at=12
        )
        self.store.write(
            "planning", "Plan first", "worker", uid="planning-id", updated_at=24
        )
        with web_server(self.root) as client:
            exported = client.get("/api/export")
            self.assertEqual(exported.status_code, 200)
        with ZipFile(io.BytesIO(exported.content)) as archive:
            records = json.loads(archive.read("summaries.json"))
        self.assertEqual(
            {entry["channel"]: entry["uid"] for entry in records},
            {"general": "general-id", "planning": "planning-id"},
        )

        target = self.root / "import-target"
        target.mkdir()
        with web_server(target) as client:
            imported = client.post(
                "/api/import",
                files={"file": ("summary.zip", exported.content, "application/zip")},
            )
            self.assertEqual(imported.status_code, 200, imported.text)
            self.assertEqual(
                imported.json()["sections"]["summaries"],
                {"created": 2, "updated": 0, "skipped": 0},
            )
        self.assertEqual(
            SummaryStore(target / "data" / "summaries.json").get_all(),
            self.store.get_all(),
        )
