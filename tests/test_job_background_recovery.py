"""G1.4 recovery contracts using the existing isolated store fixtures."""
import asyncio
import unittest
from unittest.mock import AsyncMock, Mock, patch

from aichat.jobs.gateway import JobGateway
from aichat.jobs.job_service import JobService
from aichat.server.run import _plugin_job_callbacks, _restart_resolver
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
        gateway = Mock(wraps=JobGateway(None, f.jobs))
        f.watchdog.jobs = gateway
        tick = f.jobs.tick_watchdog

        def snooze_first(*args):
            f.watchdog.action(f.job_id, "snooze", 30)
            return tick(*args)

        with patch.object(f.jobs, "tick_watchdog", side_effect=snooze_first) as write:
            f.tick(15)
            write.assert_called_once()
        gateway.tick_watchdog.assert_called_once()
        gateway.watchdog_action.assert_called_once()
        gateway.deliver_watchdog_wake.assert_called_once()
        self.assertEqual(gateway.watchdog_action.call_args.args[3:5], ("snooze", 30))
        f.open_stores()
        f.watchdog.jobs = JobGateway(None, f.jobs)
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

    def test_deferred_restart_preserves_current_boot_and_retries_same_uid(self):
        f = self.fixture(waits.JobWaitTargetTests)
        restart = {"kind": "server_restart"}
        f.jobs.set_wait_target(f.job["id"], restart, can_read=f.reader, is_operator=True)
        room = waits.Application()
        room.jobs = waits.JobStore(f.path, boot_id="boot-b")
        room.app.state.job_gateway = JobGateway(None, room.jobs)
        room.registry = Mock()
        room.registry.get_instance.return_value = {"identity_id": "worker-id"}
        room.agents = Mock()
        queue = room.agents.queue_job_wait_wake
        queue.side_effect = [False, True]
        room.jobs.set_wait_target(f.target["id"], restart, can_read=f.reader, is_operator=True)
        self.assertEqual(room.jobs.get(f.job["id"])["wait_target"], restart)
        self.assertEqual(room.jobs.pending_wait_wakes(), [])

        # Resume after readiness. The first enqueue refuses delivery during a toggle.
        _restart_resolver(room.app.state.job_gateway)()
        wake, = room.jobs.pending_wait_wakes()
        self.assertEqual(wake["job_id"], f.job["id"])
        room._dispatch_wait_wakes()
        room.jobs = waits.JobStore(f.path, boot_id="boot-b")
        room.app.state.job_gateway = JobGateway(None, room.jobs)
        _restart_resolver(room.app.state.job_gateway)()
        pending, = room.jobs.pending_wait_wakes()
        self.assertEqual(pending["uid"], wake["uid"])
        room._dispatch_wait_wakes()
        room._dispatch_wait_wakes()
        self.assertEqual([call.kwargs["wake_uid"] for call in queue.call_args_list],
                         [wake["uid"], wake["uid"]])
        self.assertEqual(room.jobs.pending_wait_wakes(), [])
        self.assertEqual(room.jobs.get(f.target["id"])["wait_target"], restart)

    def test_general_schedule_dispatches_with_jobs_disabled(self):
        f = self.fixture(schedules.OneShotDeliveryTests)
        self.addCleanup(f.messages._db.close)
        room = waits.Application()
        room.app.state.jobs_enabled = False
        room.schedules = f.schedules
        room.store = f.messages
        with (patch("aichat.server.schedules.time.time", return_value=201),
              patch.object(room, "_system_event") as event):
            room._dispatch_due_schedules()
            room._dispatch_due_schedules()
            event.assert_called_once()
        f.delivered.assert_called_once()
        self.assertEqual(f.messages.get_recent()[0]["text"], "@codex ping")

    def test_disabled_pass_keeps_registry_and_status_without_job_effects(self):
        f = self.fixture(waits.JobWaitTargetTests)
        room = waits.Application()
        state = room.app.state
        state.jobs_enabled = False
        state.job_gateway = None
        state.quota_producers = Mock()
        state.job_waits_ready = Mock()
        room.registry = Mock()
        room.agents = Mock()
        room.broadcast_status = AsyncMock()
        with (patch("aichat.server.app.PresenceMonitor") as monitor,
              patch.object(room, "_expire_crashed_agents", return_value=set())):
            monitor.return_value.poll.return_value = (set(), False)
            check = room._make_background_check(f.path.parent, None, None)
            self.assertTrue(check())
            room._dispatch_wait_wakes()
            asyncio.run(room._quota_report_changed())
        room.registry.reconcile_quota_fences.assert_called_once()
        state.quota_producers.retry_cleanup.assert_called_once()
        room.broadcast_status.assert_awaited_once()
        room.agents.dispatch_job_invitations.assert_not_called()
        room.agents.queue_job_wait_wake.assert_not_called()

    def test_disabled_plugin_callbacks_refuse_calls_and_restart_is_inert(self):
        for name, callback in _plugin_job_callbacks(None).items():
            with self.subTest(name=name), self.assertRaisesRegex(RuntimeError, "Jobs are disabled"):
                callback()
        self.assertIsNone(_restart_resolver(None)())

    def test_plugin_preserves_status_precondition_and_copy_boundary(self):
        f = self.fixture(waits.JobWaitTargetTests)
        gateway = JobGateway(JobService(f.jobs, None, None, None), f.jobs)
        callbacks = _plugin_job_callbacks(gateway)
        key = f.job["id"]
        self.assertEqual(callbacks["list_jobs"](status="done"), f.jobs.list_all(status="done"))
        with patch.object(gateway, "update_status", wraps=gateway.update_status) as write:
            result = callbacks["update_job_status"](key, waits.CLOSED, expected_status=waits.ACTIVE)
            write.assert_called_once_with(key, waits.CLOSED, expected_status=waits.ACTIVE)
            self.assertEqual(result["lifecycle"]["core_id"], waits.CLOSED)
            result["lifecycle"].clear()
            self.assertEqual(callbacks["get_job"](key)["lifecycle"]["core_id"], waits.CLOSED)
