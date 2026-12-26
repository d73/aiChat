import asyncio
import tempfile
import threading
import unittest
from dataclasses import replace
from importlib.util import find_spec
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from fastapi.responses import JSONResponse

from aichat.jobs.jobs import JobStore
from aichat.mail.gmail import DECISION_PENDING, DECISION_RESOLVED
from aichat.mail.replies import (
    Choice, ChoiceWithNote, FreeText, ReplyHandler, bind_decision_resolver, matches_reply, parse_reply,
)
from aichat.server import app as chat_app, mcp_bridge
from aichat.server.router import Router
from aichat.server.store import MessageStore
from aichat.server.web_routes.jobs import JobWriteHandlers


HAS_COORDINATOR = find_spec("aichat.mail.coordinator") is not None
CHOICES = ["Keep", "Change"]
OWNER = "owner@example.test"
NOW = 10_000


class ReplyParserTests(unittest.TestCase):
    def test_numeric_and_exact_choice_allow_every_delimiter_and_new_line_note(self):
        for delimiter in ".):-–—":
            for prefix in ("2", "  cHaNgE  "):
                with self.subTest(delimiter=delimiter, prefix=prefix):
                    self.assertEqual(
                        parse_reply(f"{prefix}{delimiter} set port 9000\nKeep the service up.", CHOICES),
                        ChoiceWithNote("Change", "set port 9000\nKeep the service up."),
                    )
        self.assertEqual(parse_reply("  CHANGE  ", CHOICES), Choice("Change"))
        self.assertEqual(parse_reply("\n2\n\nKeep the service up.", CHOICES),
                         ChoiceWithNote("Change", "Keep the service up."))

    def test_free_text_and_ambiguous_number(self):
        self.assertEqual(parse_reply("2 weeks is too long", CHOICES), FreeText("2 weeks is too long"))
        self.assertEqual(parse_reply("2", ["2", "Keep"]), FreeText("2"))
        self.assertEqual(parse_reply("2", ["Keep", "2"]), Choice("2"))
        self.assertEqual(parse_reply("2", ["Keep", " 2 ", "2"]), FreeText("2"))

    def test_quotes_and_signatures_are_not_choices_or_notes(self):
        quoted = "> 1. Keep\n> 2. Change\nOn Thursday, Mail\n wrote:\n2"
        self.assertEqual(parse_reply(quoted, CHOICES), FreeText(""))
        self.assertEqual(parse_reply("2\nUse the default.\n-- \nSignature", CHOICES),
                         ChoiceWithNote("Change", "Use the default."))
        self.assertEqual(parse_reply("2\n\nSent from my phone", CHOICES), Choice("Change"))

    def test_match_by_thread_or_new_token_and_ignore_other_ids(self):
        entry = SimpleNamespace(
            thread_id="tracked", token="D7-ABCDEF", sent_message_ids=("sent",), processed_inbound_ids=("done",),
        )
        message = SimpleNamespace(message_id="reply", thread_id="tracked", text="2", html=None)
        self.assertTrue(matches_reply(entry, message))
        message.thread_id = "detached"
        self.assertFalse(matches_reply(entry, message))
        message.text = "2\nRef: D7-ABCDEF"
        self.assertTrue(matches_reply(entry, message))
        message.text = "> Ref: D7-ABCDEF"
        self.assertFalse(matches_reply(entry, message))
        message.text = "Ref: D7-ABCDEFX"
        self.assertFalse(matches_reply(entry, message))
        message.text = "Ref: D7-ABCDEF"
        for message_id in ("sent", "done"):
            message.message_id = message_id
            self.assertFalse(matches_reply(entry, message))


