"""Exercise decision delivery with isolated stores and a fake mailbox."""

from contextlib import ExitStack
import json
from pathlib import Path
import re
import tempfile
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from websockets.sync.client import connect
from websockets.exceptions import ConnectionClosed

from aichat.common.email_client import build_email
from aichat.jobs.jobs import JobStore
from aichat.mail import away
from aichat.mail.attachments import PNG_SIGNATURE
from aichat.mail.coordinator import ANSWER_DELAY, DecisionMailCoordinator
from aichat.mail.store import DecisionMailStore, RETENTION_SECONDS
from aichat.mail.transport import FakeTransport, InboundMessage
from aichat.server.store import MessageStore
from test_readiness import LocalServerTestCase, base_url, reserve_ports


class DecisionMailTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.mail_path = root / "decision_mail.json"
        self.messages = MessageStore(str(root / "messages.jsonl"))
        self.jobs = JobStore(str(root / "jobs.json"))
        self.transport = FakeTransport()
        self.events = []
        self.now = 10_000_000
        self.away = False

    def coordinator(self, *, activate=True, **kwargs):
        store = DecisionMailStore(self.mail_path)
        if activate:
            store.ensure_enabled(self.now - 1)
        return DecisionMailCoordinator(
            store, self.messages, self.jobs, self.transport,
            recipient="owner@example.test", get_username=lambda: "Derek", is_away=lambda: self.away,
            notify=self.events.append, clock=lambda: self.now, **kwargs,
        )

    def decision(self, text="@Derek Keep this?", **metadata):
        return self.messages.add(
            "worker", text, msg_type="decision", timestamp=self.now,
            metadata={"choices": ["Yes", "No"], "resolved": False, **metadata},
        )

    def test_waits_thirty_minutes_and_away_sends_immediately(self):
        first = self.decision()
        coordinator = self.coordinator()
        coordinator.tick()
        self.now += ANSWER_DELAY - 1
        coordinator.tick()
        self.assertEqual(self.transport.sent, [])
        self.now += 1
        coordinator.tick()
        second = self.decision("New question for @derek?")
        self.away = True
        coordinator.tick()
        self.assertEqual([item["msg_id"] for item in self.events], [first["id"], second["id"]])
        self.assertEqual(len(self.transport.sent), 2)

    def test_requires_an_exact_mention_or_a_linked_job_waiting_for_operator(self):
        self.away = True
        self.decision("Choose for @Derek-other")
        self.decision("The example is `@Derek`")
        self.decision(resolved=True)
        self.decision(job_reopen={"bound": True})
        self.decision(choices=[])
        anchored = self.decision("Choose for this Job")
        job = self.jobs.create("Anchored", "job", "general", "user", anchor_msg_id=anchored["id"])
        self.jobs.update_waiting_on(job["id"], "Derek")
        sourced = self.decision("Choose for the linked source")
        source_job = self.jobs.create("Source", "job", "general", "user", source_msg_id=sourced["id"])
        self.jobs.update_waiting_on(source_job["id"], "Derek")
        self.jobs.add_message(job["id"], "worker", "@Derek Job-only decision", msg_type="decision")

        coordinator = self.coordinator()
        coordinator.tick()
        self.assertEqual([entry.job_id for entry in coordinator.store.entries()], [job["id"], source_job["id"]])
        self.assertEqual(len(self.transport.sent), 2)

    def test_verified_reply_resolves_and_relabels_an_existing_email(self):
        self.away = True
        coordinator = self.coordinator()
        card = self.decision()
        coordinator.tick()
        entry = coordinator.store.get(card["id"])
        reply = self.messages.add(
            "Derek", "Proceed", reply_to=card["id"], _verified_operator=True,
        )
        coordinator.tick()
        saved = self.messages.get_by_id(card["id"])
        self.assertTrue(saved["metadata"]["resolved"])
        self.assertEqual(saved["decision_chat_resolution"], {"outcome": "Answered in chat", "message_id": reply["id"]})
        self.assertEqual(self.transport.labels[entry.thread_id], {"aiChat/Decision-Resolved"})
        self.assertIsNone(coordinator.store.get(card["id"]))
        self.assertEqual(len(self.transport.sent), 1)
        self.now += RETENTION_SECONDS
        coordinator.tick()
        saved = self.messages.get_by_id(card["id"])
        self.assertTrue(saved["metadata"]["resolved"])
        self.assertNotIn("decision_chat_resolution", saved)

    def test_verified_job_reply_resolves_a_linked_card(self):
        self.away = True
        card = self.decision()
        job = self.jobs.create("Linked", "job", "general", "operator", anchor_msg_id=card["id"])
        self.jobs.add_message(job["id"], "Derek", "Old post", timestamp=self.now - 1, verified_operator=True)
        self.jobs.add_message(job["id"], "Derek", "Unverified post", timestamp=self.now + 1)
        answer = self.jobs.add_message(
            job["id"], "Derek", "Proceed", timestamp=self.now + 2, verified_operator=True,
        )
        self.now += 3
        coordinator = self.coordinator(activate=False)
        coordinator.store.ensure_enabled(self.now - 4)
        coordinator.tick()
        saved = self.messages.get_by_id(card["id"])
        self.assertEqual(saved["decision_chat_resolution"]["job_id"], job["id"])
        self.assertEqual(saved["decision_chat_resolution"]["message_id"], answer["id"])
        self.assertEqual(self.transport.sent, [])

    def test_verified_mention_suppresses_mail_and_preserves_actionable_choices(self):
        coordinator = self.coordinator()
        card = self.decision()
        self.messages.add("Derek", "Spoofed reply", reply_to=card["id"], sender_kind="human")
        incidental = self.messages.add("Derek", "@worker Do you have a status update?", _verified_operator=True)
        self.now += ANSWER_DELAY
        coordinator.tick()
        saved = self.messages.get_by_id(card["id"])
        self.assertEqual(saved["decision_mail_suppression"], {"message_id": incidental["id"], "channel": "general"})
        self.assertEqual(saved["metadata"], {"choices": ["Yes", "No"], "resolved": False})
        self.assertEqual(self.transport.sent, [])
        self.messages.add("Derek", "Yes", reply_to=card["id"], _verified_operator=True)
        coordinator.tick()
        self.assertTrue(self.messages.get_by_id(card["id"])["metadata"]["resolved"])

    def test_sent_id_survives_restart_and_body_is_never_persisted(self):
        self.away = True
        message = self.decision("@Derek Private test question\nBody-only details")
        coordinator = self.coordinator()
        coordinator.tick()
        coordinator = self.coordinator()
        coordinator.tick()
        entry = coordinator.store.get(message["id"])
        self.assertRegex(entry.token, rf"^D{message['id']}-[A-Z0-9]{{6}}$")
        self.assertEqual(entry.sent_message_ids, ("1",))
        self.assertEqual(len(self.transport.sent), 1)
        self.assertEqual(self.transport.labels[entry.thread_id], {"aiChat/Decision-Pending"})
        self.assertEqual(entry.expected_subject, "#general - Private test question")
        self.assertNotIn("Body-only details", self.mail_path.read_text(encoding="utf-8"))

    def test_uncertain_send_reconciles_before_any_retry(self):
        self.away = True
        message = self.decision()
        self.transport.lose_send_result = True
        self.transport.hide_sent = True
        with self.assertLogs("aichat.mail.coordinator", "WARNING"):
            self.coordinator().tick()
        self.assertTrue(self.coordinator().store.get(message["id"]).send_pending)
        self.coordinator().tick()
        self.assertEqual(len(self.transport.sent), 1)
        self.transport.hide_sent = False
        coordinator = self.coordinator()
        coordinator.tick()
        self.assertEqual(coordinator.store.get(message["id"]).sent_message_ids, ("1",))
        self.assertEqual(len(self.transport.sent), 1)

    def test_local_png_references_attach_once_and_missing_png_holds_before_send(self):
        self.away = True
        self.messages.upload_dir = self.mail_path.parent / "uploads"
        self.messages.upload_dir.mkdir()
        upload = "/uploads/" + "a" * 32 + ".png"
        path = self.messages.upload_dir / Path(upload).name
        question = f"@Derek Review {upload} and [Preview.png](http://localhost:8338{upload})."
        card = self.decision(question)
        self.decision(f"@Derek The external image is [Preview.png](https://other.example.test{upload})")
        self.decision(r"@Derek Review `C:\private\local.png`.")
        coordinator = self.coordinator(desktop_origin="http://127.0.0.1:8338")
        coordinator.tick()
        self.assertEqual(len(self.transport.sent), 1)
        self.assertEqual(self.transport.sent_attachments, [()])
        self.assertFalse(coordinator.store.get(card["id"]).send_pending)
        path.write_bytes(PNG_SIGNATURE + b"fixture")
        coordinator.tick()
        self.assertEqual(len(self.transport.sent), 2)
        attachment, = self.transport.sent_attachments[-1]
        self.assertEqual(attachment.content, PNG_SIGNATURE + b"fixture")
        self.assertIn(f"Attached: {attachment.filename}", self.transport.sent[-1][3])
        _, to, subject, text, html = self.transport.sent[-1]
        mime = build_email("sender@example.test", to, subject, text, html,
                           attachments=self.transport.sent_attachments[-1])
        self.assertEqual([part.get_content_type() for part in mime.iter_attachments()], ["image/png"])

        existing = self.decision(f"@Derek Review `Preview Draft.png` and {upload}")
        self.messages.update_message(existing["id"], {"attachments": [{"url": upload, "name": "Preview Draft.png"}]})
        coordinator.tick()
        self.assertEqual([a.filename for a in self.transport.sent_attachments[-1]], ["Preview_Draft.png"])

    def test_definitely_unattempted_send_can_retry(self):
        self.away = True
        message = self.decision()
        self.transport.fail_before_send = True
        coordinator = self.coordinator()
        coordinator.tick()
        self.assertFalse(coordinator.store.get(message["id"]).send_pending)
        self.assertEqual(self.transport.sent, [])
        self.transport.fail_before_send = False
        coordinator.tick()
        self.assertEqual(len(self.transport.sent), 1)

    def test_html_override_survives_coordinator_restart_and_bad_edit_falls_back(self):
        self.away = True
        override = self.mail_path.parent / "config" / "decision_email.html"
        override.parent.mkdir(exist_ok=True)
        override.write_text("<h2>Operator layout</h2>{{question}}{{choices}}{{reference}}", encoding="utf-8")
        self.decision()
        self.coordinator().tick()
        self.assertIn("Operator layout", self.transport.sent[-1][4])
        self.decision("@Derek Next request?")
        self.coordinator().tick()
        self.assertIn("Operator layout", self.transport.sent[-1][4])
        override.write_text("{{question}}", encoding="utf-8")
        self.decision("@Derek Fallback request?")
        with self.assertLogs("aichat.mail.templates", "WARNING"):
            self.coordinator().tick()
        self.assertEqual(len(self.transport.sent), 3)
        self.assertIn("How to reply", self.transport.sent[-1][4])

    def test_label_failure_does_not_block_new_mail_or_replies(self):
        self.away = True
        oldest = self.decision()
        handled = []

        def handle(entry, reply):
            handled.append((entry.msg_id, reply.message_id))
            return False

        def matches(entry, reply):
            return entry.thread_id == reply.thread_id

        set_labels = self.transport.set_labels

        def fail_oldest(thread_id, add, remove):
            if thread_id == "thread-1":
                raise OSError("simulated provider failure")
            set_labels(thread_id, add, remove)

        with patch.object(self.transport, "set_labels", side_effect=fail_oldest):
            with self.assertLogs("aichat.mail.coordinator", "WARNING"):
                self.coordinator(handle_reply=handle, matches_reply=matches).tick()
            newer = self.decision("Another question for @Derek")
            self.transport.inbound.append(InboundMessage("reply", "thread-2", "owner", "choice", "yes"))
            restarted = self.coordinator(handle_reply=handle, matches_reply=matches)
            with self.assertLogs("aichat.mail.coordinator", "WARNING"):
                restarted.tick()
            self.assertTrue(restarted.store.get(oldest["id"]).pending_label)
            self.assertFalse(restarted.store.get(newer["id"]).pending_label)
            self.assertEqual(handled, [(newer["id"], "reply")])

        restarted.tick()
        self.assertFalse(restarted.store.get(oldest["id"]).pending_label)
        self.assertEqual(len(self.transport.sent), 2)

    def test_first_enable_ignores_backlog_and_persists_the_boundary(self):
        old = self.decision()
        self.now += ANSWER_DELAY
        self.away = True
        first_enabled = self.now
        self.coordinator(activate=False).tick()
        self.assertEqual(self.transport.sent, [])

        self.now += 1
        new = self.decision("New decision for @Derek")
        restarted = self.coordinator(activate=False)
        restarted.tick()
        self.assertEqual(restarted.store.ensure_enabled(self.now), first_enabled)
        self.assertIsNone(restarted.store.get(old["id"]))
        self.assertIsNotNone(restarted.store.get(new["id"]))
        self.assertEqual(len(self.transport.sent), 1)

    def test_subject_uses_short_first_line_and_linked_job_has_desktop_url(self):
        self.away = True
        first_line = "@Derek " + "long question " * 6
        message = self.decision(f"{first_line}\nSecond line")
        job = self.jobs.create("Linked", "job", "general", "user", anchor_msg_id=message["id"])
        contexts = []

        def render(context):
            contexts.append(context)
            return context["subject"], "test", "<p>test</p>"

        self.coordinator(renderer=render, desktop_origin="http://127.0.0.1:8338").tick()
        self.assertEqual(
            self.transport.sent[0][2],
            f"#general job {job['id']} - {'long question ' * 3}long question long",
        )
        self.assertEqual(contexts[0]["job_url"], f"http://127.0.0.1:8338/?job={job['id']}")

    def test_prunes_browser_resolution_job_close_and_seven_day_expiry(self):
        self.away = True
        browser = self.decision()
        closed = self.decision()
        old = self.decision()
        job = self.jobs.create("Related", "job", "general", "user", anchor_msg_id=closed["id"])
        coordinator = self.coordinator()
        coordinator.tick()
        self.messages.update_message(browser["id"], {"metadata": {"choices": ["Yes", "No"], "resolved": True}})
        self.jobs.update_status(job["id"], "archived")
        coordinator.tick()
        self.assertEqual([entry.msg_id for entry in coordinator.store.entries()], [old["id"]])
        self.now += RETENTION_SECONDS
        coordinator.tick()
        self.assertEqual(coordinator.store.entries(), ())
        self.assertEqual([event["status"] for event in self.events[3:]], [None, None, None])

    def test_removing_linked_job_does_not_resend_standalone_mention(self):
        self.away = True
        message = self.decision()
        job = self.jobs.create("Related", "job", "general", "user", anchor_msg_id=message["id"])
        coordinator = self.coordinator()
        coordinator.tick()
        self.jobs.update_status(job["id"], "archived")
        self.assertIsNotNone(self.jobs.delete(job["id"]))
        coordinator.tick()
        self.assertEqual(coordinator.store.entries(), ())
        self.coordinator().tick()
        self.assertEqual(len(self.transport.sent), 1)

    def test_email_resolution_keeps_minimal_projection_for_seven_days(self):
        self.away = True
        message = self.decision()
        handled = []

        def handle(entry, reply):
            handled.append(reply.message_id)
            self.messages.update_message(
                entry.msg_id, {"metadata": {"choices": ["Yes", "No"], "resolved": True}},
            )
            return True

        def matches(entry, reply):
            return entry.thread_id == reply.thread_id

        coordinator = self.coordinator(handle_reply=handle, matches_reply=matches)
        self.transport.inbound.append(InboundMessage("historical", "thread-1", "owner", "old", "yes"))
        coordinator.tick()
        self.assertEqual(handled, [])
        reply = InboundMessage("reply", "thread-1", "owner", "choice", "yes")
        self.transport.inbound.extend([reply, reply])
        self.now += 2
        coordinator.tick()
        self.assertEqual(handled, ["reply"])
        self.assertEqual(coordinator.store.entries(), ())
        self.assertTrue(coordinator.store.seen_mail("reply"))
        state = {"status": "resolved_via_email", "emailed_at": self.now - 2, "resolved_at": self.now}
        self.assertEqual(coordinator.store.delivery_state(), {str(message["id"]): state})
        self.assertNotIn("\"token\"", self.mail_path.read_text(encoding="utf-8"))
        self.now += RETENTION_SECONDS
        coordinator.tick()
        self.assertEqual(coordinator.store.delivery_state(), {})


