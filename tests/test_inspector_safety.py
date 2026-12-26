"""G2 read boundaries, exercised against a disposable real JobStore."""
import json
import unittest
from copy import deepcopy
from unittest.mock import patch

from aichat.jobs.gateway import JobGateway
from aichat.jobs.job_service import JobService
from jobs_fixture import synthetic_profile


class InspectorSafety(unittest.TestCase):
    def setUp(self):
        self.p = p = self.enterContext(synthetic_profile())
        self.store = p.store
        self.gateway = JobGateway(JobService(p.store, None, None, None), p.store)
        self.key = p.active_id
        self.hidden = p.store.create("Restricted dependency", "job", "team", "leader")
        self.allowed = {self.key, p.pending["id"]}
        self.worker = {"name": "worker", "identity_id": "worker-id"}

    def viewer(self, key="reader"):
        from aichat.jobs.inspector import InspectionViewer
        return InspectionViewer(key=key, can_read=lambda job: job["id"] in self.allowed,
                                is_operator=False, agent=self.worker, is_peer=True)

    def inspect(self, **kwargs):
        return self.gateway.inspect_job(self.key, viewer=self.viewer(), **kwargs)

    def snapshot(self):
        files = {f: (f.stat().st_mtime_ns, f.read_bytes())
                 for f in self.p.root.rglob("*") if f.is_file()}
        return deepcopy((self.store._jobs, self.store.pending_wait_wakes(),
                         self.p.effects.events, files))

    def assert_private(self, payload):
        wire = json.dumps(payload)
        for marker in ("Restricted dependency", "Check ordering.", "See decision 42",
                       "note.txt", "worker-id", "leader-id", self.hidden["uid"],
                       self.p.pending["assignment"]["assignment_id"], "sender_identity"):
            self.assertNotIn(marker, wire)

    def seed_history(self):
        for i in range(30):
            self.p.clock.advance(1)
            self.store.update_waiting_on(self.key, "alpha" if i % 2 else "beta",
                                         agent=self.worker, is_peer=True)

    def test_visibility_and_repeated_reads(self):
        before = self.snapshot()
        viewer = self.viewer()
        with patch("threading.Timer.start") as start:
            for _ in range(2):
                rows = self.gateway.discover_jobs("team", "", viewer=viewer)
                self.assertEqual({r["id"] for r in rows}, self.allowed)
                self.assert_private(rows)
                for row in rows:
                    self.assertEqual(set(row), {"id", "title", "channel", "status"})
                    detail = self.gateway.inspect_job(row["id"], viewer=viewer)
                    self.assertEqual(detail["summary"], row)
                    self.assert_private(detail)
                for key in (self.hidden["id"], 999999):
                    self.assertIsNone(self.gateway.inspect_job(key, viewer=viewer))
            start.assert_not_called()
        self.assertEqual(before, self.snapshot())

    def test_dependency_revocation_and_older_history(self):
        target = self.hidden["id"]
        self.store.set_wait_target(self.key, {"kind": "job", "job_id": target},
                                   can_read=lambda job: True, is_operator=True)
        self.allowed.add(target)
        self.assertEqual(self.inspect()["wait"]["job_id"], target)
        self.allowed.remove(target)
        restricted = self.inspect()
        self.assertEqual(restricted["wait"], {"kind": "unavailable"})
        self.assert_private(restricted)
        self.seed_history()
        # Unknown private metadata in a legacy event must stay out of older pages.
        raw = next(job for job in self.store._jobs if job["id"] == self.key)
        raw["waiting_on_events"][0]["internal"] = self.hidden["uid"]
        page = self.inspect()
        self.assert_private(page)
        self.assertTrue(page["next_cursor"])
        older = self.inspect(cursor=page["next_cursor"])
        self.assertTrue(older["history"])
        self.assert_private(older)
        for event in older["history"]:
            self.assertEqual(set(event), {"label", "actor", "time"})

    def test_cursor_scope_and_failures(self):
        self.seed_history()
        before = self.snapshot()
        first = self.inspect()
        self.assertEqual(len(first["history"]), 25)
        cursor = first["next_cursor"]
        self.assertTrue(cursor)
        viewer = self.viewer()
        for key, reader, token in [(self.key, self.viewer("other"), cursor),
                                   (self.p.pending["id"], viewer, cursor),
                                   (self.key, viewer, "invalid")]:
            with self.subTest(key=key, reader=reader.key), self.assertRaises(ValueError):
                self.gateway.inspect_job(key, viewer=reader, cursor=token)
        self.allowed.remove(self.key)
        self.assertIsNone(self.gateway.inspect_job(self.key, viewer=viewer, cursor=cursor))
        self.assertEqual(before, self.snapshot())
        self.allowed.add(self.key)
        self.store.update_waiting_on(self.key, "gamma", agent=self.worker, is_peer=True)
        with self.assertRaises(ValueError):
            self.inspect(cursor=cursor)
