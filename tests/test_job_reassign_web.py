import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from aichat.jobs.jobs import AssignmentConflict, JobStore
from aichat.server import mcp_bridge
from aichat.server.operator_auth import verify_operator
from aichat.server.registry import RuntimeRegistry
from aichat.server.security import SecurityMiddleware
from aichat.server.web_routes.jobs import JobWriteHandlers


class JobReassignWebTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = root / "jobs.json"
        self.jobs = JobStore(self.path)
        self.registry = RuntimeRegistry(data_dir=str(root))
        self.registry.seed({"codex": {}})
        self.worker = self.registry.register("codex", requested_name="worker")
        self.leader = self.registry.register("codex", requested_name="leader")
        self.revoked = self.registry.register("codex", requested_name="revoked")
        self.stale = self.registry.register("codex", requested_name="stale")
        self.reclaimable = self.registry.register("codex", requested_name="reclaimable")
        self.role_changed = self.registry.register("codex", requested_name="role-changed")
        self.enterContext(patch.multiple(mcp_bridge, _roles={
            "worker": "Builder", "leader": "Leader", "revoked": "Leader", "stale": "Leader",
            "reclaimable": "Leader", "role-changed": "Builder",
        }))
        for inst in [self.leader, self.revoked, self.stale, self.reclaimable, self.role_changed]:
            self.registry.set_leader_authority(inst["name"], inst["identity_id"], True, role="leader")
        self.registry.set_leader_authority("revoked", self.revoked["identity_id"], False)
        self.registry.deregister("stale")
        self.registry.deregister("reclaimable", reclaimable=True)
        self.registry_events = Mock()
        self.registry.on_change(self.registry_events)

        self.events = Mock()
        self.jobs.on_change(self.events)
        self.session = "fixture-session"
        operator = {"operator": {"identity": "Fixture Operator"}}

        handlers = JobWriteHandlers(
            get_jobs=lambda: self.jobs,
            get_registry=lambda: self.registry,
            operator_for=lambda request: verify_operator(request, operator, self.session, room_username="user"),
            get_store=Mock(), get_agents=Mock(), get_watchdog=Mock(), get_username=Mock(),
            missing_job=Mock(), missing_message=Mock(), broadcast=Mock(),
        )
        app = FastAPI()
        app.add_api_route("/api/jobs/{job_id}", handlers.update_job, methods=["PATCH"])
        app.add_middleware(SecurityMiddleware, port=8765, session_token=self.session,
                           resolve_agent=self.registry.resolve_token, ready_path="/ready",
                           plugin_asset_prefix="/assets/")
        self.client = self.enterContext(TestClient(app, base_url="http://127.0.0.1:8765",
                                                  client=("127.0.0.1", 54000)))

    def registry_snapshot(self):
        with self.registry._lock:
            registrations = tuple(
                {name: (item.identity_id, item.state, item.last_seen, item.leader_authority, item.leader_role)
                 for name, item in collection.items()}
                for collection in (self.registry._instances, self.registry._reclaimable)
            )
        return registrations, self.registry._instances_path().read_bytes()

    def assigned_job(self, *, accepted):
        job = self.jobs.assign(
            None, title="Original title", channel="general", assigned_by="leader",
            assigned_by_identity_id=self.leader["identity_id"], assignee_name="worker",
            assignee_identity_id=self.worker["identity_id"], instructions="Run the fixture.",
        )
        if accepted:
            return self.jobs.accept(job["id"], job["assignment"]["assignment_id"], channel="general",
                                    assignee_identity_id=self.worker["identity_id"])
        return job

    def test_operator_and_active_leader_reassign_pending_and_accepted_jobs(self):
        for accepted in (False, True):
            for actor in (None, self.leader):
                with self.subTest(accepted=accepted, actor=actor and actor["name"]):
                    job = self.assigned_job(accepted=accepted)
                    headers = {"X-Session-Token": self.session}
                    if actor:
                        headers["Authorization"] = f"Bearer {actor['token']}"
                    registry_before = self.registry_snapshot()
                    response = self.client.patch(f"/api/jobs/{job['id']}", headers=headers,
                                                 json={"assignee": "replacement"})
                    self.assertEqual(response.status_code, 200, response.text)
                    updated = response.json()
                    self.assertEqual(updated["assignee"], "replacement")
                    self.assertTrue(self.registry_snapshot() == registry_before, "Reassignment mutated the registry")
                    self.registry_events.assert_not_called()
                    self.assertEqual(updated["messages"], job["messages"])
                    self.assertEqual(updated.get("lifecycle_events", []), job.get("lifecycle_events", []))
                    if accepted:
                        self.assertEqual(updated["assignment"]["state"], "accepted")
                    else:
                        self.assertEqual(updated["assignment"]["state"], "declined")
                        self.assertTrue(updated["assignment"]["invalidated"])

    def test_denial_never_mutates_jobs_or_registrations(self):
        session = {"X-Session-Token": self.session}
        cases = {
            "missing session": ({}, {}),
            "Leader without browser session": ({"Authorization": f"Bearer {self.leader['token']}"}, {}),
            "query session only": ({}, {"token": self.session}),
            "invalid session": ({"X-Session-Token": "invalid"}, {}),
            "unverified agent": (session | {"X-Agent-Token": "invalid"}, {}),
            "non-Leader": (session | {"X-Agent-Token": self.worker["token"]}, {}),
            "revoked grant": (session | {"Authorization": f"Bearer {self.revoked['token']}"}, {}),
            "retired registration": (session | {"Authorization": f"Bearer {self.stale['token']}"}, {}),
            "reclaimable Leader": (session | {"Authorization": f"Bearer {self.reclaimable['token']}"}, {}),
            "role changed after grant": (session | {"X-Agent-Token": self.role_changed["token"]}, {}),
            "disallowed origin": (session | {"Origin": "http://example.test"}, {}),
        }
        for accepted in (False, True):
            for case, (headers, params) in cases.items():
                with self.subTest(accepted=accepted, case=case):
                    job = self.assigned_job(accepted=accepted)
                    original = self.path.read_bytes()
                    self.events.reset_mock()
                    registry_before = self.registry_snapshot()
                    self.registry_events.reset_mock()
                    response = self.client.patch(
                        f"/api/jobs/{job['id']}", headers=headers, params=params,
                        json={"assignee": "replacement", "status": "archived",
                              "title": "Should never be written", "waiting_on": "other"},
                    )
                    self.assertEqual(response.status_code, 403)
                    self.assertTrue(self.registry_snapshot() == registry_before, "Denial mutated the registry")
                    self.registry_events.assert_not_called()
                    self.assertEqual(self.path.read_bytes(), original)
                    self.assertEqual(self.jobs.get(job["id"]), job)
                    self.events.assert_not_called()

    def test_assignment_conflict_keeps_existing_result(self):
        job = self.assigned_job(accepted=False)
        with patch.object(self.jobs, "update_assignee", side_effect=AssignmentConflict("Paused")):
            response = self.client.patch(f"/api/jobs/{job['id']}",
                                         headers={"X-Session-Token": self.session},
                                         json={"assignee": "replacement"})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json(), {"error": "Paused"})
        self.assertEqual(self.jobs.get(job["id"]), job)
