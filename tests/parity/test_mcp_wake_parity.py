"""Baseline contracts through the hidden loopback server and real MCP client.

Run explicitly with AGENTCHATTR_RUN_PARITY=1:
    python -m unittest tests.parity.test_mcp_wake_parity
"""

import asyncio
import json
import os
import shutil
import time
import unittest
from contextlib import ExitStack
from unittest.mock import Mock, patch

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

import wrapper
from tests.test_readiness import ROOT, LocalServerTestCase, base_url, reserve_ports

_LOOPBACK_CONFIG = """
from pathlib import Path
import config_loader

load_config = config_loader.load_config

def loopback_config(_root=None):
    config = load_config(Path({config_dir!r}))
    config["server"].update(host="127.0.0.1", allow_lan=False, auto_shutdown=False)
    return config

config_loader.load_config = loopback_config
"""

_CLOCK_TEXT = r"^\d{2}:\d{2}:\d{2}$"
_WAKE_PROMPT = (
    "use mcp to read job_id={job_id} - you're mentioned in a job thread, "
    "take appropriate action and respond  ROLE: Worker"
)


class _StopWatcher(BaseException):
    """Exit the real watcher at the end of one poll."""


@unittest.skipUnless(os.environ.get("AGENTCHATTR_RUN_PARITY") == "1", "opt-in loopback parity")
class McpWakeParityTests(LocalServerTestCase):
    def setUp(self):
        super().setUp()
        self.data = self.temp / "parity-data"
        config_dir = self.temp / "config"
        config_dir.mkdir()
        shutil.copyfile(ROOT / "config.toml", config_dir / "config.toml")
        with ExitStack() as stack:
            self.web, self.mcp, sse = [port.getsockname()[1] for port in reserve_ports(stack, 3)]
        server = self.start_server(
            self.data.name, self.web, self.mcp, sse,
            before_run=_LOOPBACK_CONFIG.format(config_dir=str(config_dir)),
        )
        self.wait_for_readiness(self.web, server, 200)

    def tool(self, name, agent=None, **arguments):
        async def call():
            headers = {"Authorization": f"Bearer {agent['token']}"} if agent else {}
            async with asyncio.timeout(8), httpx.AsyncClient(
                headers=headers, trust_env=False,
            ) as client, streamable_http_client(
                f"{base_url(self.mcp)}/mcp", http_client=client,
            ) as (reader, writer, _), ClientSession(reader, writer) as session:
                await session.initialize()
                result = await session.call_tool(name, arguments)
                self.assertFalse(result.isError, result.content)
                self.assertEqual(len(result.content), 1)
                self.assertEqual(result.content[0].type, "text")
                text = result.content[0].text
                self.assertEqual(result.structuredContent, {"result": text})
                return text

        return asyncio.run(call())

    def test_wrapper_registration_and_mcp_channel_presence(self):
        self.assertEqual(self.tool("chat_who"), "Nobody online.")
        writer = wrapper._register_instance(self.web, "claude", name="Parity Writer", role="Leader")
        reader = wrapper._register_instance(self.web, "codex", name="Parity Reader", role="Worker")

        self.assertEqual(
            {key: reader[key] for key in ("name", "base", "label", "role", "slot", "state")},
            {"name": "parity-reader", "base": "codex", "label": "Parity Reader",
             "role": "Worker", "slot": 1, "state": "active"},
        )
        self.assertRegex(reader["identity_id"], r"^[0-9a-f]{32}$")
        self.assertTrue(reader["token"])
        with self.assertRaisesRegex(wrapper.NameInUseError, "^Name already in use: parity-reader$"):
            wrapper._register_instance(self.web, "codex", name="Parity Reader")
        self.assertEqual(self.tool("chat_who"), "Online: parity-writer, parity-reader")

        sent = self.tool("chat_send", writer, sender="claude", message="  Channel café  ",
                         channel="general", choices=[])
        read = json.loads(self.tool("chat_read", reader, sender="codex", channel="general", limit=1))
        self.assertEqual(len(read), 1)
        message = read[0]
        self.assertIs(type(message["id"]), int)
        self.assertRegex(message["time"], _CLOCK_TEXT)
        self.assertEqual(sent, f"Sent (id={message['id']})")
        self.assertEqual(message, {
            "id": message["id"], "sender": "parity-writer", "text": "Channel café",
            "type": "chat", "time": message["time"], "channel": "general",
        })
        self.assertEqual(
            self.tool("chat_read", reader, sender="codex", channel="general"),
            "No new messages. Do not poll — wait for your next prompt.",
        )

        response = self.client.post(
            f"{base_url(self.web)}/api/deregister/parity-reader",
            headers={"Authorization": f"Bearer {reader['token']}"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"ok": True})
        self.assertEqual(self.tool("chat_who"), "Online: parity-writer")

    def test_mcp_assignment_and_job_mention_reach_wrapper(self):
        leader = wrapper._register_instance(self.web, "claude", name="parity-leader", role="Leader")
        worker = wrapper._register_instance(self.web, "codex", name="parity-worker", role="Worker")
        assignment = json.loads(self.tool(
            "job_assign", leader, title="Parity fixture", instructions="Check the baseline.",
            assignee=worker["name"], channel="general",
        ))
        job_id = assignment["job_id"]
        ids = {"job_id": job_id, "assignment_id": assignment["assignment_id"]}
        self.assertEqual(assignment, {
            **ids, "job_uid": assignment["job_uid"], "title": "Parity fixture", "channel": "general",
            "status": "core.todo", "state": "pending", "assignee": worker["name"],
        })
        self.assert_wake(worker, job_id, sender="?", text="")
        header = json.loads(self.tool("chat_read", worker, sender="codex", job_id=job_id))[0]
        self.assertEqual(header["assignment"], {"assignment_id": ids["assignment_id"], "state": "pending"})
        self.assertEqual(header["lifecycle"]["core_id"], "core.todo")
        self.assertEqual(header["uid"], assignment["job_uid"])

        accepted = json.loads(self.tool("job_accept", worker, **ids))
        self.assertTrue(accepted["dispatch_id"])
        self.assertEqual(accepted, {
            **assignment, "status": "core.active", "state": "accepted",
            "dispatch_id": accepted["dispatch_id"], "instructions": "Check the baseline.",
        })

        text = "@parity-worker please confirm the fixture"
        sent = self.tool("chat_send", leader, sender="claude", job_id=job_id, message=text, choices=[])
        self.assert_wake(worker, job_id, sender=leader["name"], text=f"{leader['name']}: {text}")
        header, *thread = json.loads(self.tool("chat_read", worker, sender="codex", job_id=job_id))
        self.assertEqual(header["type"], "job_header")
        self.assertEqual(header["lifecycle"]["core_id"], "core.active")
        self.assertNotIn("assignment", header)
        message = thread[-1]
        self.assertRegex(message["time"], _CLOCK_TEXT)
        self.assertEqual(message, {
            "id": message["id"], "sender": leader["name"], "sender_identity": leader["identity_id"],
            "text": text, "time": message["time"], "job_id": job_id,
        })
        self.assertEqual(sent, f"Sent to job #{job_id} (msg_id={message['id']})")

    def assert_wake(self, worker, job_id, *, sender, text):
        queue = self.data / f"{worker['name']}_queue.jsonl"
        spool = self.data / "identity_triggers" / worker["identity_id"]
        records = list(spool.iterdir())
        self.assertEqual(len(records), 1, records)
        self.assertRegex(records[0].name, r"^\d{20}-[0-9a-f]{32}\.json$")
        payload = json.loads(records[0].read_text(encoding="utf-8"))
        self.assertRegex(payload["time"], _CLOCK_TEXT)
        self.assertEqual(payload, {
            "channel": "general", "job_id": job_id, "kind": "mention",
            "sender": sender, "text": text, "time": payload["time"],
        })
        self.assertFalse(queue.exists())
        self.assertFalse(queue.with_suffix(".d").exists())

        def finish_poll(seconds):
            if seconds == 1:
                raise _StopWatcher

        inject = Mock(return_value=True)
        with patch.object(wrapper, "time", wraps=time) as clock:
            clock.sleep.side_effect = finish_poll
            with self.assertRaises(_StopWatcher):
                wrapper._queue_watcher(
                    lambda: (worker["name"], queue), inject, server_port=self.web,
                    get_identity_id_fn=lambda: worker["identity_id"],
                    get_token_fn=lambda: worker["token"],
                )
        inject.assert_called_once_with(_WAKE_PROMPT.format(job_id=job_id))
        self.assertEqual(list(spool.iterdir()), [])
