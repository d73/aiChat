from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from dchatroom.common.loop_guard_state import BurstLimit, GuardScope, GuardSnapshot, JobResetHistory, LoopGuardStore, WakeResult


class LoopGuardStateTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(folder) / "loop_guard_state.json"
        self.now = 100
        self.guard = self.reopen()
        self.job = GuardScope("job", "same-id")
        self.channel = GuardScope("channel", "same-id")

    def reopen(self, *, hop_limit=20):
        return LoopGuardStore(self.path, hop_limit=hop_limit, clock=lambda: self.now)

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
        retry = self.guard.record_wake(self.job, "wake:trip", 20)
        self.assertIs(retry.result, WakeResult.PAUSED)
        self.assertEqual(retry.snapshot.trip_id, trip.snapshot.trip_id)
        self.assertIs(self.guard.record_wake(self.job, "blocked-while-paused", 21).result, WakeResult.PAUSED)

        self.assertEqual(self.reopen().snapshot(self.job), trip.snapshot)
        self.assertTrue(self.guard.reset_from_human(self.job, "resume:1", paused_only=True))
        self.assertEqual(self.reopen().snapshot(self.job), GuardSnapshot())
        self.assertEqual(self.reopen().snapshot(self.channel).message_ids, (0,))
        self.assertIs(self.guard.record_wake(self.job, "wake:trip", 20).result, WakeResult.ALLOW)
        self.assertIs(self.guard.record_wake(self.job, "blocked-while-paused", 21).result, WakeResult.ALLOW)
        self.assertEqual(self.guard.snapshot(self.job).message_ids, (20, 21))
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
        with patch("dchatroom.common.loop_guard_state.atomic_write_text", side_effect=OSError("disk busy")):
            with self.assertLogs("dchatroom.common.loop_guard_state", "ERROR"):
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
        with patch("dchatroom.common.loop_guard_state.atomic_write_text", side_effect=OSError("disk busy")):
            with self.assertLogs("dchatroom.common.loop_guard_state", "ERROR"):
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
        with patch("dchatroom.common.loop_guard_state.atomic_write_text", side_effect=OSError("disk busy")):
            with self.assertLogs("dchatroom.common.loop_guard_state", "ERROR"):
                self.assertIs(self.guard.record_wake(self.job, "trip", 20).result, WakeResult.TRIPPED)
        self.assertTrue(self.guard.snapshot(self.job).paused)
        self.assertFalse(self.reopen().snapshot(self.job).paused)
        self.assertIs(self.guard.record_wake(self.job, "trip", 20).result, WakeResult.PAUSED)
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
        backup = self.path.with_suffix(".json.corrupt")
        for content in (b"not-json", b'{"version":1,"scopes":[{}]}',
                        b'{"version":true,"scopes":[]}', b" " * 129):
            with self.subTest(content=content), patch("dchatroom.common.loop_guard_state._FILE_LIMIT", 128):
                self.path.write_bytes(content)
                with self.assertLogs("dchatroom.common.loop_guard_state", "ERROR"):
                    self.assertEqual(self.reopen().snapshot(self.job), GuardSnapshot())
                self.assertFalse(self.path.exists())
                self.assertEqual(backup.read_bytes(), content)
        self.guard.record_wake(self.job, "fresh", 1)
        self.guard.flush(force=True)
        self.assertEqual(self.reopen().snapshot(self.job).message_ids, (1,))
        self.assertEqual(backup.read_bytes(), b" " * 129)
        with patch("dchatroom.common.loop_guard_state.Path.open", side_effect=PermissionError("unreadable")):
            with self.assertLogs("dchatroom.common.loop_guard_state", "ERROR"):
                self.assertEqual(self.reopen().snapshot(self.job), GuardSnapshot())

    def test_persisted_data_uses_ids_only_and_stays_bounded(self):
        for batch in range(16):
            for index in range(20):
                wake = f"private-event-id:{batch}:{index}"
                self.assertIs(self.guard.record_wake(self.job, wake, index).result, WakeResult.ALLOW)
            if batch < 15:
                self.guard.reset_from_human(self.job, f"reset:{batch}")
        self.guard.record_wake(self.job, "trip", 20)
        self.guard.flush(force=True)
        text = self.path.read_text()
        self.assertNotIn("private-event-id", text)
        job, = json.loads(text)["scopes"]
        self.assertEqual(job["message_ids"], list(range(20)))
        self.assertEqual(len(job["receipts"]), 256)
        retry = self.reopen().record_wake(self.job, "private-event-id:15:19", 19)
        self.assertIs(retry.result, WakeResult.DUPLICATE)

    def test_global_burst_spans_scopes_without_spending_local_hops(self):
        limit = BurstLimit(2, 5)
        self.guard = LoopGuardStore(self.path, hop_limit=20, burst_limit=limit, clock=lambda: self.now)
        self.assertIs(self.guard.record_wake(self.job, "first", 1).result, WakeResult.ALLOW)
        self.assertIs(self.guard.record_wake(self.job, "first", 1).result, WakeResult.DUPLICATE)
        self.assertIs(self.guard.record_wake(self.channel, "second", 2).result, WakeResult.ALLOW)
        self.guard.reset_from_human(self.channel, "reset")
        blocked = self.guard.record_wake(self.channel, "third", 3)
        self.assertIs(blocked.result, WakeResult.BURST_BLOCKED)
        self.assertEqual(blocked.signals, ("global_burst",))
        self.assertEqual(blocked.snapshot, GuardSnapshot())

        self.assertIs(self.guard.record_wake(self.channel, "third", 3).result, WakeResult.BURST_BLOCKED)
        self.now += limit.window_seconds
        self.assertIs(self.guard.record_wake(self.channel, "third", 3).result, WakeResult.ALLOW)
        self.assertIs(self.guard.record_wake(self.channel, "third", 3).result, WakeResult.DUPLICATE)
        self.assertEqual(self.guard.snapshot(self.channel).message_ids, (3,))

    def test_scope_trip_captures_combined_signals_and_stable_metadata(self):
        self.guard = LoopGuardStore(self.path, hop_limit=20, burst_limit=BurstLimit(20, 5), clock=lambda: self.now)
        trip = self.pause(self.job)
        self.assertEqual(trip.signals, ("hop_limit", "global_burst"))
        self.assertEqual(trip.snapshot, self.reopen().snapshot(self.job))
        self.assertEqual(trip.snapshot.signals, trip.signals)
        self.assertTrue(self.guard.reset_from_human(self.job, "resume", paused_only=True))
        self.assertEqual(trip.snapshot.message_ids, tuple(range(20)))
        self.assertIsNotNone(trip.snapshot.trip_id)

    def test_milestones_cannot_clear_a_pause_or_spend_reset_credit(self):
        trip = self.pause(self.job)
        self.assertFalse(self.guard.reset_for_activation(self.job))
        self.assertFalse(self.guard.reset_for_review(self.job, "review:1"))
        self.assertEqual(self.reopen().snapshot(self.job), trip.snapshot)
        self.assertTrue(self.guard.reset_from_human(self.job, "resume", paused_only=True))
        self.assertTrue(self.guard.reset_for_activation(self.job))
        self.assertTrue(self.guard.reset_for_review(self.job, "review:1"))

    def test_human_and_wake_receipts_with_the_same_event_id_are_independent(self):
        self.assertIs(self.guard.record_wake(self.job, "shared-id", 1).result, WakeResult.ALLOW)
        self.assertTrue(self.guard.reset_from_human(self.job, "shared-id"))
        self.assertIs(self.guard.record_wake(self.job, "next", 2).result, WakeResult.ALLOW)
        self.assertFalse(self.guard.reset_from_human(self.job, "shared-id"))
        self.assertIs(self.guard.record_wake(self.job, "shared-id", 1).result, WakeResult.DUPLICATE)
        self.assertEqual(self.guard.snapshot(self.job).message_ids, (2,))

    def test_capacity_evicts_the_fewest_hops_then_oldest_scope(self):
        oldest = GuardScope("channel", "oldest")
        fuller = GuardScope("channel", "fuller")
        newer = GuardScope("channel", "newer")
        self.guard.record_wake(fuller, "first", 1)
        self.guard.record_wake(fuller, "second", 2)
        self.guard.record_wake(oldest, "first", 1)
        self.guard.record_wake(newer, "first", 1)
        self.guard.flush(force=True)
        self.guard = self.reopen()
        with patch("dchatroom.common.loop_guard_state._SCOPE_LIMIT", 3), self.assertLogs("dchatroom.common.loop_guard_state", "WARNING") as logs:
            self.assertIs(self.guard.record_wake(self.job, "first", 1).result, WakeResult.ALLOW)
        self.assertIn("Evicted idle loop guard scope channel oldest", logs.output[0])
        self.guard.flush(force=True)
        restored = self.reopen()
        self.assertEqual(restored.snapshot(oldest), GuardSnapshot())
        self.assertEqual(restored.snapshot(newer).message_ids, (1,))
        self.assertEqual(restored.snapshot(fuller).message_ids, (1, 2))

    def test_capacity_all_paused_returns_fail_open_result_without_raising(self):
        self.pause(self.job)
        self.pause(self.channel)
        other = GuardScope("job", "other")
        with patch("dchatroom.common.loop_guard_state._SCOPE_LIMIT", 2), self.assertLogs("dchatroom.common.loop_guard_state", "WARNING"):
            result = self.guard.record_wake(other, "wake", 1)
            self.assertIs(result.result, WakeResult.CAPACITY)
            self.assertFalse(self.guard.reset_from_human(other, "human"))
            self.assertFalse(self.guard.reset_for_activation(other))
            self.assertFalse(self.guard.reset_for_review(other, "review"))
            self.assertFalse(self.guard.restore_job_history(other, JobResetHistory(closed=True), "reopen"))
        self.assertTrue(self.guard.snapshot(self.job).paused)
        self.assertTrue(self.guard.snapshot(self.channel).paused)

    def test_capacity_retains_unhanded_job_milestones(self):
        self.guard.reset_for_activation(self.job)
        with patch("dchatroom.common.loop_guard_state._SCOPE_LIMIT", 1), self.assertLogs("dchatroom.common.loop_guard_state", "WARNING"):
            self.assertIs(self.guard.record_wake(self.channel, "first", 1).result, WakeResult.CAPACITY)
        self.assertFalse(self.guard.reset_for_activation(self.job))

    def test_quarantine_failure_cannot_overwrite_original_and_is_retried(self):
        content = b"invalid data"
        self.path.write_bytes(content)
        with patch("dchatroom.common.loop_guard_state.Path.replace", side_effect=PermissionError("file busy")):
            with self.assertLogs("dchatroom.common.loop_guard_state", "ERROR"):
                restarted = self.reopen()
                self.assertTrue(restarted.reset_from_human(self.channel, "reset"))
        self.assertEqual(self.path.read_bytes(), content)
        self.assertTrue(restarted.flush(force=True))
        self.assertEqual(self.path.with_suffix(".json.corrupt").read_bytes(), content)
        self.assertFalse(self.reopen().reset_from_human(self.channel, "reset"))

    def test_close_merges_only_three_earliest_review_cycles(self):
        self.guard.reset_for_review(self.job, "later-first")
        self.guard.reset_for_review(self.job, "later-second")
        local = self.guard.job_history_for_close(self.job)
        existing = JobResetHistory(closed=True, reviews=("a" * 64, "b" * 64))
        combined = self.guard.job_history_for_close(self.job, existing=existing)
        self.assertEqual(combined.reviews, (*existing.reviews, local.reviews[0]))
        self.assertTrue(self.guard.close_job(self.job, combined))

    def test_lowering_limit_trips_on_next_new_wake_without_losing_counted_ids(self):
        for index in range(5):
            self.assertIs(self.guard.record_wake(self.job, f"wake:{index}", index).result, WakeResult.ALLOW)

        self.guard.set_hop_limit(2)
        self.assertFalse(self.guard.snapshot(self.job).paused)
        self.assertIs(self.guard.record_wake(self.job, "wake:0", 0).result, WakeResult.DUPLICATE)
        decision = self.guard.record_wake(self.job, "next", 5)
        self.assertIs(decision.result, WakeResult.TRIPPED)
        self.assertEqual(decision.snapshot.message_ids, tuple(range(5)))

    def test_raising_limit_keeps_paused_scope_and_updates_future_wakes(self):
        self.guard.set_hop_limit(1)
        self.guard.record_wake(self.job, "first", 1)
        trip = self.guard.record_wake(self.job, "next", 2)
        self.assertIs(trip.result, WakeResult.TRIPPED)

        self.guard.set_hop_limit(3)
        blocked = self.guard.record_wake(self.job, "next", 2)
        self.assertIs(blocked.result, WakeResult.PAUSED)
        self.assertEqual(blocked.snapshot, trip.snapshot)

        self.assertTrue(self.guard.reset_from_human(self.job, "resume", paused_only=True))
        for index in range(3):
            self.assertIs(self.guard.record_wake(self.job, f"new:{index}", index).result, WakeResult.ALLOW)
        self.assertIs(self.guard.record_wake(self.job, "new:trip", 3).result, WakeResult.TRIPPED)

    def test_paused_file_loads_under_reraised_or_lowered_configured_limit(self):
        self.guard.set_hop_limit(50)
        for index in range(50):
            self.assertIs(self.guard.record_wake(self.job, f"wake:{index}", index).result, WakeResult.ALLOW)
        high_trip = self.guard.record_wake(self.job, "high-trip", 50)
        self.assertIs(high_trip.result, WakeResult.TRIPPED)

        self.guard.set_hop_limit(1)
        self.guard.record_wake(self.channel, "first", 1)
        low_trip = self.guard.record_wake(self.channel, "low-trip", 2)
        self.assertIs(low_trip.result, WakeResult.TRIPPED)

        for limit in (1, 20, 50):
            with self.subTest(limit=limit):
                restarted = self.reopen(hop_limit=limit)
                self.assertEqual(restarted.snapshot(self.job), high_trip.snapshot)
                self.assertEqual(restarted.snapshot(self.channel), low_trip.snapshot)

    def test_limit_must_be_a_normalized_settings_integer(self):
        for limit in (0, 51, True, "20", 2.0):
            with self.subTest(limit=limit):
                with self.assertRaises(ValueError):
                    self.reopen(hop_limit=limit)
                with self.assertRaises(ValueError):
                    self.guard.set_hop_limit(limit)

    def test_full_fanout_admission_and_retry_use_a_rolling_sixty_second_window(self):
        self.guard = LoopGuardStore(self.path, hop_limit=20, burst_limit=BurstLimit(60, 60), clock=lambda: self.now)
        first = self.guard.record_wake(self.job, "first", 1, recipient_count=35)
        self.assertIs(first.result, WakeResult.ALLOW)
        self.assertEqual(first.snapshot.hop_count, 1)

        self.now += 20
        second = self.guard.record_wake(self.channel, "second", 2, recipient_count=25)
        self.assertIs(second.result, WakeResult.ALLOW)
        self.assertEqual(second.snapshot.hop_count, 1)
        self.assertIs(
            self.guard.record_wake(self.job, "first", 1, recipient_count=35).result,
            WakeResult.DUPLICATE,
        )

        self.now += 39
        denied = self.guard.record_wake(self.channel, "deferred", 3, recipient_count=35)
        self.assertIs(denied.result, WakeResult.BURST_BLOCKED)
        self.assertEqual(denied.snapshot.message_ids, (2,))
        self.now += 1
        self.assertIs(
            self.guard.record_wake(self.channel, "too-many", 4, recipient_count=36).result,
            WakeResult.BURST_BLOCKED,
        )
        retry = self.guard.record_wake(self.channel, "deferred", 3, recipient_count=35)
        self.assertIs(retry.result, WakeResult.ALLOW)
        self.assertEqual(retry.snapshot.message_ids, (2, 3))
        self.assertIs(
            self.guard.record_wake(self.channel, "deferred", 3, recipient_count=35).result,
            WakeResult.DUPLICATE,
        )
        self.assertIs(
            self.guard.record_wake(self.job, "next", 5, recipient_count=1).result,
            WakeResult.BURST_BLOCKED,
        )

    def test_weighted_simultaneous_trip_does_not_charge_either_budget(self):
        self.guard = LoopGuardStore(self.path, hop_limit=1, burst_limit=BurstLimit(60, 60), clock=lambda: self.now)
        self.assertIs(self.guard.record_wake(self.job, "first", 1, recipient_count=55).result, WakeResult.ALLOW)
        trip = self.guard.record_wake(self.job, "trip", 2, recipient_count=6)
        self.assertIs(trip.result, WakeResult.TRIPPED)
        self.assertEqual(trip.signals, ("hop_limit", "global_burst"))
        self.assertEqual(trip.snapshot.message_ids, (1,))
        fills_remaining = self.guard.record_wake(self.channel, "fits", 3, recipient_count=5)
        self.assertIs(fills_remaining.result, WakeResult.ALLOW)
        self.assertEqual(fills_remaining.snapshot.hop_count, 1)
        self.assertEqual(self.reopen().snapshot(self.job), trip.snapshot)

    def test_concurrent_fanouts_cannot_partially_spend_headroom(self):
        self.guard = LoopGuardStore(self.path, hop_limit=20, burst_limit=BurstLimit(60, 60), clock=lambda: self.now)
        scopes = (self.job, self.channel)
        with ThreadPoolExecutor(max_workers=2) as pool:
            decisions = list(pool.map(
                lambda scope: self.guard.record_wake(scope, "fanout", 1, recipient_count=40).result,
                scopes,
            ))
        self.assertCountEqual(decisions, [WakeResult.ALLOW, WakeResult.BURST_BLOCKED])
        winner = scopes[decisions.index(WakeResult.ALLOW)]
        deferred = scopes[decisions.index(WakeResult.BURST_BLOCKED)]
        self.assertEqual(self.guard.snapshot(winner).message_ids, (1,))
        self.assertEqual(self.guard.snapshot(deferred), GuardSnapshot())
        self.assertIs(self.guard.record_wake(winner, "fits", 2, recipient_count=20).result, WakeResult.ALLOW)
        self.assertIs(
            self.guard.record_wake(deferred, "fanout", 1, recipient_count=40).result,
            WakeResult.BURST_BLOCKED,
        )

    def test_resolved_recipient_count_must_be_positive_integer(self):
        for count in (0, -1, True, 1.5, "2"):
            with self.subTest(count=count):
                with self.assertRaisesRegex(ValueError, "positive integer"):
                    self.guard.record_wake(self.job, "wake", 1, recipient_count=count)
        self.assertEqual(self.guard.snapshot(self.job), GuardSnapshot())
