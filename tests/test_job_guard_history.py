import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from dchatroom.jobs.jobs import JobStore
from dchatroom.common.loop_guard_state import GuardScope, JobResetHistory, LoopGuardStore


class JobGuardHistoryTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = root / "jobs.json"
        self.store = JobStore(self.path)
        self.guard = LoopGuardStore(root / "guard.json", hop_limit=4)

    def transition(self, job, event, **options):
        return self.store.transition_job(
            job["id"],
            event,
            actor="operator",
            actor_kind="human",
            expected_uid=job["uid"],
            expected_version=job["lifecycle"]["version"],
            operation_id=f"{event}-{job['lifecycle']['version']}",
            **options,
        )

    def review(self, job, cycle, **overrides):
        scope = {
            "expected_uid": job["uid"],
            "expected_version": job["lifecycle"]["version"],
        }
        return self.store.record_guard_review(
            job["id"], review_cycle_id=cycle, **(scope | overrides)
        )

    def request(self, closed):
        return self.store.request_reopen(
            closed["id"],
            expected_uid=closed["uid"],
            expected_version=closed["lifecycle"]["version"],
            requester="operator",
            reason="Follow up on the completed work",
        )["request"]

    def approve(self, closed, request):
        return self.store.decide_reopen(
            closed["id"],
            request["id"],
            expected_uid=closed["uid"],
            expected_version=closed["lifecycle"]["version"],
            actor="operator",
            role="owner",
            decision="approve",
        )["job"]

    def corrupt_history(self, raw):
        records = json.loads(self.path.read_bytes())
        records[0]["_loop_guard_reset_history"] = raw
        original = json.dumps(records).encode()
        self.path.write_bytes(original)
        self.store = JobStore(self.path)
        return original

    def test_corrupt_guard_context_uses_audit_and_warns_once_without_saving(self):
        job = self.store.create("Work", "job", "general", "operator")
        active = self.transition(job, "start")
        closed = self.transition(active, "complete")
        request = self.request(closed)
        self.approve(closed, request)
        for raw in (
            [],
            {"activated": True, "closed": False},
            {"activated": True, "closed": False, "reviews": ["bad-digest"]},
            {
                "activated": True,
                "closed": False,
                "reviews": [str(n) * 64 for n in range(4)],
            },
        ):
            with self.subTest(raw=raw):
                original = self.corrupt_history(raw)
                with self.assertLogs("dchatroom.jobs.jobs", "WARNING") as logs:
                    first = self.store.get_guard_context(job["id"])
                    self.assertEqual(self.store.get_guard_context(job["id"]), first)
                self.assertEqual(len(logs.output), 1)
                self.assertNotIn("bad-digest", logs.output[0])
                self.assertEqual(first.generation, request["id"])
                self.assertTrue(first.history.activated)
                self.assertTrue(first.history.closed)
                self.assertEqual(len(first.history.reviews), 3)
                self.assertEqual(self.path.read_bytes(), original)

    def test_close_recovers_corrupt_history_and_persists_with_lifecycle(self):
        job = self.store.create("Work", "job", "general", "operator")
        active = self.transition(job, "start")
        original = self.corrupt_history(None)
        with self.assertLogs("dchatroom.jobs.jobs", "WARNING") as logs:
            with (
                patch.object(self.store, "_save", side_effect=OSError("write failed")),
                self.assertRaisesRegex(OSError, "write failed"),
            ):
                self.transition(active, "complete")
            self.assertEqual(self.path.read_bytes(), original)
            self.transition(active, "complete")
        self.assertEqual(len(logs.output), 1)
        with self.assertNoLogs("dchatroom.jobs.jobs", "WARNING"):
            context = JobStore(self.path).get_guard_context(job["id"])
        self.assertFalse(context.is_open)
        self.assertTrue(context.history.activated)
        self.assertTrue(context.history.closed)
        self.assertEqual(len(context.history.reviews), 3)

    def test_corrupt_history_exhausts_review_budget_until_and_after_repair(self):
        job = self.store.create("Work", "job", "general", "operator")
        active = self.transition(job, "start")
        original = self.corrupt_history(
            {"activated": "yes", "closed": False, "reviews": []}
        )
        with self.assertLogs("dchatroom.jobs.jobs", "WARNING") as logs:
            self.assertIsNone(self.review(active, "new-review"))
            self.assertIsNone(self.review(active, "another-review"))
        self.assertEqual(len(logs.output), 1)
        self.assertEqual(self.path.read_bytes(), original)

        updated = self.transition(active, "set_flags", flags=["attention"])
        self.store = JobStore(self.path)
        with self.assertNoLogs("dchatroom.jobs.jobs", "WARNING"):
            self.assertIsNone(self.review(updated, "new-review"))
        context = self.store.get_guard_context(job["id"])
        self.assertTrue(context.history.activated)
        self.assertFalse(context.history.closed)
        self.assertEqual(len(context.history.reviews), 3)

    def test_close_is_atomic_and_persists_before_scope_cleanup(self):
        job = self.store.create("Work", "job", "general", "operator")
        scope = GuardScope("job", job["uid"])
        active = self.transition(job, "start")
        self.assertTrue(self.guard.reset_for_activation(scope))
        recorded = self.review(active, "cycle-one")
        self.assertTrue(self.guard.reset_for_review(scope, "cycle-one"))
        expected = JobResetHistory(
            activated=True, closed=True, reviews=recorded.reviews
        )
        updates = []

        def after_commit(action, row):
            if action == "update" and row["status"] == "archived":
                context = JobStore(self.path).get_guard_context(job["id"])
                updates.append(context)
                self.guard.close_job(scope, context.history)

        self.store.on_change(after_commit)
        before = self.path.read_bytes()
        with (
            patch.object(self.store, "_save", side_effect=OSError("write failed")),
            self.assertRaisesRegex(OSError, "write failed"),
        ):
            self.transition(active, "complete")
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(updates, [])
        self.assertEqual(self.store.get_guard_context(job["id"]).history, recorded)
        self.assertEqual(self.guard.job_history_for_close(scope), expected)

        closed = self.transition(active, "complete")
        self.assertEqual(len(updates), 1)
        self.assertFalse(updates[0].is_open)
        self.assertEqual(updates[0].history, expected)
        self.assertEqual(
            self.guard.job_history_for_close(scope), JobResetHistory(closed=True)
        )
        self.assertEqual(self.transition(active, "complete"), closed)
        self.assertEqual(len(updates), 1)
        self.assertNotIn("_loop_guard_reset_history", closed)

    def test_approved_reopen_generation_only_changes_on_commit(self):
        job = self.store.create("Work", "job", "general", "operator")
        active = self.transition(job, "start")
        for cycle in ("one", "two", "three"):
            reviewed = self.review(active, cycle)
        closed = self.transition(active, "complete")
        request = self.request(closed)
        before = self.path.read_bytes()
        with (
            patch.object(self.store, "_save", side_effect=OSError("write failed")),
            self.assertRaisesRegex(OSError, "write failed"),
        ):
            self.approve(closed, request)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(
            self.store.get(closed["id"])["reopen_requests"][-1]["status"], "pending"
        )
        self.assertIsNone(self.store.get_guard_context(job["id"]).generation)
        self.assertFalse(self.store.get_guard_context(job["id"]).is_open)

        reopened = self.approve(closed, request)
        self.assertEqual(self.approve(closed, request), reopened)
        self.assertEqual(len(reopened["lifecycle_events"]), 3)
        self.transition(reopened, "set_flags", flags=["attention"])
        self.store = JobStore(self.path)
        context = self.store.get_guard_context(job["id"])
        self.assertEqual(
            (context.uid, context.generation, context.is_open),
            (job["uid"], request["id"], True),
        )
        self.assertEqual(
            context.history,
            JobResetHistory(activated=True, closed=True, reviews=reviewed.reviews),
        )
        self.assertIsNone(self.review(self.store.get(job["id"]), "four"))
        self.assertTrue(
            self.guard.restore_job_history(
                GuardScope("job", job["uid"]), context.history, context.generation
            )
        )
        second_close = self.transition(self.store.get(job["id"]), "complete")
        second = self.request(second_close)
        self.approve(second_close, second)
        current = JobStore(self.path).get_guard_context(job["id"])
        self.assertEqual(current.generation, second["id"])
        self.assertEqual(current.history, context.history)

    def test_assignment_activation_is_committed_with_the_assignment(self):
        job = self.store.assign(
            None,
            channel="general",
            assigned_by="leader",
            assigned_by_identity_id="leader-id",
            assignee_identity_id="worker-id",
            assignee_name="worker",
            instructions="Review the synthetic fixture.",
            title="Assignment",
        )
        args = (job["id"], job["assignment"]["assignment_id"])
        actor = {"assignee_identity_id": "worker-id", "channel": "general"}
        with (
            patch.object(self.store, "_save", side_effect=OSError("write failed")),
            self.assertRaisesRegex(OSError, "write failed"),
        ):
            self.store.accept(*args, **actor)
        self.assertEqual(
            self.store.get_guard_context(job["id"]).history, JobResetHistory()
        )
        with patch.object(self.store, "_save", wraps=self.store._save) as save:
            accepted = self.store.accept(*args, **actor)
            self.assertEqual(self.store.accept(*args, **actor), accepted)
        save.assert_called_once_with()
        self.assertEqual(
            JobStore(self.path).get_guard_context(job["id"]).history,
            JobResetHistory(activated=True),
        )

    def test_verified_review_is_deduplicated_capped_and_retryable(self):
        job = self.store.create("Work", "job", "general", "operator")
        self.assertIsNone(self.review(job, "cycle-one"))
        active = self.transition(job, "start")
        self.assertIsNone(self.review(active, "cycle-one", expected_uid="other"))
        self.assertIsNone(self.review(active, "cycle-one", expected_version=0))
        before = self.path.read_bytes()
        with (
            patch.object(self.store, "_save", side_effect=OSError("write failed")),
            self.assertRaisesRegex(OSError, "write failed"),
        ):
            self.review(active, "cycle-one")
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.store.get_guard_context(job["id"]).history.reviews, ())

        for cycle in ("cycle-one", "cycle-two", "cycle-three"):
            history = self.review(active, cycle)
        with patch.object(self.store, "_save") as save:
            self.assertEqual(self.review(active, "cycle-three"), history)
            self.assertIsNone(self.review(active, "cycle-four"))
        save.assert_not_called()
        self.assertEqual(
            JobStore(self.path).get_guard_context(job["id"]).history, history
        )
        self.assertEqual(self.store.get(job["id"])["lifecycle"], active["lifecycle"])

    def test_legacy_audit_derivation_ignores_imported_generation_and_does_not_write(
        self,
    ):
        job = self.store.create("Work", "job", "general", "operator")
        active = self.transition(job, "start")
        closed = self.transition(active, "complete")
        request = self.request(closed)
        self.approve(closed, request)
        rows = json.loads(self.path.read_bytes())
        row = rows[0]
        row.pop("_loop_guard_reset_history")
        row["imported_lifecycle_events"] = [
            dict(row["lifecycle_events"][-1], operation_id="untrusted-import")
        ]
        original = json.dumps(rows).encode()
        self.path.write_bytes(original)
        self.store = JobStore(self.path)
        context = self.store.get_guard_context(job["id"])
        self.assertEqual(context.generation, request["id"])
        self.assertEqual(context.history, JobResetHistory(activated=True, closed=True))
        self.assertEqual(self.path.read_bytes(), original)
        self.assertIsNone(self.store.get_guard_context(-1))
