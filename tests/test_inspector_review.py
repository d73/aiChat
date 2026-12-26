"""Opt-in Review shares the Job transaction across human, legacy and MCP completion."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aichat.jobs.jobs import JobStore


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "jobs.json"
        self.store = JobStore(self.path)
        self.job = self.store.create("Work", "job", "team", "Author", status="core.active")
        self.key = self.job["id"]
        self.store.inspector_review("team", True, "operator")

    def decide(self, job, approve=True, actor="reviewer"):
        return self.store.inspector_decide(self.key, approve, actor, job["uid"], job["lifecycle"]["version"])

    def peer(self, version):
        return self.store.close_as_peer(
            self.key, channel="team", actor={"name": "peer", "identity_id": "peer-id"},
            is_peer=True, expected_version=version, note="Ready",
        )

    def test_peer_request_is_atomic_and_survives_restart(self):
        events = []
        self.store.on_change(lambda action, payload: events.append((action, payload)))
        with patch.object(self.store, "_save", side_effect=OSError("full")), self.assertRaises(OSError):
            self.peer(0)
        self.assertEqual(events, [])
        pending = self.peer(0)
        self.assertEqual(pending["lifecycle"]["core_id"], "core.active")
        self.assertEqual(pending["review"]["stage"], "Review")
        self.assertEqual([event for event, _ in events], ["update", "message"])
        self.assertIn("Please review", events[-1][1]["message"]["text"])
        self.store = JobStore(self.path)
        self.assertTrue(self.store.inspector_review_enabled("team"))
        self.assertEqual(self.store.get(self.key)["review"], pending["review"])
        with self.assertRaisesRegex(ValueError, "awaiting review"):
            self.peer(1)
        self.assertEqual(len(self.store.get(self.key)["messages"]), 1)
        for invalid in (dict(pending, uid="different"), self.job):
            with self.assertRaises(ValueError):
                self.decide(invalid)
        with self.assertRaises(ValueError):
            self.decide(pending, actor=" AUTHOR ")
        closed = self.decide(pending)
        self.assertEqual(closed["lifecycle"]["close_outcome"], "completed")
        self.assertIsNone(closed["review"])
        self.assertEqual(closed["lifecycle_events"][-1]["actor"], "reviewer")
        with self.assertRaises(ValueError):
            self.decide(pending)

    def test_human_retry_rejection_edit_and_cancel(self):
        def complete(version):
            return self.store.transition_job(
                self.key, "complete", actor="operator", actor_kind="human",
                expected_uid=self.job["uid"], expected_version=version, operation_id=f"op-{version}",
            )

        first = complete(0)
        self.assertEqual(len(complete(0)["messages"]), 1)
        with self.assertRaises(ValueError):
            complete(1)
        rejected = self.decide(first, approve=False)
        self.assertEqual(rejected["lifecycle"]["core_id"], "core.active")
        self.assertIsNone(rejected["review"])
        second = complete(2)
        self.store.update_title(self.key, "Changed")
        with self.assertRaises(ValueError):
            self.decide(second)
        self.assertIsNone(complete(3))
        third = complete(4)
        self.assertEqual(third["review"]["reviewRevision"], 2)
        self.assertEqual(len(third["messages"]), 3)
        cancelled = self.store.update_status(self.key, "archived", cancel=True)
        self.assertEqual(cancelled["lifecycle"]["close_outcome"], "cancelled")
        self.assertIsNone(cancelled["review"])

    def test_legacy_pending_cannot_be_bypassed_by_disabling_channel(self):
        pending = self.store.update_status(self.key, "archived")
        self.assertEqual(pending["review"]["authorId"], "Author")
        self.store.inspector_review("team", False, "operator")
        with self.assertRaises(ValueError):
            self.store.update_status(self.key, "archived")
        self.decide(pending, approve=False)
        self.assertEqual(self.peer(2)["lifecycle"]["close_outcome"], "completed")
        self.assertFalse(JobStore(self.path).inspector_review_enabled("team"))

    def test_channel_and_profile_isolation_and_failed_toggle(self):
        with patch.object(self.store, "_write_text", side_effect=OSError("full")), self.assertRaises(OSError):
            self.store.inspector_review("team", False, "operator")
        self.assertTrue(self.store.inspector_review_enabled("team"))
        self.assertFalse(JobStore(self.path.parent / "other" / "jobs.json").inspector_review_enabled("team"))
        other = self.store.create("Other", "job", "elsewhere", "Author", status="core.active")
        self.assertEqual(self.store.update_status(other["id"], "archived")["lifecycle"]["core_id"], "core.closed")
