"""Quota-pause report schema checks independent of transport and persistence."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from aichat.server import app, mcp_bridge
from aichat.server.agents import _spool_trigger, take_trigger
from aichat.server.quota_reports import QUOTA_REPORT_PATH, QuotaProducers, QuotaReport, sync_quota_registry
from aichat.server.registry import RuntimeRegistry
from aichat.server.security import SecurityMiddleware
from aichat.server.web_routes.quota_pause import build_router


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
        self.generation_verified = True
        self.service = self.new_service()
        self.body = TestQuotaReport.body.copy()

    def new_service(self):
        return QuotaProducers(
            self.root,
            current_registration=lambda agent, identity, epoch: (
                agent == "fixture-agent" and identity == "identity" and epoch == self.epoch
            ),
            isolated=lambda _state, _producer, _retirements: self.isolated,
            clock=lambda: self.now,
            generation_verified=lambda *_: self.generation_verified,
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


    def test_retirement_cleanup_resumes_after_projection_failure_and_restart(self):
        path, token = self.provision()
        self.assertEqual(self.service.apply(token, self.body), ("accepted", 1))
        queue_file = self.root / "fixture-agent_queue.jsonl"
        queue = self.root / "identity_triggers" / "identity"
        _spool_trigger(queue, {"kind": "mention", "text": "held for retired registration"})

        with mock.patch.object(self.service, "_project_wake_state", side_effect=OSError):
            self.service.retire({"identity"})
            self.assertTrue(path.exists())
            self.assertEqual(self.service.apply(token, self.body), ("denied", None))
            self.assertIsNone(take_trigger(queue_file, "identity"))

        self.service = self.new_service()
        self.service.retire({"identity"})  # Can safely replay the retirement event.
        self.assertFalse(path.exists())
        self.assertEqual(self.service.apply(token, self.body), ("denied", None))
        self.assertIsNone(take_trigger(queue_file, "identity"))
        self.assertNotIn("_cleanup", json.loads((self.root / "private" / "quota-bindings.json").read_text()))

        sync_quota_registry(self.root, {"new-identity": 1})
        current_queue = self.root / "identity_triggers" / "new-identity"
        _spool_trigger(current_queue, {"kind": "mention", "text": "current registration"})
        sync_quota_registry(self.root, {"new-identity": 1})
        self.assertEqual(take_trigger(queue_file, "new-identity")["text"], "current registration")

    def test_never_paused_retirement_fences_identity_and_name_spools_on_projection_error(self):
        path, token = self.provision()
        queue_file = self.root / "fixture-agent_queue.jsonl"
        identity_queue = self.root / "identity_triggers" / "identity"
        _spool_trigger(identity_queue, {"kind": "mention", "text": "retired identity"})
        _spool_trigger(queue_file.with_suffix(".d"), {"kind": "mention", "text": "current name"})

        with mock.patch.object(QuotaProducers, "_project_wake_state", side_effect=OSError):
            self.service.retire({"identity"})
            self.assertFalse(self.service.recognizes(token))
            self.assertIsNone(take_trigger(queue_file, "identity"))
            self.service = self.new_service()
            self.assertFalse(self.service.recognizes(token))
            self.assertIsNone(take_trigger(queue_file, "identity"))

        self.service.retry_cleanup()
        self.assertFalse(path.exists())
        self.assertIsNone(take_trigger(queue_file, "identity"))
        sync_quota_registry(self.root, {"new-identity": 1})
        self.assertEqual(take_trigger(queue_file, "new-identity")["text"], "current name")
        self.assertEqual(len(list(identity_queue.glob("*.json"))), 1)

    def test_fence_write_failure_leaves_retirement_uncommitted(self):
        _, token = self.provision()
        from aichat.server import quota_reports

        write = quota_reports.atomic_write_text

        def fail_fence(path, text):
            if path == self.root / "quota-retired-registrations.json":
                raise OSError("retirement ledger write interrupted")
            write(path, text)

        with mock.patch.object(quota_reports, "atomic_write_text", side_effect=fail_fence):
            with self.assertRaisesRegex(OSError, "retirement ledger"):
                self.service.retire({"identity"})
        self.assertTrue(self.new_service().recognizes(token))

    def test_restart_reconciles_retirement_before_private_cleanup_is_saved(self):
        path, token = self.provision()
        queue_file = self.root / "fixture-agent_queue.jsonl"
        queue_file.write_text('{"kind":"mention","text":"legacy name-based wake"}\n', encoding="utf-8")

        with mock.patch.object(QuotaProducers, "_save", side_effect=OSError("private write interrupted")):
            self.service.retire({"identity"})
            self.assertTrue(path.exists())
            self.assertFalse(self.service.recognizes(token))
            self.assertIsNone(take_trigger(queue_file, "identity"))

        self.service = self.new_service()
        self.assertFalse(path.exists())
        self.assertFalse(self.service.recognizes(token))
        self.assertIsNone(take_trigger(queue_file, "identity"))
        sync_quota_registry(self.root, {"new-identity": 1})
        self.assertEqual(take_trigger(queue_file, "new-identity")["text"], "legacy name-based wake")
        self.assertIsNone(take_trigger(queue_file, "new-identity"))

    def test_initialized_room_with_missing_or_corrupt_fence_holds_wakes(self):
        self.provision()
        queue_file = self.root / "fixture-agent_queue.jsonl"
        spool = queue_file.with_suffix(".d")
        _spool_trigger(spool, {"kind": "mention", "text": "held while ledger unavailable"})
        fence = self.root / "quota-retired-registrations.json"
        fence.unlink()
        self.assertIsNone(take_trigger(queue_file, "identity"))
        fence.write_text('{"identity": {"retired": "invalid", "epoch": 1}}', encoding="utf-8")
        self.assertIsNone(take_trigger(queue_file, "identity"))
        self.assertEqual(len(list(spool.glob("*.json"))), 1)

    def test_real_registry_retirement_fences_stale_reader_of_reused_name(self):
        registry = RuntimeRegistry(self.root)
        registry.seed({"codex": {}})
        old = registry.register("codex", requested_name="fixture-agent")

        service = self.new_service_from_registry(registry)
        registry.on_retirement(lambda identities, _names: service.retire(identities))
        path = service.provision(old["name"], old["identity_id"], old["epoch"], "old-generation")
        token = path.read_text(encoding="utf-8").strip().split("=", 1)[1]
        queue_file = self.root / "fixture-agent_queue.jsonl"
        with mock.patch.object(QuotaProducers, "_project_wake_state", side_effect=OSError):
            registry.retire_authenticated(old["token"])
            current = registry.register("codex", requested_name="fixture-agent")
            spool = queue_file.with_suffix(".d")
            _spool_trigger(spool, {"kind": "mention", "text": "replacement name-based wake"})
            self.assertFalse(service.recognizes(token))
            self.assertIsNone(take_trigger(queue_file, old["identity_id"]))
            reopened_registry = RuntimeRegistry(self.root)
            reopened_registry.seed({"codex": {}})
            reopened_registry.resolve_token(current["token"])
            reopened = self.new_service_from_registry(reopened_registry)
            self.assertFalse(reopened.recognizes(token))
            self.assertIsNone(take_trigger(queue_file, old["identity_id"]))

        reopened.retry_cleanup()
        self.assertFalse(path.exists())
        self.assertIsNone(take_trigger(queue_file, old["identity_id"]))
        self.assertEqual(take_trigger(queue_file, current["identity_id"])["text"], "replacement name-based wake")
        self.assertIsNone(take_trigger(queue_file, current["identity_id"]))

    def test_registry_failure_rolls_fence_back_and_restart_repairs_interrupted_rollback(self):
        registry = RuntimeRegistry(self.root)
        registry.seed({"codex": {}})
        worker = registry.register("codex", requested_name="fixture-agent")
        service = self.new_service_from_registry(registry)
        path = service.provision(worker["name"], worker["identity_id"], worker["epoch"], "producer-session")
        queue_file = self.root / "fixture-agent_queue.jsonl"
        spool = queue_file.with_suffix(".d")
        _spool_trigger(spool, {"kind": "mention", "text": "still current"})

        with mock.patch("aichat.server.registry.atomic_write_text", side_effect=OSError("registry commit failed")):
            with self.assertRaisesRegex(OSError, "registry commit failed"):
                registry.retire_authenticated(worker["token"])
        self.assertEqual(registry.get_instance(worker["name"])["identity_id"], worker["identity_id"])
        self.assertEqual(take_trigger(queue_file, worker["identity_id"])["text"], "still current")

        _spool_trigger(spool, {"kind": "mention", "text": "after restart"})
        from aichat.server import quota_reports
        write_fence = quota_reports._write_quota_retirements
        first_write = True

        def interrupt_rollback(directory, records):
            nonlocal first_write
            if not first_write:
                raise OSError("rollback interrupted")
            first_write = False
            write_fence(directory, records)

        with (
            mock.patch("aichat.server.registry.atomic_write_text", side_effect=OSError("registry commit failed")),
            mock.patch.object(quota_reports, "_write_quota_retirements", side_effect=interrupt_rollback),
        ):
            with self.assertRaisesRegex(OSError, "registry commit failed"):
                registry.retire_authenticated(worker["token"])

        self.assertIsNone(take_trigger(queue_file, worker["identity_id"]))
        reopened = RuntimeRegistry(self.root)
        reopened.seed({"codex": {}})
        reopened.resolve_token(worker["token"])
        restarted = self.new_service_from_registry(reopened)
        token = path.read_text(encoding="utf-8").strip().split("=", 1)[1]
        self.assertTrue(restarted.recognizes(token))
        self.assertEqual(take_trigger(queue_file, worker["identity_id"])["text"], "after restart")

    def test_registry_fence_write_failure_keeps_registration_and_bearer_current(self):
        registry = RuntimeRegistry(self.root)
        registry.seed({"codex": {}})
        worker = registry.register("codex", requested_name="fixture-agent")
        service = self.new_service_from_registry(registry)
        path = service.provision(worker["name"], worker["identity_id"], worker["epoch"], "producer-session")
        token = path.read_text(encoding="utf-8").strip().split("=", 1)[1]
        with mock.patch("aichat.server.quota_reports._write_quota_retirements", side_effect=OSError("fence write")):
            with self.assertRaisesRegex(OSError, "fence write"):
                registry.retire_authenticated(worker["token"])
        self.assertEqual(registry.get_instance(worker["name"])["identity_id"], worker["identity_id"])
        self.assertTrue(service.recognizes(token))
        self.assertIn(worker["identity_id"], RuntimeRegistry(self.root).get_identity_ids())

    def test_startup_finishes_registry_retirement_committed_before_callbacks(self):
        registry = RuntimeRegistry(self.root)
        registry.seed({"codex": {}})
        worker = registry.register("codex", requested_name="fixture-agent")
        service = self.new_service_from_registry(registry)
        path = service.provision(worker["name"], worker["identity_id"], worker["epoch"], "producer-session")
        token = path.read_text(encoding="utf-8").strip().split("=", 1)[1]
        queue_file = self.root / "fixture-agent_queue.jsonl"
        _spool_trigger(queue_file.with_suffix(".d"), {"kind": "mention", "text": "same name"})
        self.assertEqual(registry.retire_authenticated(worker["token"]), worker["name"])
        self.assertTrue(path.exists())
        self.assertFalse(service.recognizes(token))
        self.assertIsNone(take_trigger(queue_file, worker["identity_id"]))

        reopened = RuntimeRegistry(self.root)
        reopened.seed({"codex": {}})
        current = reopened.register("codex", requested_name="fixture-agent")
        reopened_service = self.new_service_from_registry(reopened)
        self.assertFalse(path.exists())
        self.assertFalse(reopened_service.recognizes(token))
        records = json.loads((self.root / "quota-retired-registrations.json").read_text())
        self.assertNotIn(worker["identity_id"], records)
        self.assertIsNone(take_trigger(queue_file, worker["identity_id"]))
        self.assertIsNone(take_trigger(queue_file))
        self.assertEqual(take_trigger(queue_file, current["identity_id"])["text"], "same name")
        self.assertIsNone(take_trigger(queue_file, current["identity_id"]))

    def test_two_registry_retirements_complete_without_deadlock(self):
        from concurrent.futures import ThreadPoolExecutor

        registry = RuntimeRegistry(self.root)
        registry.seed({"codex": {}})
        workers = [registry.register("codex", requested_name=f"fixture-agent-{index}") for index in range(2)]
        service = self.new_service_from_registry(registry)
        paths = [service.provision(worker["name"], worker["identity_id"], worker["epoch"], "generation")
                 for worker in workers]
        registry.on_retirement(lambda identities, _names: service.retire(identities))
        pool = ThreadPoolExecutor(max_workers=2)
        try:
            retirements = [pool.submit(registry.retire_authenticated, worker["token"]) for worker in workers]
            self.assertEqual([result.result(timeout=5) for result in retirements], [worker["name"] for worker in workers])
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        self.assertTrue(all(not path.exists() for path in paths))

    def new_service_from_registry(self, registry):
        def is_current(name, identity, epoch):
            instance = registry.get_instance(name)
            return bool(instance and instance["identity_id"] == identity and instance["epoch"] == epoch)

        return QuotaProducers(
            self.root, current_registration=is_current, isolated=lambda *_: True,
            generation_verified=lambda *_: True, clock=lambda: self.now,
            initialize_registry=registry.initialize_quota_fences,
        )

    def test_generation_replacement_releases_current_wake_after_projection_retry(self):
        old_path, old_token = self.provision()
        self.assertEqual(self.service.apply(old_token, self.body), ("accepted", 1))
        queue_file = self.root / "fixture-agent_queue.jsonl"
        queue = self.root / "identity_triggers" / "identity"
        _spool_trigger(queue, {"kind": "mention", "text": "held until generation replacement"})
        self.epoch = 2

        with mock.patch.object(self.service, "_project_wake_state", side_effect=OSError):
            new_path, new_token = self.provision("replacement")
            self.assertTrue(old_path.exists())
            self.assertEqual(self.service.apply(old_token, self.body), ("denied", None))
            self.assertIsNone(take_trigger(queue_file, "identity"))

        self.service = self.new_service()
        self.assertFalse(old_path.exists())
        self.assertTrue(new_path.exists())
        self.assertEqual(self.service.apply(old_token, self.body), ("denied", None))
        self.assertTrue(self.service.recognizes(new_token))
        self.assertEqual(take_trigger(queue_file, "identity")["text"], "held until generation replacement")
        self.assertIsNone(take_trigger(queue_file, "identity"))

    def test_cleanup_retry_does_not_release_new_generation_pause(self):
        old_path, old_token = self.provision()
        self.service.apply(old_token, self.body)
        with mock.patch.object(self.service, "_remove_secret", side_effect=OSError):
            new_path, new_token = self.provision("replacement")
            self.assertEqual(self.service.apply(new_token, {**self.body, "session": "replacement"}), ("accepted", 1))
            self.assertTrue(old_path.exists())

        self.service = self.new_service()
        self.assertFalse(old_path.exists())
        self.assertTrue(new_path.exists())
        self.assertEqual(self.service.apply(old_token, self.body), ("denied", None))
        queue_file = self.root / "fixture-agent_queue.jsonl"
        queue = self.root / "identity_triggers" / "identity"
        _spool_trigger(queue, {"kind": "mention", "text": "still held"})
        self.assertIsNone(take_trigger(queue_file, "identity"))

    def test_isolation_is_required_for_provision_and_report(self):
        _, token = self.provision()
        self.isolated = False
        self.assertEqual(self.service.apply(token, self.body), ("denied", None))
        with self.assertRaises(PermissionError):
            self.provision()

    def test_missing_generation_refuses_without_mutation(self):
        self.generation_verified = False
        with self.assertRaisesRegex(PermissionError, "generation"):
            self.provision()
        self.assertFalse(list((self.root / "private" / "quota-producers").glob("*.env")))
        self.assertFalse((self.root / "private" / "quota-bindings.json").exists())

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

    def test_all_shared_detection_cases_at_the_consumer_boundary(self):
        fixture = json.loads((Path(__file__).resolve().parents[1] / "docs" / "quota-pause-v1.json")
                             .read_text(encoding="utf-8"))
        self.assertEqual(len(fixture["detection"]), 8)
        api = FastAPI()

        async def status_changed():
            return None

        api.include_router(build_router(lambda: self.service, status_changed, lambda _request: False))
        _, token = self.provision()
        with TestClient(api, client=("127.0.0.1", 50100)) as client:
            for seq, case in enumerate(fixture["detection"], 1):
                with self.subTest(case=case["id"]):
                    expected = case["expected"]
                    previous = self.service.pause("identity")
                    if expected["state"] == "unchanged":
                        # A pane has only its text. It has no producer bearer, even
                        # with an event name or claimed provenance in the body.
                        response = client.post(QUOTA_REPORT_PATH, json={
                            **self.body, "seq": seq, "text": case["text"], "source": case["origin"],
                        })
                        self.assertEqual((response.status_code, response.json()), (403, {"result": "denied"}))
                        self.assertEqual(self.service.pause("identity"), previous)
                    else:
                        response = client.post(QUOTA_REPORT_PATH, json={**self.body, **expected, "seq": seq},
                                               headers={"Authorization": f"Bearer {token}"})
                        self.assertEqual(response.json(), {"result": "accepted", "seq": seq})
                        pause = self.service.pause("identity")
                        if expected["state"] == "quota_paused":
                            self.assertEqual((pause["reason"], pause["retry_at"]),
                                             (expected["reason"], expected["retry_at"]))
                        else:
                            self.assertIsNone(pause)

class TestQuotaWorkerGrant(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.registry = RuntimeRegistry(self.root)
        self.registry.seed({"codex": {}})
        self.worker = self.registry.register("codex", requested_name="candidate")
        self.identity = self.worker["identity_id"]
        api = FastAPI()
        api.include_router(app.identity_router)
        self.enterContext(mock.patch.object(app, "app", api))
        self.enterContext(mock.patch.object(app, "registry", self.registry))
        self.enterContext(mock.patch.object(app, "session_token", "fixture"))
        self.enterContext(mock.patch.object(app, "broadcast_status", new=mock.AsyncMock()))
        self.enterContext(mock.patch.object(mcp_bridge.roles, "_roles", {}))
        self.enterContext(mock.patch.object(mcp_bridge.roles, "_path", None))
        app._install_security_middleware("fixture", {})
        self.client = self.enterContext(TestClient(
            api, base_url="http://127.0.0.1:8338", client=("127.0.0.1", 50100),
        ))

    def edit(self, role, *, identity=None, headers=None):
        return self.client.post(
            "/api/roles/candidate", headers=headers,
            json={"role": role, "verify_worker_subtype": True,
                  "registration_identity": identity or self.identity},
        )

    def test_operator_bound_grant_and_restart(self):
        self.assertIsNone(self.registry.verified_worker_subtype("candidate", self.identity))
        self.registry.update_registration_grants("candidate", self.identity, role="builder")
        self.assertIsNone(self.registry.verified_worker_subtype("candidate", self.identity))
        bearer = {"Authorization": f"Bearer {self.worker['token']}"}
        self.assertEqual(self.edit("Builder", headers=bearer).status_code, 403)
        headers = {"X-Session-Token": "fixture"}
        self.assertEqual(self.edit("Builder", identity="replaced", headers=headers).status_code, 409)
        self.assertEqual(self.edit("Builder", headers=headers).status_code, 200)
        self.assertEqual(self.registry.verified_worker_subtype("candidate", self.identity), "builder")
        reloaded = RuntimeRegistry(self.root)
        reloaded.seed({"codex": {}})
        reloaded.resolve_token(self.worker["token"])
        self.assertEqual(reloaded.verified_worker_subtype("candidate", self.identity), "builder")
        self.assertEqual(self.edit("", headers=headers).status_code, 200)
        self.assertIsNone(self.registry.verified_worker_subtype("candidate", self.identity))

    def test_reused_name_does_not_inherit_grant(self):
        headers = {"X-Session-Token": "fixture"}
        self.assertEqual(self.edit("Builder", headers=headers).status_code, 200)
        self.registry.deregister("candidate", identity_id=self.identity)
        replacement = self.registry.register("codex", requested_name="candidate")
        self.assertNotEqual(replacement["identity_id"], self.identity)
        self.assertIsNone(self.registry.verified_worker_subtype("candidate", replacement["identity_id"]))

class TestQuotaGraceApi(unittest.TestCase):
    def test_operator_controls_grace_and_rejected_saves_have_no_effect(self):
        api = FastAPI()
        api.add_api_route("/api/settings/quota-handoff", app.edit_quota_handoff_grace, methods=["PATCH"])
        settings = {"quota_handoff_grace_minutes": 10}
        jobs = mock.Mock()
        from aichat.jobs.gateway import JobGateway
        gateway = JobGateway(None, jobs)
        jobs.save_quota_grace.side_effect = lambda save: save()
        agents = mock.Mock()

        def operator_for(request):
            return "fixture-operator" if request.headers.get("x-session-token") == "fixture" else None

        with (
            mock.patch.object(app, "room_settings", settings),
            mock.patch.object(app.app.state, "job_gateway", gateway, create=True),
            mock.patch.object(app, "agents", agents),
            mock.patch.object(app, "_browser_operator", side_effect=operator_for),
            mock.patch.object(app, "_save_settings") as persist,
            mock.patch.object(app, "broadcast_settings", new=mock.AsyncMock()),
            TestClient(api, client=("127.0.0.1", 50201)) as client,
        ):
            path = "/api/settings/quota-handoff"
            denied = client.patch(path, json={"quota_handoff_grace_minutes": 0})
            self.assertEqual(denied.status_code, 403)
            headers = {"X-Session-Token": "fixture"}
            for invalid in (True, -1, 1441, 1.5, "10"):
                response = client.patch(path, headers=headers, json={"quota_handoff_grace_minutes": invalid})
                self.assertEqual(response.status_code, 400)
            self.assertEqual(settings["quota_handoff_grace_minutes"], 10)
            persist.assert_not_called()
            jobs.reconcile_quota_pauses.assert_not_called()
            response = client.patch(path, headers=headers, json={"quota_handoff_grace_minutes": 0})
            self.assertEqual((response.status_code, response.json()),
                             (200, {"quota_handoff_grace_minutes": 0}))
            persist.assert_called_once()
            jobs.reconcile_quota_pauses.assert_called_once()
            agents.dispatch_job_invitations.assert_called_once_with(gateway)