class AwayStateTests(unittest.TestCase):
    def make_state(self, minutes):
        self.now = 100
        self.saved = []
        self.settings = {"away": away.off(), "idle_away_minutes": minutes}
        return away.AwayState(
            self.settings, lambda: self.saved.append(dict(self.settings)),
            clock=lambda: self.now, wall_clock=lambda: 1_000_000 + self.now,
        )

    def test_legacy_away_does_not_expire_and_normalizes_without_trusting_expires_at(self):
        state = away.current({"on": True, "since": 100, "expires_at": 28_900}, now=50_000)
        self.assertEqual(state, {"on": True, "since": 100, "expires_at": None})
        self.assertEqual(away.updated(state, {"on": True}, now=50_000), state)
        self.assertEqual(away.updated(state, {"on": 1}, now=50_000), state)
        self.assertEqual(away.current({"on": "true"}, now=50_000), away.off())
        self.assertEqual(away.current({"on": True, "since": float("nan")}, now=50_000)["since"], 50_000)

    def test_idle_minutes_at_exact_deadline_and_off_never_enters(self):
        for minutes in (5, 15, 30, 60, 1441):
            with self.subTest(minutes=minutes):
                state = self.make_state(minutes)
                original = state.revision
                self.now += minutes * 60 - 1
                self.assertFalse(state.tick())
                self.assertEqual(state.revision, original)
                self.now += 1
                self.assertTrue(state.tick())
                self.assertNotEqual(state.revision, original)
                self.assertFalse(state.tick())
                self.assertEqual(len(self.saved), 1)
                self.assertNotIn("revision", self.saved[0]["away"])
        state = self.make_state(0)
        self.now += 100_000
        self.assertFalse(state.tick())
        self.assertEqual(self.saved, [])

    def test_stale_activity_and_malformed_settings_do_not_change_countdown(self):
        state = self.make_state(5)
        original = state.revision
        self.now = 200
        for invalid in (True, 5.0, "5", -5, "", {}, [], float("inf"), float("nan"), away.MAX_IDLE_MINUTES + 1):
            state.update_settings(minutes=invalid, toggle={"on": 1})
            self.assertEqual(self.settings["idle_away_minutes"], 5)
            self.assertEqual(state.revision, original)
        self.now = 400
        self.assertFalse(state.activity("old-revision"))
        self.assertTrue(state.tick())
        self.assertFalse(state.activity(original))
        self.assertTrue(state.is_on())
        self.assertTrue(state.activity(state.revision))
        self.assertFalse(state.is_on())
        self.now = 699
        self.assertFalse(state.tick())
        self.now = 700
        self.assertTrue(state.tick())

    def test_idle_minutes_has_the_browser_safe_integer_limit(self):
        self.assertEqual(away.idle_minutes(0), 0)
        self.assertEqual(away.idle_minutes(9_007_199_254_740_991), 9_007_199_254_740_991)
        self.assertIsNone(away.idle_minutes(9_007_199_254_740_992))

    def test_off_restart_uses_a_fresh_idle_deadline(self):
        previous = self.make_state(5)
        self.now = 1_000
        state = away.AwayState(self.settings, lambda: None, clock=lambda: self.now)
        self.assertNotEqual(state.revision, previous.revision)
        self.assertFalse(state.tick())
        self.now = 1_299
        self.assertFalse(state.tick())
        self.now = 1_300
        self.assertTrue(state.tick())

    def test_manual_off_resets_the_countdown_and_failed_save_keeps_revision(self):
        state = self.make_state(5)
        state.update_settings(toggle={"on": True})
        original = state.payload()
        self.now = 1_000
        with patch.object(state, "_save", side_effect=OSError("disk blocked")):
            with self.assertRaises(OSError):
                state.update_settings(toggle={"on": False}, minutes=15)
        self.assertEqual(state.payload(), original)
        self.assertEqual(self.settings["idle_away_minutes"], 5)
        state.update_settings(toggle={"on": False})
        self.assertNotEqual(state.revision, original["revision"])
        self.now = 1_299
        self.assertFalse(state.tick())
        self.now = 1_300
        self.assertTrue(state.tick())


