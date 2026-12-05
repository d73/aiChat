"""Exercise a built release with real MCP sessions and a fake Gmail connector."""

import asyncio
from base64 import b64decode
from hashlib import sha256
import json
import re
import time
import tomllib
import unittest
from contextlib import ExitStack
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from dchatroom.server.agents import take_identity_trigger
from dchatroom.server.registry import RuntimeRegistry
from tools import build_release
import test_readiness
from test_decision_mail_mcp import FakeConnector, TO, sent_content
from test_readiness import LocalServerTestCase, base_url, reserve_ports


PNG_FIXTURE = b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+j6Y4AAAAASUVORK5CYII=")
UPLOAD_NAME = "b" * 32 + ".png"

_SERVER = """
import time
from dchatroom.common import config_loader
from dchatroom.mail import relay
from dchatroom.server import app as room

original_load = config_loader.load_config
original_configure = room.configure

def load_config(root):
    config = original_load(root)
    config["server"].update(host="127.0.0.1", allow_lan=False, auto_shutdown=False)
    return config

def configure(config, session_token=""):
    original_configure(config, session_token)
    room.room_settings["username"] = "Derek"
    now = time.time()
    room.app.state.decision_mail_store.ensure_enabled(now - 3_000)
    room.app.state.decision_mail_runner.interval = 0.2
    relay.FAST_CHECK_SECONDS = 0.1
    attachments = None
    if attachment_png:
        room.store.upload_dir.mkdir(parents=True, exist_ok=True)
        (room.store.upload_dir / upload_name).write_bytes(attachment_png)
        attachments = [{"url": "/uploads/" + upload_name, "name": "Review preview.png",
                        "size": len(attachment_png), "kind": "image", "media_type": "image/png"}]
    card = room.store.add(
        "asker", "@Derek Pick a deployment window", msg_type="decision", sender_kind="agent",
        timestamp=now - 2_000, metadata={"choices": ["Wait", "Deploy"]}, attachments=attachments,
    )
    if attachment_png:
        room.jobs.create("Deployment review", "", "general", "Derek", source_msg_id=card["id"], status="done")

config_loader.load_config = load_config
room.configure = configure
"""


