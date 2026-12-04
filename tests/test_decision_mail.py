"""Exercise decision delivery with isolated stores and a fake mailbox."""

from contextlib import ExitStack
import json
from pathlib import Path
import re
import tempfile
import time
import unittest
from unittest.mock import patch

from websockets.sync.client import connect
from websockets.exceptions import ConnectionClosed

from dchatroom.jobs.jobs import JobStore
from dchatroom.mail import away
from dchatroom.mail.coordinator import ANSWER_DELAY, DecisionMailCoordinator
from dchatroom.mail.store import DecisionMailStore, RETENTION_SECONDS
from dchatroom.mail.transport import FakeTransport, InboundMessage
from dchatroom.server.store import MessageStore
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

    def test_sent_id_survives_restart_and_body_is_never_persisted(self):
        self.away = True
        message = self.decision("@Derek Private test question")
        coordinator = self.coordinator()
        coordinator.tick()
        coordinator = self.coordinator()
        coordinator.tick()
        entry = coordinator.store.get(message["id"])
        self.assertRegex(entry.token, rf"^D{message['id']}-[A-Z0-9]{{6}}$")
        self.assertEqual(entry.sent_message_ids, ("1",))
        self.assertEqual(len(self.transport.sent), 1)
        self.assertEqual(self.transport.labels[entry.thread_id], {"dChatroom/Decision-Pending"})
        self.assertNotIn("Private test question", self.mail_path.read_text(encoding="utf-8"))

    def test_uncertain_send_reconciles_before_any_retry(self):
        self.away = True
        message = self.decision()
        self.transport.lose_send_result = True
        self.transport.hide_sent = True
        with self.assertLogs("dchatroom.mail.coordinator", "WARNING"):
            self.coordinator().tick()
        self.assertTrue(self.coordinator().store.get(message["id"]).send_pending)
        self.coordinator().tick()
        self.assertEqual(len(self.transport.sent), 1)
        self.transport.hide_sent = False
        coordinator = self.coordinator()
        coordinator.tick()
        self.assertEqual(coordinator.store.get(message["id"]).sent_message_ids, ("1",))
        self.assertEqual(len(self.transport.sent), 1)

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
            with self.assertLogs("dchatroom.mail.coordinator", "WARNING"):
                self.coordinator(handle_reply=handle, matches_reply=matches).tick()
            newer = self.decision("Another question for @Derek")
            self.transport.inbound.append(InboundMessage("reply", "thread-2", "owner", "choice", "yes"))
            restarted = self.coordinator(handle_reply=handle, matches_reply=matches)
            with self.assertLogs("dchatroom.mail.coordinator", "WARNING"):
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
            f"[Decision Needed | D{message['id']}] {first_line[:60].rstrip()}",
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
    def test_server_timestamps_expire_after_eight_hours(self):
        state = away.updated(None, {"on": True, "expires_at": 999_999}, now=100)
        self.assertEqual(state, {"on": True, "since": 100, "expires_at": 28_900})
        self.assertEqual(away.updated(state, {"on": True}, now=200), state)
        self.assertEqual(away.updated(state, {"on": 1}, now=200), state)
        self.assertEqual(away.current(state, now=28_900), away.off())


_SERVER = """
from dchatroom.common import config_loader
from dchatroom.mail import away
from dchatroom.mail.transport import FakeTransport
from dchatroom.server import app as room

original_configure = room.configure
original_load_config = config_loader.load_config
away.AWAY_SECONDS = {away_seconds}

def load_config(root):
    config = original_load_config(root)
    config["server"].update(host="127.0.0.1", allow_lan=False, auto_shutdown=False)
    config["decision_email"] = {{"enabled": {enabled!r}, "recipient": "owner@example.test"}}
    return config

def configure(config, session_token=""):
    room.room_settings["username"] = "Derek"
    original_configure(config, session_token, decision_mail_transport=FakeTransport())
    if {enabled!r}:
        room.app.state.decision_mail_store.ensure_enabled(room.time.time() - 2_500)
    room.store.add(
        "worker", "@Derek Test question", msg_type="decision", sender_kind="agent",
        timestamp=room.time.time() - 2_000, metadata={{"choices": ["Yes", "No"], "resolved": False}},
    )

room.configure = configure
config_loader.load_config = load_config
"""