_SERVER = """
import time
from pathlib import Path
from aichat.common import config_loader
from aichat.mail import away
from aichat.mail.transport import FakeTransport
from aichat.server import app as room

original_configure = room.configure
original_load_config = config_loader.load_config
clock_file = Path({clock_path!r})
send_gate = {send_gate!r}
original_away = away.AwayState

def fixture_clock():
    return float(clock_file.read_text(encoding="utf-8"))

def fixture_away(settings, save):
    return original_away(settings, save, clock=fixture_clock,
                         wall_clock=lambda: 1_000_000 + fixture_clock())

away.AwayState = fixture_away

class FixtureTransport(FakeTransport):
    def send(self, *args, **kwargs):
        if send_gate:
            deadline = time.monotonic() + 10
            while not Path(send_gate).exists():
                if time.monotonic() >= deadline:
                    raise RuntimeError("Fixture send gate timed out")
                time.sleep(0.02)
        return super().send(*args, **kwargs)

def load_config(root):
    config = original_load_config(root)
    config["server"].update(host="127.0.0.1", allow_lan=False, auto_shutdown=False)
    config["decision_email"] = {{"enabled": {enabled!r}, "recipient": "owner@example.test"}}
    return config

def configure(config, session_token=""):
    room.room_settings["username"] = "Derek"
    original_configure(config, session_token, decision_mail_transport=FixtureTransport())
    if not room.jobs.list_all():
        room.jobs.create("Away fixture", "job", "general", "Derek")
    if {enabled!r}:
        room.app.state.decision_mail_store.ensure_enabled(room.time.time() - 2_500)
    room.store.add(
        "worker", "@Derek Test question", msg_type="decision", sender_kind="agent",
        timestamp=room.time.time() - {card_age!r}, metadata={{"choices": ["Yes", "No"], "resolved": False}},
    )

room.configure = configure
config_loader.load_config = load_config
"""