@unittest.skipUnless(find_spec("dchatroom.mail.relay"), "Requires the merged relay coordinator")
class PackagedDecisionMailMcpTests(LocalServerTestCase):
    def tool(self, action, actor, **arguments):
        async def call():
            headers = {"Authorization": f"Bearer {actor['token']}"} if actor else {}
            async with asyncio.timeout(8), httpx.AsyncClient(headers=headers, trust_env=False) as client:
                async with streamable_http_client(f"{base_url(self.mcp)}/mcp", http_client=client) as transport:
                    async with ClientSession(*transport[:2]) as session:
                        await session.initialize()
                        result = await session.call_tool(f"decision_mail_{action}", arguments)
                        self.assertFalse(result.isError, result.content)
                        self.assertEqual(len(result.content), 1, result.content)
                        return json.loads(result.content[0].text)

        return asyncio.run(call())

    def take_wake(self):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            wake = take_identity_trigger(self.data, self.leader["identity_id"])
            if wake is not None:
                prompt = json.loads(wake)["prompt"]
                task = re.search(r"decision_mail_claim\(task_id='([0-9a-f]+)'\)", prompt)
                self.assertIsNotNone(task)
                self.assertNotIn(self.recipient, prompt)
                self.assertNotIn(self.expected_sender, prompt)
                return task[1]
            time.sleep(0.05)
        self.fail("No decision mail wake arrived for the configured leader")

    def start_release(self, recipient, reply_from, *, attached=False):
        self.recipient = recipient
        self.expected_sender = reply_from if reply_from is not None else recipient
        output = Path(build_release.build())
        try:
            with ZipFile(output) as archive:
                names = archive.namelist()
                obsolete = (
                    "/dchatroom/mail/gmail.py", "/tools/gmail_auth.py",
                    "/secrets/gmail.env", "/secrets/gmail.env.example",
                )
                self.assertFalse(any(name.endswith(obsolete) for name in names))
                self.assertEqual(sum(name.endswith("/dchatroom/mail/attachments.py") for name in names), 1)
                self.assertEqual(sum(name.endswith("/dchatroom/mail/decision_email.html") for name in names), 1)
                self.assertEqual(sum(name.endswith("/dchatroom/mail/subjects.py") for name in names), 1)
                archive.extractall(self.temp)
            checkout = self.temp / output.stem
        finally:
            output.unlink()

        settings = tomllib.loads((checkout / "config" / "config.toml").read_text(encoding="utf-8"))
        self.assertFalse(settings["decision_email"]["enabled"])
        self.data = self.temp / "relay"
        self.data.mkdir()
        registry = RuntimeRegistry(data_dir=str(self.data))
        registry.seed({"codex": {}})
        self.leader = registry.register("codex", requested_name="relay-leader")
        self.worker = registry.register("codex", requested_name="relay-worker")
        registry.set_leader_authority(self.leader["name"], self.leader["identity_id"], True)
        (self.data / "roles.json").write_text(json.dumps({self.leader["name"]: "leader"}), encoding="utf-8")
        local = [
            "[decision_email]", "enabled = true", f"recipient = {json.dumps(recipient)}",
            f"gmail_leaders = [{json.dumps(self.leader['name'])}]",
        ]
        if reply_from is not None:
            local.append(f"reply_from = {json.dumps(reply_from)}")
        if attached:
            local.extend(f"gmail_{role}_leaders = [{json.dumps(self.leader['name'])}]"
                         for role in ("attachment", "cleanup"))
        (checkout / "config.local.toml").write_text("\n".join(local) + "\n", encoding="utf-8")
        with ExitStack() as stack:
            self.web, self.mcp = (listener.getsockname()[1] for listener in reserve_ports(stack, 2))
        png = PNG_FIXTURE if attached else None
        bootstrap = f"attachment_png = {png!r}\nupload_name = {UPLOAD_NAME!r}\n" + _SERVER
        with patch.object(test_readiness, "ROOT", checkout):
            server = self.start_server("relay", self.web, self.mcp, before_run=bootstrap)
        self.wait_for_readiness(self.web, server, 200)
        self.origin = base_url(self.web)
        page = self.client.get(self.origin)
        self.assertEqual(page.status_code, 200)
        token = re.search(r'window\.__SESSION_TOKEN__="([^"]+)"', page.text)
        self.assertIsNotNone(token)
        self.headers = {"X-Session-Token": token[1]}

    def fake_send(self, connector, claim):
        self.assertEqual(connector.search_sent(claim["sent_marker"], limit=20), [])
        claim_id = claim["claim_id"]
        self.assertTrue(self.tool("report", self.leader, claim_id=claim_id, kind="not_found", payload={})["ok"])
        self.assertTrue(self.tool("start_send", self.leader, claim_id=claim_id)["ok"])
        result = connector.send_email(
            to=claim["to"], subject=claim["subject"], response_fields=["id", "thread_id"],
            reply_message_id=claim["reply_message_id"],
            attachments=[{
                "content": f"sha256:{record['sha256']}:{record['path']}",
                "filename": record["filename"], "mimeType": record["mime_type"],
            } for record in claim.get("attachments", [])],
            payload={"mime_type": "multipart/alternative", "parts": [
                {"mime_type": "text/plain", "body": {"content": claim["text"]}},
                {"mime_type": "text/html", "body": {"content": claim["html"]}},
            ]},
        )
        self.assertTrue(self.tool("report", self.leader, claim_id=claim_id, kind="sent", payload={
            "message_id": result["id"], "thread_id": result["thread_id"],
        })["ok"])
        return result

    def test_packaged_relay_with_real_mcp_auth_and_both_reply_paths(self):
        self.verify_reply_paths(TO)

    def test_packaged_alias_routes_native_and_legacy_detached_replies_and_validates_from(self):
        self.verify_reply_paths("owner+decisions@example.test", reply_from=TO)

    def test_packaged_attachment_is_one_regular_png_and_native_reply_resolves(self):
        self.start_release(TO, None, attached=True)
        self.assertFalse(self.tool("claim", self.leader, task_id="unknown")["ok"])
        task_id = self.take_wake()
        rejected = self.tool("claim", self.worker, task_id=task_id)
        self.assertFalse(rejected["ok"])
        self.assertNotIn("attachments", rejected)
        request = self.tool("claim", self.leader, task_id=task_id)
        record, = request["attachments"]
        self.assertEqual(record, {
            "path": str((self.temp / "relay-uploads" / UPLOAD_NAME).resolve()),
            "filename": "Review_preview.png", "size": len(PNG_FIXTURE),
            "sha256": sha256(PNG_FIXTURE).hexdigest(), "mime_type": "image/png",
        })
        self.assertIn("sha256:<sha256>:<absolute path>", request["instructions"])
        self.assertIn("regular, non-inline attachments", request["instructions"])
        self.assertIn(
            "Send one Gmail message using only the supplied recipient, subject, "
            "the supplied text/plain and text/html alternatives, and all verified PNGs",
            request["instructions"],
        )
        self.assertIn("Attached: Review_preview.png", request["text"])
        self.assertIn("Attached: Review_preview.png", request["html"])
        self.assertNotIn("mailto:", request["html"])
        self.assertRegex(request["subject"], r"^#general job \d+ - Pick a deployment window$")
        connector = FakeConnector()
        sent = self.fake_send(connector, request)
        self.assertEqual(len(connector.outbox), 1)
        self.assertEqual(connector.attachment_batches, [[("Review_preview.png", PNG_FIXTURE)]])
        check = self.tool("claim", self.leader, task_id=self.take_wake())
        self.assertEqual(check["kind"], "check")
        self.assertNotIn("attachments", check)
        reply = sent_content(
            "native-choice", sent["thread_id"],
            "2\nDeploy tonight\n\nOn Tue, dChatroom wrote:\n> " + request["sent_marker"],
        )
        reply["subject"] = f"Re: {request['subject']}"
        connector.visible.append(reply)
        self.assertTrue(self.tool("report", self.leader, claim_id=check["claim_id"], kind="replies", payload={
            "replies": [{**reply, "sender": TO}],
        })["ok"])
        confirmation = self.tool("claim", self.leader, task_id=self.take_wake())
        self.assertEqual(confirmation["kind"], "confirm")
        self.assertNotIn("attachments", confirmation)
        self.assertEqual(confirmation["reply_message_id"], "native-choice")
        self.assertIn('Applied: Option 2 ("Deploy") + posted your note', confirmation["text"])
        acknowledged = self.fake_send(connector, confirmation)
        self.assertEqual(acknowledged["thread_id"], sent["thread_id"])
        cleanup = self.tool("claim", self.leader, task_id=self.take_wake())
        self.assertEqual(cleanup["kind"], "archive_request")
        self.assertEqual(cleanup["expected_subject"], request["subject"])
        self.assertEqual(cleanup["message_id"], sent["id"])
        evidence = {
            "message_id": sent["id"], "thread_id": sent["thread_id"], "sender": TO,
            "subject": request["subject"], "plaintext": request["text"], "label_ids": ["SENT", "INBOX"],
            "action": "archive_request",
        }
        self.assertFalse(self.tool("report", self.leader, claim_id=cleanup["claim_id"], kind="cleanup_evidence",
                                   payload={**evidence, "subject": confirmation["subject"]})["ok"])
        authorized = self.tool("report", self.leader, claim_id=cleanup["claim_id"], kind="cleanup_evidence",
                               payload=evidence)
        self.assertEqual(authorized["status"], "authorized")
        self.assertTrue(self.tool("report", self.leader, claim_id=cleanup["claim_id"], kind="cleanup_result",
                                  payload={"message_id": sent["id"], "action": "archive_request",
                                           "status": "applied"})["ok"])
        state = self.client.get(self.origin + "/api/decision-mail", headers=self.headers).json()
        card_id, = state
        self.assertEqual(state[card_id]["status"], "resolved_via_email")
        card = self.client.get(f"{self.origin}/api/messages/{card_id}", headers=self.headers).json()
        self.assertEqual(card["metadata"]["chosen"], "Deploy")
        response = self.client.get(self.origin + "/api/messages?channel=general", headers=self.headers)
        self.assertEqual(response.status_code, 200, response.text)
        replies = [msg["text"] for msg in response.json() if msg.get("reply_to") == int(card_id)]
        self.assertEqual(replies, ["@asker Deploy\n\nDeploy tonight"])
        tracking = (self.data / "decision_mail.json").read_text(encoding="utf-8")
        self.assertNotIn(UPLOAD_NAME, tracking)

    def verify_reply_paths(self, recipient, *, reply_from=None):
        self.start_release(recipient, reply_from)
        self.assertFalse(self.tool("claim", self.leader, task_id="unknown")["ok"])
        task_id = self.take_wake()
        self.assertFalse(self.tool("claim", None, task_id=task_id)["ok"])
        self.assertFalse(self.tool("claim", self.worker, task_id=task_id)["ok"])
        request = self.tool("claim", self.leader, task_id=task_id)
        self.assertEqual(request["kind"], "send")
        self.assertIn(request["sent_marker"], request["text"].splitlines())
        self.assertNotIn("mailto:", request["html"])
        self.assertNotIn("reply_to", request)
        self.assertNotIn("Reply-To", request["instructions"])
        connector = FakeConnector(recipient=recipient)
        sent = self.fake_send(connector, request)
        self.assertEqual(connector.recipients, [recipient])

        check = self.tool("claim", self.leader, task_id=self.take_wake())
        self.assertEqual(check["kind"], "check")
        target, = check["targets"]
        self.assertEqual(target["thread_id"], sent["thread_id"])
        self.assertEqual(check["expected_sender"], self.expected_sender)
        self.assertIn(sent["id"], target["known_message_ids"])
        native = sent_content("native-reply", sent["thread_id"], "Three weeks is too long.")
        native["subject"] = f"Re: {request['subject']}"
        detached = sent_content("detached-reply", "detached-thread", f"2: deploy tonight\nRef: {target['token']}")
        detached["subject"] = "Edited draft subject"
        connector.visible.extend([native, detached])
        replies = [
            *connector.read_thread(target["thread_id"], limit=20),
            *connector.search_sent(target["token"], limit=20),
        ]
        payload = {"replies": [{**message, "sender": self.expected_sender} for message in replies]}
        if reply_from is not None:
            inbox_only = sent_content("inbox", "detached-inbox", f"1\nRef: {target['token']}", labels=["INBOX"])
            self.assertFalse(self.tool("report", self.leader, claim_id=check["claim_id"], kind="replies", payload={
                "replies": [{**inbox_only, "sender": reply_from}],
            })["ok"])
            payload["replies"][:0] = [
                {**sent_content("wrong-from", sent["thread_id"], "Unauthorised comment"), "sender": recipient},
                {**sent_content("other-plus-tag", "wrong-thread", f"1\nRef: {target['token']}"),
                 "sender": "owner+other@example.test"},
            ]
        self.assertTrue(self.tool("report", self.leader, claim_id=check["claim_id"], kind="replies", payload=payload)["ok"])
        self.assertFalse(self.tool("report", self.leader, claim_id=check["claim_id"], kind="replies", payload=payload)["ok"])

        confirmations = {}
        for _ in range(2):
            claim = self.tool("claim", self.leader, task_id=self.take_wake())
            self.assertEqual(claim["kind"], "confirm")
            self.assertIn(claim["sent_marker"], claim["text"].splitlines())
            self.assertIn("dChatroom-Confirm: D", claim["html"])
            self.assertIn("dChatroom-Confirm: D", claim["text"].splitlines()[-1])
            if claim["reply_message_id"] == "detached-reply":
                self.assertEqual(claim["label_thread_id"], sent["thread_id"])
                self.assertEqual(claim["subject"], "Re: Edited draft subject")
            else:
                self.assertIn("Posted your reply to #general", claim["text"])
                self.assertEqual(claim["subject"], f"Re: {request['subject']}")
            confirmations[claim["reply_message_id"]] = self.fake_send(connector, claim)
        self.assertEqual(confirmations["native-reply"]["thread_id"], sent["thread_id"])
        self.assertEqual(confirmations["detached-reply"]["thread_id"], "detached-thread")
        self.assertEqual(len(connector.outbox), 3)
        self.assertEqual(connector.recipients[1:], [recipient, recipient])

        state = self.client.get(self.origin + "/api/decision-mail", headers=self.headers)
        self.assertEqual(state.status_code, 200, state.text)
        card_id, = state.json()
        self.assertEqual(state.json()[card_id]["status"], "resolved_via_email")
        response = self.client.get(self.origin + "/api/messages?channel=general", headers=self.headers)
        self.assertEqual(response.status_code, 200, response.text)
        replies = [msg["text"] for msg in response.json() if msg.get("reply_to") == int(card_id)]
        self.assertEqual(replies, ["@asker Three weeks is too long.", "@asker Deploy\n\ndeploy tonight"])
        tracking = (self.data / "decision_mail.json").read_text(encoding="utf-8")
        self.assertNotIn("Three weeks is too long.", tracking)
        self.assertNotIn("deploy tonight", tracking)