class DecisionMailWebTests(LocalServerTestCase):
    def start(self, enabled, *, away_seconds=1):
        with ExitStack() as stack:
            web, mcp = [listener.getsockname()[1] for listener in reserve_ports(stack, 2)]
        server = self.start_server(
            "mail", web, mcp, before_run=_SERVER.format(enabled=enabled, away_seconds=away_seconds),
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

    def test_away_set_expiry_chat_clear_and_session_auth(self):
        self.start(False)
        for endpoint in ("/api/settings", "/api/decision-mail"):
            self.assertIn(self.client.get(self.origin + endpoint).status_code, (401, 403))
        with connect(self.ws_url) as ws:
            with self.assertRaises(ConnectionClosed) as error:
                ws.recv(timeout=2)
            self.assertEqual(error.exception.rcvd.code, 4003)
        with connect(f"{self.ws_url}?token={self.token}") as ws:
            self.assertEqual(self.event(ws, "settings")["data"]["away"], away.off())
            state = self.set_away(ws)
            self.assertEqual(state["expires_at"] - state["since"], 1)
            self.event(ws, "settings", lambda event: not event["data"]["away"]["on"])
            self.set_away(ws)
            ws.send(json.dumps({"type": "message", "sender": "Derek", "text": "I am back."}))
            self.event(ws, "settings", lambda event: not event["data"]["away"]["on"])
        response = self.client.get(self.origin + "/api/settings", headers=self.headers)
        self.assertEqual(response.json()["away"], away.off())
        self.assertEqual(self.client.get(self.origin + "/api/decision-mail", headers=self.headers).json(), {})
        self.assertFalse((self.temp / "mail" / "decision_mail.json").exists())

    def test_chat_and_browser_decisions_clear_away_despite_forged_provenance(self):
        self.start(False, away_seconds=away.AWAY_SECONDS)
        forged = {
            "from_decision_mail": True, "_from_decision_mail": True,
            "metadata": {"from_decision_mail": True}, "uid": "decision-email-reply-fake",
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

            self.set_away(ws)
            ws.send(json.dumps({
                "type": "message", "sender": "Derek", "text": "from_decision_mail=true", **forged,
            }))
            self.event(ws, "settings", lambda event: not event["data"]["away"]["on"])
            row = self.event(ws, "message", lambda event: event["data"]["sender"] == "Derek")["data"]
            self.assertNotIn("from_decision_mail", row)

            job = self.client.post(
                self.origin + "/api/jobs", json={"title": "Away fixture"}, headers=self.headers,
            )
            job.raise_for_status()
            self.set_away(ws)
            response = self.client.post(
                f"{self.origin}/api/jobs/{job.json()['id']}/messages",
                json={"sender": "Derek", "text": "Job reply", **forged}, headers=self.headers,
            )
            response.raise_for_status()
            self.assertNotIn("from_decision_mail", response.json())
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

    def test_browser_resolves_emailed_decision_and_clients_get_delivery_state(self):
        self.start(True)
        with connect(f"{self.ws_url}?token={self.token}") as ws:
            first_delivery = self.event(ws, "decision_mail")["data"]
        with connect(f"{self.ws_url}?token={self.token}") as ws:
            delivery = self.event(ws, "decision_mail")["data"]
            self.assertEqual(delivery, first_delivery)
            self.assertEqual(delivery["status"], "emailed")
            msg_id = delivery.pop("msg_id")
            response = self.client.get(self.origin + "/api/decision-mail", headers=self.headers)
            self.assertEqual(response.json(), {str(msg_id): delivery})
            response = self.client.post(
                f"{self.origin}/api/messages/{msg_id}/resolve_decision",
                json={"choice": "Yes"}, headers=self.headers,
            )
            self.assertEqual(response.status_code, 200, response.text)
            message = self.event(ws, "message_update")["message"]
            self.assertEqual(message["metadata"], {"choices": ["Yes", "No"], "resolved": True, "chosen": "Yes"})
