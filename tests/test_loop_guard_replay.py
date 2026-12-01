"""Verify scoped guard policy and compare the two burst accounting units."""

import unittest

from tests.fixtures.loop_guard_replay import (
    CHANNEL,
    EXCLUDED,
    JOB_A,
    JOB_B,
    RECEIPT_LIMIT,
    Replay,
    UpstreamAuthority,
    event,
    measure,
    sequence,
    workloads,
)

CALIBRATION_HOP_LIMIT = 20


class LoopGuardReplayTests(unittest.TestCase):
    def test_normal_handoffs_continue_and_legacy_146_counter_would_pause(self):
        wakes = workloads()["healthy-146-paced"]
        replay = Replay(
            hop_limit=CALIBRATION_HOP_LIMIT,
            burst=(60, 60),
            upstream=UpstreamAuthority(),
        )
        for wake in wakes:
            self.assertEqual(replay.route(wake), "allow")
        first_legacy_trip = next(
            wake for hop, wake in enumerate(wakes, start=1) if hop > 50
        )
        self.assertEqual(
            (first_legacy_trip.event_id, first_legacy_trip.second), (50, 9000)
        )
        self.assertEqual({state.hops for state in replay.live.values()}, {15})

    def test_scope_hopping_spends_both_budgets_without_resetting_either(self):
        replay = Replay(hop_limit=CALIBRATION_HOP_LIMIT, upstream=UpstreamAuthority())
        wakes = sequence(42, spacing=1, scopes=[CHANNEL, JOB_A])
        self.assertEqual(
            [replay.route(wake) for wake in wakes], ["allow"] * 40 + ["scope-trip"] * 2
        )
        self.assertEqual(replay.route(wakes[-1]), "duplicate")
        self.assertEqual(replay.route(event(100, scope=JOB_B)), "allow")
        self.assertFalse(replay.human_reset(CHANNEL, authorized=False))
        self.assertEqual(replay.route(event(101)), "paused")
        self.assertTrue(replay.human_reset(JOB_A, authorized=True))
        self.assertEqual(replay.route(event(102, scope=JOB_A)), "allow")
        self.assertTrue(replay.budget(CHANNEL).paused)

    def test_configured_hop_limits_change_the_trip_without_changing_burst_units(self):
        for hop_limit in (4, CALIBRATION_HOP_LIMIT):
            with self.subTest(hop_limit=hop_limit):
                replay = Replay(
                    hop_limit=hop_limit, burst=(60, 60), upstream=UpstreamAuthority()
                )
                wakes = sequence(
                    hop_limit + 1, spacing=1, scopes=[CHANNEL], recipients=2
                )
                self.assertEqual(
                    [replay.route(wake) for wake in wakes],
                    ["allow"] * hop_limit + ["scope-trip"],
                )
                self.assertEqual(replay.budget(CHANNEL).hops, hop_limit)
                self.assertEqual(len(replay.wake_times), 2 * hop_limit)
                self.assertEqual(replay.route(event(99, scope=JOB_A)), "allow")

    def test_excluded_and_unrouted_messages_leave_budgets_unchanged(self):
        replay = Replay(
            hop_limit=CALIBRATION_HOP_LIMIT,
            burst=(60, 60),
            upstream=UpstreamAuthority(),
        )
        for index, kind in enumerate(sorted(EXCLUDED)):
            self.assertEqual(replay.route(event(index, kind=kind)), "excluded")
        self.assertEqual(replay.route(event(99, recipients=0)), "excluded")
        self.assertEqual(replay.live, {})
        self.assertFalse(replay.wake_times)
        self.assertEqual(replay.route(event(100, recipients=4)), "allow")
        self.assertEqual(replay.budget(CHANNEL).hops, 1)
        self.assertEqual(len(replay.wake_times), 4)

    def test_global_ceiling_recovers_after_window_without_resetting_scope(self):
        replay = Replay(
            hop_limit=CALIBRATION_HOP_LIMIT, burst=(4, 10), upstream=UpstreamAuthority()
        )
        self.assertEqual(replay.route(event(0, recipients=3)), "allow")
        self.assertEqual(replay.route(event(1, scope=JOB_A, recipients=2)), "burst")
        self.assertEqual(replay.budget(JOB_A).hops, 0)
        self.assertEqual(replay.route(event(2, scope=JOB_B)), "allow")
        self.assertEqual(replay.route(event(3, scope=JOB_A)), "burst")
        self.assertEqual(replay.route(event(10, scope=JOB_A, recipients=2)), "allow")
        self.assertEqual(
            replay.route(event(1, second=11, scope=JOB_A, recipients=2)), "duplicate"
        )
        self.assertEqual(replay.budget(CHANNEL).hops, 1)

    def test_retries_and_replays_need_upstream_authority_after_local_eviction(self):
        authority = UpstreamAuthority()
        protected = Replay(hop_limit=CALIBRATION_HOP_LIMIT, upstream=authority)
        local_only = Replay(hop_limit=CALIBRATION_HOP_LIMIT)
        original = event(0)
        for replay in (protected, local_only):
            self.assertEqual(replay.route(original), "allow")
            self.assertEqual(replay.route(original), "duplicate")
            for index in range(1, RECEIPT_LIMIT + 1):
                if (index - 1) % CALIBRATION_HOP_LIMIT == 0:
                    replay.human_reset(CHANNEL, authorized=True)
                self.assertEqual(replay.route(event(index)), "allow")
            self.assertNotIn(original.event_id, replay.budget(CHANNEL).receipts)
        self.assertEqual(protected.route(original), "duplicate")
        self.assertEqual(local_only.route(original), "allow")
        self.assertEqual(
            Replay(hop_limit=CALIBRATION_HOP_LIMIT, upstream=authority).route(original),
            "duplicate",
        )

    def test_job_lifetime_milestones_and_stale_wakes_after_reopen(self):
        authority = UpstreamAuthority()
        replay = Replay(hop_limit=CALIBRATION_HOP_LIMIT, upstream=authority)
        self.assertEqual(replay.route(event(1)), "allow")
        prior = event(2, scope=JOB_A)
        late = event(3, scope=JOB_A)
        self.assertEqual(replay.route(prior), "allow")
        self.assertTrue(replay.activate(JOB_A))
        self.assertEqual(replay.budget(JOB_A).hops, 0)
        self.assertEqual(replay.route(event(7, scope=JOB_A)), "allow")
        self.assertFalse(replay.activate(JOB_A))
        self.assertEqual(replay.budget(JOB_A).hops, 1)
        for cycle in (10, 11, 12):
            self.assertTrue(replay.review(JOB_A, cycle))
            self.assertFalse(replay.review(JOB_A, cycle))
        self.assertFalse(replay.review(JOB_A, 13))
        self.assertTrue(replay.close_job(JOB_A))
        self.assertNotIn(JOB_A, replay.live)
        self.assertEqual(replay.route(late), "stale")

        # Reopen rebuilds the closed Job's counter from its lifetime history.
        replay.reopen_job(JOB_A)
        self.assertFalse(replay.activate(JOB_A))
        self.assertFalse(replay.review(JOB_A, 13))
        self.assertEqual(replay.route(prior), "stale")
        self.assertEqual(replay.route(late), "stale")
        self.assertEqual(replay.route(event(4, scope=JOB_A, generation=1)), "allow")
        self.assertFalse(replay.close_job(JOB_A))
        self.assertNotIn(JOB_A, replay.live)
        self.assertEqual(replay.budget(CHANNEL).hops, 1)
        self.assertEqual(replay.route(event(5)), "allow")
        replay.delete_channel(CHANNEL)
        self.assertNotIn(CHANNEL, replay.live)
        self.assertEqual(replay.route(event(6)), "stale")

    def test_recommended_ceiling_accepts_samples_and_intercepts_dense_loops(self):
        cases = workloads()
        for name in ("healthy-146-paced", "healthy-fanout", "healthy-two-waves"):
            self.assertEqual(
                measure(cases[name], (60, 60), hop_limit=CALIBRATION_HOP_LIMIT),
                (0, None),
            )
        for name, expected in (("loop-fast", 12.0), ("loop-moderate", 48.0)):
            blocked, first = measure(
                cases[name], (60, 60), hop_limit=CALIBRATION_HOP_LIMIT
            )
            self.assertGreater(blocked, 0)
            self.assertAlmostEqual(first, expected)
        self.assertEqual(
            measure(cases["loop-slow"], (60, 60), hop_limit=CALIBRATION_HOP_LIMIT),
            (0, None),
        )

    def test_per_event_ceiling_undercounts_fanout(self):
        case = workloads()["loop-fanout"]
        self.assertEqual(
            measure(case, (60, 60), hop_limit=CALIBRATION_HOP_LIMIT), (40, 3.0)
        )
        self.assertEqual(
            measure(
                case, (60, 60), hop_limit=CALIBRATION_HOP_LIMIT, count_recipients=False
            ),
            (0, None),
        )


if __name__ == "__main__":
    unittest.main()
