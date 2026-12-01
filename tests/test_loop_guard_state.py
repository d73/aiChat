from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from loop_guard_state import BurstLimit, GuardScope, GuardSnapshot, JobResetHistory, LoopGuardStore, WakeResult


class LoopGuardStateTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(folder) / "loop_guard_state.json"
        self.now = 100
        self.guard = self.reopen()
        self.job = GuardScope("job", "same-id")
        self.channel = GuardScope("channel", "same-id")

    def reopen(self):
        return LoopGuardStore(self.path, clock=lambda: self.now)

    def pause(self, scope, prefix="wake"):
        for index in range(20):
            result = self.guard.record_wake(scope, f"{prefix}:{index}", index)
            self.assertIs(result.result, WakeResult.ALLOW)
        trip = self.guard.record_wake(scope, f"{prefix}:trip", 20)
        self.assertIs(trip.result, WakeResult.TRIPPED)
        return trip

    def test_independent_scopes_and_immediate_persisted_pause(self):
        trip = self.pause(self.job)
        self.assertTrue(trip.snapshot.paused)
        self.assertEqual(trip.snapshot.message_ids, tuple(range(20)))
        self.assertRegex(trip.snapshot.trip_id, r"^[0-9a-f]{64}$")
        self.assertEqual(trip.signals, ("hop_limit",))
        self.assertEqual(self.guard.snapshot(self.channel), GuardSnapshot())
        self.assertIs(self.guard.record_wake(self.channel, "wake:0", 0).result, WakeResult.ALLOW)
        self.assertIs(self.guard.record_wake(self.job, "wake:trip", 20).result, WakeResult.DUPLICATE)
        self.assertIs(self.guard.record_wake(self.job, "blocked-while-paused", 21).result, WakeResult.PAUSED)

        self.assertEqual(self.reopen().snapshot(self.job), trip.snapshot)
        self.assertTrue(self.guard.reset_from_human(self.job, "resume:1", paused_only=True))
        self.assertEqual(self.reopen().snapshot(self.job), GuardSnapshot())
        self.assertEqual(self.reopen().snapshot(self.channel).message_ids, (0,))
        self.assertIs(self.guard.record_wake(self.job, "blocked-while-paused", 21).result, WakeResult.DUPLICATE)
        self.assertEqual(trip.snapshot.message_ids, tuple(range(20)))

    def test_event_and_human_reset_replay_cannot_spend_or_reset_twice(self):
        self.guard.record_wake(self.channel, "initial-wake", 1)
        self.assertTrue(self.guard.reset_from_human(self.channel, "human:1"))
        self.guard = self.reopen()
        self.assertIs(self.guard.record_wake(self.channel, "initial-wake", 1).result, WakeResult.DUPLICATE)

        self.pause(self.channel, "next")
        self.assertFalse(self.guard.reset_from_human(self.channel, "human:1", paused_only=True))
        self.assertTrue(self.guard.snapshot(self.channel).paused)
        self.assertTrue(self.guard.reset_from_human(self.channel, "human:2", paused_only=True))
        self.assertFalse(self.guard.reset_from_human(self.channel, "human:2", paused_only=True))
        self.assertEqual(self.guard.snapshot(self.channel), GuardSnapshot())

    def test_retry_counting_is_thread_safe(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            outcomes = list(pool.map(
                lambda _: self.guard.record_wake(self.channel, "same-wake", 4).result,
                range(24),
            ))
        self.assertEqual(outcomes.count(WakeResult.ALLOW), 1)
        self.assertEqual(outcomes.count(WakeResult.DUPLICATE), 23)
        self.assertEqual(self.guard.snapshot(self.channel).message_ids, (4,))

    def test_counter_checkpoints_are_debounced_with_an_explicit_flush(self):
        self.guard.record_wake(self.job, "wake:1", 1)
        self.assertFalse(self.path.exists())
        self.guard.flush()
        self.assertFalse(self.path.exists())
        self.now += 1
        self.assertTrue(self.guard.flush())
        self.assertEqual(self.reopen().snapshot(self.job).message_ids, (1,))
        self.guard.record_wake(self.job, "wake:2", 2)
        self.assertTrue(self.guard.flush(force=True))
        self.assertEqual(self.reopen().snapshot(self.job).message_ids, (1, 2))

    def test_activation_and_three_unique_reviews_are_lifetime_milestones(self):
        self.assertTrue(self.guard.reset_for_activation(self.job))
        self.guard.record_wake(self.job, "wake:1", 1)
        self.assertFalse(self.guard.reset_for_activation(self.job))
        for cycle in ("review:1", "review:2", "review:3"):
            self.assertTrue(self.guard.reset_for_review(self.job, cycle))
            self.guard.record_wake(self.job, f"wake:{cycle}", 2)
            self.assertFalse(self.guard.reset_for_review(self.job, cycle))
            self.assertEqual(self.guard.snapshot(self.job).message_ids, (2,))
        self.guard.record_wake(self.channel, "unrelated:channel", 7)

        history = self.guard.job_history_for_close(self.job)
        self.assertTrue(history.activated and history.closed)
        self.assertTrue(self.guard.close_job(self.job, history))
        self.assertFalse(self.guard.close_job(self.job, history))
        self.assertNotIn(self.job.kind, [row["kind"] for row in json.loads(self.path.read_text())["scopes"]])
        self.assertEqual(self.guard.snapshot(self.channel).message_ids, (7,))

        persisted = JobResetHistory(**json.loads(json.dumps(asdict(history))))
        self.guard = self.reopen()
        self.assertTrue(self.guard.restore_job_history(self.job, persisted, "reopen:1"))
        self.assertEqual(self.guard.snapshot(self.job), GuardSnapshot())
        self.guard.record_wake(self.job, "after-reopen", 8)
        self.guard.flush(force=True)
        self.guard = self.reopen()
        self.assertFalse(self.guard.restore_job_history(self.job, persisted, "reopen:1"))
        self.assertFalse(self.guard.reset_for_activation(self.job))
        self.assertFalse(self.guard.reset_for_review(self.job, "review:4"))
        self.assertEqual(self.guard.snapshot(self.job).message_ids, (8,))
        self.assertEqual(self.guard.job_history_for_close(self.job, existing=persisted), persisted)
        self.assertTrue(self.guard.close_job(self.job, persisted))

    def test_close_rejects_stale_handoff_after_another_milestone(self):
        self.guard.reset_for_activation(self.job)
        stale = self.guard.job_history_for_close(self.job)
        self.guard.reset_for_review(self.job, "review:1")
        with self.assertRaisesRegex(ValueError, "history changed"):
            self.guard.close_job(self.job, stale)
        current = self.guard.job_history_for_close(self.job, existing=stale)
        self.assertEqual(len(current.reviews), 1)
        self.assertTrue(self.guard.close_job(self.job, current))

    def test_reopen_after_failed_close_write_clears_the_stale_pause(self):
        self.guard.reset_for_activation(self.job)
        self.pause(self.job)
        history = self.guard.job_history_for_close(self.job)
        with patch("loop_guard_state.atomic_write_text", side_effect=OSError("disk busy")):
            with self.assertLogs("loop_guard_state", "ERROR"):
                self.assertTrue(self.guard.close_job(self.job, history))
        self.guard = self.reopen()
        self.assertTrue(self.guard.snapshot(self.job).paused)
        self.assertTrue(self.guard.restore_job_history(self.job, history, "reopen:1"))
        self.assertEqual(self.reopen().snapshot(self.job), GuardSnapshot())
        self.assertFalse(self.guard.reset_for_activation(self.job))
        self.assertIs(self.guard.record_wake(self.job, "wake:0", 0).result, WakeResult.DUPLICATE)

    def test_resume_write_failure_keeps_memory_state_and_retries_without_corrupting_disk(self):
        self.pause(self.job)
        durable = self.path.read_bytes()
        with patch("loop_guard_state.atomic_write_text", side_effect=OSError("disk busy")):
            with self.assertLogs("loop_guard_state", "ERROR"):
                self.assertTrue(self.guard.reset_from_human(self.job, "resume:1", paused_only=True))
        self.assertEqual(self.guard.snapshot(self.job), GuardSnapshot())
        self.assertEqual(self.path.read_bytes(), durable)
        self.assertTrue(self.reopen().snapshot(self.job).paused)
        self.now += 1
        self.assertTrue(self.guard.flush())
        self.assertEqual(self.reopen().snapshot(self.job), GuardSnapshot())

    def test_failed_pause_write_retries_without_reemitting_trip(self):
        for index in range(20):
            self.guard.record_wake(self.job, f"wake:{index}", index)
        self.guard.flush(force=True)
        with patch("loop_guard_state.atomic_write_text", side_effect=OSError("disk busy")):
            with self.assertLogs("loop_guard_state", "ERROR"):
                self.assertIs(self.guard.record_wake(self.job, "trip", 20).result, WakeResult.TRIPPED)
        self.assertTrue(self.guard.snapshot(self.job).paused)
        self.assertFalse(self.reopen().snapshot(self.job).paused)
        self.assertIs(self.guard.record_wake(self.job, "trip", 20).result, WakeResult.DUPLICATE)
        self.assertIs(self.guard.record_wake(self.job, "later", 21).result, WakeResult.PAUSED)
        self.assertTrue(self.guard.flush(force=True))
        self.assertTrue(self.reopen().snapshot(self.job).paused)

    def test_close_delete_and_startup_sweep_remove_only_the_target_scopes(self):
        another_job = GuardScope("job", "retained")
        another_channel = GuardScope("channel", "retained")
        for scope in (self.job, self.channel, another_job, another_channel):
            self.guard.record_wake(scope, "wake", 1)
        self.assertTrue(self.guard.delete_channel(self.channel))
        restarted = self.reopen()
        self.assertEqual(restarted.prune_orphans(live_job_ids=["retained"], live_channel_ids=["retained"]), 1)
        restarted = self.reopen()
        self.assertEqual(restarted.snapshot(self.job), GuardSnapshot())
        self.assertEqual(restarted.snapshot(self.channel), GuardSnapshot())
        self.assertEqual(restarted.snapshot(another_job).message_ids, (1,))
        self.assertEqual(restarted.snapshot(another_channel).message_ids, (1,))

    def test_corrupt_unreadable_and_oversized_files_start_fresh_without_overwrite(self):
        for content in (b"not-json", b'{"version":1,"scopes":[{}]}',
                        b'{"version":true,"scopes":[]}', b" " * 129):
            with self.subTest(content=content), patch("loop_guard_state._FILE_LIMIT", 128):
                self.path.write_bytes(content)
                with self.assertLogs("loop_guard_state", "ERROR"):
                    self.assertEqual(self.reopen().snapshot(self.job), GuardSnapshot())
                self.assertEqual(self.path.read_bytes(), content)
        with patch("loop_guard_state.Path.open", side_effect=PermissionError("unreadable")):
            with self.assertLogs("loop_guard_state", "ERROR"):
                self.assertEqual(self.reopen().snapshot(self.job), GuardSnapshot())

    def test_persisted_data_uses_ids_only_and_stays_bounded(self):
        with patch("loop_guard_state._SCOPE_LIMIT", 2):
            self.guard.reset_for_activation(self.job)
            self.guard.record_wake(self.channel, "wake:1", 1)
            with self.assertRaises(OverflowError):
                self.guard.record_wake(GuardScope("channel", "new"), "event:1", 1)
        for index in range(400):
            self.guard.record_wake(self.job, f"private-event-id:{index}", index)
        self.guard.flush(force=True)
        text = self.path.read_text()
        self.assertNotIn("private-event-id", text)
        rows = json.loads(text)["scopes"]
        job = next(row for row in rows if row["kind"] == "job")
        self.assertEqual(job["message_ids"], list(range(20)))
        self.assertEqual(len(job["receipts"]), 256)
        self.assertIs(self.reopen().record_wake(self.job, "private-event-id:399", 399).result, WakeResult.DUPLICATE)

    def test_global_burst_spans_scopes_without_spending_local_hops(self):
        limit = BurstLimit(2, 5)
        self.guard = LoopGuardStore(self.path, burst_limit=limit, clock=lambda: self.now)
        self.assertIs(self.guard.record_wake(self.job, "first", 1).result, WakeResult.ALLOW)
        self.assertIs(self.guard.record_wake(self.job, "first", 1).result, WakeResult.DUPLICATE)
        self.assertIs(self.guard.record_wake(self.channel, "second", 2).result, WakeResult.ALLOW)
        self.guard.reset_from_human(self.channel, "reset")
        blocked = self.guard.record_wake(self.channel, "third", 3)
        self.assertIs(blocked.result, WakeResult.BURST_BLOCKED)
        self.assertEqual(blocked.signals, ("global_burst",))
        self.assertEqual(blocked.snapshot, GuardSnapshot())

        self.now += limit.window_seconds
        self.assertIs(self.guard.record_wake(self.channel, "third", 3).result, WakeResult.DUPLICATE)
        self.assertIs(self.guard.record_wake(self.channel, "fourth", 4).result, WakeResult.ALLOW)
        self.assertEqual(self.guard.snapshot(self.channel).message_ids, (4,))

    def test_scope_trip_captures_combined_signals_and_stable_metadata(self):
        self.guard = LoopGuardStore(self.path, burst_limit=BurstLimit(20, 5), clock=lambda: self.now)
        trip = self.pause(self.job)
        self.assertEqual(trip.signals, ("hop_limit", "global_burst"))
        self.assertEqual(trip.snapshot, self.reopen().snapshot(self.job))
        self.assertEqual(trip.snapshot.signals, trip.signals)
        self.assertTrue(self.guard.reset_from_human(self.job, "resume", paused_only=True))
        self.assertEqual(trip.snapshot.message_ids, tuple(range(20)))
        self.assertIsNotNone(trip.snapshot.trip_id)
