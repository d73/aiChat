"""Start isolated dChatroom servers without contacting Gmail."""

import json
import re
import time
from contextlib import ExitStack

from test_readiness import ROOT, LocalServerTestCase, base_url, reserve_ports


_SERVER = """
import sys
import threading
from pathlib import Path
from unittest.mock import patch
from dchatroom.common import config_loader
from dchatroom.mail import leader_relay
from dchatroom.server import app as room, mcp_bridge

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
        assert mode in ("fake", "fake_saved") and names == [leader_name]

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
        with patch.object(room.log, "warning", wraps=room.log.warning) as warning:
            original_configure(config, session_token)
        warning.assert_called_once_with("Decision email disabled. reply_from must be one bare email address")
    elif mode == "invalid_reply_check_seconds":
        assert config["decision_email"]["reply_check_seconds"] is True
        with patch.object(room.log, "warning", wraps=room.log.warning) as warning:
            original_configure(config, session_token)
        warning.assert_called_once_with("Decision email disabled. reply_check_seconds must be a positive integer")
    else:
        original_configure(config, session_token)
    assert "dchatroom.mail.gmail" not in sys.modules
    room.room_settings["username"] = "Derek"
    if mode in ("fake", "fake_saved"):
        assert coordinator.get_reply_check_seconds() == (60 if mode == "fake" else 95)
        fake_now = room.time.time()
        coordinator.clock = lambda: fake_now
        room.app.state.decision_mail_runner.interval = 0.1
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
        config_root.mkdir(exist_ok=True)
        base = (ROOT / "config.toml").read_text(encoding="utf-8")
        base = base.replace("allow_lan = true", "allow_lan = false").replace("auto_shutdown = true", "auto_shutdown = false")
        (config_root / "config.toml").write_text(base, encoding="utf-8")
        local = ['[decision_email]', 'recipient = "owner@example.test"']
        if mode not in ("disabled", "settings"):
            local.append("enabled = true")
        if mode != "missing":
            local.append('gmail_leaders = ["relay-leader"]')
        if mode == "invalid_reply_from":
            local.append('reply_from = "irrelevant-private@example.test,second@example.test"')
        if mode == "invalid_reply_check_seconds":
            local.append("reply_check_seconds = true")
        if mode == "fake":
            local.append("reply_check_seconds = 60")
        if mode in ("fake_saved", "settings"):
            local.append("reply_check_seconds = 95")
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
        return server

    def get(self, route):
        response = self.client.get(self.origin + route, headers=self.headers)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_disabled_startup_does_not_open_credentials(self):
        self.start("disabled")
        self.assertEqual(self.get("/api/decision-mail"), {})
        self.assertEqual(self.get("/api/settings")["decision_email_reply_check"], {
            "effective_seconds": 900, "saved_minutes": None, "can_edit": True,
        })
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
        msg_id = self.wait_for_delivery("resolved_via_email")
        card = self.get(f"/api/messages/{msg_id}")
        self.assertEqual(card["metadata"], {"choices": ["Wait", "Deploy"], "chosen": "Deploy", "resolved": True})
        channel = self.get("/api/messages?channel=general")
        replies = [msg for msg in channel if msg.get("reply_to") == msg_id]
        self.assertEqual(len(replies), 1)
        self.assertEqual(
            (replies[0]["sender"], replies[0]["sender_kind"], replies[0]["text"]),
            ("Derek", "human", "@asker Deploy\n\nKeep the worker running."),
        )

    def wait_for_delivery(self, status):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            delivery = self.get("/api/decision-mail")
            matches = [msg_id for msg_id, value in delivery.items() if value["status"] == status]
            if matches:
                self.assertEqual(len(matches), 1)
                return int(matches[0])
            time.sleep(0.05)
        self.fail(f"Expected delivery status {status!r}. Last delivery state was {delivery!r}")

    def test_operator_save_applies_to_pending_mail_and_survives_restart(self):
        server = self.start("fake_saved")
        msg_id = self.wait_for_delivery("emailed")
        key = "decision_email_reply_check"
        save = self.origin + "/api/settings/decision-email-reply-check"
        self.assertEqual(self.get("/api/settings")[key], {
            "effective_seconds": 95, "saved_minutes": None, "can_edit": True,
        })
        non_operator = {**self.headers, "X-Agent-Token": "test-agent"}
        response = self.client.get(self.origin + "/api/settings", headers=non_operator)
        self.assertFalse(response.json()[key]["can_edit"])
        response = self.client.post(save, headers=non_operator, json={"minutes": 1})
        self.assertEqual((response.status_code, response.json()["code"]), (403, "operator_required"))
        for value in (None, "", "1", True, 0, -1, 1.25, 2**53):
            with self.subTest(value=value):
                response = self.client.post(save, headers=self.headers, json={"minutes": value})
                self.assertEqual((response.status_code, response.json()["code"]), (400, "invalid_minutes"))
        self.assertEqual(self.get("/api/settings")[key]["effective_seconds"], 95)
        response = self.client.post(save, headers=self.headers, json={"minutes": 1})
        self.assertEqual(response.status_code, 200, response.text)
        saved = {"effective_seconds": 60, "saved_minutes": 1, "can_edit": True}
        self.assertEqual(response.json(), {key: saved})
        self.assertEqual(self.wait_for_delivery("resolved_via_email"), msg_id)
        path = self.temp / "gmail" / "settings.json"
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["decision_email_reply_check_minutes"], 1)
        self.stop_server(server[0])
        restarted = self.start("settings")
        self.assertEqual(self.get("/api/settings")[key], saved)
        self.stop_server(restarted[0])
        path.unlink()
        self.start("settings")
        self.assertEqual(self.get("/api/settings")[key], {
            "effective_seconds": 95, "saved_minutes": None, "can_edit": True,
        })
