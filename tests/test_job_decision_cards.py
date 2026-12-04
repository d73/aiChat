import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from dchatroom.jobs.job_lifecycle import ACTIVE, CLOSED
from dchatroom.jobs.jobs import JobStore
from dchatroom.mail.replies import ReplyHandler
from dchatroom.mail.request_cleanup import DecisionRequestCleanup
from dchatroom.mail.store import CleanupRequest, DecisionMailStore
from dchatroom.mail.transport import InboundMessage
from dchatroom.server import mcp_bridge
from dchatroom.server.store import MessageStore
from dchatroom.server.web_routes.jobs import JobWriteHandlers, build_router


class JobDecisionCardTests(unittest.TestCase):
    def setUp(self):
        workspace = Path(__file__).resolve().parents[2]
        temp = workspace if workspace.name.casefold() == "temp" else workspace / "Temp"
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=temp)))
        self.events = Mock()
        self.load_stores()
        missing = lambda *_: JSONResponse({}, status_code=404)
        handlers = JobWriteHandlers(
            get_store=lambda: self.messages, get_jobs=lambda: self.jobs, get_registry=lambda: None,
            get_agents=lambda: None, get_watchdog=lambda: None, get_username=lambda: "Derek",
            operator_for=lambda request: request.headers.get("x-fixture-operator"),
            missing_job=missing, missing_message=missing, broadcast=AsyncMock(),
        )
        app = FastAPI()
        app.include_router(build_router(handlers, missing_job=missing))
        self.browser = self.enterContext(TestClient(app))
        self.operator = {"x-fixture-operator": "Derek"}
        self.actor = {"name": "leader", "identity_id": "leader-id"}

    def load_stores(self):
        self.messages = MessageStore(self.root / "messages.jsonl")
        self.jobs = JobStore(self.root / "jobs.json", message_store=self.messages, notify_decision_closed=self.events)

    def card(self, channel="general", **metadata):
        return self.messages.add("asker", "Choose", msg_type="decision", channel=channel,
                                 metadata={"choices": ["Yes", "No"], **metadata})

    @staticmethod
    def link(card):
        return {"message_id": card["id"], "message_uid": card["uid"]}

    def create(self, *cards):
        return self.jobs.create("Work", "job", "general", "leader",
                                decision_cards=[self.link(card) for card in cards])

    def browser_close(self, job):
        return self.browser.patch(f"/api/jobs/{job['id']}", json={"status": "archived"})

    def choose(self, card):
        return self.browser.post(f"/api/messages/{card['id']}/resolve_decision", json={"choice": "Yes"})

    def metadata(self, card):
        return self.messages.get_by_id(card["id"])["metadata"]

    def assert_closed(self, job, card):
        self.assertEqual(self.metadata(card), {
            "choices": ["Yes", "No"], "resolved": True,
            "closed_by_job": {"job_id": job["id"], "job_uid": job["uid"]},
        })

    def test_browser_closes_multiple_cards_and_preserves_choices_and_other_cards(self):
        first, second, answered, unrelated = (self.card() for _ in range(4))
        reopen = self.card(job_reopen={"request_id": "fixture"})
        job = self.create(first, second, answered)
        self.assertEqual(self.choose(answered).json(), {"ok": True, "chosen": "Yes"})
        self.jobs.update_status(job["id"], ACTIVE)
        self.assertEqual(self.browser_close(job).json()["lifecycle"]["core_id"], CLOSED)
        for card in (first, second):
            self.assert_closed(job, card)
            self.events.assert_any_call(self.messages.get_by_id(card["id"]))
        self.assertEqual(self.events.call_count, 2)
        self.assertEqual(self.metadata(answered)["chosen"], "Yes")
        self.assertEqual(self.metadata(unrelated), unrelated["metadata"])
        self.assertEqual(self.metadata(reopen), reopen["metadata"])
        self.assertEqual(self.browser_close(job).status_code, 200)
        self.assertEqual(self.events.call_count, 2)

        closed = self.jobs.get(job["id"])
        reopened = self.jobs.transition_job(
            job["id"], "reopen", actor="operator", actor_kind="human", approved_reopen=True,
            expected_uid=job["uid"], expected_version=closed["lifecycle"]["version"], operation_id="reopen-fixture",
            reason="Further work",
        )
        self.assertEqual(reopened["lifecycle"]["core_id"], ACTIVE)
        self.load_stores()
        self.jobs.reconcile_decision_cards()
        self.assert_closed(job, first)
        conflict = self.choose(first)
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.json(), {
            "error": "decision closed by Job", "message": self.messages.get_by_id(first["id"]),
        })
        self.assertEqual(self.events.call_count, 2)

    def test_mcp_validates_leader_job_and_card_references_before_closing(self):
        original, replacement, other_channel = self.card(), self.card(), self.card("ops")
        job = self.create(original)
        other_job = self.create(replacement)
        with (patch.object(mcp_bridge, "_assignment_actor", return_value=self.actor),
              patch.object(mcp_bridge, "_active_job_leader", return_value=False) as authorized,
              patch.object(mcp_bridge, "jobs", self.jobs)):
            def set_cards(*links, uid=job["uid"], job_id=job["id"]):
                return mcp_bridge.job_set_decision_cards(job_id, uid, list(links))

            self.assertIn("Leader role", set_cards())
            authorized.return_value = True
            self.assertIn("ID and UID", set_cards(uid="stale-job"))
            self.assertIn("stale", set_cards(dict(self.link(original), message_uid="stale-card")))
            self.assertIn("another channel", set_cards(self.link(other_channel)))
            self.assertIn("unsupported", set_cards(self.link(self.card(job_reopen={"id": "special"}))))
            self.assertIn("another Job", set_cards(self.link(replacement)))
            self.assertEqual(json.loads(set_cards(uid=other_job["uid"], job_id=other_job["id"]))["decision_cards"], [])
            self.assertEqual(json.loads(set_cards(self.link(replacement)))["decision_cards"], [self.link(replacement)])
            active = self.jobs.update_status(job["id"], ACTIVE)
            self.assertIn("during Job setup", set_cards())
            result = mcp_bridge.job_close(job["id"], active["lifecycle"]["version"])
            self.assertEqual(json.loads(result)["status"], CLOSED)
            self.assertEqual(mcp_bridge.job_close(job["id"], active["lifecycle"]["version"]), result)
        self.assert_closed(job, replacement)
        self.assertEqual(self.metadata(original), original["metadata"])

    def test_browser_creation_binds_verified_anchor_and_proposal_source(self):
        anchor, source = self.card(), self.card()
        proposal = self.messages.add("leader", "Proposal", msg_type="job_proposal",
                                     metadata={"source_msg_id": source["id"], "source_msg_uid": source["uid"]})
        for originating, card in ((anchor, anchor), (proposal, source)):
            body = {"title": "Job", "anchor_msg_id": originating["id"], "anchor_msg_uid": originating["uid"]}
            self.assertEqual(self.browser.post("/api/jobs", json=body).status_code, 403)
            created = self.browser.post("/api/jobs", json=body, headers=self.operator)
            self.assertEqual(created.status_code, 200)
            self.assertEqual(created.json()["decision_cards"], [self.link(card)])
        historical = self.card()
        old = self.jobs.create("Old", "job", "general", "leader", anchor_msg_id=historical["id"])
        self.assertEqual(self.browser_close(old).status_code, 200)
        self.assertEqual(self.metadata(historical), historical["metadata"])

    def test_job_failure_allows_choice_and_card_failure_blocks_it_until_restart(self):
        card = self.card()
        job = self.create(card)
        with patch.object(self.jobs, "_save", side_effect=OSError("Job write failed")):
            with self.assertRaises(OSError):
                self.browser_close(job)
        self.assertEqual(self.choose(card).status_code, 200)

        first, second = self.card(), self.card()
        job = self.create(first, second)
        with (patch.object(self.messages, "_rewrite", side_effect=OSError("Card write failed")),
              self.assertLogs("dchatroom.jobs.jobs", level="ERROR")):
            self.assertEqual(self.browser_close(job).json()["lifecycle"]["core_id"], CLOSED)
            self.assertEqual(self.metadata(first), first["metadata"])
            self.assertEqual(self.metadata(second), second["metadata"])
            conflict = self.choose(first)
            self.assertEqual(conflict.status_code, 409)
            self.assertNotIn("chosen", conflict.json()["message"]["metadata"])
            self.assertEqual(self.events.call_count, 0)
        self.load_stores()
        self.jobs.reconcile_decision_cards()
        self.assert_closed(job, first)
        self.assert_closed(job, second)
        self.jobs.reconcile_decision_cards()
        self.assertEqual(self.events.call_count, 2)

    def test_interrupted_closure_blocks_deletion_and_recovers_after_reopen(self):
        card = self.card()
        job = self.create(card)
        self.jobs.update_status(job["id"], ACTIVE)
        with (patch.object(self.messages, "_rewrite", side_effect=OSError("Card write failed")),
              self.assertLogs("dchatroom.jobs.jobs", level="ERROR")):
            closed = self.browser_close(job).json()
            deletion = self.browser.delete(f"/api/jobs/{job['id']}?permanent=true")
            self.assertEqual(deletion.status_code, 503)
            self.assertIn("Retry deletion", deletion.json()["error"])
            self.assertEqual(self.jobs.get(job["id"])["lifecycle"]["core_id"], CLOSED)
            reopened = self.jobs.transition_job(
                job["id"], "reopen", actor="operator", actor_kind="human", approved_reopen=True,
                expected_uid=job["uid"], expected_version=closed["lifecycle"]["version"],
                operation_id="reopen-before-reconcile", reason="Further work",
            )
            self.assertEqual(reopened["lifecycle"]["core_id"], ACTIVE)
            self.assertEqual(self.metadata(card), card["metadata"])
        self.load_stores()
        self.jobs.reconcile_decision_cards()
        self.assert_closed(job, card)
        self.assertEqual(self.jobs.get(job["id"])["lifecycle"]["core_id"], ACTIVE)
        self.assertEqual(self.events.call_count, 1)

    def test_mail_reply_to_automatically_closed_card_is_not_confirmed_or_resolved(self):
        card = self.card()
        job = self.create(card)
        self.browser_close(job)
        transport = Mock()
        resolve_choice = Mock()
        handler = ReplyHandler(
            transport=transport, messages=self.messages, address="owner@example.test",
            username=lambda: "Derek", resolve_choice=resolve_choice, jobs=self.jobs,
        )
        incoming = InboundMessage("inbound", "thread", "owner@example.test", "Re: Decision", "Yes")
        entry = Mock(msg_id=card["id"], message_uid=card["uid"])
        with patch("dchatroom.mail.replies.matches_reply", return_value=True):
            self.assertFalse(handler.handle_reply(entry, incoming))
        resolve_choice.assert_not_called()
        transport.send.assert_not_called()
        transport.set_labels.assert_not_called()

    def test_automatic_closure_preserves_existing_archive_authority_without_granting_trash(self):
        card = self.card()
        job = self.jobs.create("Work", "job", "general", "leader", source_msg_id=card["id"],
                               decision_cards=[self.link(card)])
        active = self.jobs.update_status(job["id"], ACTIVE)
        mail_store = DecisionMailStore(self.root / "decision_mail.json")
        now = time.time()
        request = CleanupRequest(
            "gmail-request", "thread", card["id"], card["uid"], job["id"], job["uid"], "ref", "token",
            archive_at=now - 5, expected_subject="Decision request",
        )
        mail_store.update_cleanup_request(request.message_id, request)
        cleanup = DecisionRequestCleanup(mail_store, self.jobs, self.messages, "owner@example.test", lambda: now)
        self.browser_close(job)
        cleanup.schedule(now)
        self.assertEqual([task.kind for task in mail_store.relay_tasks()], ["archive_request"])
        closed = self.jobs.get(job["id"])
        self.jobs.transition_job(
            job["id"], "reopen", actor="operator", actor_kind="human", approved_reopen=True,
            expected_uid=job["uid"], expected_version=closed["lifecycle"]["version"], operation_id="mail-reopen",
            reason="Further work",
        )
        cleanup.schedule(now)
        self.assertIsNone(mail_store.get_cleanup_request(request.message_id).resolved_at)
        self.browser_close(active)
        cleanup.schedule(now)
        self.assertEqual([task.kind for task in mail_store.relay_tasks()], ["archive_request"])
