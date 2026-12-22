"""Start isolated aiChat servers without contacting Gmail."""

import re
import time
from contextlib import ExitStack

from test_readiness import ROOT, LocalServerTestCase, base_url, reserve_ports


_SERVER = """
import sys
import threading
from pathlib import Path
from unittest.mock import patch
from aichat.common import config_loader
from aichat.mail import leader_relay
from aichat.server import app as room, decision_mail_wiring, mcp_bridge

mode = {mode!r}
mailbox = "owner@example.test"
leader = "1" * 32
leader_name = "relay-leader"
original_configure = room.configure
original_load_config = config_loader.load_config
coordinator = None
fake_now = None

def install(coordinator_arg=None, relay=None):
    global coordinator
    coordinator = coordinator_arg

class FakeLeaderRelay:
    def __init__(self, registry, agents, names, **kwargs):
        assert mode == "fake" and names == [leader_name]

    def select_leader(self):
        return leader

    def select_cleanup_leader(self):
        return None

    def allows_cleanup(self, identity):
        return False

    def select_attachment_leader(self):
        return None

    def allows_attachments(self, identity):
        return False

    def wake_leader(self, identity, task_id):
        threading.Thread(target=self.work, args=(identity, task_id), daemon=True).start()

    @staticmethod
    def work(identity, task_id):
        global fake_now
        task = coordinator.claim(identity, task_id)
        assert task["ok"]
        claim = task["claim_id"]
        if task["kind"] == "check":
            reply = {{
                "message_id": "fake-inbound", "thread_id": "request-thread", "sender": mailbox,
                "subject": "Re: " + task["targets"][0]["expected_subject"], "label_ids": ["SENT"],
                "plaintext": "2: Keep the worker running.",
            }}
            assert coordinator.report(identity, claim, "replies", {{"replies": [reply]}})["ok"]
        else:
            assert coordinator.report(identity, claim, "not_found", {{}})["ok"]
            assert coordinator.start_send(identity, claim)["ok"]
            assert coordinator.report(identity, claim, "sent", {{
                "message_id": task["kind"] + "-provider-id", "thread_id": "request-thread",
            }})["ok"]
            if task["kind"] == "send":
                fake_now += 60

if mode not in ("unavailable", "invalid_html_only", "unlisted_html_only", "invalid_cleanup", "unlisted_cleanup"):
    mcp_bridge.set_decision_mail_relay = install
    leader_relay.LeaderRelay = FakeLeaderRelay
elif mode == "unavailable":
    mcp_bridge.set_decision_mail_relay = None

def load_config(root):
    return original_load_config(Path({config_root!r}))


def configure(config, session_token=""):
    global fake_now
    if mode == "invalid_reply_from":
        assert config["decision_email"]["reply_from"] == "irrelevant-private@example.test,second@example.test"
        with patch.object(decision_mail_wiring.log, "warning", wraps=decision_mail_wiring.log.warning) as warning:
            original_configure(config, session_token)
        warning.assert_called_once_with("Decision email disabled. reply_from must be one bare email address")
    elif mode in ("invalid_reply_check_seconds", "invalid_reply_check_max_age_seconds"):
        key = mode.removeprefix("invalid_")
        with patch.object(decision_mail_wiring.log, "warning", wraps=decision_mail_wiring.log.warning) as warning:
            original_configure(config, session_token)
        warning.assert_called_once_with(f"Decision email disabled. {{key}} must be a positive integer")
    else:
        original_configure(config, session_token)
    assert "aichat.mail.gmail" not in sys.modules
    room.room_settings["username"] = "Derek"
    if mode == "fake":
        assert coordinator.reply_check_seconds == 60
        assert coordinator.reply_check_max_age_seconds == 43200
        fake_now = room.time.time()
        coordinator.clock = lambda: fake_now
        room.app.state.decision_mail_store.ensure_enabled(fake_now - 2_500)
        room.store.add(
            "asker", "@Derek Select a deployment option", msg_type="decision", sender_kind="agent",
            timestamp=fake_now - 2_000, metadata={{"choices": ["Wait", "Deploy"]}},
        )
    else:
        assert room.app.state.decision_mail_runner is None
        assert room.app.state.decision_mail_store is None

room.configure = configure
config_loader.load_config = load_config
"""


