"""Start isolated dChatroom servers without contacting Gmail."""

import re
import time
from contextlib import ExitStack

from test_readiness import LocalServerTestCase, base_url, reserve_ports


_SERVER = """
from pathlib import Path
from dchatroom.common import config_loader
from dchatroom.mail import gmail
from dchatroom.mail.transport import FakeTransport, InboundMessage
from dchatroom.server import app as room

mode = {mode!r}
gmail.CREDENTIALS_PATH = Path({credentials_path!r})
mailbox = "owner@example.test"
original_configure = room.configure
original_load_config = config_loader.load_config

class FakeGmail(FakeTransport):
    address = mailbox

    def send(self, to, subject, text, html, thread_id=None, in_reply_to=None):
        ref = super().send(to, subject, text, html, thread_id, in_reply_to)
        if thread_id is None:
            self.inbound.append(InboundMessage(
                "fake-inbound", ref.thread_id, mailbox, subject,
                "2: Keep the worker running.", "<reply@example.test>",
            ))
        return ref

    def close(self):
        pass

if mode in ("fake", "mismatch"):
    gmail.GmailTransport.from_file = lambda path: FakeGmail()
elif mode == "disabled":
    def forbidden(path):
        raise AssertionError("Disabled decision mail attempted to open credentials")
    gmail.GmailTransport.from_file = forbidden

def load_config(root):
    config = original_load_config(root)
    config["server"].update(host="127.0.0.1", allow_lan=False, auto_shutdown=False)
    recipient = "other@example.test" if mode == "mismatch" else mailbox
    config["decision_email"] = {{"enabled": mode != "disabled", "recipient": recipient}}
    return config

def configure(config, session_token=""):
    original_configure(config, session_token)
    room.room_settings["username"] = "Derek"
    if mode == "fake":
        room.app.state.decision_mail_store.ensure_enabled(room.time.time() - 2_500)
        room.store.add(
            "asker", "@Derek Select a deployment option", msg_type="decision", sender_kind="agent",
            timestamp=room.time.time() - 2_000, metadata={{"choices": ["Wait", "Deploy"]}},
        )
    else:
        assert room.app.state.decision_mail_runner is None
        assert room.app.state.decision_mail_store is None

room.configure = configure
config_loader.load_config = load_config
"""


class GmailStartupTests(LocalServerTestCase):
    def start(self, mode):
        with ExitStack() as stack:
            web, mcp = [listener.getsockname()[1] for listener in reserve_ports(stack, 2)]
        path = self.temp / "secrets" / "gmail.env"
        before_run = _SERVER.format(mode=mode, credentials_path=str(path))
        server = self.start_server("gmail", web, mcp, before_run=before_run)
        self.wait_for_readiness(web, server, 200)
        self.log_path = server[1]
        self.origin = base_url(web)
        page = self.client.get(self.origin)
        self.assertEqual(page.status_code, 200)
        token = re.search(r'window\.__SESSION_TOKEN__="([^"]+)"', page.text)
        self.assertIsNotNone(token)
        self.headers = {"X-Session-Token": token[1]}

    def get(self, route):
        response = self.client.get(self.origin + route, headers=self.headers)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_disabled_startup_does_not_open_credentials(self):
        self.start("disabled")
        self.assertEqual(self.get("/api/decision-mail"), {})
        self.assertFalse((self.temp / "gmail" / "decision_mail.json").exists())

    def test_enabled_without_credentials_starts_with_decision_email_off(self):
        self.start("missing")
        self.assertEqual(self.get("/api/decision-mail"), {})
        self.assertFalse((self.temp / "gmail" / "decision_mail.json").exists())
        output = self.log_path.read_text(encoding="utf-8", errors="replace")
        self.assertIn("Decision email disabled. Gmail credentials could not be read", output)
        self.assertIn(str(self.temp / "secrets" / "gmail.env"), output)

    def test_mailbox_mismatch_starts_with_decision_email_off(self):
        self.start("mismatch")
        self.assertEqual(self.get("/api/decision-mail"), {})
        self.assertFalse((self.temp / "gmail" / "decision_mail.json").exists())
        output = self.log_path.read_text(encoding="utf-8", errors="replace")
        self.assertIn("The configured recipient must match the Gmail account", output)

    def test_production_wiring_receives_and_resolves_fake_gmail_reply(self):
        self.start("fake")
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            delivery = self.get("/api/decision-mail")
            resolved = [msg_id for msg_id, value in delivery.items() if value["status"] == "resolved_via_email"]
            if resolved:
                break
            time.sleep(0.05)
        else:
            self.fail(f"Fake Gmail reply did not resolve. Last delivery state was {delivery!r}")
        self.assertEqual(len(resolved), 1)
        msg_id = int(resolved[0])
        card = self.get(f"/api/messages/{msg_id}")
        self.assertEqual(card["metadata"], {"choices": ["Wait", "Deploy"], "chosen": "Deploy", "resolved": True})
        channel = self.get("/api/messages?channel=general")
        replies = [msg for msg in channel if msg.get("reply_to") == msg_id]
        self.assertEqual(len(replies), 1)
        self.assertEqual(
            (replies[0]["sender"], replies[0]["sender_kind"], replies[0]["text"]),
            ("Derek", "human", "@asker Deploy\n\nKeep the worker running."),
        )