@unittest.skipUnless(HAS_COORDINATOR, "Job #37 coordinator contract is required")
class ReplyHandlerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from aichat.mail.coordinator import DecisionMailCoordinator
        from aichat.mail.store import DecisionMailStore
        from aichat.mail.transport import FakeTransport

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.messages = MessageStore(root / "messages.jsonl")
        self.jobs = JobStore(root / "jobs.json")
        self.mail_state = DecisionMailStore(root / "decision_mail.json")
        self.transport = FakeTransport()
        self.card = self.messages.add(
            "asker", "@Derek choose a port", msg_type="decision", sender_kind="agent", sender_identity="asker-id",
            channel="ops", timestamp=NOW - 2400, metadata={"choices": CHOICES},
        )
        self.browser = JobWriteHandlers(
            get_store=lambda: self.messages, get_jobs=lambda: self.jobs, get_registry=lambda: None,
            get_agents=lambda: None, get_watchdog=lambda: None, get_username=lambda: "Derek",
            operator_for=lambda request: "Derek",
            missing_job=lambda *_: JSONResponse({}, status_code=404),
            missing_message=lambda *_: JSONResponse({}, status_code=404),
            broadcast=AsyncMock(),
        )
        self.handler = ReplyHandler(
            transport=self.transport, messages=self.messages, address=OWNER, username=lambda: "Derek",
            resolve_choice=lambda *_, **__: False, clock=lambda: NOW,
        )
        self.coordinator = DecisionMailCoordinator(
            self.mail_state, self.messages, self.jobs, self.transport, recipient=OWNER,
            get_username=lambda: "Derek", is_away=lambda: False, notify=lambda event: None,
            handle_reply=self.handler.handle_reply, matches_reply=matches_reply, clock=lambda: NOW,
        )
        self.handler.scope_current = self.coordinator.scope_is_current
        self.mail_state.ensure_enabled(NOW - 2500)
        self.coordinator.tick()
        self.entry = self.mail_state.get(self.card["id"])
        self.assertIn(DECISION_PENDING, self.transport.labels[self.entry.thread_id])

    def reply(self, *, message_id="inbound", thread_id=None, text="", html=None, sender=OWNER):
        from aichat.mail.transport import InboundMessage

        return InboundMessage(
            message_id, thread_id or self.entry.thread_id, sender, "Re: aiChat decision",
            text, "<reply@example.test>", html,
        )

    def bind_existing_resolver(self):
        loop = asyncio.get_running_loop()
        self.handler.resolve_choice = bind_decision_resolver(
            self.browser.resolve_decision_choice, lambda: loop, self.messages,
        )

    async def test_token_fallback_html_accepts_choice_note_and_deduplicates(self):
        self.bind_existing_resolver()
        self.transport.inbound.append(self.reply(
            thread_id="detached",
            html=(f"<div>2: Use port 9000</div><div>Ref: {self.entry.token}</div>"
                  '<div class="gmail_signature">Signature</div><div class="gmail_quote">1: old</div>'),
        ))
        loop = asyncio.get_running_loop()
        wake = asyncio.Event()
        identity = {"name": "asker", "identity_id": "asker-id", "state": "active"}
        registry = Mock()
        registry.get_active_instance_by_identity.return_value = identity
        registry.get_instance.return_value = identity
        registry.resolve_to_instances.side_effect = lambda target: [target]
        agents = Mock()
        agents.is_available.return_value = True
        agents.mentions.history.sent.return_value = "decision-receipt"
        agents.trigger = AsyncMock(side_effect=lambda *args, **kwargs: wake.set())
        self.browser.get_registry = lambda: registry
        self.messages.on_message(chat_app._on_store_message)
        with patch.multiple(
            chat_app, _event_loop=loop, store=self.messages, registry=registry,
            agents=agents, router=Router(["asker"]), session_engine=None,
            _unarchive_for_activity=Mock(return_value=False),
        ), patch.object(mcp_bridge.presence, "is_online", return_value=True):
            await asyncio.to_thread(self.coordinator.tick)
            await asyncio.wait_for(wake.wait(), timeout=3)
        expected_reply = "@asker Change\n\nUse port 9000"
        posted = self.messages.get_by_uid("decision-email-reply-inbound")
        agents.trigger.assert_awaited_once_with(
            "asker", message=f"Derek: {expected_reply}", channel="ops", prompt="", identity_id="asker-id",
            receipt="decision-receipt", human_message_id=posted["id"],
        )
        self.assertEqual(self.messages.get_by_id(self.card["id"])["metadata"], {
            "choices": CHOICES, "chosen": "Change", "resolved": True,
        })
        self.assertEqual((posted["sender"], posted["sender_kind"], posted["text"], posted["reply_to"]),
                         ("Derek", "human", expected_reply, self.card["id"]))
        self.assertEqual([msg["text"] for msg in self.messages.get_recent() if msg.get("reply_to") == self.card["id"]],
                         [expected_reply])
        self.assertEqual(self.transport.sent[-1][0].thread_id, "detached")
        self.assertEqual(self.transport.labels[self.entry.thread_id], {DECISION_RESOLVED})
        delivery = self.mail_state.delivery_state()[str(self.card["id"])]
        self.assertEqual(delivery["status"], "resolved_via_email")
        self.assertTrue(self.mail_state.seen_mail("inbound"))

        self.mail_state.set_cursor("0")
        await asyncio.to_thread(self.coordinator.tick)
        self.assertEqual(len(self.transport.sent), 2)

    async def test_free_text_mentions_asker_and_keeps_pending_label(self):
        self.transport.inbound.extend([
            self.reply(message_id=self.entry.sent_message_ids[0], text="1"),
            self.reply(text="2 weeks is too long\n> 2. Change"),
        ])
        await asyncio.to_thread(self.coordinator.tick)
        posted = self.messages.get_by_uid("decision-email-reply-inbound")
        self.assertEqual(posted["text"], "@asker 2 weeks is too long")
        self.assertEqual(posted["metadata"], {"decision_author_identity": "asker-id"})
        self.assertNotIn("resolved", self.messages.get_by_id(self.card["id"])["metadata"])
        self.assertEqual(self.transport.labels[self.entry.thread_id], {DECISION_PENDING})
        self.assertIn("Posted your reply", self.transport.sent[-1][3])

        self.mail_state.set_cursor("0")
        await asyncio.to_thread(self.coordinator.tick)
        self.assertEqual(len(self.transport.sent), 2)

    async def test_browser_click_wins_race_against_email(self):
        self.bind_existing_resolver()
        resolve_email = self.handler.resolve_choice
        email_ready = threading.Event()
        browser_finished = threading.Event()

        def delayed_resolve(msg_id, choice, **kwargs):
            email_ready.set()
            if not browser_finished.wait(5):
                raise RuntimeError("Browser fixture did not finish")
            return resolve_email(msg_id, choice, **kwargs)

        self.handler.resolve_choice = delayed_resolve
        inbound = self.reply(text="2: Use port 9000")
        task = asyncio.create_task(asyncio.to_thread(self.handler.handle_reply, self.entry, inbound))
        try:
            self.assertTrue(await asyncio.to_thread(email_ready.wait, 5))
            browser_request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(jobs_enabled=True)),
                                          json=AsyncMock(return_value={"choice": "Change", "reply_note": "Ignored"}))
            self.assertEqual(await self.browser.resolve_decision(self.card["id"], browser_request),
                             {"ok": True, "chosen": "Change"})
        finally:
            browser_finished.set()
        self.assertFalse(await task)
        self.assertIsNone(self.messages.get_by_uid("decision-email-reply-inbound"))
        self.assertEqual(self.messages.get_by_id(self.card["id"])["metadata"], {
            "choices": CHOICES, "chosen": "Change", "resolved": True,
        })
        self.assertIn("Already resolved", self.transport.sent[-1][3])
        replies = [msg["text"] for msg in self.messages.get_recent() if msg.get("reply_to") == self.card["id"]]
        self.assertEqual(replies, ["@asker Change"])

    async def test_timeout_reconciles_only_a_persisted_reply_from_this_email(self):
        self.bind_existing_resolver()
        self.browser.broadcast = AsyncMock(side_effect=TimeoutError)
        self.assertTrue(await asyncio.to_thread(
            self.handler.handle_reply, self.entry, self.reply(text="2: Use port 9000"),
        ))
        self.assertEqual(self.messages.get_by_uid("decision-email-reply-inbound")["text"],
                         "@asker Change\n\nUse port 9000")
        self.assertIn("Applied", self.transport.sent[-1][3])

    async def test_timeout_cannot_claim_the_same_choice_made_in_browser(self):
        self.bind_existing_resolver()
        browser_request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(jobs_enabled=True)),
                                          json=AsyncMock(return_value={"choice": "Change"}))
        await self.browser.resolve_decision(self.card["id"], browser_request)

        def time_out(coroutine, loop):
            coroutine.close()
            return Mock(result=Mock(side_effect=TimeoutError))

        with patch("aichat.mail.replies.asyncio.run_coroutine_threadsafe", side_effect=time_out):
            with self.assertRaises(TimeoutError):
                await asyncio.to_thread(
                    self.handler.resolve_choice, self.card["id"], "Change",
                    reply_note="Use port 9000", reply_uid="decision-email-reply-inbound",
                )
        self.assertIsNone(self.messages.get_by_uid("decision-email-reply-inbound"))
        self.assertEqual(len(self.transport.sent), 1)

    async def test_poll_confirms_a_matched_reply_after_browser_resolution(self):
        browser_request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(jobs_enabled=True)),
                                          json=AsyncMock(return_value={"choice": "Keep"}))
        self.assertEqual(await self.browser.resolve_decision(self.card["id"], browser_request),
                         {"ok": True, "chosen": "Keep"})
        self.transport.inbound.append(self.reply(text="2"))
        await asyncio.to_thread(self.coordinator.tick)
        self.assertIn("Already resolved", self.transport.sent[-1][3])
        self.assertEqual(len(self.transport.sent), 2)
        self.assertIsNone(self.messages.get_by_uid("decision-email-reply-inbound"))
        self.assertEqual(self.messages.get_by_id(self.card["id"])["metadata"]["chosen"], "Keep")

    async def test_expired_entry_confirms_without_posting_and_wrong_sender_is_ignored(self):
        expired = replace(self.entry, expires_at=NOW - 1)
        self.assertFalse(await asyncio.to_thread(self.handler.handle_reply, expired, self.reply(text="2")))
        self.assertIn("Already resolved", self.transport.sent[-1][3])
        self.assertFalse(await asyncio.to_thread(
            self.handler.handle_reply, self.entry, self.reply(text="2", sender="outsider@example.test"),
        ))
        self.assertEqual(len(self.transport.sent), 2)
        self.assertEqual(self.messages.get_by_id(self.card["id"])["metadata"], {"choices": CHOICES})