class RelayStartupTests(LocalServerTestCase):
    def start(self, mode):
        with ExitStack() as stack:
            web, mcp = [listener.getsockname()[1] for listener in reserve_ports(stack, 2)]
        config_root = self.temp / "config"
        config_root.mkdir()
        base = (ROOT / "config" / "config.toml").read_text(encoding="utf-8")
        base = base.replace("allow_lan = true", "allow_lan = false").replace("auto_shutdown = true", "auto_shutdown = false")
        (config_root / "config.toml").write_text(base, encoding="utf-8")
        local = ['[decision_email]', 'recipient = "owner@example.test"']
        if mode != "disabled":
            local.append("enabled = true")
        if mode != "missing":
            local.append('gmail_leaders = ["relay-leader"]')
        if mode == "invalid_reply_from":
            local.append('reply_from = "irrelevant-private@example.test,second@example.test"')
        if mode == "invalid_reply_check_seconds":
            local.append("reply_check_seconds = true")
        if mode == "invalid_reply_check_max_age_seconds":
            local.append("reply_check_max_age_seconds = 0")
        if mode == "fake":
            local.append("reply_check_seconds = 60")
            local.append("reply_check_max_age_seconds = 43200")
        if mode == "invalid_html_only":
            local.append('gmail_html_only_leaders = "relay-leader"')
        if mode == "unlisted_html_only":
            local.append('gmail_html_only_leaders = ["different-leader"]')
        if mode == "invalid_cleanup":
            local.append('gmail_cleanup_leaders = "relay-leader"')
        if mode == "unlisted_cleanup":
            local.append('gmail_cleanup_leaders = ["different-leader"]')
        (config_root / "config.local.toml").write_text("\n".join(local) + "\n", encoding="utf-8")
        before_run = _SERVER.format(mode=mode, config_root=str(config_root))
        server = self.start_server("gmail", web, mcp, before_run=before_run)
        self.wait_for_readiness(web, server, 200)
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

    def test_enabled_without_explicit_leader_names_starts_with_decision_email_off(self):
        self.start("missing")
        self.assertEqual(self.get("/api/decision-mail"), {})
        self.assertFalse((self.temp / "gmail" / "decision_mail.json").exists())

    def test_bridge_unavailable_leaves_decision_email_off(self):
        self.start("unavailable")
        self.assertEqual(self.get("/api/decision-mail"), {})
        self.assertFalse((self.temp / "gmail" / "decision_mail.json").exists())

    def test_invalid_local_reply_from_leaves_decision_email_off(self):
        self.start("invalid_reply_from")
        self.assertEqual(self.get("/api/decision-mail"), {})
        self.assertFalse((self.temp / "gmail" / "decision_mail.json").exists())

    def test_boolean_local_reply_check_interval_leaves_decision_email_off(self):
        self.start("invalid_reply_check_seconds")
        self.assertEqual(self.get("/api/decision-mail"), {})
        self.assertFalse((self.temp / "gmail" / "decision_mail.json").exists())

    def test_zero_local_reply_check_max_age_leaves_decision_email_off(self):
        self.start("invalid_reply_check_max_age_seconds")
        self.assertEqual(self.get("/api/decision-mail"), {})
        self.assertFalse((self.temp / "gmail" / "decision_mail.json").exists())

    def test_html_only_setting_requires_a_list(self):
        self.start("invalid_html_only")
        self.assertEqual(self.get("/api/decision-mail"), {})
        self.assertFalse((self.temp / "gmail" / "decision_mail.json").exists())

    def test_html_only_setting_requires_allowlisted_names(self):
        self.start("unlisted_html_only")
        self.assertEqual(self.get("/api/decision-mail"), {})
        self.assertFalse((self.temp / "gmail" / "decision_mail.json").exists())

    def test_invalid_local_cleanup_leaders_leave_decision_email_off(self):
        self.start("invalid_cleanup")
        self.assertEqual(self.get("/api/decision-mail"), {})

    def test_unlisted_cleanup_leaders_leave_decision_email_off(self):
        self.start("unlisted_cleanup")
        self.assertEqual(self.get("/api/decision-mail"), {})

    def test_production_wiring_with_local_interval_receives_and_resolves_fake_leader_reply(self):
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
