"""On-disk compatibility for ordinary JobStore operations."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from dchatroom.jobs.job_lifecycle import new_lifecycle
from dchatroom.jobs.jobs import JobStore


class JobPersistenceTests(TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(TemporaryDirectory()))
        self.path = root / "jobs.json"
        self.marker = root / "jobs.json.next-id"
        self.record = {
            "id": 6,
            "uid": "existing-job",
            "title": "Café",
            "type": "job",
            "channel": "general",
            "lifecycle": new_lifecycle(),
            "sort_order": 3,
            "messages": [],
            "updated_at": 100,
            "_extra": {"value": "naïve"},
        }
        self.original = self.encode_record(self.record)
        self.path.write_bytes(self.original)

    @staticmethod
    def encode_record(record: dict) -> bytes:
        return (json.dumps([record], indent=2, ensure_ascii=False) + "\n").encode("utf-8")

    def test_reload_preserves_bytes_and_loads_the_higher_id_floor(self) -> None:
        for marker, expected_id in ((b"2\n", 7), (b"19\n", 19)):
            with self.subTest(marker=marker):
                self.path.write_bytes(self.original)
                self.marker.write_bytes(marker)
                history = Mock(side_effect=AssertionError("Existing marker should skip the history scan"))
                store = JobStore(self.path, history_next_id=history)

                self.assertEqual(self.path.read_bytes(), self.original)
                self.assertEqual(self.marker.read_bytes(), marker)
                self.assertEqual(store.get(6)["title"], "Café")
                self.assertEqual(store.create("Next", "job", "general", "ben")["id"], expected_id)
                history.assert_not_called()

    def test_failed_update_rolls_back_and_retry_emits_after_bytes_are_replaced(self) -> None:
        store = JobStore(self.path)
        events = []
        store.on_change(lambda action, data: events.append((action, data["title"], self.path.read_bytes())))
        with (
            patch("dchatroom.jobs.jobs.atomic_write_text", side_effect=PermissionError(13, "denied")),
            self.assertRaises(OSError) as error,
        ):
            store.update_title(6, "Étude")
        self.assertEqual(error.exception.filename, str(self.path.resolve()))
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertEqual(store.get(6)["title"], "Café")
        self.assertEqual(events, [])

        with patch("dchatroom.jobs.jobs.time.time", return_value=200):
            store.update_title(6, "Étude")
        expected = self.encode_record(dict(self.record, title="Étude", updated_at=200))
        self.assertEqual(events, [("update", "Étude", expected)])
        self.assertEqual(self.path.read_bytes(), expected)
        self.assertEqual(JobStore(self.path).get(6)["title"], "Étude")
        self.assertEqual(self.path.read_bytes(), expected)
