"""Recipient ranking for quota-pause handoff."""

import tempfile
import unittest
from pathlib import Path

from dchatroom.jobs.job_service import select_quota_handoff_worker
from dchatroom.jobs.jobs import AssignmentConflict, JobStore, WaitPermissionError
from dchatroom.server.mcp_bridge import StatusPresence


class TestQuotaHandoffRanking(unittest.TestCase):
    def select(self, statuses, *, excluded=(), paused=(), subtypes=None):
        registrations = {
            name: {"identity_id": f"id-{name}", "state": "active"} for name in statuses
        }
        snapshots = []

        def capture(names):
            snapshots.append(set(names))
            return {name: statuses[name] for name in names}

        result = select_quota_handoff_worker(
            registrations, required_subtype="builder",
            subtype_for=lambda name, _identity: (subtypes or {}).get(name, "builder"),
            excluded=excluded, is_paused=lambda identity: identity in paused,
            capture_presence=capture,
        )
        self.assertEqual(len(snapshots), 1)
        return result

    def test_longest_raw_idle_then_registered_name(self):
        result = self.select({
            "alpha": StatusPresence(True, False, idle_seconds=90),
            "Zulu": StatusPresence(True, False, idle_seconds=120),
        })
        self.assertEqual(result["name"], "Zulu")
        result = self.select({
            "alpha": StatusPresence(True, False, idle_seconds=120),
            "Zulu": StatusPresence(True, False, idle_seconds=120),
        })
        self.assertEqual(result["name"], "alpha")

    def test_unavailable_unknown_paused_and_unqualified_are_excluded(self):
        idle = StatusPresence(True, False, idle_seconds=120)
        result = self.select({
            "busy": StatusPresence(True, True, idle_seconds=200),
            "offline": StatusPresence(False),
            "unknown": StatusPresence(True),
            "waiting": StatusPresence(True, False, True, 200),
            "paused": idle, "qa": idle, "reserved": idle, "builder": idle,
        }, excluded={"id-reserved"}, paused={"id-paused"}, subtypes={"qa": "qa"})
        self.assertEqual(result["name"], "builder")
        self.assertIsNone(self.select({"unknown": StatusPresence(True)}))

class TestQuotaHandoffPolicy(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "jobs.json"
        self.jobs = JobStore(str(self.path), known_handoff_identity=lambda identity: identity == "reviewer-id")
        self.leader = {"identity_id": "leader-id", "name": "leader"}
        self.worker = {"identity_id": "worker-id", "name": "worker"}
        self.policy = {
            "worker_subtype": "builder", "review_revision": None,
            "lead": "reviewer-id", "security": None, "qa": None, "excluded": [],
        }
        self.job = self.jobs.assign(
            None, channel="general", assigned_by="leader", assigned_by_identity_id="leader-id",
            assignee_identity_id="worker-id", assignee_name="worker", instructions="Read the checkpoint.",
            title="Fixture", spec=None,
        )
        self.assignment_id = self.job["assignment"]["assignment_id"]

    def update(self, version, **authority):
        return self.jobs.update_handoff_policy(
            self.job["id"], self.job["uid"], version, self.policy,
            expected_assignment_id=self.assignment_id, **authority,
        )

    def test_missing_policy_and_worker_denial(self):
        self.assertNotIn("handoff_policy", self.job)
        with self.assertRaises(WaitPermissionError):
            self.update(0, actor=self.worker, is_leader=lambda _actor: True)
        self.assertNotIn("handoff_policy", self.jobs.get(self.job["id"]))

    def test_revision_binding_and_persistence(self):
        result = self.update(0, actor=self.leader, is_leader=lambda _actor: True)
        policy = {**self.policy, "assignment_id": self.assignment_id, "version": 1}
        self.assertEqual(result["handoff_policy"], policy)
        with self.assertRaises(AssignmentConflict):
            self.update(0, is_operator=True)
        reopened = JobStore(str(self.path))
        self.assertEqual(reopened.get(self.job["id"])["handoff_policy"], policy)
        with self.assertRaises(AssignmentConflict):
            self.jobs.update_handoff_policy(
                self.job["id"], self.job["uid"], 1, self.policy,
                expected_assignment_id="stale", is_operator=True,
            )

