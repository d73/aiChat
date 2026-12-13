"""Quota-pause report schema checks independent of transport and persistence."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from dchatroom.server.quota_reports import QUOTA_REPORT_PATH, QuotaProducers, QuotaReport
from dchatroom.server.security import SecurityMiddleware
from dchatroom.server.web_routes.quota_pause import build_router


class TestQuotaReport(unittest.TestCase):
    body = {
        "version": 1,
        "agent": "fixture-agent",
        "session": "fixture-session-A",
        "seq": 1,
        "state": "quota_paused",
        "reason": "quota",
        "retry_at": "2026-12-13T12:10:00Z",
    }

    def test_parse_pause_and_recovery(self):
        pause = QuotaReport.parse(self.body)
        self.assertEqual((pause.state, pause.reason, pause.retry_at),
                         ("quota_paused", "quota", "2026-12-13T12:10:00Z"))
        recovery = QuotaReport.parse({
            **self.body, "seq": 2, "state": "recovered", "reason": None, "retry_at": None,
        })
        self.assertEqual((recovery.state, recovery.reason, recovery.retry_at),
                         ("recovered", None, None))

    def test_invalid_fields(self):
        cases = (
            {"version": True}, {"version": 2}, {"agent": ""}, {"session": None},
            {"seq": True}, {"seq": 1.0}, {"state": "unknown"}, {"reason": []},
            {"retry_at": "2026-12-13T12:10:00"},
            {"retry_at": "2026-12-13T12:10:00-05:00"},
            {"retry_at": "2026-02-30T12:10:00Z"}, {"state": "recovered"},
        )
        for changes in cases:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                QuotaReport.parse({**self.body, **changes})

    def test_fixture_uses_the_wire_schema(self):
        path = Path(__file__).resolve().parents[1] / "docs" / "quota-pause-v1.json"
        fixture = json.loads(path.read_text(encoding="utf-8"))
        for case in fixture["detection"]:
            expected = case["expected"]
            if expected["state"] == "unchanged":
                continue
            with self.subTest(case=case["id"]):
                parsed = QuotaReport.parse({**self.body, **expected})
                self.assertEqual(parsed.state, expected["state"])

class TestQuotaProducers(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / "private" / "quota-producers").mkdir(parents=True)
        self.now = 0
        self.epoch = 1
        self.isolated = True
        self.service = self.new_service()
        self.body = TestQuotaReport.body.copy()

    def new_service(self):
        return QuotaProducers(
            self.root,
            current_registration=lambda agent, identity, epoch: (
                agent == "fixture-agent" and identity == "identity" and epoch == self.epoch
            ),
            isolated=lambda _state, _producer: self.isolated,
            clock=lambda: self.now,
        )

    def provision(self, session=None):
        path = self.service.provision("fixture-agent", "identity", self.epoch,
                                      session or self.body["session"])
        return path, path.read_text(encoding="utf-8").strip().split("=", 1)[1]

    def test_duplicate_and_older_events_do_not_reset_episode(self):
        _, token = self.provision()
        self.assertEqual(self.service.apply(token, self.body), ("accepted", 1))
        first = self.service.pause("identity")
        self.now = 4
        self.assertEqual(self.service.apply(token, self.body), ("duplicate", 1))
        self.assertEqual(self.service.apply(token, {**self.body, "reason": "both"}), ("stale", None))
        self.assertEqual(self.service.pause("identity"), first)
        self.assertEqual(self.service.apply(token, {**self.body, "seq": 2, "reason": "both"}),
                         ("accepted", 2))
        self.assertEqual(self.service.pause("identity"), {**first, "reason": "both"})
        recovery = {**self.body, "seq": 3, "state": "recovered", "reason": None, "retry_at": None}
        self.assertEqual(self.service.apply(token, recovery), ("accepted", 3))
        self.assertEqual(self.service.apply(token, self.body), ("stale", None))
        self.assertIsNone(self.service.pause("identity"))

    def test_restart_preserves_pause_and_requires_current_session_for_transfer(self):
        _, token = self.provision()
        self.service.apply(token, self.body)
        original = self.service.pause("identity")
        self.service = self.new_service()
        self.assertEqual(self.service.pause("identity"), original)
        self.assertIsNone(self.service.pause("identity", reconciled=True))
        self.assertEqual(self.service.apply(token, self.body), ("duplicate", 1))
        self.assertEqual(self.service.pause("identity", reconciled=True), original)

    def test_cross_agent_and_superseded_generation_are_denied(self):
        old_path, old_token = self.provision()
        self.assertEqual(self.service.apply(old_token, {**self.body, "agent": "other"}), ("denied", None))
        self.assertIsNone(self.service.pause("identity"))
        self.service.apply(old_token, self.body)
        self.epoch = 2
        self.assertEqual(self.service.apply(old_token, self.body), ("denied", None))
        self.assertIsNone(self.service.pause("identity"))
        _, token = self.provision("new-session")
        self.assertFalse(old_path.exists())
        self.assertEqual(self.service.apply(token, self.body), ("denied", None))
        self.assertEqual(self.service.apply(token, {**self.body, "session": "new-session"}), ("accepted", 1))
        self.service.retire({"identity"})
        self.assertEqual(self.service.apply(token, {**self.body, "session": "new-session"}), ("denied", None))

    def test_isolation_is_required_for_provision_and_report(self):
        _, token = self.provision()
        self.isolated = False
        self.assertEqual(self.service.apply(token, self.body), ("denied", None))
        with self.assertRaises(PermissionError):
            self.provision()

    def test_failed_digest_write_leaves_previous_binding_current(self):
        path, token = self.provision()
        with mock.patch.object(self.service, "_save", side_effect=OSError):
            with self.assertRaises(OSError):
                self.provision("replacement")
        self.assertEqual(list(path.parent.glob("*.env")), [path])
        self.assertEqual(self.service.apply(token, self.body), ("accepted", 1))

    def test_http_authentication_and_acknowledgments(self):
        updates = []

        async def status_changed():
            updates.append(True)

        api = FastAPI()
        api.include_router(build_router(
            lambda: self.service, status_changed,
            lambda request: request.headers.get("x-session-token") == "fixture-browser",
        ))
        api.add_middleware(SecurityMiddleware, port=8338, session_token="fixture-browser",
                           resolve_agent=lambda _token: {}, ready_path="/api/ready",
                           plugin_asset_prefix="/plugins")
        _, token = self.provision()
        headers = {"Authorization": f"Bearer {token}"}
        with TestClient(api, base_url="http://127.0.0.1:8338", client=("127.0.0.1", 50000)) as client:
            denied = client.post(QUOTA_REPORT_PATH, json=self.body,
                                 headers={"X-Session-Token": "fixture-browser"})
            invalid = client.post(QUOTA_REPORT_PATH, content="not-json", headers=headers)
            cross = client.post(QUOTA_REPORT_PATH, json={**self.body, "agent": "other"}, headers=headers)
            self.assertIsNone(self.service.pause("identity"))
            accepted = client.post(QUOTA_REPORT_PATH, json=self.body, headers=headers)
            duplicate = client.post(QUOTA_REPORT_PATH, json=self.body, headers=headers)
            stale = client.post(QUOTA_REPORT_PATH, json={**self.body, "reason": "both"}, headers=headers)
            self.assertEqual((denied.status_code, denied.json()), (403, {"result": "denied"}))
            self.assertEqual((invalid.status_code, invalid.json()), (400, {"result": "invalid"}))
            self.assertEqual((cross.status_code, cross.json()), (403, {"result": "denied"}))
            self.assertEqual((accepted.status_code, accepted.json()), (200, {"result": "accepted", "seq": 1}))
            self.assertEqual((duplicate.status_code, duplicate.json()), (200, {"result": "duplicate", "seq": 1}))
            self.assertEqual((stale.status_code, stale.json()), (409, {"result": "stale"}))
            self.assertEqual(updates, [True])
            provision_url = "/api/quota-pause/v1/producers"
            not_operator = client.post(provision_url, headers=headers)
            self.assertEqual(not_operator.status_code, 403)
            blocked = client.post(provision_url, headers={"X-Session-Token": "fixture-browser"})
            self.assertEqual((blocked.status_code, blocked.json()["result"]), (409, "isolation_not_established"))
            self.assertEqual(len(list((self.root / "private" / "quota-producers").glob("*.env"))), 1)

