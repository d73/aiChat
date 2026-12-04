import asyncio
import tempfile
import threading
import unittest
from dataclasses import replace
from importlib.util import find_spec
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi.responses import JSONResponse

from dchatroom.jobs.jobs import JobStore
from dchatroom.mail.gmail import DECISION_PENDING, DECISION_RESOLVED
from dchatroom.mail.replies import (
    Choice, ChoiceWithNote, FreeText, ReplyHandler, bind_decision_resolver, matches_reply, parse_reply,
)
from dchatroom.server.store import MessageStore
from dchatroom.server.web_routes.jobs import JobWriteHandlers


HAS_COORDINATOR = find_spec("dchatroom.mail.coordinator") is not None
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
        from dchatroom.mail.coordinator import DecisionMailCoordinator
        from dchatroom.mail.store import DecisionMailStore
        from dchatroom.mail.transport import FakeTransport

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
            operator_for=lambda request: None,
            missing_job=lambda *_: JSONResponse({}, status_code=404),
            missing_message=lambda *_: JSONResponse({}, status_code=404),
            broadcast=AsyncMock(),
        )
        self.handler = ReplyHandler(
            transport=self.transport, messages=self.messages, address=OWNER, username=lambda: "Derek",
            resolve_choice=lambda *_: False, clock=lambda: NOW,
        )
        self.coordinator = DecisionMailCoordinator(
            self.mail_state, self.messages, self.jobs, self.transport, recipient=OWNER,
            get_username=lambda: "Derek", is_away=lambda: False, notify=lambda event: None,
            handle_reply=self.handler.handle_reply, matches_reply=matches_reply, clock=lambda: NOW,
        )
        self.handler.scope_current = self.coordinator.scope_is_current
        self.coordinator.tick()
        self.entry = self.mail_state.get(self.card["id"])
        self.assertIn(DECISION_PENDING, self.transport.labels[self.entry.thread_id])

    def reply(self, *, message_id="inbound", thread_id=None, text="", html=None, sender=OWNER):
        from dchatroom.mail.transport import InboundMessage

        return InboundMessage(
            message_id, thread_id or self.entry.thread_id, sender, "Re: dChatroom decision",
            text, "<reply@example.test>", html,
        )

    def bind_existing_resolver(self):
        loop = asyncio.get_running_loop()
        self.handler.resolve_choice = bind_decision_resolver(self.browser.resolve_decision, lambda: loop)

    async def test_token_fallback_html_accepts_choice_note_and_deduplicates(self):
        self.bind_existing_resolver()
        self.transport.inbound.append(self.reply(
            thread_id="detached",
            html=(f"<div>2: Use port 9000</div><div>Ref: {self.entry.token}</div>"
                  '<div class="gmail_signature">Signature</div><div class="gmail_quote">1: old</div>'),
        ))
        await asyncio.to_thread(self.coordinator.tick)
        self.assertEqual(self.messages.get_by_id(self.card["id"])["metadata"], {
            "choices": CHOICES, "chosen": "Change", "resolved": True,
        })
        posted = self.messages.get_by_uid("decision-email-reply-inbound")
        self.assertEqual((posted["sender"], posted["sender_kind"], posted["text"], posted["reply_to"]),
                         ("Derek", "human", "Use port 9000", self.card["id"]))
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

        def delayed_resolve(msg_id, choice):
            email_ready.set()
            if not browser_finished.wait(5):
                raise RuntimeError("Browser fixture did not finish")
            return resolve_email(msg_id, choice)

        self.handler.resolve_choice = delayed_resolve
        inbound = self.reply(text="2: Use port 9000")
        task = asyncio.create_task(asyncio.to_thread(self.handler.handle_reply, self.entry, inbound))
        try:
            self.assertTrue(await asyncio.to_thread(email_ready.wait, 5))
            browser_request = SimpleNamespace(json=AsyncMock(return_value={"choice": "Keep"}))
            self.assertEqual(await self.browser.resolve_decision(self.card["id"], browser_request),
                             {"ok": True, "chosen": "Keep"})
        finally:
            browser_finished.set()
        self.assertFalse(await task)
        self.assertIsNone(self.messages.get_by_uid("decision-email-reply-inbound"))
        self.assertEqual(self.messages.get_by_id(self.card["id"])["metadata"], {
            "choices": CHOICES, "chosen": "Keep", "resolved": True,
        })
        self.assertIn("Already resolved", self.transport.sent[-1][3])

    async def test_poll_confirms_a_matched_reply_after_browser_resolution(self):
        browser_request = SimpleNamespace(json=AsyncMock(return_value={"choice": "Keep"}))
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
