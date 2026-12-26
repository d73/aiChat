"""G1.3 baseline at the persistence boundary, without live delivery."""
import asyncio
import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import AsyncMock, Mock, patch

from aichat.server import mcp_bridge as bridge
from aichat.server.app import Application

from aichat.jobs.gateway import JobGateway
from aichat.jobs.job_service import JobService
from aichat.jobs.jobs import AssignmentConflict, JobStore


class LifecycleParity(unittest.TestCase):
    def commands(self, store):
        return store

    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "jobs.json"
        store = JobStore(self.path)
        self.jobs = self.commands(store)
        self.job = self.jobs.assign(
            None, channel="team", assigned_by="leader", assigned_by_identity_id="leader-id",
            assignee_name="worker", assignee_identity_id="worker-id",
            title="Review", instructions="Check the fixture.",
        )
        self.key = self.job["id"]
        self.events = []
        store.on_change(lambda action, data: self.events.append((action, data)))

    def close(self, name, version, peer=True):
        return self.jobs.close_as_peer(
            self.key, channel="team", actor={"name": name, "identity_id": name + "-id"},
            is_peer=peer, expected_version=version, note="Checked",
        )

    def activate(self):
        self.jobs.accept(self.key, self.job["assignment"]["assignment_id"],
                         assignee_identity_id="worker-id", channel="team")
        self.events.clear()
        return self.jobs.get(self.key)

    def test_rejected_writes_preserve_bytes_and_emit_nothing(self):
        initial = self.path.read_bytes()
        with self.assertRaisesRegex(AssignmentConflict, "pending assignment"):
            self.close("leader", 0)
        with self.assertRaises(AssignmentConflict):
            self.jobs.accept(self.key, self.job["assignment"]["assignment_id"],
                             assignee_identity_id="replacement-id", channel="team")
        self.assertEqual(self.path.read_bytes(), initial)
        self.assertEqual(self.events, [])

        active = self.activate()
        saved = self.path.read_bytes()
        version = active["lifecycle"]["version"]
        with self.assertRaisesRegex(AssignmentConflict, "active peer"):
            self.close("leader", version, peer=False)
        with self.assertRaisesRegex(AssignmentConflict, "changed since version"):
            self.close("worker", version - 1)
        self.assertIsNone(self.jobs.update_status(self.key, "archived", expected_scope={"uid": "other"}))
        self.assertEqual(self.path.read_bytes(), saved)
        self.assertEqual(self.events, [])

    def test_competing_peers_retry_and_stale_close_after_reopen(self):
        active = self.activate()
        version = active["lifecycle"]["version"]
        start = Barrier(2, timeout=5)

        def race(name):
            start.wait()
            try:
                self.close(name, version)
                return name
            except AssignmentConflict as exc:
                self.assertEqual(str(exc), "already closed")
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(race, ["worker", "leader"]))
        self.assertEqual(results.count(None), 1)
        winner = next(name for name in results if name)
        closed = self.jobs.get(self.key)
        self.assertEqual(closed["lifecycle"]["version"], version + 1)
        self.assertEqual(closed["assignment"], active["assignment"])
        self.assertEqual(closed["uid"], active["uid"])
        self.assertEqual(len(closed["messages"]), len(active["messages"]) + 1)
        self.assertEqual(closed["messages"][-1]["sender"], winner)
        self.assertEqual(self.close(winner, version), closed)
        self.assertEqual([action for action, _ in self.events], ["update", "message"])
        self.assertEqual(JobStore(self.path).get(self.key), closed)

        scope = dict(expected_uid=closed["uid"], expected_version=version + 1)
        request = self.jobs.request_reopen(self.key, requester="browser", reason="Review", **scope)
        self.jobs.decide_reopen(self.key, request["request"]["id"], actor="owner-id",
                                role="owner", decision="approve", **scope)
        self.events.clear()
        saved = self.path.read_bytes()
        with self.assertRaisesRegex(AssignmentConflict, "changed since version"):
            self.close(winner, version)
        self.assertEqual(self.events, [])
        self.assertEqual(self.path.read_bytes(), saved)
        self.assertEqual(JobStore(self.path).get(self.key)["lifecycle"]["core_id"], "core.active")


class GatewayLifecycleParity(LifecycleParity):
    def commands(self, store):
        return JobGateway(JobService(store, None, None, None), store)

    def test_handoff_revision_shared_by_mcp_and_browser(self):
        store = JobStore(self.path, known_handoff_identity=lambda identity: identity == "reviewer-id")
        gateway = self.commands(store)
        server = Application()
        server.jobs = store
        server.app.state.job_gateway = gateway
        handlers = server.job_write_handlers
        actor = {"identity_id": "leader-id", "name": "leader"}
        policy = {"worker_subtype": "builder", "review_revision": None,
                  "lead": "reviewer-id", "security": None, "qa": None, "excluded": []}
        assignment = self.job["assignment"]["assignment_id"]
        body = {"job_uid": self.job["uid"], "expected_assignment_id": assignment,
                "expected_version": 0, "handoff_policy": policy}
        request = Mock(app=server.app, json=AsyncMock(return_value=body))
        with (patch.multiple(bridge, jobs=store, job_gateway=gateway, room_settings={}),
              patch.object(bridge, "_assignment_actor", return_value=actor),
              patch.object(bridge, "_active_job_peer", return_value=True)):
            result = bridge.job_set_handoff_policy(self.key, self.job["uid"], 0, assignment, policy)
        self.assertEqual(json.loads(result)["handoff_policy"]["version"], 1)
        saved = self.path.read_bytes()
        with patch.object(handlers, "operator_for", return_value="operator"):
            response = asyncio.run(handlers.update_handoff_policy(self.key, request))
            self.assertEqual(response.status_code, 409)
            self.assertEqual(saved, self.path.read_bytes())
            body["expected_version"] = 1
            updated = asyncio.run(handlers.update_handoff_policy(self.key, request))
        self.assertEqual(updated["handoff_policy"]["version"], 2)
