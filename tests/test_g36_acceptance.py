"""Independent Jobs acceptance. Use only disposable stores and simulated time."""
import unittest
from unittest.mock import patch

from aichat.jobs.job_lifecycle import ACTIVE, CLOSED
from aichat.jobs.jobs import AssignmentConflict, JobStore
from jobs_fixture import synthetic_profile


class JobsAcceptance(unittest.TestCase):
    def setUp(self):
        self.room = self.enterContext(synthetic_profile())
        self.jobs = self.room.store
        self.worker = {"name": "worker", "identity_id": "worker-id"}

    def restart(self):
        self.jobs = JobStore(self.room.root / "jobs.json")

    def close(self, job, peer=True):
        return self.jobs.close_as_peer(
            job["id"], channel="team", actor=self.worker, is_peer=peer,
            expected_version=job["lifecycle"]["version"], note="Acceptance complete")

    def test_standard_permission_and_retry_after_restart(self):
        key = self.room.active_id
        original = self.jobs.get(key)
        with self.assertRaises(AssignmentConflict):
            self.close(original, peer=False)
        self.restart()
        self.assertEqual(self.jobs.get(key)["lifecycle"]["core_id"], ACTIVE)
        self.close(original)
        self.restart()
        messages = self.jobs.get_messages(key)
        self.close(original)
        self.assertEqual(self.jobs.get_messages(key), messages)
        self.assertEqual(self.jobs.get(key)["lifecycle"]["core_id"], CLOSED)

    def test_wait_delivery_crash_after_receipt(self):
        key = self.room.active_id
        target = self.room.todo["id"]
        self.jobs.set_wait_target(key, {"kind": "job", "job_id": target},
                                  can_read=lambda job: True, is_operator=True)
        self.jobs.update_status(target, CLOSED)
        self.restart()
        wake, = self.jobs.pending_wait_wakes()
        uid = wake["uid"]
        self.assertEqual(self.jobs.bind_wait_wake(key, uid, "worker-id"), "worker-id")
        self.assertTrue(self.room.deliver(uid))
        with patch.object(self.jobs, "_save", side_effect=OSError("interrupted receipt")):
            with self.assertRaises(OSError):
                self.jobs.finish_wait_wake(key, uid)
        self.restart()
        self.assertEqual(self.jobs.bind_wait_wake(key, uid, "other-id"), "worker-id")
        self.assertFalse(self.room.deliver(uid))
        self.jobs.finish_wait_wake(key, uid)
        self.restart()
        self.assertEqual(self.jobs.pending_wait_wakes(), [])

    def test_thread_and_attachment_survive_restart_and_clock_boundary(self):
        key = self.room.active_id
        messages = self.jobs.get_messages(key)
        self.assertEqual(messages[-1]["attachments"][0]["name"], "note.txt")
        for seconds in (1799, 1, 1800):
            self.room.clock.advance(seconds)
            self.restart()
            self.assertEqual(self.jobs.get_messages(key), messages)
            self.assertEqual((self.room.root / "uploads/note.txt").read_bytes(), b"fixture")

    def review(self, job, actor, action):
        return self.jobs.review(job["id"], job_uid=job["uid"], actor=actor, action=action,
                                expected_version=job["lifecycle"]["version"],
                                identity=actor + "-id")

    def request_review(self, **policy):
        job = self.jobs.create("Panel", "job", "team", "leader", assignee="worker",
                               status="done", **policy)
        return self.review(job, "worker", "request")

    def test_review_cannot_replace_close_permission(self):
        job = self.request_review(workflow="independent_review", reviewer="reviewer")
        with self.assertRaises(PermissionError):
            self.review(job, "worker", "approve")
        with self.assertRaises(ValueError):
            self.close(job)
        changes = self.review(job, "reviewer", "request_changes")
        again = self.review(changes, "worker", "request")
        with self.assertRaises(ValueError):
            self.review(job, "reviewer", "approve")
        approved = self.review(again, "reviewer", "approve")
        self.restart()
        with self.assertRaises(AssignmentConflict):
            self.close(approved, peer=False)
        self.close(approved)
        self.assertEqual(self.jobs.get(job["id"])["lifecycle"]["core_id"], CLOSED)

    def customization(self):
        from aichat.jobs.customization import JobCustomization
        return JobCustomization(self.jobs, channel="team", reviewer="reviewer", test_room=True)

    def activate(self):
        rule = self.customization()
        preview = rule.command(dict(channel="team", action="preview", text=(
            "Require independent review for new UI Jobs. "
            "Escalate after 30 minutes and show overdue reviews.")), operator=True)
        self.assertFalse(preview["active"])
        rows = rule.command(dict(channel="team", action="simulate"), operator=True)["simulation"]
        self.assertEqual([(r["minute"], r["overdue"], r["alerts"], r["can_close"])
                          for r in rows if r["minute"] in (29, 30)],
                         [(29, False, 0, False), (30, True, 1, False)])
        self.assertFalse(rule.creation("team", ["UI"]))
        command = dict(channel="team", action="activate", version=preview["version"])
        with self.assertRaises(PermissionError):
            rule.command(command, operator=False)
        rule.command(command, operator=True)
        self.assertFalse(rule.creation("other", ["UI"]))
        self.assertFalse(rule.creation("team", ["build"]))
        return rule

    def test_scoped_timer_and_undo(self):
        existing = self.jobs.get(self.room.active_id)
        rule = self.activate()
        job = self.request_review(**rule.creation("team", ["UI"]))
        key = job["id"]
        self.jobs.add_message(key, "worker", "Keep this reply")
        with self.assertRaises(ValueError):
            self.close(job)
        alerts = []
        for seconds, expected in [(1799, []), (1, [(key, "leader")]), (60, [(key, "leader")])]:
            self.room.clock.advance(seconds)
            self.restart()
            rule = self.customization()
            rule.tick(self.room.clock(), lambda *args: alerts.append(args))
            self.assertEqual(alerts, expected)
            self.assertEqual(bool(self.jobs.get(key)["workflow"].get("overdue")), bool(expected))
        approved = self.review(self.jobs.get(key), "reviewer", "approve")
        replies = self.jobs.get_messages(key)
        undo = rule.command(dict(channel="team", action="preview_undo"), operator=True)
        rule.command(dict(channel="team", action="undo", version=undo["version"]), operator=True)
        self.restart()
        self.assertFalse(self.customization().creation("team", ["UI"]))
        self.assertEqual(self.jobs.get(key)["workflow"], approved["workflow"])
        self.assertEqual(self.jobs.get_messages(key), replies)
        self.assertEqual(self.jobs.get(existing["id"])["lifecycle"], existing["lifecycle"])

    def test_uncertain_notification_is_not_replayed(self):
        rule = self.activate()
        job = self.request_review(**rule.creation("team", ["UI"]))
        self.room.clock.advance(1800)

        def interrupted(*args):
            raise OSError("lost acknowledgement")

        with self.assertRaises(OSError):
            rule.tick(self.room.clock(), interrupted)
        self.restart()
        self.customization().tick(self.room.clock(), lambda *args: self.fail("duplicate"))
        hidden = self.jobs.delivery_events(can_read=lambda row: False, kind="review")
        self.assertFalse(hidden["events"])
        visible = self.jobs.delivery_events(can_read=lambda row: row["id"] == job["id"],
                                            kind="review")
        self.assertEqual([e["state"] for e in visible["events"]], ["uncertain"])