class DecisionMailWebTests(LocalServerTestCase):
    def start(self, enabled, *, send_gate=None, card_age=2_000):
        self.clock_path = self.temp / "clock.txt"
        if not self.clock_path.exists():
            self.advance_clock(100)
        with ExitStack() as stack:
            web, mcp = [listener.getsockname()[1] for listener in reserve_ports(stack, 2)]
        server = self.start_server(
            "mail", web, mcp, before_run=_SERVER.format(
                enabled=enabled, clock_path=str(self.clock_path), card_age=card_age,
                send_gate=str(send_gate) if send_gate else None,
            ),
        )
        self.wait_for_readiness(web, server, 200)
        self.origin = base_url(web)
        self.ws_url = f"ws://127.0.0.1:{web}/ws"
        page = self.client.get(self.origin)
        self.assertEqual(page.status_code, 200)
        token = re.search(r'window\.__SESSION_TOKEN__="([^"]+)"', page.text)
        self.assertIsNotNone(token)
        self.token = token[1]
        self.headers = {"X-Session-Token": self.token}
        return server[0]

    def advance_clock(self, seconds):
        from aichat.common.atomic_io import atomic_write_text

        atomic_write_text(self.clock_path, str(seconds))

    def settings(self):
        response = self.client.get(self.origin + "/api/settings", headers=self.headers)
        response.raise_for_status()
        return response.json()

    def update_settings(self, ws, data):
        request_id = uuid4().hex
        ws.send(json.dumps({"type": "update_settings", "data": data, "typography_request_id": request_id}))
        return self.event(ws, "settings", lambda event: event.get("typography_request_id") == request_id)["data"]

    def event(self, ws, kind, predicate=lambda _: True):
        deadline = time.monotonic() + 6
        while (remaining := deadline - time.monotonic()) > 0:
            frame = json.loads(ws.recv(timeout=remaining))
            if frame["type"] == kind and predicate(frame):
                return frame
        self.fail(f"Missing WebSocket event {kind!r}")

    def set_away(self, ws):
        ws.send(json.dumps({"type": "update_settings", "data": {"away": {"on": True}}}))
        return self.event(ws, "settings", lambda event: event["data"]["away"]["on"])["data"]["away"]

    def test_away_persists_across_restart_has_one_revision_per_room_and_requires_session_auth(self):
        server = self.start(False)
        for endpoint in ("/api/settings", "/api/decision-mail"):
            self.assertIn(self.client.get(self.origin + endpoint).status_code, (401, 403))
        with connect(self.ws_url) as ws:
            with self.assertRaises(ConnectionClosed) as error:
                ws.recv(timeout=2)
            self.assertEqual(error.exception.rcvd.code, 4003)
        with connect(f"{self.ws_url}?token={self.token}") as first, connect(f"{self.ws_url}?token={self.token}") as second:
            initial = self.event(first, "settings")["data"]["away"]
            self.assertEqual(initial, self.event(second, "settings")["data"]["away"])
            self.assertEqual(initial, {**away.off(), "revision": initial["revision"]})
            state = self.set_away(first)
            self.assertEqual(state, self.event(second, "settings")["data"]["away"])
            self.assertNotEqual(state["revision"], initial["revision"])
            self.assertIsNone(state["expires_at"])
            self.advance_clock(40_000)
            self.assertEqual(self.settings()["away"], state)
        self.stop_server(server)

        settings_path = self.temp / "mail" / "config" / "settings.json"
        persisted = json.loads(settings_path.read_text(encoding="utf-8"))
        self.assertEqual(persisted["away"], {key: state[key] for key in ("on", "since", "expires_at")})
        persisted["away"]["expires_at"] = persisted["away"]["since"] + 8 * 60 * 60
        settings_path.write_text(json.dumps(persisted), encoding="utf-8")
        self.start(False)
        with connect(f"{self.ws_url}?token={self.token}") as ws:
            current = self.event(ws, "settings")["data"]["away"]
            self.assertEqual(current, {**state, "revision": current["revision"]})
            self.assertNotEqual(current["revision"], state["revision"])
            for value in (None, False, {}, state["revision"]):
                ws.send(json.dumps({"type": "operator_activity", "revision": value}))
            self.assertEqual(self.update_settings(ws, {})["away"], current)
            ws.send(json.dumps({"type": "operator_activity", "revision": current["revision"]}))
            cleared = self.event(ws, "settings")["data"]["away"]
            self.assertEqual(cleared, {**away.off(), "revision": cleared["revision"]})
            self.assertEqual(self.settings()["away"], cleared)
        self.assertEqual(self.client.get(self.origin + "/api/decision-mail", headers=self.headers).json(), {})
        self.assertFalse((self.temp / "mail" / "decision_mail.json").exists())

    def test_idle_timer_resets_for_operator_activity_and_ignores_agent_and_background_traffic(self):
        self.start(False)
        ws_address = f"{self.ws_url}?token={self.token}"
        with connect(ws_address) as ws:
            self.event(ws, "settings")
            off = self.update_settings(ws, {"idle_away_minutes": 5})["away"]
            self.advance_clock(300)
            ws.send(json.dumps({"type": "operator_activity", "revision": off["revision"]}))
            self.update_settings(ws, {})
            self.advance_clock(500)
            with connect(ws_address) as second:
                self.assertFalse(self.event(second, "settings")["data"]["away"]["on"])
            agent = self.client.post(self.origin + "/api/register", json={"base": "codex", "name": "agent"})
            agent.raise_for_status()
            auth = {"Authorization": f"Bearer {agent.json()['token']}"}
            response = self.client.post(self.origin + "/api/send", headers=auth, json={
                "sender": "Derek", "text": "operator_activity", "revision": off["revision"],
                "type": "operator_activity", "sender_kind": "human",
            })
            response.raise_for_status()
            self.event(ws, "message", lambda frame: frame["data"]["text"] == "operator_activity")
            self.advance_clock(600)
            state = self.event(ws, "settings", lambda frame: frame["data"]["away"]["on"])["data"]["away"]
            self.assertNotEqual(state["revision"], off["revision"])

            # Both events are handled by the WebSocket server, but a connection
            # carrying agent credentials is excluded from operator authority.
            with connect(ws_address, additional_headers=auth) as agent_ws:
                self.event(agent_ws, "settings")
                agent_ws.send(json.dumps({"type": "operator_activity", "revision": state["revision"]}))
                agent_ws.send(json.dumps({
                    "type": "update_settings", "data": {"away": {"on": False}, "idle_away_minutes": 0},
                }))
                self.assertEqual(self.event(agent_ws, "error"), {
                    "type": "error", "action": "update_settings", "error": "Operator authorization required.",
                })
                saved = self.settings()
                self.assertEqual((saved["away"], saved["idle_away_minutes"]), (state, 5))

            ws.send(json.dumps({"type": "operator_activity", "revision": off["revision"]}))
            self.assertEqual(self.update_settings(ws, {})["away"], state)
            off = self.update_settings(ws, {"away": {"on": False}})["away"]
            self.assertFalse(off["on"])
            self.advance_clock(900)
            self.event(ws, "settings", lambda frame: frame["data"]["away"]["on"])
            stayed_on = self.update_settings(ws, {"idle_away_minutes": 0})
            self.assertTrue(stayed_on["away"]["on"])
            self.assertEqual(stayed_on["idle_away_minutes"], 0)
            self.assertFalse(self.update_settings(ws, {"away": {"on": False}})["away"]["on"])

    def test_authenticated_socket_validates_idle_minutes(self):
        self.start(False)
        with connect(f"{self.ws_url}?token={self.token}") as ws:
            initial = self.event(ws, "settings")["data"]
            self.assertEqual(initial["idle_away_minutes"], 0)
            for minutes in (1441, 9_007_199_254_740_991, 0, 1441):
                saved = self.update_settings(ws, {"idle_away_minutes": minutes})
                self.assertEqual(saved["idle_away_minutes"], minutes)
                self.assertEqual(saved["away"], initial["away"])
            for invalid in ("", -1, 1.5, True, None, "15", "1e2", [], {}, 9_007_199_254_740_992):
                with self.subTest(invalid=invalid):
                    rejected = self.update_settings(ws, {"idle_away_minutes": invalid})
                    self.assertEqual(rejected["idle_away_minutes"], 1441)
                    self.assertEqual(rejected["away"], initial["away"])
            for literal in ("1e999", "NaN"):
                request = '{"type":"update_settings","data":{"idle_away_minutes":' + literal + '}}'
                ws.send(request)
                self.assertEqual(self.event(ws, "settings")["data"]["idle_away_minutes"], 1441)
            self.assertEqual(self.settings()["idle_away_minutes"], 1441)

    def test_chat_and_browser_decisions_clear_away_despite_forged_provenance(self):
        self.start(False)
        forged = {
            "verified_operator": False, "_verified_operator": False,
            "from_decision_mail": True, "_from_decision_mail": True,
            "decision_emailed": True,
            "metadata": {"from_decision_mail": True, "decision_emailed": True}, "uid": "decision-email-reply-fake",
        }
        with connect(f"{self.ws_url}?token={self.token}") as ws:
            agent = self.client.post(self.origin + "/api/register", json={"base": "codex", "name": "fixture"})
            agent.raise_for_status()
            response = self.client.post(
                self.origin + "/api/send", json={"sender": "Derek", "text": "Agent reply", **forged},
                headers={"Authorization": f"Bearer {agent.json()['token']}"},
            )
            response.raise_for_status()
            self.assertEqual(response.json()["sender_kind"], "agent")
            self.assertNotIn("from_decision_mail", response.json())
            self.assertNotIn("decision_emailed", response.json())
            self.assertNotIn("verified_operator", response.json())

            self.set_away(ws)
            ws.send(json.dumps({
                "type": "message", "sender": "Derek", "text": "from_decision_mail=true", **forged,
            }))
            self.event(ws, "settings", lambda event: not event["data"]["away"]["on"])
            row = self.event(ws, "message", lambda event: event["data"]["sender"] == "Derek")["data"]
            self.assertNotIn("from_decision_mail", row)
            self.assertIs(row["verified_operator"], True)

            jobs = self.client.get(self.origin + "/api/jobs", headers=self.headers)
            jobs.raise_for_status()
            job, = jobs.json()
            self.set_away(ws)
            response = self.client.post(
                f"{self.origin}/api/jobs/{job['id']}/messages",
                json={"sender": "Derek", "text": "Job reply", **forged}, headers=self.headers,
            )
            response.raise_for_status()
            self.assertNotIn("from_decision_mail", response.json())
            self.assertIs(response.json()["verified_operator"], True)
            self.event(ws, "settings", lambda event: not event["data"]["away"]["on"])

            messages = self.client.get(self.origin + "/api/messages", headers=self.headers)
            messages.raise_for_status()
            card = next(row for row in messages.json() if row["type"] == "decision")
            self.set_away(ws)
            response = self.client.post(
                f"{self.origin}/api/messages/{card['id']}/resolve_decision",
                json={"choice": "Yes", "reply_uid": "decision-email-reply-fake", **forged},
                headers=self.headers,
            )
            self.assertEqual(response.json(), {"ok": True, "chosen": "Yes"})
            self.event(ws, "settings", lambda event: not event["data"]["away"]["on"])
            row = self.event(ws, "message", lambda event: event["data"].get("reply_to") == card["id"])["data"]
            self.assertNotIn("from_decision_mail", row)
            self.assertNotIn("decision_emailed", row)
            card_response = self.client.get(f"{self.origin}/api/messages/{card['id']}", headers=self.headers)
            self.assertNotIn("decision_emailed", card_response.json())

    def test_only_operator_websocket_reply_resolves_the_card(self):
        self.start(True, card_age=120)
        card = next(row for row in self.client.get(
            self.origin + "/api/messages", headers=self.headers,
        ).json() if row["type"] == "decision")
        address = f"{self.ws_url}?token={self.token}"
        with connect(address, additional_headers={"Authorization": "Bearer unusable-as-operator"}) as spoof:
            spoof.send(json.dumps({
                "type": "message", "sender": "Derek", "text": "Spoofed reply",
                "reply_to": card["id"], "verified_operator": True,
            }))
            denied = self.event(spoof, "message_error")
            self.assertEqual("Operator or registered agent authorization required.", denied["error"])
        messages = self.client.get(self.origin + "/api/messages", headers=self.headers).json()
        self.assertFalse(any(row["text"] == "Spoofed reply" for row in messages))
        card_url = f"{self.origin}/api/messages/{card['id']}"
        self.assertFalse(self.client.get(card_url, headers=self.headers).json()["metadata"]["resolved"])
        with connect(address) as operator:
            operator.send(json.dumps({
                "type": "message", "sender": "Derek", "text": "Verified reply", "reply_to": card["id"],
            }))
            verified = self.event(operator, "message", lambda e: e["data"].get("text") == "Verified reply")["data"]
            self.assertIs(verified["verified_operator"], True)
            self.event(operator, "message_update", lambda e: e["message"].get("decision_chat_resolution"))
        result = self.client.get(card_url, headers=self.headers).json()
        self.assertEqual(result["decision_chat_resolution"]["message_id"], verified["id"])
        self.assertNotIn("decision_emailed", result)

    def test_disabled_mail_can_start_with_unreadable_legacy_evidence(self):
        evidence_path = self.temp / "mail" / "decision_mail.json"
        evidence_path.parent.mkdir()
        evidence_path.write_text("[]", encoding="utf-8")
        self.start(False)
        response = self.client.get(self.origin + "/api/decision-mail", headers=self.headers)
        self.assertEqual(response.json(), {})
        self.assertEqual(evidence_path.read_text(encoding="utf-8"), "[]")

    def test_browser_resolves_emailed_decision_and_clients_get_delivery_state(self):
        gate = self.temp / "allow-send"
        self.start(True, send_gate=gate)
        with connect(f"{self.ws_url}?token={self.token}") as ws:
            self.event(ws, "history_complete")
            gate.touch()
            emailed = self.event(ws, "message_update")["message"]
            self.assertIs(emailed["decision_emailed"], True)
            first_delivery = self.event(ws, "decision_mail")["data"]
        with connect(f"{self.ws_url}?token={self.token}") as ws:
            delivery = self.event(ws, "decision_mail")["data"]
            self.assertEqual(delivery, first_delivery)
            self.assertEqual(delivery["status"], "emailed")
            msg_id = delivery.pop("msg_id")
            read = self.client.get(f"{self.origin}/api/messages/{msg_id}", headers=self.headers)
            self.assertEqual(read.json(), emailed)
            ws.send(json.dumps({"type": "load_earlier", "channel": emailed["channel"], "before_id": msg_id + 1}))
            self.assertIn(emailed, self.event(ws, "history_earlier")["messages"])
            response = self.client.get(self.origin + "/api/decision-mail", headers=self.headers)
            self.assertEqual(response.json(), {str(msg_id): delivery})
            response = self.client.post(
                f"{self.origin}/api/messages/{msg_id}/resolve_decision",
                json={"choice": "Yes"}, headers=self.headers,
            )
            self.assertEqual(response.status_code, 200, response.text)
            message = self.event(ws, "message_update")["message"]
            self.assertEqual(message["metadata"], {"choices": ["Yes", "No"], "resolved": True, "chosen": "Yes"})
            self.assertIs(message["decision_emailed"], True)
