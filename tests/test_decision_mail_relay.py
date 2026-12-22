"""Exercise relay claims and reports without a Gmail account or real wakes."""

import asyncio
from base64 import urlsafe_b64decode, urlsafe_b64encode
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from starlette.responses import JSONResponse

from aichat.jobs.jobs import JobStore
from aichat.mail import away
from aichat.mail.attachments import MAX_BYTES, PNG_SIGNATURE
from aichat.mail.leader_relay import LeaderRelay
from aichat.mail.relay import DecisionMailRelayCoordinator, LEASE_SECONDS
from aichat.mail.replies import ReplyHandler, _message_lines, bind_decision_resolver
from aichat.mail.store import CleanupRequest, DecisionMailStore, RETENTION_SECONDS
from aichat.mail.transport import InboundMessage
from aichat.server import app as chat_app, mcp_bridge
from aichat.server.registry import RuntimeRegistry
from aichat.server.router import Router
from aichat.server.store import MessageStore
from aichat.server.web_routes.jobs import JobWriteHandlers

OWNER = "owner@example.test"
CHOICES = ["Wait", "Deploy"]


def extracted_sent_text(html, message_id, thread_id, subject):
    """Model a single-part Gmail response and extract only its visible new text."""
    payload = {
        "mimeType": "text/html",
        "body": {"data": urlsafe_b64encode(html.encode("utf-8")).decode("ascii")},
    }
    body = urlsafe_b64decode(payload["body"]["data"]).decode("utf-8")
    message = InboundMessage(message_id, thread_id, OWNER, subject, "", html=body)
    return "\n".join(_message_lines(message))


class RelayTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.messages = MessageStore(self.root / "messages.jsonl")
        self.messages.upload_dir = self.root / "uploads"
        self.messages.upload_dir.mkdir()
        self.jobs = JobStore(self.root / "jobs.json")
        self.now = 10_000_000
        self.leader = "first-leader"
        self.attachment_leader = None
        self.wakes = []
        self.events = []
        self.message_updates = []
        self.away = True
        self.browser = JobWriteHandlers(
            get_store=lambda: self.messages, get_jobs=lambda: self.jobs, get_registry=lambda: None,
            get_agents=lambda: None, get_watchdog=lambda: None, get_username=lambda: "Derek",
            operator_for=lambda request: None, missing_job=lambda *_: JSONResponse({}, status_code=404),
            missing_message=lambda *_: JSONResponse({}, status_code=404), broadcast=AsyncMock(),
        )
        self.coordinator = self.make_coordinator()

    def make_coordinator(self, *, reply_check_seconds=None, reply_check_max_age_seconds=None):
        resolver = bind_decision_resolver(
            self.browser.resolve_decision_choice, lambda: self.loop, self.messages,
        )
        handler = ReplyHandler(
            transport=None, messages=self.messages, address=OWNER, username=lambda: "Derek",
            resolve_choice=resolver, scope_current=lambda entry: self.coordinator.scope_is_current(entry),
            clock=lambda: self.now,
        )
        return DecisionMailRelayCoordinator(
            DecisionMailStore(self.root / "decision_mail.json"), self.messages, self.jobs,
            select_leader=lambda: self.leader, wake_leader=lambda identity, task: self.wakes.append((identity, task)),
            apply_reply=handler.apply_reply, recipient=OWNER, get_username=lambda: "Derek",
            is_away=lambda: self.away, notify=self.events.append, clock=lambda: self.now,
            notify_message=self.message_updates.append,
            get_room_title=lambda: 'Launch <room>\nFriday',
            reply_check_seconds=reply_check_seconds,
            reply_check_max_age_seconds=reply_check_max_age_seconds,
            select_attachment_leader=lambda: self.attachment_leader,
            allows_attachments=lambda identity: identity == self.attachment_leader,
        )

    async def asyncSetUp(self):
        self.loop = asyncio.get_running_loop()

    def decision(self, text="@Derek Choose a deployment option", *, attachments=None):
        return self.messages.add(
            "asker", text, msg_type="decision", timestamp=self.now, metadata={"choices": CHOICES},
            sender_kind="agent", sender_identity="asker-id", channel="ops", attachments=attachments,
        )

    def png(self, name="Preview.png", content=PNG_SIGNATURE + b"fixture"):
        path = self.messages.upload_dir / f"{uuid4().hex}.png"
        path.write_bytes(content)
        return path, {"url": f"/uploads/{path.name}", "name": name}

    def test_disappearing_request_cannot_issue_a_send_claim(self):
        from unittest.mock import patch

        self.activate()
        self.decision()
        self.coordinator.tick()
        task, = self.coordinator.store.relay_tasks()
        with patch.object(self.coordinator, "_lookup", return_value=task), \
                patch.object(self.coordinator.store, "get", return_value=None):
            result = self.coordinator.claim(self.leader, task.task_id)
        self.assertFalse(result["ok"])
        self.assertNotIn("to", result)

    def test_chat_answer_after_queue_blocks_claim(self):
        self.activate()
        card = self.decision()
        self.coordinator.tick()
        task, = self.coordinator.store.relay_tasks()
        self.messages.add("Derek", "Wait", channel="ops", reply_to=card["id"], _verified_operator=True)
        self.assertFalse(self.coordinator.claim(self.leader, task.task_id)["ok"])
        self.assertTrue(self.messages.get_by_id(card["id"])["metadata"]["resolved"])

    def test_chat_answer_after_claim_blocks_start_send(self):
        self.activate()
        card = self.decision()
        self.coordinator.tick()
        task, = self.coordinator.store.relay_tasks()
        claim = self.coordinator.claim(self.leader, task.task_id)
        self.assertTrue(claim["ok"])
        self.assertTrue(self.coordinator.report(self.leader, claim["claim_id"], "not_found", {})["ok"])
        self.messages.add("Derek", "Deploy", channel="ops", reply_to=card["id"], _verified_operator=True)
        self.assertFalse(self.coordinator.start_send(self.leader, claim["claim_id"])["ok"])
        self.assertFalse(self.coordinator.store.get(card["id"]).send_pending)

    def test_relay_holds_missing_named_png_and_auto_attaches_room_upload(self):
        self.attachment_leader = self.leader
        self.activate()
        path, added = self.png()
        missing = self.decision("@Derek See `Missing Preview.png`", attachments=[added])
        linked = self.decision(f"@Derek See {added['url']} twice: {added['url']}")
        self.coordinator.tick()
        self.assertEqual(self.coordinator.store.delivery_state()[str(missing["id"])]["reason"], "unavailable")
        self.assertEqual(len(self.wakes), 1)
        task = next(task for task in self.coordinator.store.relay_tasks() if task.msg_id == linked["id"])
        claim = self.coordinator.claim(self.leader, task.task_id)
        attachment, = claim["attachments"]
        self.assertEqual(attachment["sha256"], sha256(path.read_bytes()).hexdigest())

    def test_attachments_hold_invalid_outside_missing_oversized_or_mismatched_uploads(self):
        self.attachment_leader = self.leader
        self.activate()
        valid, attachment = self.png()
        outside = self.root / f"{uuid4().hex}.png"
        outside.write_bytes(PNG_SIGNATURE)
        _, wrong = self.png(content=b"not a png")
        missing, missing_record = self.png()
        missing.unlink()
        big, big_record = self.png()
        with big.open("rb+") as stream:
            stream.truncate(MAX_BYTES)
        pending = [
            ([{"url": f"/uploads/../{outside.name}"}], "invalid"),
            ([{**attachment, "file_path": str(outside)}], "invalid"),
            ([attachment, attachment], "invalid"),
            ([{**attachment, "size": valid.stat().st_size - 1}], "invalid"),
            ([{**attachment, "media_type": "image/jpeg"}], "invalid"),
            ([wrong], "invalid"),
            ([missing_record], "unavailable"),
            ([big_record, attachment], "oversized"),
            ([attachment] * 5, "oversized"),
        ]
        for records, reason in pending:
            card = self.decision(attachments=records)
            self.coordinator.tick()
            self.assertEqual(
                self.coordinator.store.delivery_state()[str(card["id"])]["reason"], reason,
            )
        self.assertEqual(self.wakes, [])
        self.assertTrue(all(task.claim_id is None for task in self.coordinator.store.relay_tasks()))
        self.assertNotIn(str(outside), self.coordinator.store.path.read_text(encoding="utf-8"))

    def test_upload_symlink_to_outside_is_held(self):
        self.attachment_leader = self.leader
        self.activate()
        outside = self.root / "outside.png"
        outside.write_bytes(PNG_SIGNATURE)
        link = self.messages.upload_dir / f"{uuid4().hex}.png"
        try:
            link.symlink_to(outside)
        except OSError as error:
            self.skipTest(f"File symlink unavailable ({type(error).__name__})")
        card = self.decision(attachments=[{"url": f"/uploads/{link.name}"}])
        self.coordinator.tick()
        self.assertEqual(self.coordinator.store.delivery_state()[str(card["id"])]["reason"], "invalid")
        self.assertEqual(self.wakes, [])

    async def test_attachment_hold_clears_when_resolved_or_a_capable_leader_becomes_available(self):
        self.activate()
        _, record = self.png()
        card = self.decision(attachments=[record])
        sent_later = self.decision(attachments=[record])
        self.coordinator.tick()
        self.assertEqual(self.wakes, [])
        self.assertEqual(self.coordinator.store.delivery_state()[str(card["id"])]["reason"], "no_capable_leader")
        self.assertTrue((await self.browser.resolve_decision_choice(card["id"], "Wait"))["ok"])
        self.attachment_leader = "capable"
        self.coordinator.tick()
        self.assertEqual(self.coordinator.store.delivery_state(), {})
        self.assertIn({"msg_id": card["id"], "status": None, "emailed_at": None, "resolved_at": None}, self.events)
        self.assertIn({"msg_id": sent_later["id"], "status": None, "emailed_at": None, "resolved_at": None}, self.events)
        self.assertEqual([identity for identity, _ in self.wakes], ["capable"])

    def test_attachment_claim_is_bound_and_replacement_cannot_cross_the_fence(self):
        self.activate()
        self.attachment_leader = "capable"
        path, record = self.png("../plan é.png")
        _, opaque = self.png(uuid4().hex + ".png")
        card = self.decision("@Derek ignore https://external.example.test/uploads/unrelated.png", attachments=[record, opaque])
        render_context = []
        previous_renderer = self.coordinator.renderer
        self.coordinator.renderer = lambda context: (render_context.append(context) or previous_renderer(context))
        self.coordinator.tick()
        identity, task_id = self.wakes[-1]
        self.assertEqual(identity, "capable")
        self.assertFalse(self.coordinator.claim(self.leader, task_id)["ok"])
        claim = self.coordinator.claim(identity, task_id)
        self.assertEqual(claim["attachments"][0], {
            "path": str(path), "filename": "plan.png", "mime_type": "image/png",
            "size": path.stat().st_size, "sha256": sha256(path.read_bytes()).hexdigest(),
        })
        self.assertEqual(render_context[-1]["attachment_names"], ["plan.png", f"D{card['id']}-attachment-2.png"])
        self.assertNotIn(str(path), self.coordinator.store.path.read_text(encoding="utf-8"))
        self.leader = identity
        self.assertTrue(self.report(claim, "not_found")["ok"])
        path.write_bytes(PNG_SIGNATURE + b"CHANGED")
        self.assertFalse(self.coordinator.start_send(identity, claim["claim_id"])["ok"])
        self.assertFalse(self.coordinator.claim(identity, task_id)["ok"])
        self.assertFalse(self.coordinator.store.get(card["id"]).send_pending)
        self.assertEqual(self.events[-1]["reason"], "unavailable")

    def test_attachment_lease_restarts_without_exposing_paths_during_reconciliation(self):
        self.activate()
        self.attachment_leader = self.leader
        path, record = self.png()
        card = self.decision(attachments=[record])
        self.coordinator.tick()
        initial = self.payload("send")
        self.coordinator = self.make_coordinator()
        self.assertFalse(self.coordinator.claim(self.leader, initial["task_id"])["ok"])
        self.coordinator.tick()
        fresh = self.payload("send")
        self.assertNotEqual(fresh["claim_id"], initial["claim_id"])
        self.assertTrue(self.report(fresh, "not_found")["ok"])
        self.assertTrue(self.coordinator.start_send(self.leader, fresh["claim_id"])["ok"])
        path.unlink()
        self.coordinator = self.make_coordinator()
        self.now += LEASE_SECONDS
        self.assertFalse(self.coordinator.claim(self.leader, fresh["task_id"])["ok"])
        self.attachment_leader = None
        self.coordinator.tick()
        reconcile = self.payload("send")
        self.assertEqual(reconcile["kind"], "reconcile")
        self.assertNotIn("attachments", reconcile)
        self.assertFalse(self.coordinator.start_send(self.leader, reconcile["claim_id"])["ok"])
        self.assertTrue(self.report(
            reconcile, "found_sent", message_id="sent", thread_id="thread",
            subject=fresh["subject"], plaintext=fresh["text"], label_ids=["SENT"], is_first=True, sender=OWNER,
        )["ok"])
        self.assertEqual(self.coordinator.store.delivery_state()[str(card["id"])]["status"], "emailed")

    def activate(self):
        self.coordinator.tick()
        self.now += 1

    def payload(self, kind):
        tasks = self.coordinator.store.relay_tasks()
        task = next(task for task in tasks if task.kind == kind)
        return self.coordinator.claim(self.leader, task.task_id)

    def report(self, task, kind, **payload):
        return self.coordinator.report(self.leader, task["claim_id"], kind, payload)

    def sent(self, task, message_id, thread_id):
        self.assertTrue(self.report(task, "not_found")["ok"])
        self.assertTrue(self.coordinator.start_send(self.leader, task["claim_id"])["ok"])
        self.assertTrue(self.report(task, "sent", message_id=message_id, thread_id=thread_id)["ok"])

    def reply(self, message_id, thread_id, plaintext, *, subject=None, sender=OWNER):
        if subject is None:
            expected = next((entry.expected_subject for entry in self.coordinator.store.entries()
                             if entry.thread_id == thread_id and entry.expected_subject), "Decision")
            subject = f"Re: {expected}"
        return dict(message_id=message_id, thread_id=thread_id, sender=sender, subject=subject,
                    label_ids=["SENT"], plaintext=plaintext)

    def test_activation_and_unanswered_delay(self):
        old = self.decision()
        self.now += 60
        self.away = False
        self.activate()
        fresh = self.decision()
        self.now += 1799
        self.coordinator.tick()
        self.assertEqual(self.wakes, [])
        self.now += 1
        self.coordinator.tick()
        self.assertIsNone(self.coordinator.store.get(old["id"]))
        self.assertIsNotNone(self.coordinator.store.get(fresh["id"]))
        task = self.payload("send")
        self.assertEqual(task["kind"], "send")
        self.assertIn("Tap Gmail’s Reply button", task["html"])
        self.assertNotIn("mailto:", task["html"])

    async def test_gmail_reply_does_not_extend_the_operator_idle_deadline(self):
        self.activate()
        self.decision()
        self.coordinator.tick()
        self.sent(self.payload("send"), "request", "thread")
        self.now += LEASE_SECONDS
        self.coordinator.tick()
        check = self.payload("check")

        settings = {"username": "Derek", "away": away.off(), "idle_away_minutes": 5}
        clock = 100
        away_state = away.AwayState(settings, lambda: None, clock=lambda: clock)
        self.browser.on_operator_activity = chat_app._record_operator_http_message
        delivered = asyncio.Event()

        async def capture(message):
            if message["text"] == "@asker Deploy":
                self.assertTrue(message["from_decision_mail"])
                delivered.set()

        self.messages.on_message(chat_app._on_store_message)
        with patch.multiple(
            chat_app, _event_loop=self.loop, store=self.messages, registry=None,
            agents=Mock(**{"is_available.return_value": False}),
            router=Router(["asker"]), session_engine=None, room_settings=settings,
            _away_state=away_state, broadcast=capture,
        ):
            clock = 350
            result = await asyncio.to_thread(self.report, check, "replies",
                                             replies=[self.reply("inbound", "thread", "2")])
            self.assertTrue(result["ok"])
            await asyncio.wait_for(delivered.wait(), timeout=3)
            self.assertFalse(away_state.tick())
            clock = 400
            self.assertTrue(away_state.tick())

    async def test_gmail_replies_keep_away_and_next_decision_queues_on_the_next_tick(self):
        self.activate()
        cards = [self.decision(f"@Derek Decision {index}") for index in range(3)]
        self.coordinator.tick()
        for index in range(len(cards)):
            self.sent(self.payload("send"), f"request-{index}", f"thread-{index}")
        self.now += LEASE_SECONDS
        self.coordinator.tick()
        check = self.payload("check")
        replies = [
            self.reply("choice", "thread-0", "1"),
            self.reply("choice-with-note", "thread-1", "2: Keep the backup."),
            self.reply("free-text", "thread-2", "Can we revisit this tomorrow?"),
        ]
        expected = {
            "choice": "@asker Wait",
            "choice-with-note": "@asker Deploy\n\nKeep the backup.",
            "free-text": "@asker Can we revisit this tomorrow?",
        }
        away_state = away.updated(None, {"on": True}, time.time())
        settings = {"username": "Derek", "away": away_state}
        self.coordinator.is_away = lambda: away.current(settings["away"], time.time())["on"]
        dispatched = asyncio.Event()
        next_dispatched = asyncio.Event()
        next_question = "@Derek Next eligible decision"
        broadcasts = []

        async def capture(message):
            broadcasts.append(message.get("text"))
            if all(text in broadcasts for text in expected.values()):
                dispatched.set()
            if message.get("text") == next_question:
                next_dispatched.set()

        self.messages.on_message(chat_app._on_store_message)
        with patch.multiple(
            chat_app, _event_loop=self.loop, store=self.messages, registry=None,
            agents=Mock(**{"is_available.return_value": False}),
            router=Router(["asker"]), session_engine=None, room_settings=settings,
            _unarchive_for_activity=Mock(return_value=False), _save_settings=Mock(),
            broadcast=capture,
        ):
            self.assertTrue((await asyncio.to_thread(self.report, check, "replies", replies=replies))["ok"])
            await asyncio.wait_for(dispatched.wait(), timeout=3)
            self.assertEqual(settings["away"], away_state)
            chat_app._save_settings.assert_not_called()
            next_card = self.decision(next_question)
            self.coordinator.tick()
            sends = [task.msg_id for task in self.coordinator.store.relay_tasks() if task.kind == "send"]
            self.assertEqual(sends, [next_card["id"]])
            await asyncio.wait_for(next_dispatched.wait(), timeout=3)

        reloaded = MessageStore(self.root / "messages.jsonl")
        for card, (message_id, reply_text) in zip(cards, expected.items()):
            posted = reloaded.get_by_uid(f"decision-email-reply-{message_id}")
            self.assertTrue(posted["from_decision_mail"])
            self.assertEqual((posted["sender"], posted["sender_kind"], posted["text"], posted["reply_to"]),
                             ("Derek", "human", reply_text, card["id"]))
            self.assertNotIn("from_decision_mail", reloaded.get_by_id(card["id"]))
        self.assertEqual(reloaded.get_by_id(cards[0]["id"])["metadata"]["chosen"], "Wait")
        self.assertEqual(reloaded.get_by_id(cards[1]["id"])["metadata"]["chosen"], "Deploy")
        self.assertNotIn("resolved", reloaded.get_by_id(cards[2]["id"])["metadata"])

    def test_fence_survives_crash_and_stale_sent_search_cannot_authorize_resend(self):
        self.activate()
        card = self.decision()
        self.coordinator.tick()
        task = self.payload("send")
        claim = task["claim_id"]
        ids = {"message_id": "request", "thread_id": "thread-a"}
        self.assertFalse(self.coordinator.claim("other", task["task_id"])["ok"])
        self.assertFalse(self.coordinator.report("other", claim, "not_found", {})["ok"])
        self.assertFalse(self.report(task, "sent", **ids)["ok"])
        self.assertTrue(self.report(task, "not_found")["ok"])
        self.assertTrue(self.coordinator.start_send(self.leader, claim)["ok"])
        self.assertFalse(self.coordinator.start_send(self.leader, claim)["ok"])

        self.coordinator = self.make_coordinator()
        self.now += LEASE_SECONDS
        self.assertFalse(self.report(task, "sent", **ids)["ok"])
        self.leader = "replacement"
        self.coordinator.tick()
        successor = self.payload("send")
        self.assertEqual(successor["kind"], "reconcile")
        self.assertFalse(self.coordinator.start_send(self.leader, successor["claim_id"])["ok"])
        self.assertTrue(self.report(successor, "not_found")["ok"])
        self.now += LEASE_SECONDS
        self.coordinator.tick()
        visible = self.payload("send")
        evidence = dict(**ids, subject=task["subject"], plaintext=task["text"], label_ids=["SENT"],
                        is_first=True, sender=OWNER)
        self.assertFalse(self.report(visible, "found_sent", **{**evidence, "plaintext": "not its reference"})["ok"])
        self.assertNotIn("decision_emailed", self.messages.get_by_id(card["id"]))
        self.assertTrue(self.report(visible, "found_sent", **evidence)["ok"])
        self.assertEqual(self.coordinator.store.get(card["id"]).sent_message_ids, ("request",))
        self.assertEqual(self.events[-1]["status"], "emailed")
        self.assertEqual(self.message_updates, [{**card, "decision_emailed": True}])

    def test_accepted_send_recovers_marker_after_failed_history_write_and_restart(self):
        self.activate()
        card = self.decision()
        self.coordinator.tick()
        task = self.payload("send")
        self.assertNotIn("decision_emailed", self.messages.get_by_id(card["id"]))
        with patch.object(self.messages, "_rewrite", side_effect=OSError("History unavailable")):
            self.sent(task, "request", "thread")
            self.assertEqual(self.messages.get_by_id(card["id"]), card)
            self.assertEqual(self.message_updates, [])
            with self.assertRaises(OSError):
                self.coordinator.tick()
        self.assertIsNotNone(self.coordinator.store.get(card["id"]).emailed_at)

        self.messages = MessageStore(self.root / "messages.jsonl")
        self.assertEqual(self.messages.get_by_id(card["id"]), card)
        self.coordinator = self.make_coordinator()
        self.now += RETENTION_SECONDS
        self.coordinator.tick()
        self.assertEqual(self.coordinator.store.delivery_state(), {})
        self.coordinator.tick()
        marked = {**card, "decision_emailed": True}
        self.assertEqual(self.message_updates, [marked])
        self.assertEqual(self.messages.get_recent(), [marked])
        self.assertEqual(self.messages.get_before(card["id"] + 1), ([marked], False))
        self.assertEqual(MessageStore(self.root / "messages.jsonl").get_by_id(card["id"]), marked)

    def test_upgrade_repair_requires_exact_verified_evidence(self):
        self.activate()
        active, cleaned, resolved, legacy_resolved, stale, pending = [self.decision() for _ in range(6)]
        self.coordinator.tick()
        store = self.coordinator.store

        def sent_entry(card):
            return replace(store.get(card["id"]), emailed_at=self.now, thread_id=f"thread-{card['id']}",
                           sent_message_ids=(f"request-{card['id']}",))

        store.put(sent_entry(active))
        store.put(replace(sent_entry(stale), message_uid="different-question"))
        store.put(replace(sent_entry(pending), send_pending=True))
        store.resolve(sent_entry(resolved), self.now)
        store.resolve(sent_entry(legacy_resolved), self.now)
        cleaned_entry = sent_entry(cleaned)
        store.update_cleanup_request("request-cleaned", CleanupRequest(
            "request-cleaned", cleaned_entry.thread_id, cleaned["id"], cleaned["uid"],
            1, "job-uid", cleaned_entry.ref, cleaned_entry.token,
        ))
        store.remove(cleaned["id"], now=self.now)
        persisted = json.loads(store.path.read_text(encoding="utf-8"))
        legacy = next(item for item in persisted["resolved"] if item["msg_id"] == legacy_resolved["id"])
        legacy.pop("message_uid")
        store.path.write_text(json.dumps(persisted), encoding="utf-8")

        self.coordinator = self.make_coordinator()
        self.coordinator.tick()
        self.assertEqual({msg["id"] for msg in self.message_updates}, {active["id"], cleaned["id"], resolved["id"]})
        for card in (legacy_resolved, stale, pending):
            self.assertNotIn("decision_emailed", self.messages.get_by_id(card["id"]))
        self.now += RETENTION_SECONDS + 1
        self.coordinator.tick()
        self.assertNotIn(str(resolved["id"]), self.coordinator.store.delivery_state())
        self.assertIs(self.messages.get_by_id(resolved["id"])["decision_emailed"], True)

    def test_verified_receipt_cannot_stamp_a_deleted_card_or_reused_id(self):
        self.activate()
        card = self.decision()
        self.coordinator.tick()
        with patch.object(self.messages, "_rewrite", side_effect=OSError("History unavailable")):
            self.sent(self.payload("send"), "request", "thread")
        self.messages.delete([card["id"]])
        self.assertIsNone(self.messages.get_by_id(card["id"]))

        self.messages = MessageStore(self.root / "replacement.jsonl")
        replacement = self.decision("A different question with the same ID")
        self.assertEqual(replacement["id"], card["id"])
        self.coordinator = self.make_coordinator()
        self.coordinator.tick()
        self.assertEqual(self.messages.get_by_id(card["id"]), replacement)
        self.assertEqual(self.message_updates, [])

    def test_three_sent_misses_over_fifteen_minutes_stop_reconciliation(self):
        self.activate()
        card = self.decision()
        self.coordinator.tick()
        task = self.payload("send")
        self.assertTrue(self.report(task, "not_found")["ok"])
        self.assertTrue(self.coordinator.start_send(self.leader, task["claim_id"])["ok"])
        baseline = self.now
        for minute in (5, 10, 20):
            self.coordinator = self.make_coordinator()
            self.now = baseline + minute * 60 - 1
            expected_wakes = len(self.wakes)
            self.coordinator.tick()
            self.assertEqual(len(self.wakes), expected_wakes)
            self.now += 1
            self.coordinator.tick()
            successor = self.payload("send")
            self.assertEqual(successor["kind"], "reconcile")
            self.assertTrue(self.report(successor, "not_found")["ok"])
        self.assertEqual(self.coordinator.store.relay_tasks(), ())
        self.assertEqual(self.coordinator.store.delivery_state()[str(card["id"])]["status"], "send_uncertain")
        self.assertEqual(self.events[-1]["status"], "send_uncertain")
        self.assertNotIn("decision_emailed", self.messages.get_by_id(card["id"]))
        expected_wakes = len(self.wakes)
        self.now += 60 * 60
        self.coordinator = self.make_coordinator()
        self.coordinator.tick()
        self.assertEqual(len(self.wakes), expected_wakes)

    def test_subject_survives_attachment_hold_edits_and_restart(self):
        self.activate()
        _, attachment = self.png()
        card = self.decision("@Derek\n## [Review](https://example.test/preview)\x00plan_v2_final\u202e now",
                             attachments=[attachment])
        job = self.jobs.create("Original title", "", "ops", "Derek", source_msg_id=card["id"])
        self.coordinator.tick()
        frozen = self.coordinator.store.get(card["id"]).expected_subject
        self.assertEqual(frozen, f"#ops job {job['id']} - Review plan_v2_final now")
        pending, = self.coordinator.store.relay_tasks()
        self.assertIsNone(pending.owner)

        self.messages.update_message(card["id"], {"text": "@Derek Updated decision"})
        self.jobs.update_title(job["id"], "Updated title")
        self.coordinator = self.make_coordinator()
        self.attachment_leader = self.leader
        self.coordinator.tick()
        request = self.payload("send")
        self.assertEqual(request["subject"], frozen)
        self.assertIn("Updated title", request["text"])
        self.assertIn("Updated decision", request["text"])
        self.assertEqual(len(request["attachments"]), 1)

    def test_same_subject_cannot_replace_other_requests_provider_evidence(self):
        self.activate()
        first = self.decision()
        self.coordinator.tick()
        request = self.payload("send")
        self.sent(request, "first-request", "first-thread")
        second = self.decision()
        self.coordinator.tick()
        next_request = self.payload("send")
        self.assertEqual(request["subject"], "#ops - Choose a deployment option")
        self.assertEqual(next_request["subject"], request["subject"])
        self.assertNotEqual(next_request["sent_marker"], request["sent_marker"])
        self.assertTrue(self.report(next_request, "not_found")["ok"])
        self.assertTrue(self.coordinator.start_send(self.leader, next_request["claim_id"])["ok"])
        self.coordinator = self.make_coordinator()
        self.now += LEASE_SECONDS
        self.coordinator.tick()
        reconcile = self.payload("send")
        evidence = dict(message_id="second-request", thread_id="second-thread", sender=OWNER,
                        subject=request["subject"], plaintext=request["text"], label_ids=["SENT"],
                        is_first=True)
        self.assertFalse(self.report(reconcile, "found_sent", **evidence)["ok"])
        evidence["plaintext"] = next_request["text"]
        self.assertFalse(self.report(reconcile, "found_sent", **{**evidence, "sender": "other@example.test"})["ok"])
        self.assertFalse(self.report(reconcile, "found_sent", **{**evidence, "message_id": "first-request"})["ok"])
        self.assertTrue(self.report(reconcile, "found_sent", **evidence)["ok"])
        for card, message_id, thread_id in ((first, "first-request", "first-thread"),
                                            (second, "second-request", "second-thread")):
            entry = self.coordinator.store.get(card["id"])
            self.assertEqual(entry.sent_message_ids, (message_id,))
            self.assertEqual(entry.thread_id, thread_id)

    def test_conflicting_sent_subject_stops_without_resend(self):
        self.activate()
        card = self.decision()
        self.coordinator.tick()
        request = self.payload("send")
        self.assertFalse(self.report(
            request, "found_sent", message_id="request", thread_id="thread", subject="Conflicting decision",
            plaintext=request["text"], label_ids=["SENT"], is_first=True, sender=OWNER,
        )["ok"])
        self.assertFalse(self.coordinator.start_send(self.leader, request["claim_id"])["ok"])
        self.coordinator = self.make_coordinator()
        self.now += LEASE_SECONDS
        self.coordinator.tick()
        self.assertEqual(self.coordinator.store.relay_tasks(), ())
        self.assertEqual(self.coordinator.store.get(card["id"]).outcome, "send_uncertain")

    async def test_legacy_fenced_request_recovers_and_keeps_native_confirmation_in_thread(self):
        self.activate()
        card = self.decision()
        self.coordinator.tick()
        request = self.payload("send")
        self.assertTrue(self.report(request, "not_found")["ok"])
        self.assertTrue(self.coordinator.start_send(self.leader, request["claim_id"])["ok"])
        entry = self.coordinator.store.get(card["id"])
        subject = f"[Decision Needed | {entry.ref}] @Derek Choose a deployment option"
        self.coordinator.store.put(replace(entry, expected_subject=None))
        self.coordinator = self.make_coordinator()
        self.now += LEASE_SECONDS
        self.coordinator.tick()
        reconcile = self.payload("send")
        self.assertTrue(self.report(
            reconcile, "found_sent", message_id="legacy-request", thread_id="legacy-thread",
            subject=subject, plaintext=request["text"], label_ids=["SENT"], is_first=True, sender=OWNER,
        )["ok"])
        self.assertEqual(self.coordinator.store.get(card["id"]).expected_subject, subject)

        self.now += LEASE_SECONDS
        self.coordinator.tick()
        reply = self.reply("legacy-reply", "legacy-thread", "1", subject=f"Re: {subject}")
        check = self.payload("check")
        wrong = {**reply, "message_id": "invalid-reply", "subject": "Re: Other decision", "plaintext": "2"}
        self.assertTrue((await asyncio.to_thread(self.report, check, "replies", replies=[wrong, reply]))["ok"])
        self.coordinator.tick()
        confirmation = self.payload("confirm")
        self.assertEqual(confirmation["reply_message_id"], "legacy-reply")
        self.assertEqual(confirmation["thread_id"], "legacy-thread")
        self.assertEqual(confirmation["subject"], f"Re: {subject}")

    def reconcile_html_only_send(self, task, kind, message_id, thread_id, *markers):
        original_leader = self.leader
        self.assertTrue(self.report(task, "not_found")["ok"])
        self.assertTrue(self.coordinator.start_send(self.leader, task["claim_id"])["ok"])
        self.assertFalse(self.report(task, "sent", message_id="", thread_id=thread_id)["ok"])
        self.now += LEASE_SECONDS
        self.leader = "multipart-leader"
        self.coordinator = self.make_coordinator()
        self.coordinator.tick()
        self.assertFalse(self.coordinator.claim(original_leader, task["task_id"])["ok"])
        self.assertFalse(self.coordinator.report(original_leader, task["claim_id"], "sent", {
            "message_id": message_id, "thread_id": thread_id,
        })["ok"])
        successor = self.payload(kind)
        self.assertEqual(successor["kind"], "reconcile")
        self.assertFalse(self.coordinator.start_send(self.leader, successor["claim_id"])["ok"])

        bare = task["html"]
        wrapped = f'<div class="gmail_default">{bare}</div>'
        for html in (bare, wrapped):
            plaintext = extracted_sent_text(html, message_id, thread_id, task["subject"])
            for marker in markers:
                self.assertIn(marker, plaintext.splitlines())

        evidence = dict(message_id=message_id, thread_id=thread_id, subject=task["subject"],
                        label_ids=["SENT"], plaintext=plaintext, is_first=kind == "send", sender=OWNER)
        marker = task["sent_marker"]
        quarantined_html = (
            f'<head><style>{marker}</style></head><blockquote>{marker}</blockquote>'
            f'<div class="gmail_quote">{marker}</div><script>{marker}</script>'
            + "".join(f"<div>{other}</div>" for other in markers[1:])
        )
        for invalid in (
            {"plaintext": plaintext.replace(marker, f"> {marker}")},
            {"plaintext": plaintext.replace(marker, f"{marker} ")},
            {"plaintext": plaintext.replace(marker, f"{marker}-different")},
            {"plaintext": extracted_sent_text(quarantined_html, message_id, thread_id, task["subject"])},
            {"label_ids": ["TRASH"]},
            {"message_id": "not an identifier"},
        ):
            self.assertFalse(self.report(successor, "found_sent", **{**evidence, **invalid})["ok"], invalid)
        if kind == "confirm":
            for invalid in (
                {"thread_id": "wrong-thread"},
                {"plaintext": plaintext.replace(markers[-1], f"> {markers[-1]}")},
            ):
                self.assertFalse(self.report(successor, "found_sent", **{**evidence, **invalid})["ok"])
        self.assertTrue(self.report(successor, "found_sent", **evidence)["ok"])
        self.assertTrue(self.coordinator.store.seen_mail(message_id))

    def test_html_only_request_recovers_after_lost_report(self):
        self.leader = "html-only-leader"
        self.activate()
        card = self.decision()
        self.coordinator.tick()
        request = self.payload("send")
        self.reconcile_html_only_send(request, "send", "html-request", "thread-html", request["sent_marker"])
        self.assertEqual(self.coordinator.store.get(card["id"]).sent_message_ids, ("html-request",))

    async def test_html_only_confirmation_recovers_after_lost_report(self):
        self.activate()
        card = self.decision()
        self.coordinator.tick()
        self.sent(self.payload("send"), "request", "thread-html")
        self.now += LEASE_SECONDS
        self.coordinator.tick()
        reply = self.reply("html-parent", "thread-html", "1")
        checked = await asyncio.to_thread(self.report, self.payload("check"), "replies", replies=[reply])
        self.assertTrue(checked["ok"])
        self.assertEqual(self.messages.get_by_id(card["id"])["metadata"]["chosen"], "Wait")

        self.leader = "html-only-leader"
        self.coordinator.tick()
        confirmation = self.payload("confirm")
        self.assertEqual(confirmation["reply_message_id"], "html-parent")
        self.reconcile_html_only_send(
            confirmation, "confirm", "html-confirm", "thread-html",
            confirmation["sent_marker"], f"aiChat-Confirm: D{card['id']}",
        )
        self.assertIn("Decision: @Derek Choose a deployment option", confirmation["text"])
        self.assertNotIn("#ops job ", confirmation["text"] + confirmation["html"])

    async def test_linked_confirmation_uses_original_source_after_restart(self):
        self.activate()
        question = "@Derek Deploy now?\nKeep this line in the confirmation."
        card = self.decision(question)
        job = self.jobs.create('Release <script>"Friday"</script>\r\nnext', "", "ops", "Derek",
                               source_msg_id=card["id"])
        self.coordinator.tick()
        request = self.payload("send")
        header = f'Launch <room> Friday · #ops job {job["id"]} - Release <script>"Friday"</script> next'
        self.assertIn(header, request["text"])
        self.assertIn(f"Decision: {question}", request["text"])
        self.sent(request, "linked-request", "linked-thread")
        self.now += LEASE_SECONDS
        self.coordinator.tick()
        reply = self.reply("linked-reply", "linked-thread", "1")
        report = await asyncio.to_thread(self.report, self.payload("check"), "replies", replies=[reply])
        self.assertTrue(report["ok"])

        self.coordinator = self.make_coordinator()
        self.assertIsNone(self.coordinator.store.get(card["id"]))
        self.assertEqual(self.coordinator.store.entries(), ())
        self.assertNotIn("Keep this line", self.coordinator.store.path.read_text(encoding="utf-8"))
        self.coordinator.tick()
        confirm = self.payload("confirm")
        self.assertEqual(confirm["subject"], f'Re: {request["subject"]}')
        self.assertIn(header, confirm["text"])
        self.assertIn(f"Decision: {question}", confirm["text"])
        self.assertIn('Release &lt;script&gt;&quot;Friday&quot;&lt;/script&gt; next', confirm["html"])
        self.assertNotIn("<script>", confirm["html"])

        replacement = {**job, "uid": "new-job", "title": "Wrong Job"}
        with patch.object(self.jobs, "get", return_value=replacement):
            stale = self.payload("confirm")
        self.assertNotIn("#ops job ", stale["text"] + stale["html"])
        self.assertNotIn("Wrong Job", stale["text"] + stale["html"])
        self.assertIn(f"Decision: {question}", stale["text"])
        with patch.object(self.messages, "get_by_id", return_value={**card, "uid": "different-card"}):
            stale = self.payload("confirm")
        self.assertNotIn(question, stale["text"])
        self.assertNotIn("#ops job ", stale["text"] + stale["html"])
        self.sent(confirm, "linked-confirm", "linked-thread")
        self.assertIsNone(self.coordinator.store.confirmation_source(card["id"]))

    def test_batched_five_then_fifteen_minute_checks(self):
        self.activate()
        self.decision()
        self.decision("@Derek Another question")
        self.coordinator.tick()
        for i in range(2):
            self.sent(self.payload("send"), f"request-{i}", f"thread-{i}")
        baseline = self.now
        for minutes in (*range(5, 61, 5), 75):
            self.now = baseline + minutes * 60 - 1
            self.coordinator.tick()
            self.assertFalse(self.coordinator.store.relay_tasks())
            self.now += 1
            self.coordinator.tick()
            batch = self.payload("check")
            self.assertEqual({target["thread_id"] for target in batch["targets"]}, {"thread-0", "thread-1"})
            self.assertTrue(self.report(batch, "replies", replies=[])["ok"])
        self.coordinator = self.make_coordinator()
        self.now += 60
        self.coordinator.tick()
        self.assertFalse(self.coordinator.store.relay_tasks())

    def test_fixed_minute_interval_before_and_after_an_hour_with_persisted_check_time(self):
        self.coordinator = self.make_coordinator(reply_check_seconds=60)
        self.activate()
        self.decision()
        self.decision("@Derek Another question")
        self.coordinator.tick()
        self.sent(self.payload("send"), "request-1", "thread-1")
        self.sent(self.payload("send"), "request-2", "thread-2")
        sent_at = self.now

        self.now = sent_at + 59
        self.coordinator.tick()
        self.assertEqual(self.coordinator.store.relay_tasks(), ())
        self.now += 1
        self.coordinator.tick()
        first_check = self.payload("check")
        self.assertEqual({target["thread_id"] for target in first_check["targets"]}, {"thread-1", "thread-2"})
        self.assertTrue(self.report(first_check, "replies", replies=[])["ok"])

        self.now = sent_at + 3601
        self.coordinator.tick()
        self.assertTrue(self.report(self.payload("check"), "replies", replies=[])["ok"])
        self.coordinator = self.make_coordinator(reply_check_seconds=60)
        self.now += 59
        self.coordinator.tick()
        self.assertEqual(self.coordinator.store.relay_tasks(), ())
        self.now += 1
        self.coordinator.tick()
        self.assertEqual(len(self.payload("check")["targets"]), 2)

    def test_on_demand_check_coalesces_queued_and_leased_tasks_and_limits_new_requests(self):
        self.coordinator = self.make_coordinator(reply_check_seconds=3600)
        self.activate()
        self.assertEqual(self.coordinator.check_replies_now(lambda: True),
                         {"ok": True, "status": "nothing_to_check"})
        self.decision()
        self.coordinator.tick()
        self.sent(self.payload("send"), "request", "thread")
        first_at = self.now
        with patch.object(self.coordinator, "wake_leader", wraps=self.coordinator.wake_leader) as wake:
            first = self.coordinator.check_replies_now(lambda: True)
            self.assertEqual(first, {"ok": True, "task_id": first["task_id"], "eligible_count": 1})
            self.assertEqual(self.coordinator.check_replies_now(lambda: True), first)
            self.assertEqual([task.task_id for task in self.coordinator.store.relay_tasks()], [first["task_id"]])
            wake.assert_not_called()
            self.coordinator.tick()
            wake.assert_called_once_with(self.leader, first["task_id"])
        claim = self.payload("check")
        self.assertEqual(claim["task_id"], first["task_id"])
        self.assertEqual(self.coordinator.check_replies_now(lambda: True), first)
        self.assertTrue(self.report(claim, "replies", replies=[])["ok"])

        self.now = first_at + 299
        limited = self.coordinator.check_replies_now(lambda: True)
        self.assertEqual(limited, {"ok": False, "error": "Reply check rate limit reached.",
                                   "next_allowed_at": first_at + 300})
        self.assertEqual(self.coordinator.store.relay_tasks(), ())
        self.now = first_at + 300
        self.assertNotEqual(self.coordinator.check_replies_now(lambda: True)["task_id"], first["task_id"])

    def test_on_demand_replaces_an_unclaimed_check_whose_targets_aged_out(self):
        self.coordinator = self.make_coordinator(reply_check_seconds=3600, reply_check_max_age_seconds=3605)
        self.activate()
        first = self.decision()
        self.coordinator.tick()
        self.sent(self.payload("send"), "request-a", "thread-a")

        self.now += 3600
        self.decision()
        self.coordinator.tick()
        old = next(task for task in self.coordinator.store.relay_tasks() if task.kind == "check")
        self.assertEqual(old.target_ids, (first["id"],))
        self.assertIsNone(old.claim_id)
        self.sent(self.payload("send"), "request-b", "thread-b")

        self.now += 6
        result = self.coordinator.check_replies_now(lambda: True)
        self.assertEqual(result["eligible_count"], 1)
        self.assertNotEqual(result["task_id"], old.task_id)
        self.assertEqual([task.task_id for task in self.coordinator.store.relay_tasks()], [result["task_id"]])
        self.coordinator.tick()
        self.assertFalse(self.coordinator.claim(self.leader, old.task_id)["ok"])
        claim = self.payload("check")
        self.assertEqual(claim["task_id"], result["task_id"])
        self.assertEqual([target["thread_id"] for target in claim["targets"]], ["thread-b"])
        self.assertTrue(self.report(claim, "replies", replies=[])["ok"])
        self.assertIsNone(self.coordinator.store.relay_checked_at)
        self.assertFalse(self.coordinator.check_replies_now(lambda: True)["ok"])

    def test_on_demand_preserves_an_issued_lease_when_its_targets_age_out(self):
        self.coordinator = self.make_coordinator(reply_check_seconds=3600, reply_check_max_age_seconds=3605)
        self.activate()
        self.decision()
        self.coordinator.tick()
        self.sent(self.payload("send"), "request-a", "thread-a")

        self.now += 3600
        self.decision()
        self.coordinator.tick()
        claim = self.payload("check")
        self.sent(self.payload("send"), "request-b", "thread-b")
        self.now += 6

        before = self.coordinator.store.relay_tasks()
        result = self.coordinator.check_replies_now(lambda: True)
        self.assertEqual(result, {"ok": True, "task_id": claim["task_id"], "eligible_count": 0})
        self.assertEqual(self.coordinator.store.relay_tasks(), before)
        self.assertTrue(self.report(claim, "replies", replies=[])["ok"])
        self.assertEqual(self.coordinator.store.relay_checked_at, self.now)
        self.assertEqual(self.coordinator.check_replies_now(lambda: True)["eligible_count"], 1)

    def test_on_demand_report_after_restart_does_not_shift_hourly_check(self):
        self.coordinator = self.make_coordinator(reply_check_seconds=3600)
        self.activate()
        self.decision()
        self.coordinator.tick()
        self.sent(self.payload("send"), "request", "thread")
        sent_at = self.now

        self.now = sent_at + 3600
        self.coordinator.tick()
        hourly = self.payload("check")
        self.assertTrue(self.report(hourly, "replies", replies=[])["ok"])
        checked_at = self.coordinator.store.relay_checked_at

        self.now = checked_at + 1200
        manual = self.coordinator.check_replies_now(lambda: True)
        self.coordinator = self.make_coordinator(reply_check_seconds=3600)
        self.coordinator.tick()
        claim = self.payload("check")
        self.assertEqual(claim["task_id"], manual["task_id"])
        self.assertTrue(self.report(claim, "replies", replies=[])["ok"])
        self.assertEqual(self.coordinator.store.relay_checked_at, checked_at)

        self.now = checked_at + 3599
        self.coordinator.tick()
        self.assertEqual(self.coordinator.store.relay_tasks(), ())
        self.now += 1
        self.coordinator.tick()
        follow_up = self.payload("check")
        self.assertEqual(self.coordinator.check_replies_now(lambda: True)["task_id"], follow_up["task_id"])

    async def test_on_demand_mcp_check_uses_normal_reply_matching_and_resolution(self):
        registry = RuntimeRegistry(data_dir=str(self.root))
        registry.seed({"codex": {}})
        magnus = registry.register("codex", requested_name="magnus")
        self.leader = magnus["identity_id"]
        registry.update_registration_grants("magnus", self.leader, mail_relay=True)
        relay = LeaderRelay(
            registry, None, ["magnus"], get_role=lambda name: "leader", is_online=lambda name: True,
        )
        ctx = SimpleNamespace(request_context=SimpleNamespace(request=SimpleNamespace(
            headers={"authorization": f"Bearer {magnus['token']}"},
        )))
        self.coordinator = self.make_coordinator(reply_check_seconds=3600)
        self.activate()
        card = self.decision()
        self.coordinator.tick()
        self.sent(self.payload("send"), "request", "thread")
        with patch.multiple(mcp_bridge, registry=registry, _decision_mail_relay=(self.coordinator, relay)):
            queued = json.loads(await mcp_bridge.decision_mail_check_replies_now(ctx=ctx))
            self.assertEqual(queued, {"ok": True, "task_id": queued["task_id"], "eligible_count": 1})
            self.assertEqual(json.loads(await mcp_bridge.decision_mail_check_replies_now(ctx=ctx)), queued)
            self.assertEqual(len(self.coordinator.store.relay_tasks()), 1)
            self.coordinator.tick()
            claim = json.loads(await mcp_bridge.decision_mail_claim(queued["task_id"], ctx=ctx))
            self.assertTrue(claim["ok"])
            self.assertEqual(claim["kind"], "check")
            replies = [
                self.reply("wrong-sender", "thread", "2", sender="other@example.test"),
                self.reply("accepted", "thread", "1"),
            ]
            result = await mcp_bridge.decision_mail_report(claim["claim_id"], "replies", {"replies": replies}, ctx=ctx)
        self.assertTrue(json.loads(result)["ok"])
        self.assertTrue(self.messages.get_by_id(card["id"])["metadata"]["resolved"])
        self.assertIsNone(self.coordinator.store.relay_checked_at)

    def test_fixed_interval_skips_checks_without_pending_mail(self):
        self.coordinator = self.make_coordinator(reply_check_seconds=60)
        self.activate()
        self.now += 3601
        self.coordinator.tick()
        self.assertEqual(self.wakes, [])
        self.assertEqual(self.coordinator.store.relay_tasks(), ())

    def test_fixed_interval_does_not_duplicate_an_in_flight_check(self):
        self.coordinator = self.make_coordinator(reply_check_seconds=60)
        self.activate()
        self.decision()
        self.coordinator.tick()
        self.sent(self.payload("send"), "request", "thread")
        self.now += 60
        self.coordinator.tick()
        active = self.payload("check")
        wakes = list(self.wakes)
        self.now += 120
        self.coordinator.tick()
        self.assertEqual(self.wakes, wakes)
        self.assertEqual([task.task_id for task in self.coordinator.store.relay_tasks()], [active["task_id"]])
        self.assertTrue(self.report(active, "replies", replies=[])["ok"])

    def test_reply_check_cutoff_uses_original_send_time_of_persisted_request(self):
        self.activate()
        card = self.decision()
        self.now += 900
        self.coordinator.tick()
        self.sent(self.payload("send"), "request", "thread")
        sent_at = self.now
        self.coordinator = self.make_coordinator(
            reply_check_seconds=3600, reply_check_max_age_seconds=43200,
        )
        entry = self.coordinator.store.get(card["id"])
        self.assertEqual(entry.emailed_at, sent_at)

        self.now = sent_at + 43199
        self.coordinator.tick()
        check = self.payload("check")
        self.assertEqual([target["thread_id"] for target in check["targets"]], ["thread"])

        self.now += 1
        self.assertFalse(self.coordinator.claim(self.leader, check["task_id"])["ok"])
        wakes = list(self.wakes)
        self.coordinator.tick()
        self.assertEqual(self.wakes, wakes)
        self.assertEqual([task.task_id for task in self.coordinator.store.relay_tasks()], [check["task_id"]])
        self.now = check["expires_at"]
        self.coordinator.tick()
        self.assertEqual(self.coordinator.store.relay_tasks(), ())
        self.assertEqual(self.coordinator.store.get(card["id"]), entry)
        self.assertTrue(self.coordinator.scope_is_current(entry))

        self.coordinator = self.make_coordinator(reply_check_seconds=3600)
        self.coordinator.tick()
        self.assertTrue(self.payload("check")["ok"])

    def test_cutoff_filters_queued_staggered_batch_at_claim_and_next_schedule(self):
        self.coordinator = self.make_coordinator(
            reply_check_seconds=3600, reply_check_max_age_seconds=43200,
        )
        self.activate()
        self.decision()
        self.coordinator.tick()
        self.sent(self.payload("send"), "older-request", "older-thread")
        sent_at = self.now
        self.now += 7200
        self.decision()
        self.coordinator.tick()
        self.sent(self.payload("send"), "newer-request", "newer-thread")
        self.assertTrue(self.report(self.payload("check"), "replies", replies=[])["ok"])

        self.now = sent_at + 43199
        self.coordinator.tick()
        task, = self.coordinator.store.relay_tasks()
        self.assertEqual(len(task.target_ids), 2)
        self.assertIsNone(task.claim_id)
        self.now += 1
        check = self.payload("check")
        self.assertEqual([target["thread_id"] for target in check["targets"]], ["newer-thread"])
        excluded = self.reply("expired-reply", "older-thread", "1")
        with patch.object(self.coordinator, "apply_reply") as apply_reply:
            self.assertTrue(self.report(check, "replies", replies=[excluded])["ok"])
            apply_reply.assert_not_called()

        self.now = sent_at + 46800
        self.coordinator.tick()
        next_check = self.payload("check")
        self.assertEqual([target["thread_id"] for target in next_check["targets"]], ["newer-thread"])
        self.assertTrue(self.report(next_check, "replies", replies=[])["ok"])

        self.now = sent_at + 50400
        self.coordinator.tick()
        self.assertEqual(self.coordinator.store.relay_tasks(), ())

    async def test_claimed_reply_crosses_cutoff_and_still_records_cleanup(self):
        self.coordinator = self.make_coordinator(
            reply_check_seconds=3600, reply_check_max_age_seconds=43200,
        )
        self.activate()
        card = self.decision()
        job = self.jobs.create("Linked job", "", "ops", "Derek", source_msg_id=card["id"])
        self.coordinator.tick()
        self.sent(self.payload("send"), "request", "thread")
        sent_at = self.now
        self.now = sent_at + 43190
        self.coordinator.tick()
        check = self.payload("check")
        self.assertEqual([target["thread_id"] for target in check["targets"]], ["thread"])
        wakes = list(self.wakes)

        self.coordinator = self.make_coordinator(
            reply_check_seconds=3600, reply_check_max_age_seconds=43200,
        )
        self.now = sent_at + 43220
        self.coordinator.tick()
        self.assertEqual(self.wakes, wakes)
        self.assertFalse(self.coordinator.claim(self.leader, check["task_id"])["ok"])
        reply = self.reply("after-cutoff", "thread", "1")
        result = await asyncio.to_thread(self.report, check, "replies", replies=[reply])
        self.assertTrue(result["ok"])
        self.assertEqual(self.messages.get_by_id(card["id"])["metadata"]["chosen"], "Wait")
        cleanup = self.coordinator.store.get_cleanup_request("request")
        self.assertEqual(cleanup.job_id, job["id"])
        self.assertEqual(cleanup.resolved_at, self.now)
        self.coordinator.tick()
        confirm = self.payload("confirm")
        self.sent(confirm, "confirmation", "thread")
        self.assertEqual(self.coordinator.store.get_cleanup_request("request").archive_at, self.now)

    def test_expired_unclaimed_queued_check_does_not_wake_a_leader(self):
        self.coordinator = self.make_coordinator(
            reply_check_seconds=3600, reply_check_max_age_seconds=43200,
        )
        self.activate()
        self.decision()
        self.coordinator.tick()
        self.sent(self.payload("send"), "request", "thread")
        sent_at = self.now
        self.now = sent_at + 43000
        self.leader = None
        self.coordinator.tick()
        task, = self.coordinator.store.relay_tasks()
        self.assertIsNone(task.claim_id)
        wakes = list(self.wakes)

        self.leader = "first-leader"
        self.now = sent_at + 43200
        self.coordinator.tick()
        self.assertEqual(self.coordinator.store.relay_tasks(), ())
        self.assertEqual(self.wakes, wakes)

    def test_check_retry_does_not_wake_a_leader_after_cutoff(self):
        self.coordinator = self.make_coordinator(
            reply_check_seconds=3600, reply_check_max_age_seconds=43200,
        )
        self.activate()
        self.decision()
        self.coordinator.tick()
        self.sent(self.payload("send"), "request", "thread")
        self.now += 43199
        self.coordinator.tick()
        check = self.payload("check")
        self.assertTrue(check["ok"])
        wakes = list(self.wakes)
        self.now += LEASE_SECONDS
        self.coordinator.tick()
        self.assertEqual(self.coordinator.store.relay_tasks(), ())
        self.assertEqual(self.wakes, wakes)
        self.assertFalse(self.report(check, "replies", replies=[])["ok"])

    def test_cutoff_is_rechecked_after_selecting_the_leader(self):
        self.coordinator = self.make_coordinator(
            reply_check_seconds=3600, reply_check_max_age_seconds=43200,
        )
        self.activate()
        self.decision()
        self.coordinator.tick()
        self.sent(self.payload("send"), "request", "thread")
        self.now += 43199
        wakes = list(self.wakes)

        def select_leader():
            self.now += 1
            return self.leader

        self.coordinator.select_leader = select_leader
        self.coordinator.tick()
        self.assertEqual(self.coordinator.store.relay_tasks(), ())
        self.assertEqual(self.wakes, wakes)

    async def test_native_and_clickable_replies_dedup_and_wake_only_the_asker(self):
        self.activate()
        first = self.decision()
        second = self.decision("@Derek Next deployment")
        self.coordinator.tick()
        first_task = self.payload("send")
        self.sent(first_task, "request-a", "thread-a")
        self.sent(self.payload("send"), "request-b", "thread-b")
        token = self.coordinator.store.get(second["id"]).token
        self.now += LEASE_SECONDS
        self.coordinator.tick()
        check = self.payload("check")
        clicked = self.reply("clicked", "detached", f"2: Use the backup. @someone\n\nRef: {token}")
        records = [
            self.reply("request-a", "thread-a", "2"),
            self.reply("unrecorded-self", "thread-a", first_task["text"], subject=first_task["subject"]),
            self.reply("lost-confirm-id", "thread-a", f"Applied\n\naiChat-Confirm: D{first['id']}"),
            self.reply("wrong-sender", "thread-a", "2", sender="other@example.test"),
            self.reply("native", "thread-a", "1\n> quoted choice 2"),
            clicked, clicked,
        ]
        identity = dict(name="asker", identity_id="asker-id", state="active")
        registry, agents = Mock(), Mock()
        registry.get_active_instance_by_identity.return_value = identity
        registry.get_instance.return_value = identity
        registry.resolve_to_instances.side_effect = lambda target: [target]
        agents.is_available.return_value = True
        woke = asyncio.Event()
        agents.trigger = AsyncMock(side_effect=lambda *args, **kwargs: woke.set())
        self.browser.get_registry = lambda: registry
        self.messages.on_message(chat_app._on_store_message)
        with patch.multiple(
            chat_app, _event_loop=self.loop, store=self.messages, registry=registry,
            agents=agents, router=Router(["asker", "someone"]), session_engine=None,
            _unarchive_for_activity=Mock(return_value=False),
        ), patch.object(mcp_bridge.presence, "is_online", return_value=True):
            result = await asyncio.to_thread(self.report, check, "replies", replies=records)
            await asyncio.wait_for(woke.wait(), timeout=3)
        self.assertTrue(result["ok"])
        self.assertEqual(agents.trigger.await_count, 2)
        self.assertEqual({call.args[0] for call in agents.trigger.await_args_list}, {"asker"})
        self.assertEqual(self.messages.get_by_uid("decision-email-reply-clicked")["text"],
                         "@asker Deploy\n\nUse the backup. @someone")
        self.assertEqual(self.messages.get_by_id(first["id"])["metadata"]["chosen"], "Wait")
        self.assertEqual(self.messages.get_by_id(second["id"])["metadata"]["chosen"], "Deploy")
        self.assertTrue(self.coordinator.store.seen_mail("clicked"))
        self.assertNotIn("Use the backup", self.coordinator.store.path.read_text(encoding="utf-8"))

        self.coordinator.tick()
        confirmations = [self.coordinator.claim(self.leader, task.task_id)
                         for task in self.coordinator.store.relay_tasks() if task.kind == "confirm"]
        detached = next(task for task in confirmations if task["reply_message_id"] == "clicked")
        self.assertEqual((detached["thread_id"], detached["label_thread_id"]), ("detached", "thread-b"))
        self.assertIn(detached["sent_marker"], detached["text"].splitlines())
        self.assertEqual(detached["text"].splitlines()[-1], f"aiChat-Confirm: D{second['id']}")
        self.sent(detached, "confirmation-id", "detached")
        self.coordinator = self.make_coordinator()
        self.assertTrue(self.coordinator.store.seen_mail("confirmation-id"))

    async def test_exact_reference_without_sent_label_cannot_resolve_or_post(self):
        self.activate()
        card = self.decision()
        self.coordinator.tick()
        self.sent(self.payload("send"), "request", "thread")
        token = self.coordinator.store.get(card["id"]).token
        self.now += LEASE_SECONDS
        self.coordinator.tick()
        records = [
            {**self.reply("choice", "detached", f"2\n\nRef: {token}"), "label_ids": ["INBOX"]},
            {**self.reply("comment", "detached", f"A note\n\nRef: {token}"), "label_ids": ["INBOX"]},
        ]
        result = await asyncio.to_thread(self.report, self.payload("check"), "replies", replies=records)
        self.assertTrue(result["ok"])
        self.assertNotIn("resolved", self.messages.get_by_id(card["id"])["metadata"])
        self.assertIsNone(self.messages.get_by_uid("decision-email-reply-choice"))
        self.assertIsNone(self.messages.get_by_uid("decision-email-reply-comment"))

    async def test_successive_checks_advance_past_twenty_records(self):
        self.activate()
        card = self.decision()
        self.coordinator.tick()
        self.sent(self.payload("send"), "request", "thread")
        records = [self.reply(str(i), "thread", f"A note numbered {i}") for i in range(25)]
        for expected_count in (20, 5):
            self.now += LEASE_SECONDS
            self.coordinator = self.make_coordinator()
            self.coordinator.tick()
            batch = self.payload("check")
            self.assertEqual(batch["expected_sender"], OWNER)
            known = batch["targets"][0]["known_message_ids"]
            self.assertIn("request", known)
            remaining = [record for record in records if record["message_id"] not in known][:20]
            self.assertEqual(len(remaining), expected_count)
            result = await asyncio.to_thread(self.report, batch, "replies", replies=remaining)
            self.assertTrue(result["ok"])
        entry = self.coordinator.store.get(card["id"])
        self.assertCountEqual(entry.processed_inbound_ids, [record["message_id"] for record in records])

    async def test_browser_click_wins_race_without_duplicate_answer(self):
        self.activate()
        decision = self.decision()
        self.coordinator.tick()
        self.sent(self.payload("send"), "request", "thread")
        self.now += LEASE_SECONDS
        self.coordinator.tick()
        check = self.payload("check")
        entered, browser_finished = threading.Event(), threading.Event()
        handler = self.coordinator.apply_reply.__self__
        resolve = handler.resolve_choice

        def delayed_resolve(msg_id, choice, **kwargs):
            entered.set()
            if not browser_finished.wait(5):
                raise RuntimeError("Browser fixture did not finish")
            return resolve(msg_id, choice, **kwargs)

        handler.resolve_choice = delayed_resolve
        report = asyncio.create_task(asyncio.to_thread(
            self.report, check, "replies", replies=[self.reply("inbound", "thread", "2")],
        ))
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 5))
            self.assertTrue((await self.browser.resolve_decision_choice(decision["id"], "Wait"))["ok"])
        finally:
            browser_finished.set()
        self.assertTrue((await report)["ok"])
        self.assertIsNone(self.messages.get_by_uid("decision-email-reply-inbound"))
        self.assertEqual(self.messages.get_by_id(decision["id"])["metadata"]["chosen"], "Wait")
        self.coordinator.tick()
        self.assertIn("Already resolved", self.payload("confirm")["text"])
