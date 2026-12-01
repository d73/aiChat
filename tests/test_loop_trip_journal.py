from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from loop_trip_journal import RECORD_LIMIT, RETENTION_SECONDS, TripJournal, TripRecord


class TripJournalTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "guard" / "trips.json"
        self.now = 1_800_000_000
        self.journal = self.open_journal()

    def open_journal(self):
        return TripJournal(self.path, clock=lambda: self.now)

    def trip(self, number=1, *, timestamp=None):
        return TripRecord(
            trip_id=f"{number:064x}",
            scope_kind="job",
            scope_id="job-uid",
            timestamp=self.now if timestamp is None else timestamp,
            agents=("codex-1", "claude"),
            pairs=(("codex-1", "claude"),),
            hop_count=3,
            signals=("hop_limit", "global_burst"),
            message_ids=(101, 101, 102),
        )

    def seed(self, rows, **extra):
        self.path.parent.mkdir(exist_ok=True)
        self.path.write_text(json.dumps({"version": 1, "trips": rows, **extra}), encoding="utf-8")

    def test_restart_keeps_metadata_and_first_record_for_repeated_trip(self):
        trip = self.trip()
        self.assertEqual(self.journal.record_trip(trip), trip)

        restarted = self.open_journal()
        self.assertEqual(restarted.get_trip(trip.trip_id), trip)
        self.assertEqual(restarted.record_trip(replace(trip, timestamp=self.now + 1)), trip)
        with self.assertRaises(ValueError):
            restarted.record_trip(replace(trip, scope_kind="channel"))
        self.assertEqual(len(json.loads(self.path.read_bytes())["trips"]), 1)

    def test_applies_age_cutoff_at_startup_and_while_idle(self):
        expired = self.trip(timestamp=self.now - RETENTION_SECONDS)
        live = self.trip(2, timestamp=expired.timestamp + 1)
        self.seed([asdict(expired), asdict(live)])

        restarted = self.open_journal()
        self.assertIsNone(restarted.get_trip(expired.trip_id))
        self.assertEqual(restarted.get_trip(live.trip_id), live)
        self.assertEqual([row["trip_id"] for row in json.loads(self.path.read_bytes())["trips"]],
                         [live.trip_id])

        self.now += 1
        restarted.rotate()
        self.assertEqual(json.loads(self.path.read_bytes())["trips"], [])
        self.assertIsNone(restarted.record_trip(live))
        self.assertIsNone(restarted.link_debug_job(live.trip_id, 17))

    def test_count_cap_keeps_newest_records_including_timestamp_ties(self):
        old = self.trip(0, timestamp=self.now - 1)
        records = [self.trip(index) for index in range(1, RECORD_LIMIT + 1)]
        self.seed([asdict(old), *(asdict(record) for record in records)])

        journal = self.open_journal()
        self.assertIsNone(journal.get_trip(old.trip_id))
        inserted = self.trip(RECORD_LIMIT + 1)
        self.assertEqual(journal.record_trip(inserted), inserted)
        self.assertIsNone(journal.get_trip(records[0].trip_id))
        self.assertIsNone(journal.record_trip(old))
        self.assertEqual(journal.get_trip(records[1].trip_id), records[1])
        self.assertEqual(len(json.loads(self.path.read_bytes())["trips"]), RECORD_LIMIT)

    def test_link_retries_keep_same_job_across_restarts(self):
        trip = self.trip()
        self.journal.record_trip(trip)
        linked = self.journal.link_debug_job(trip.trip_id, 17)
        self.assertEqual(linked, replace(trip, debug_job_id=17))
        self.assertIsNone(self.journal.link_debug_job(self.trip(99).trip_id, 17))

        restarted = self.open_journal()
        self.assertEqual(restarted.link_debug_job(trip.trip_id, 17), linked)
        self.assertEqual(restarted.record_trip(trip), linked)
        with self.assertRaises(ValueError):
            restarted.link_debug_job(trip.trip_id, 18)
        self.assertEqual(restarted.get_trip(trip.trip_id), linked)

    def test_concurrent_links_cannot_replace_the_first_job(self):
        trip = self.trip()
        self.journal.record_trip(trip)

        def attempt(job_id):
            try:
                return self.journal.link_debug_job(trip.trip_id, job_id).debug_job_id
            except ValueError:
                return None

        with ThreadPoolExecutor(max_workers=4) as workers:
            result = list(workers.map(attempt, [17, 17, 18, 18]))
        linked = self.open_journal().get_trip(trip.trip_id).debug_job_id
        self.assertEqual(result.count(linked), 2)
        self.assertEqual(result.count(None), 2)

    def test_invalid_rows_are_skipped_and_extra_fields_are_scrubbed(self):
        trip = self.trip()
        good = asdict(trip)
        forbidden = "fixture message body"
        self.seed([
            {**good, "text": forbidden},
            {**good, "debug_job_id": 17},
            {**asdict(self.trip(2)), "message_ids": [1, 2, True]},
            {**asdict(self.trip(3)), "agents": [forbidden]},
            {"trip_id": self.trip(4).trip_id},
            None,
        ], metadata=forbidden)

        with self.assertLogs("loop_trip_journal", level="WARNING") as logs:
            restarted = self.open_journal()
        self.assertIn("Skipped 5 invalid", logs.output[0])
        self.assertNotIn(forbidden, self.path.read_text(encoding="utf-8"))
        self.assertEqual(restarted.get_trip(trip.trip_id), trip)
        self.assertEqual(len(json.loads(self.path.read_bytes())["trips"]), 1)

    def test_unreadable_or_unknown_format_is_not_overwritten(self):
        self.path.parent.mkdir()
        for raw in (b'{"version":', b'{"version":2,"trips":[]}'):
            with self.subTest(raw=raw):
                self.path.write_bytes(raw)
                with self.assertRaises(ValueError):
                    self.open_journal()
                self.assertEqual(self.path.read_bytes(), raw)

    def test_failed_atomic_replace_keeps_previous_disk_and_memory_state(self):
        trip = self.trip()
        other = self.trip(2)
        self.journal.record_trip(trip)
        before = self.path.read_bytes()

        with patch("atomic_io.os.replace", side_effect=OSError("injected failure")):
            with self.assertRaises(OSError):
                self.journal.link_debug_job(trip.trip_id, 17)
            with self.assertRaises(OSError):
                self.journal.record_trip(other)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.journal.get_trip(trip.trip_id), trip)
        self.assertIsNone(self.journal.get_trip(other.trip_id))
        self.assertEqual(list(self.path.parent.glob("*.tmp")), [])

        self.assertEqual(self.journal.link_debug_job(trip.trip_id, 17).debug_job_id, 17)
        self.assertEqual(self.journal.record_trip(other), other)
        self.assertEqual(self.open_journal().get_trip(trip.trip_id).debug_job_id, 17)

    def test_rotation_write_failure_is_visible_and_retryable(self):
        trip = self.trip()
        self.journal.record_trip(trip)
        before = self.path.read_bytes()
        self.now += RETENTION_SECONDS
        with patch("loop_trip_journal.atomic_write_text", side_effect=OSError("injected failure")):
            with self.assertRaises(OSError):
                self.journal.get_trip(trip.trip_id)
            self.assertEqual(self.path.read_bytes(), before)

        self.assertIsNone(self.journal.get_trip(trip.trip_id))
        self.assertEqual(json.loads(self.path.read_bytes())["trips"], [])
