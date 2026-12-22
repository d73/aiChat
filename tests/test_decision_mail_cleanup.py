"""Fake-mail coverage for exact-request cleanup and durable claim ownership."""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from aichat.mail.coordinator import PENDING_LABEL, RESOLVED_LABEL
from aichat.mail.leader_relay import LeaderRelay, claim_instructions, validate_report
from aichat.mail.relay import DecisionMailRelayCoordinator, LEASE_SECONDS
from aichat.mail.store import DecisionMailStore, RETENTION_SECONDS
from aichat.server import mcp_bridge
from aichat.server.registry import RuntimeRegistry
from aichat.server.store import MessageStore

OWNER = "owner@example.test"


class FakeMailbox:
    def __init__(self):
        self.labels = {
            "request": {"SENT", "INBOX", "UNREAD"}, "reply": {"SENT", "INBOX", "UNREAD"},
            "confirmation": {"SENT", "INBOX", "UNREAD"}, "unrelated": {"INBOX"},
        }

    def apply(self, authorization):
        labels = self.labels[authorization["message_id"]]
        if authorization["action"] == "archive_request":
            labels.difference_update({"INBOX", "UNREAD"})
        elif authorization["action"] == "relabel_request":
            labels.difference_update(authorization["labels"]["remove"])
            labels.update(authorization["labels"]["add"])
        else:
            labels.add("TRASH")


class CleanupTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.messages = MessageStore(self.root / "messages.jsonl")
        self.now = 10_000
        self.leader = "leader-identity"
        self.capable = self.leader
        self.email_outcome = "posted_reply"
        self.system_events = Mock()
        self.jobs = {
            21: {"id": 21, "uid": "original-job", "channel": "ops", "waiting_on": "Derek",
                 "lifecycle": {"core_id": "core.active", "version": 1}, "lifecycle_events": []},
        }
        self.coordinator = self.make_coordinator()
        self.tick()
        self.now += 1

    def make_coordinator(self):
        return DecisionMailRelayCoordinator(
            DecisionMailStore(self.root / "decision_mail.json"), self.messages,
            SimpleNamespace(get=self.jobs.get, list_all=lambda: list(self.jobs.values()),
                            get_messages=lambda _job_id: []),
            select_leader=lambda: self.leader, select_cleanup_leader=lambda: self.capable,
            allows_cleanup=lambda identity: identity == self.capable,
            wake_leader=lambda *_: None,
            apply_reply=lambda *_: SimpleNamespace(
                kind=self.email_outcome, resolved=self.email_outcome == "resolved",
                channel="ops", choice=None, choice_index=None,
            ),
            recipient=OWNER, get_username=lambda: "Derek", is_away=lambda: True,
            notify=lambda _: None, clock=lambda: self.now,
            record_event=self.system_events,
        )

    def tick(self, elapsed=0):
        self.now += elapsed
        self.coordinator.tick()

    def card(self, *, linked=True, key="source_msg_id"):
        card = self.messages.add(
            "asker", "@Derek Choose", msg_type="decision", metadata={"choices": ["yes"]},
            channel="ops", timestamp=self.now,
        )
        if linked:
            self.jobs[21][key] = card["id"]
        return card

    def task(self, kind):
        return next(task for task in self.coordinator.store.relay_tasks() if task.kind == kind)

    def claim(self, kind):
        task = self.task(kind)
        claim = self.coordinator.claim(task.owner, task.task_id)
        self.assertTrue(claim["ok"], claim)
        return claim

    def report(self, claim, kind, *, actor=None, **payload):
        return self.coordinator.report(actor or self.leader, claim["claim_id"], kind, payload)

    def send(self, kind, message_id="request", thread_id="shared"):
        claim = self.claim(kind)
        self.assertTrue(self.report(claim, "not_found")["ok"])
        self.assertTrue(self.coordinator.start_send(self.leader, claim["claim_id"])["ok"])
        self.assertTrue(self.report(claim, "sent", message_id=message_id, thread_id=thread_id)["ok"])
        return claim

    def reply(self):
        self.tick(300)
        check = self.claim("check")
        reply = {
            "message_id": "reply", "thread_id": "shared", "sender": OWNER,
            "subject": f"Re: {check['targets'][0]['expected_subject']}",
            "label_ids": ["SENT"], "plaintext": "Reply text",
        }
        self.assertTrue(self.report(check, "replies", replies=[reply])["ok"])
        self.tick()

    def close(self):
        self.now += 1
        job = self.jobs[21]
        old = job["lifecycle"]
        job["lifecycle"] = {"core_id": "core.closed", "version": old["version"] + 1}
        job["lifecycle_events"].append({"before": old, "after": job["lifecycle"], "time": self.now})

    def evidence(self, claim, **changes):
        return {
            "message_id": claim["message_id"], "thread_id": claim["thread_id"], "action": claim["action"],
            "sender": OWNER, "subject": claim["expected_subject"], "plaintext": claim["request_ref_line"],
            "label_ids": ["SENT", "INBOX", "UNREAD"], **changes,
        }

    def apply(self, mailbox, claim):
        verified = self.report(claim, "cleanup_evidence", **self.evidence(claim))
        self.assertEqual(verified["status"], "authorized")
        mailbox.apply(verified)
        return self.report(claim, "cleanup_result", message_id=claim["message_id"], action=claim["action"],
                           status="applied")

    def test_chat_resolution_uses_only_fixed_thread_labels(self):
        registry = RuntimeRegistry(data_dir=str(self.root))
        registry.seed({"codex": {}})
        leader = registry.register("codex", requested_name="leader")
        worker = registry.register("codex", requested_name="worker")
        registry.update_registration_grants("leader", leader["identity_id"], mail_relay=True)
        relay = LeaderRelay(
            registry, Mock(), ["leader", "worker"], cleanup_leaders=["leader", "worker"],
            get_role=lambda name: name, is_online=lambda _: True,
        )
        self.capable = self.leader = leader["identity_id"]
        card = self.card(linked=False)
        self.tick()
        self.send("send")
        self.messages.record_decision_chat_outcome(
            card["id"], card["uid"], {"outcome": "Answered in chat"}, resolve=True,
        )
        self.tick()
        task = self.task("relabel_request")
        with patch.multiple(mcp_bridge, registry=registry, _decision_mail_relay=(self.coordinator, relay)), patch.object(mcp_bridge.presence, "_last_seen", {}):
            def mcp_claim(token):
                headers = {"x-agent-token": token}
                ctx = SimpleNamespace(request_context=SimpleNamespace(request=SimpleNamespace(headers=headers)))
                return json.loads(mcp_bridge._mail_call(ctx, "claim", task.task_id))

            self.assertFalse(mcp_claim("spoofed")["ok"])
            self.assertFalse(mcp_claim(worker["token"])["ok"])
            claim = mcp_claim(leader["token"])
        self.assertTrue(claim["ok"])
        self.assertNotIn("to", claim)
        self.assertFalse(self.coordinator.start_send(self.leader, claim["claim_id"])["ok"])
        self.assertFalse(self.report(claim, "sent", message_id="request", thread_id="shared")["ok"])
        for change in ({"thread_id": "other-thread"}, {"action": "trash_request"}, {"action": "archive_request"}):
            self.assertFalse(self.report(claim, "cleanup_evidence", **self.evidence(claim, **change))["ok"])
        authorization = self.report(claim, "cleanup_evidence", **self.evidence(claim))
        self.assertEqual(authorization["thread_id"], "shared")
        self.assertEqual(authorization["labels"], {"add": [RESOLVED_LABEL], "remove": [PENDING_LABEL]})
        self.assertTrue(self.report(
            claim, "cleanup_result", message_id="request", action="relabel_request", status="applied",
        )["ok"])
        self.tick()
        self.assertIsNone(self.coordinator.store.get(card["id"]))
        self.assertFalse(self.coordinator.store.relay_tasks())

    def test_trashed_decision_relabel_retries_without_changing_other_labels(self):
        card = self.card(linked=False)
        self.tick()
        self.send("send")
        self.messages.record_decision_chat_outcome(
            card["id"], card["uid"], {"outcome": "Answered in chat"}, resolve=True,
        )
        self.tick()

        mailbox = FakeMailbox()
        mailbox.labels["request"] = {"SENT", "TRASH", "UNREAD", "custom", PENDING_LABEL}
        claim = self.claim("relabel_request")
        for attempt in range(2):
            evidence = self.evidence(claim, label_ids=sorted(mailbox.labels["request"]))
            authorization = self.report(claim, "cleanup_evidence", **evidence)
            self.assertEqual(authorization["status"], "authorized")
            self.assertEqual(authorization["action"], "relabel_request")
            self.assertEqual(authorization["thread_id"], "shared")
            self.assertEqual(authorization["labels"], {"add": [RESOLVED_LABEL], "remove": [PENDING_LABEL]})
            self.assertFalse(self.coordinator.start_send(self.leader, claim["claim_id"])["ok"])
            for action in ("archive_request", "trash_request"):
                self.assertFalse(self.report(
                    claim, "cleanup_result", message_id="request", action=action, status="applied",
                )["ok"])
            if not attempt:
                self.assertTrue(self.report(
                    claim, "cleanup_result", message_id="request", action="relabel_request", status="retry",
                )["ok"])
                self.tick(LEASE_SECONDS)
                retry = self.claim("relabel_request")
                self.assertNotEqual(retry["claim_id"], claim["claim_id"])
                claim = retry

        mailbox.apply(authorization)
        self.assertEqual(mailbox.labels["request"], {"SENT", "TRASH", "UNREAD", "custom", RESOLVED_LABEL})
        self.assertEqual(mailbox.labels["unrelated"], {"INBOX"})
        self.assertTrue(self.report(
            claim, "cleanup_result", message_id="request", action="relabel_request", status="applied",
        )["ok"])
        self.tick()
        self.assertIsNone(self.coordinator.store.get(card["id"]))
        self.assertFalse(self.coordinator.store.relay_tasks())

    def test_free_text_archives_only_request_after_reconciled_acknowledgement(self):
        card = self.card()
        self.tick()
        self.send("send")
        self.reply()
        confirmation = self.claim("confirm")
        self.assertFalse(any(task.kind == "archive_request" for task in self.coordinator.store.relay_tasks()))
        self.assertTrue(self.report(confirmation, "not_found")["ok"])
        self.assertTrue(self.coordinator.start_send(self.leader, confirmation["claim_id"])["ok"])
        self.coordinator = self.make_coordinator()
        self.tick(LEASE_SECONDS)
        reconciled = self.claim("confirm")
        self.assertEqual(reconciled["kind"], "reconcile")
        self.assertFalse(self.report(reconciled, "found_sent", message_id="confirmation", thread_id="shared",
                                     subject=confirmation["subject"], label_ids=["SENT"], plaintext="wrong",
                                     sender=OWNER)["ok"])
        self.tick()
        self.assertFalse(any(task.kind == "archive_request" for task in self.coordinator.store.relay_tasks()))
        self.assertTrue(self.report(
            reconciled, "found_sent", message_id="confirmation", thread_id="shared",
            subject=confirmation["subject"], sender=OWNER,
            label_ids=["SENT"], plaintext=f"{reconciled['sent_marker']}\naiChat-Confirm: D{card['id']}",
        )["ok"])
        self.tick()
        archive = self.claim("archive_request")
        self.assertFalse(self.coordinator.start_send(self.leader, archive["claim_id"])["ok"])
        self.assertFalse(self.report(archive, "sent", message_id="unrelated", thread_id="shared")["ok"])
        self.assertFalse(self.report(archive, "cleanup_result", message_id="request",
                                     action="archive_request", status="applied")["ok"])
        for mismatched in ({"message_id": "reply"}, {"thread_id": "another-thread"}, {"sender": "else@example.test"},
                           {"label_ids": ["INBOX"]}, {"subject": "Re: Choice"},
                           {"plaintext": "> " + archive["request_ref_line"]}):
            self.assertFalse(self.report(archive, "cleanup_evidence", **self.evidence(archive, **mismatched))["ok"])
        mailbox = FakeMailbox()
        self.assertTrue(self.apply(mailbox, archive)["ok"])
        self.assertEqual(mailbox.labels["request"], {"SENT"})
        for key in ("reply", "confirmation", "unrelated"):
            self.assertEqual(mailbox.labels[key], FakeMailbox().labels[key])
        self.assertIsNotNone(self.coordinator.store.get(card["id"]))
        self.tick()
        self.assertFalse(any(task.kind == "archive_request" for task in self.coordinator.store.relay_tasks()))

    def test_closure_before_archive_dispatch_keeps_acknowledged_request_archive_only(self):
        card = self.card()
        self.tick()
        self.send("send")
        self.reply()
        self.send("confirm", "confirmation")
        self.capable = None
        self.tick()
        self.assertIsNone(self.task("archive_request").owner)
        self.close()
        self.tick()
        self.capable = self.leader
        self.tick()
        archive = self.claim("archive_request")
        self.assertEqual(archive["message_id"], "request")
        self.assertFalse(any(task.kind == "trash_request" for task in self.coordinator.store.relay_tasks()))
        # A later card change cannot turn this closure's archive task into Trash.
        self.messages.update_message(card["id"], {"metadata": {"choices": ["yes"], "resolved": True}})
        mailbox = FakeMailbox()
        self.assertTrue(self.apply(mailbox, archive)["ok"])
        self.assertEqual(mailbox.labels["request"], {"SENT"})
        self.tick()
        self.assertIsNone(self.coordinator.store.get_cleanup_request("request"))

    def test_legacy_tracking_without_exact_subject_cannot_authorize_cleanup(self):
        self.card()
        self.tick()
        self.send("send")
        self.reply()
        self.send("confirm", "confirmation")
        self.tick()
        old_claim = self.claim("archive_request")
        path = self.coordinator.store.path
        saved = json.loads(path.read_text(encoding="utf-8"))
        del saved["cleanup_requests"][0]["expected_subject"]
        path.write_text(json.dumps(saved), encoding="utf-8")
        self.coordinator = self.make_coordinator()
        self.assertFalse(self.report(old_claim, "cleanup_evidence", **self.evidence(old_claim))["ok"])
        self.tick()
        self.assertFalse(any(task.kind == "archive_request" for task in self.coordinator.store.relay_tasks()))

    def test_equal_subjects_do_not_authorize_cleanup_for_another_request(self):
        self.card()
        self.tick()
        first = self.send("send")
        self.card(key="anchor_msg_id")
        self.tick()
        second = self.send("send", "other-request", "other-thread")
        self.assertEqual(first["subject"], second["subject"])
        self.assertNotEqual(first["sent_marker"], second["sent_marker"])
        self.reply()
        self.send("confirm", "confirmation")
        self.tick()
        archive = self.claim("archive_request")
        mismatches = (
            {"message_id": "other-request", "thread_id": "other-thread", "plaintext": second["sent_marker"]},
            {"plaintext": second["sent_marker"]},
        )
        for mismatch in mismatches:
            self.assertFalse(self.report(archive, "cleanup_evidence", **self.evidence(archive, **mismatch))["ok"])
        self.assertTrue(self.apply(FakeMailbox(), archive)["ok"])

    def test_closure_during_inflight_ack_schedules_archive_only_after_confirmation(self):
        card = self.card()
        self.tick()
        self.send("send")
        self.reply()
        ack = self.claim("confirm")
        self.assertTrue(self.report(ack, "not_found")["ok"])
        self.assertTrue(self.coordinator.start_send(self.leader, ack["claim_id"])["ok"])
        self.close()
        closed_at = self.now
        self.now += 1
        self.messages.update_message(card['id'], {"metadata": {"choices": ["yes"], "resolved": True}})
        self.tick()
        self.assertIsNotNone(self.coordinator.store.get_cleanup_request("request"))
        self.assertFalse(any(task.kind in ("archive_request", "trash_request")
                             for task in self.coordinator.store.relay_tasks()))
        self.coordinator = self.make_coordinator()
        self.assertTrue(self.report(ack, "sent", message_id="confirmation", thread_id="shared")["ok"])
        self.tick()
        archive = self.claim("archive_request")
        self.assertEqual(self.task("archive_request").until, closed_at + RETENTION_SECONDS)
        mailbox = FakeMailbox()
        self.assertTrue(self.apply(mailbox, archive)["ok"])
        self.assertEqual(mailbox.labels["request"], {"SENT"})

    def test_unconfirmed_ack_never_archives(self):
        self.card()
        self.tick()
        self.send("send")
        self.reply()
        ack = self.claim("confirm")
        self.assertTrue(self.report(ack, "not_found")["ok"])
        self.assertTrue(self.coordinator.start_send(self.leader, ack["claim_id"])["ok"])
        for elapsed in (LEASE_SECONDS, LEASE_SECONDS, 2 * LEASE_SECONDS):
            self.tick(elapsed)
            uncertain = self.claim("confirm")
            self.assertEqual(uncertain["kind"], "reconcile")
            self.assertTrue(self.report(uncertain, "not_found")["ok"])
        self.tick()
        self.assertIsNone(self.coordinator.store.get_cleanup_request("request").archive_at)
        self.assertFalse(any(task.kind == "archive_request" for task in self.coordinator.store.relay_tasks()))

    def test_closed_job_trashes_resolved_only_then_reopen_never_restores(self):
        resolved = self.card()
        self.tick()
        self.send("send")
        self.email_outcome = "resolved"
        self.reply()
        self.send("confirm", message_id="confirmation")
        self.card(key="anchor_msg_id")
        self.tick()
        self.send("send", "pending", "another-thread")
        self.card(linked=False)
        self.tick()
        self.send("send", "standalone", "standalone-thread")
        self.assertIsNone(self.coordinator.store.get_cleanup_request("standalone"))

        self.close()
        self.tick()
        trash = self.claim("trash_request")
        self.assertEqual(trash["message_id"], "request")
        self.assertIsNone(self.coordinator.store.get_cleanup_request("pending"))
        mailbox = FakeMailbox()
        self.assertTrue(self.apply(mailbox, trash)["ok"])
        self.assertIn("TRASH", mailbox.labels["request"])
        self.assertNotIn("TRASH", mailbox.labels["reply"])
        self.assertNotIn("TRASH", mailbox.labels["confirmation"])
        self.assertIsNone(self.coordinator.store.get_cleanup_request("request"))
        self.jobs[21]["lifecycle"] = {"core_id": "core.active", "version": 3}
        self.tick()
        self.assertFalse(any(task.kind == "trash_request" for task in self.coordinator.store.relay_tasks()))
        self.assertIn("TRASH", mailbox.labels["request"])
        self.assertIn(str(resolved["id"]), self.coordinator.store.delivery_state())

    def test_retry_is_bounded_and_expired_or_relaunched_leaders_cannot_report(self):
        card = self.card()
        self.tick()
        self.send("send")
        self.messages.update_message(card["id"], {"metadata": {"choices": ["yes"], "resolved": True}})
        self.tick()
        self.close()
        self.capable = None
        self.tick()
        self.assertIsNone(self.task("trash_request").owner)
        self.capable = self.leader
        self.tick()
        old = self.claim("trash_request")
        self.assertFalse(self.report(old, "cleanup_evidence", actor="wrong", **self.evidence(old))["ok"])
        self.coordinator = self.make_coordinator()
        self.capable = self.leader = "replacement"
        self.tick(LEASE_SECONDS)
        new = self.claim("trash_request")
        self.assertFalse(self.report(old, "cleanup_evidence", **self.evidence(old))["ok"])
        self.assertNotEqual(new["claim_id"], old["claim_id"])
        self.assertTrue(self.report(new, "cleanup_result", message_id="request", action="trash_request", status="retry")["ok"])
        self.tick(LEASE_SECONDS)
        last = self.claim("trash_request")
        self.assertTrue(self.report(last, "cleanup_result", message_id="request", action="trash_request", status="retry")["ok"])
        self.tick(LEASE_SECONDS)
        self.assertIsNone(self.coordinator.store.get_cleanup_request("request"))
        self.assertFalse(any(task.kind == "trash_request" for task in self.coordinator.store.relay_tasks()))

    def test_not_found_and_already_applied_are_terminal_and_close_scope_rechecked(self):
        card = self.card()
        self.tick()
        self.send("send")
        self.reply()
        self.send("confirm", "confirmation")
        self.tick()
        archive = self.claim("archive_request")
        evidence = self.evidence(archive, label_ids=["SENT"])
        self.assertEqual(self.report(archive, "cleanup_evidence", **evidence)["status"], "already_applied")
        self.assertEqual([call.kwargs["action"] for call in self.system_events.call_args_list],
                         ["sent", "cleaned_up"])
        self.assertEqual(self.system_events.call_args.kwargs, {
            "category": "decision_mail", "action": "cleaned_up", "actor": "decision_mail",
            "decision_id": card["id"], "job_id": 21,
        })
        self.messages.update_message(card["id"], {"metadata": {"choices": ["yes"], "resolved": True}})
        self.tick()
        self.close()
        self.tick()
        trash = self.claim("trash_request")
        self.jobs[21]["lifecycle"] = {"core_id": "core.active", "version": 3}
        self.assertFalse(self.report(trash, "cleanup_evidence", **self.evidence(trash))["ok"])
        self.tick()
        self.close()
        self.tick()
        trash = self.claim("trash_request")
        self.assertTrue(self.report(trash, "cleanup_result", action="trash_request",
                                    message_id="request", status="not_found")["ok"])
        self.assertIsNone(self.coordinator.store.get_cleanup_request("request"))
        self.assertEqual(self.system_events.call_count, 2)

    def test_resolution_after_close_before_first_tick_cannot_authorize_trash(self):
        card = self.card()
        self.tick()
        self.send("send")
        self.close()
        self.now += 1
        self.messages.update_message(card["id"], {"metadata": {"choices": ["yes"], "resolved": True}})
        self.coordinator = self.make_coordinator()
        self.tick()
        self.assertFalse(any(task.kind == "trash_request" for task in self.coordinator.store.relay_tasks()))
        self.assertIsNone(self.coordinator.store.get_cleanup_request("request"))

    def test_browser_resolution_not_observed_until_close_fails_safely(self):
        card = self.card()
        self.tick()
        self.send("send")
        self.messages.update_message(card["id"], {"metadata": {"choices": ["yes"], "resolved": True}})
        self.close()
        self.tick()
        self.assertFalse(any(task.kind == "trash_request" for task in self.coordinator.store.relay_tasks()))
        self.assertIsNone(self.coordinator.store.get_cleanup_request("request"))

    def test_report_rejects_reused_job_id_even_if_the_replacement_is_closed(self):
        card = self.card()
        self.tick()
        self.send("send")
        self.messages.update_message(card["id"], {"metadata": {"choices": ["yes"], "resolved": True}})
        self.tick()
        self.close()
        self.tick()
        trash = self.claim("trash_request")
        self.jobs[21]["uid"] = "replacement-job"
        self.assertFalse(self.report(trash, "cleanup_evidence", **self.evidence(trash))["ok"])
        self.tick()
        self.assertIsNone(self.coordinator.store.get_cleanup_request("request"))

    def test_mcp_requires_current_cleanup_capability_even_for_a_configured_gmail_leader(self):
        registry = RuntimeRegistry(data_dir=str(self.root))
        registry.seed({"codex": {}})
        ordinary = registry.register("codex", requested_name="ordinary")
        capable = registry.register("codex", requested_name="capable")
        for instance in (ordinary, capable):
            registry.update_registration_grants(instance["name"], instance["identity_id"], mail_relay=True)
        relay = LeaderRelay(
            registry, Mock(), ["ordinary", "capable"], cleanup_leaders=["capable"],
            get_role=lambda _: "leader", is_online=lambda _: True,
        )
        self.assertEqual(relay.select_cleanup_leader(), capable["identity_id"])
        service = Mock()
        service.report.return_value = {"ok": True}
        payload = {"message_id": "request", "action": "archive_request", "status": "retry"}

        def call(instance):
            headers = {"x-agent-token": instance["token"]}
            ctx = SimpleNamespace(request_context=SimpleNamespace(request=SimpleNamespace(headers=headers)))
            return json.loads(mcp_bridge._mail_call(ctx, "report", "claim", "cleanup_result", payload))

        with patch.multiple(mcp_bridge, registry=registry, _decision_mail_relay=(service, relay)), patch.object(mcp_bridge.presence, "_last_seen", {}):
            self.assertFalse(call(ordinary)["ok"])
            service.report.assert_not_called()
            self.assertTrue(call(capable)["ok"])
            service.report.assert_called_once_with(capable["identity_id"], "claim", "cleanup_result", payload)
            registry.deregister("capable")
            replacement = registry.register("codex", requested_name="capable")
            self.assertFalse(call(capable)["ok"])
            self.assertFalse(call(replacement)["ok"])
            self.assertIsNone(relay.select_cleanup_leader())

    def test_no_eligible_leader_expires_without_touching_gmail(self):
        card = self.card()
        self.tick()
        self.send("send")
        self.messages.update_message(card["id"], {"metadata": {"choices": ["yes"], "resolved": True}})
        self.tick()
        self.close()
        self.capable = None
        self.tick()
        self.assertIsNone(self.task("trash_request").owner)
        self.tick(RETENTION_SECONDS)
        self.assertIsNone(self.coordinator.store.get_cleanup_request("request"))
        self.assertFalse(any(task.kind == "trash_request" for task in self.coordinator.store.relay_tasks()))

    def test_protected_schema_and_message_level_instruction(self):
        with self.assertRaises(ValueError):
            validate_report("cleanup_result", {
                "action": "trash_request", "status": "applied", "message_id": "request", "thread_id": "shared",
            })
        for kind in ("trash_request", "archive_request"):
            instructions = claim_instructions(kind)
            self.assertIn("Never send mail", instructions)
            self.assertIn("modify a thread", instructions)
            self.assertIn("status=authorized", instructions)
