"""G1.4 recovery contracts using the existing isolated store fixtures."""
import unittest
from unittest.mock import patch

from tests import test_job_watchdog as watchdog
from tests import test_quota_handoff as quota
from tests import test_schedules as schedules
from tests import test_job_wait_targets as waits


class BackgroundRecoveryTests(unittest.TestCase):
    def fixture(self, case):
        fixture = case()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        return fixture

    def test_snooze_between_poll_and_tick_survives_restart(self):
        f = self.fixture(watchdog.JobWatchdogTests)
        tick = f.jobs.tick_watchdog

        def snooze_first(*args):
            f.watchdog.action(f.job_id, "snooze", 30)
            return tick(*args)

        with patch.object(f.jobs, "tick_watchdog", side_effect=snooze_first) as write:
            f.tick(15)
            write.assert_called_once()
        f.open_stores()
        f.tick(44.99)
        self.assertEqual(f.job_alerts(), [])
        f.agents.trigger_sync.assert_not_called()
        f.tick(45)
        f.tick(45)
        self.assertEqual(len(f.job_alerts()), 1)
        f.agents.trigger_sync.assert_called_once()

    def test_wait_receipt_failure_preserves_first_binding(self):
        f = self.fixture(waits.JobWaitTargetTests)
        f.set_target(f.job, f.target)
        f.jobs.update_status(f.target["id"], waits.CLOSED)
        wake, = f.jobs.pending_wait_wakes()
        key = wake["job_id"], wake["uid"]
        self.assertEqual(f.jobs.bind_wait_wake(*key, "worker-id"), "worker-id")
        with patch.object(f.jobs, "_save", side_effect=OSError("disk")):
            with self.assertRaises(OSError):
                f.jobs.finish_wait_wake(*key)
        jobs = waits.JobStore(f.path)
        self.assertEqual(jobs.bind_wait_wake(*key, "replacement-id"), "worker-id")
        jobs.finish_wait_wake(key[0], "stale")
        self.assertEqual(len(jobs.pending_wait_wakes()), 1)
        jobs.finish_wait_wake(*key)
        jobs.finish_wait_wake(*key)
        self.assertEqual(waits.JobStore(f.path).pending_wait_wakes(), [])

    def test_paused_one_shot_requires_resume_after_restart(self):
        f = self.fixture(schedules.OneShotDeliveryTests)
        self.addCleanup(f.messages._db.close)
        key = f.schedule["id"]
        f.schedules.toggle(key)
        restored = schedules.ScheduleStore(str(f.schedule_path))
        with (patch("aichat.server.schedules.time.time", return_value=201),
              patch.object(f.app, "schedules", restored),
              patch.object(f.app, "_system_event") as event):
            f.app._dispatch_due_schedules()
            f.delivered.assert_not_called()
            event.assert_not_called()
            restored.toggle(key)
            f.app._dispatch_due_schedules()
            f.app._dispatch_due_schedules()
            event.assert_called_once()
        f.delivered.assert_called_once()
        self.assertIsNone(schedules.ScheduleStore(str(f.schedule_path)).get(key))

    def test_recovery_before_restart_fences_old_quota_offer(self):
        f = self.fixture(quota.TestQuotaTransitions)
        f.event()
        offer = f.tick(10)["quota_offer"]
        f.event(2, "recovered")
        f.producers = f.open_producers()
        f.jobs = f.open_jobs()
        with self.assertRaises(quota.AssignmentConflict):
            f.accept(offer)
        for minute in (11, 12):
            job = f.tick(minute)
            self.assertEqual(job["assignee"], "owner")
            self.assertNotIn("quota_offer", job)
            self.assertFalse(job.get("quota_pause_card"))
