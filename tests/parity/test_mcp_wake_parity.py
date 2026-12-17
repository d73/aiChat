"""Baseline contracts through the hidden loopback server and real MCP client.

Run explicitly with AICHAT_RUN_PARITY=1:
    python -m unittest tests.parity.test_mcp_wake_parity
"""

import asyncio
import json
import os
import re
import shutil
import time
import unittest
from contextlib import AsyncExitStack, ExitStack
from unittest.mock import Mock, patch

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from websockets.sync.client import connect

from aichat.wrappers import wrapper
from aichat.server.agents import take_identity_trigger
from tests.test_readiness import ROOT, LocalServerTestCase, base_url, reserve_ports

_LOOPBACK_CONFIG = """
from pathlib import Path
from aichat.common import config_loader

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


@unittest.skipUnless(os.environ.get("AICHAT_RUN_PARITY") == "1", "opt-in loopback parity")
class McpWakeParityTests(LocalServerTestCase):
    def setUp(self):
        super().setUp()
        self.data = self.temp / "parity-data"
        config_dir = self.temp / "config"
        config_dir.mkdir()
        shutil.copyfile(ROOT / "config" / "config.toml", config_dir / "config.toml")
        with ExitStack() as stack:
            self.web, self.mcp = [port.getsockname()[1] for port in reserve_ports(stack, 2)]
        self.server_config = _LOOPBACK_CONFIG.format(config_dir=str(config_dir))
        self.server = self.start_server(self.data.name, self.web, self.mcp, before_run=self.server_config)
        self.wait_for_readiness(self.web, self.server, 200)

    def tool(self, name, agent=None, **arguments):
        async def call():
            headers = {"Authorization": f"Bearer {agent['token']}"} if agent else {}
            async with asyncio.timeout(8), AsyncExitStack() as stack:
                client = await stack.enter_async_context(httpx.AsyncClient(headers=headers, trust_env=False))
                transport = streamable_http_client(f"{base_url(self.mcp)}/mcp", http_client=client)
                reader, writer, *_ = await stack.enter_async_context(transport)
                session = await stack.enter_async_context(ClientSession(reader, writer))
                await session.initialize()
                result = await session.call_tool(name, arguments)
                self.assertFalse(result.isError, result.content)
                self.assertEqual(len(result.content), 1)
                self.assertEqual(result.content[0].type, "text")
                text = result.content[0].text
                self.assertEqual(result.structuredContent, {"result": text})
                return text

        return asyncio.run(call())

    def test_channel_folder_lookup_leaves_existing_mcp_arrays_unchanged(self):
        web = base_url(self.web)
        token = re.search(r'window\.__SESSION_TOKEN__="([^"]+)"', self.client.get(web).text)[1]
        operator = {"X-Session-Token": token}
        agent = wrapper._register_instance(self.web, "codex", name="folder-reader")
        folder = self.temp / "plain folder"
        folder.mkdir()
        path = f"{web}/api/channel-work-folders"
        anchor = self.tool("chat_send", agent, sender=agent["name"], channel="general", message="Folder parity anchor")
        self.assertIn("Sent", anchor)
        cursor = int(re.search(r"id=(\d+)", anchor)[1])
        self.assertIn("Sent", self.tool(
            "chat_send", agent, sender=agent["name"], channel="general", message="Folder parity message",
        ))
        before_names = self.tool("chat_channels", agent)
        before_read = self.tool("chat_read", agent, channel="general", since_id=cursor)
        revision = self.client.get(path, headers=operator).json()["channels"]["general"]["revision"]
        body = {"channel": "general", "path": str(folder), "revision": revision}

        for headers in ({}, {"Authorization": f"Bearer {agent['token']}"}, operator | {
            "Authorization": f"Bearer {agent['token']}",
        }):
            self.assertEqual(self.client.post(path + "/validate", headers=headers, json=body).status_code, 403)
            self.assertEqual(self.client.put(path, headers=headers, json=body).status_code, 403)
        self.assertEqual(self.client.put(path, headers=operator, json=body).json()["status"], "local")
        self.assertIn("authenticated", self.tool("chat_channel_work_folder", channel="general"))
        self.assertEqual(json.loads(self.tool("chat_channel_work_folder", agent, channel="general")),
                         {"channel": "general", "work_folder": str(folder.resolve())})
        self.assertEqual(self.tool("chat_channels", agent), before_names)
        self.assertEqual(self.tool("chat_read", agent, channel="general", since_id=cursor), before_read)

    def test_status_command_from_websocket_and_authenticated_mcp(self):
        idle = wrapper._register_instance(self.web, "claude", name="status-idle")
        busy = wrapper._register_instance(self.web, "codex", name="status-busy")
        web = base_url(self.web)
        page = self.client.get(web)
        page.raise_for_status()
        token = re.search(r'window\.__SESSION_TOKEN__="([^"]+)"', page.text)[1]
        for agent, active in ((idle, False), (busy, True)):
            response = self.client.post(
                f"{web}/api/heartbeat/{agent['name']}",
                headers={"X-Agent-Token": agent["token"]},
                json={"active": active, "activity_known": True, "needs_input": False},
            )
            response.raise_for_status()

        def assert_snapshot(socket, request_text, expected):
            messages = []
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                frame = json.loads(socket.recv(timeout=max(0, deadline - time.monotonic())))
                if frame["type"] != "message":
                    continue
                row = frame["data"]
                messages.append(row)
                if row.get("metadata", {}).get("agent_status"):
                    self.assertEqual(row["text"], expected)
                    self.assertEqual(row["type"], "system")
                    request = next(msg for msg in messages if msg["text"] == request_text)
                    self.assertEqual(row["reply_to"], request["id"])
                    return request["id"]
            self.fail(f"No system snapshot for {request_text}")

        with connect(f"ws://127.0.0.1:{self.web}/ws?token={token}") as socket:
            request = "/status @status-idle"
            socket.send(json.dumps({"type": "message", "text": request, "channel": "general"}))
            assert_snapshot(socket, request, "status-idle · Idle for <1 min")
            self.assertIsNone(take_identity_trigger(self.data, idle["identity_id"]))
            self.assertIsNone(take_identity_trigger(self.data, busy["identity_id"]))

            request = "/status @all"
            self.assertIn("Sent", self.tool("chat_send", idle, sender=idle["name"],
                                            message=request, channel="general"))
            request_id = assert_snapshot(socket, request,
                                         "status-busy · Working · details pending\nstatus-idle · Idle for <1 min")
            deadline = time.monotonic() + 3
            wake = None
            while not wake and time.monotonic() < deadline:
                wake = take_identity_trigger(self.data, busy["identity_id"])
                if not wake:
                    time.sleep(0.05)
            self.assertIsNotNone(wake)
            self.assertIn(f"reply_to={request_id}", json.loads(wake)["prompt"])
            self.assertIsNone(take_identity_trigger(self.data, idle["identity_id"]))
            self.assertIsNone(take_identity_trigger(self.data, busy["identity_id"]))

    def test_job_adapters_preserve_exact_results_across_http_sessions(self):
        leader = wrapper._register_instance(self.web, "claude", name="parity-leader", role="Leader")
        worker = wrapper._register_instance(self.web, "codex", name="parity-worker", role="Worker")
        assigned = self.tool("job_assign", leader, assignee=worker["name"],
                             title="Vérification", instructions="Check the response.")
        job = json.loads(assigned)
        reference = {"job_id": job["job_id"], "job_uid": job["job_uid"]}
        self.assertEqual(assigned, json.dumps({
            **reference, "channel": "general", "title": "Vérification", "status": "core.todo",
            "assignment_id": job["assignment_id"], "state": "pending", "assignee": worker["name"],
        }, ensure_ascii=False))
        self.tool("job_accept", worker, job_id=job["job_id"], assignment_id=job["assignment_id"])

        for _ in range(2):
            self.assertEqual(self.tool("job_set_waiting_on", worker,
                                       job_id=job["job_id"], waiting_on=leader["name"]),
                             json.dumps({**reference, "waiting_on": leader["name"]}))
            self.assertEqual(self.tool("chat_read", leader, sender=leader["name"], job_id=99999),
                             "Error: job #99999 not found.")
            self.assertEqual(self.tool("job_close", leader, job_id=99999, expected_version=0),
                             "Error: Job not found.")
            self.assertEqual(self.tool("job_close", leader, job_id=99999,
                                       expected_version=0, channel="general"),
                             "Error: Job not found in this channel.")

        header = json.loads(self.tool("chat_read", leader, sender=leader["name"], job_id=job["job_id"]))[0]
        for _ in range(2):
            self.assertEqual(self.tool("job_close", leader, job_id=job["job_id"],
                                       expected_version=header["lifecycle"]["version"]), json.dumps({
                **reference, "status": "core.closed", "close_outcome": "completed",
                "closed_by": leader["name"], "waiting_on": None,
            }))

    def test_assignment_decline_reassign_and_accept_preserve_http_job_state(self):
        leader = wrapper._register_instance(self.web, "claude", name="parity-leader", role="Leader")
        worker = wrapper._register_instance(self.web, "codex", name="parity-worker", role="Worker")
        assigned = json.loads(self.tool("job_assign", leader, assignee=worker["name"],
                                        title="Révision", instructions="Check"))
        job_id = assigned["job_id"]
        original = {"job_id": job_id, "assignment_id": assigned["assignment_id"]}
        self.assertEqual(self.tool("job_decline", worker, channel="other", **original),
                         "Error: Job not found in this channel.")
        declined = self.tool("job_decline", worker, reason="Later", **original)
        self.assertEqual(declined, json.dumps({**assigned, "state": "declined"}, ensure_ascii=False))

        revised = json.loads(self.tool("job_assign", leader, assignee=worker["name"],
                                       job_id=job_id, instructions="Check again"))
        self.assertEqual(revised["channel"], assigned["channel"])
        self.assertNotEqual(revised["assignment_id"], assigned["assignment_id"])
        replacement = {"job_id": job_id, "assignment_id": revised["assignment_id"]}
        accepted = self.tool("job_accept", worker, **replacement)
        self.assertEqual(accepted, json.dumps({
            **revised, "status": "core.active", "state": "accepted",
            "dispatch_id": json.loads(accepted)["dispatch_id"], "instructions": "Check again",
        }, ensure_ascii=False))
        self.assertEqual(self.tool("job_accept", worker, **replacement), accepted)

        web = base_url(self.web)
        page = self.client.get(web)
        page.raise_for_status()
        token = re.search(r'window\.__SESSION_TOKEN__="([^"]+)"', page.text)
        self.assertIsNotNone(token)
        headers = {"X-Session-Token": token[1]}
        response = self.client.patch(f"{web}/api/jobs/{job_id}", headers=headers, json={"waiting_on": "Derek"})
        response.raise_for_status()
        self.assertEqual(response.json()["waiting_on"], "Derek")
        saved = self.client.get(f"{web}/api/jobs/{job_id}", headers=headers)
        saved.raise_for_status()
        job = saved.json()
        self.assertEqual(job["lifecycle"]["version"], 1)
        self.assertEqual(job["assignment"]["dispatch_id"], json.loads(accepted)["dispatch_id"])
        self.assertEqual([message["recipient_identity"] for message in job["messages"]],
                         [worker["identity_id"]] * 3)

    def test_authenticated_chat_send_preserves_attribution_across_http_sessions(self):
        writer = wrapper._register_instance(self.web, "claude", name="parity-writer")
        reader = wrapper._register_instance(self.web, "codex", name="parity-reader")
        async def send_from_separate_sessions():
            async with asyncio.timeout(8), AsyncExitStack() as stack:
                url = f"{base_url(self.mcp)}/mcp"
                clients = [
                    await stack.enter_async_context(httpx.AsyncClient(headers=headers, trust_env=False))
                    for headers in (
                        {"Authorization": f"Bearer {writer['token']}"},
                        {"Authorization": f"Bearer {reader['token']}", "X-Agent-Token": writer["token"]},
                    )
                ]
                sessions = []
                for client in clients:
                    incoming, outgoing, _ = await stack.enter_async_context(
                        streamable_http_client(url, http_client=client)
                    )
                    session = await stack.enter_async_context(ClientSession(incoming, outgoing))
                    await session.initialize()
                    sessions.append(session)

                results = []
                for session, spoofed_sender, message in zip(sessions, ("codex", "claude"), ("first", "second")):
                    result = await session.call_tool("chat_send", {
                        "sender": spoofed_sender, "channel": "general", "message": message,
                    })
                    self.assertFalse(result.isError)
                    results.append(result.structuredContent["result"])
                return results

        sent = asyncio.run(send_from_separate_sessions())
        response = self.client.get(f"{base_url(self.web)}/api/messages", headers={
            "Authorization": f"Bearer {reader['token']}",
        })
        self.assertEqual(response.status_code, 200)
        rows = [row for row in response.json() if row["type"] == "chat"]
        self.assertEqual(sent, [f"Sent (id={row['id']})" for row in rows])
        self.assertEqual(
            [(row["text"], row["sender"], row["sender_identity"]) for row in rows],
            [("first", writer["name"], writer["identity_id"]), ("second", reader["name"], reader["identity_id"])],
        )

    def test_retired_commands_are_chat_over_websocket_and_authenticated_mcp(self):
        writer = wrapper._register_instance(self.web, "claude", name="slash-writer")
        reader = wrapper._register_instance(self.web, "codex", name="slash-reader")
        observer = wrapper._register_instance(self.web, "gemini", name="slash-observer")
        page = self.client.get(base_url(self.web))
        page.raise_for_status()
        token = re.search(r'window\.__SESSION_TOKEN__="([^"]+)"', page.text)[1]
        retired = [
            "/hatmaking", "/artchallenge", "/artchallenge Night Sky", "/roastreview",
            "/poetry", "/poetry haiku", "/poetry limerick", "/poetry sonnet", "/poetry other",
        ]

        with connect(f"ws://127.0.0.1:{self.web}/ws?token={token}") as socket:
            def browser_send(text):
                socket.send(json.dumps({"type": "message", "text": text, "sender": "user"}))

            def receive(event_type, predicate=lambda frame: True):
                deadline = time.monotonic() + 8
                while time.monotonic() < deadline:
                    frame = json.loads(socket.recv(timeout=max(0, deadline - time.monotonic())))
                    if frame["type"] == event_type and predicate(frame):
                        return frame
                self.fail(f"No matching {event_type} frame")

            def receive_chat(text, sender):
                row = receive("message", lambda frame: frame["data"]["type"] == "chat")["data"]
                self.assertEqual((row["text"], row["sender"]), (text, sender))
                return row

            receive("history_complete")
            for text in retired:
                browser_send(text)
                receive_chat(text, "user")
                sent = self.tool("chat_send", writer, sender=writer["name"], message=text)
                row = receive_chat(text, writer["name"])
                self.assertEqual(sent, f"Sent (id={row['id']})")
                self.assertEqual(row["sender_identity"], writer["identity_id"])

            tagged = f"/artchallenge @{reader['name']} Night Sky"
            browser_send(tagged)
            receive_chat(tagged, "user")
            self.tool("chat_send", writer, sender=writer["name"], message=tagged)
            receive_chat(tagged, writer["name"])

            commands = [f"/{command} @{reader['name']}" for command in ("ping", "summary", "summarise")]
            for command in commands:
                browser_send(command)
                receive_chat(command, "user")
            browser_send("/continue")
            receive("message", lambda frame: frame["data"]["text"] == "Resuming agent conversation...")

            rows = json.loads(self.tool("chat_read", reader, sender=reader["name"], limit=100))
            chats = [row for row in rows if row["type"] == "chat"]
            self.assertEqual([row["text"] for row in chats],
                             [text for text in retired for _ in range(2)] + [tagged, tagged] + commands)
            self.assertTrue(all("command_instruction" not in row for row in chats[:-3]))
            self.assertIn("reply_to", chats[-3]["command_instruction"])
            for row in chats[-2:]:
                self.assertIn("current work item", row["command_instruction"])

            wakes = [json.loads(take_identity_trigger(self.data, reader["identity_id"]))["text"]
                     for _ in range(2 + len(commands))]
            self.assertEqual(wakes, [f"user: {tagged}", f"{writer['name']}: {tagged}"]
                             + [f"user: {command}" for command in commands])
            for agent in (writer, reader, observer):
                self.assertIsNone(take_identity_trigger(self.data, agent["identity_id"]))

            browser_send("/clear")
            self.assertEqual(receive("clear")["channel"], "general")
            self.assertEqual(self.tool("chat_resync", reader, sender=reader["name"], channel="general"), "")

    def test_expanded_channel_routing_and_restart(self):
        name = ".release_v2-" + "x" * 88
        renamed = "__next.release"
        writer = wrapper._register_instance(self.web, "claude", name="channel-writer", role="Leader")
        reader = wrapper._register_instance(self.web, "codex", name="channel-reader")
        web = base_url(self.web)
        page = self.client.get(web)
        page.raise_for_status()
        token = re.search(r'window\.__SESSION_TOKEN__="([^"]+)"', page.text)[1]
        headers = {"X-Session-Token": token}

        def receive(socket, event_type, *, channel=None):
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                frame = json.loads(socket.recv(timeout=max(0, deadline - time.monotonic())))
                if frame["type"] == event_type and (channel is None or channel in frame["data"]["channels"]):
                    return frame
            self.fail(f"No {event_type} frame for {channel}")

        with connect(f"ws://127.0.0.1:{self.web}/ws?token={token}") as socket:
            socket.send(json.dumps({"type": "channel_create", "name": name.upper()}))
            receive(socket, "settings", channel=name)
            text = f"@{reader['name']} check the channel"
            sent = self.tool("chat_send", writer, sender=writer["name"], message=text, channel=name.upper())
            read = json.loads(self.tool("chat_read", reader, sender=reader["name"], channel=name.upper(), limit=1))
            self.assertEqual(sent, f"Sent (id={read[0]['id']})")
            self.assertEqual((read[0]["channel"], read[0]["text"]), (name, text))

            deadline = time.monotonic() + 5
            wake = None
            while time.monotonic() < deadline and not wake:
                wake = take_identity_trigger(self.data, reader["identity_id"])
                if not wake:
                    time.sleep(0.05)
            self.assertIsNotNone(wake)
            self.assertEqual(json.loads(wake)["channel"], name)

            assigned = json.loads(self.tool("job_assign", writer, assignee=reader["name"],
                                            title="Verify channel", channel=name, instructions="Check"))
            job_id = assigned["job_id"]
            socket.send(json.dumps({"type": "channel_rename", "old_name": name, "new_name": renamed.upper()}))
            rename = receive(socket, "channel_renamed", channel=renamed)
            self.assertEqual((rename["old_name"], rename["new_name"]), (name, renamed))

        self.stop_server(self.server[0])
        self.server = self.start_server(self.data.name, self.web, self.mcp, before_run=self.server_config)
        self.wait_for_readiness(self.web, self.server, 200)
        self.assertEqual(json.loads(self.tool("chat_channels")), ["general", "system", renamed])
        rows = json.loads(self.tool("chat_read", channel=renamed.upper()))
        self.assertIn(text, [row["text"] for row in rows])
        job = json.loads(self.tool("chat_read", job_id=job_id))[0]
        self.assertEqual(job["channel"], renamed)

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
        self.assert_wake(worker, job_id, sender="?", text="", invitation_id=ids["assignment_id"])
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

    def test_http_and_mcp_posts_share_a_thread_with_bound_mention_delivery(self):
        writer = wrapper._register_instance(self.web, "claude", name="parity-writer", role="Leader")
        recipient = wrapper._register_instance(self.web, "codex", name="parity-recipient")
        observer = wrapper._register_instance(self.web, "codex", name="parity-observer")
        web = base_url(self.web)
        page = self.client.get(web)
        page.raise_for_status()
        token = re.search(r'window\.__SESSION_TOKEN__="([^"]+)"', page.text)
        self.assertIsNotNone(token)
        headers = {"X-Session-Token": token[1]}
        assigned = json.loads(self.tool("job_assign", writer, assignee=recipient["name"],
                                        title="Shared thread", instructions="Check"))
        job_id = assigned["job_id"]
        self.tool("job_accept", recipient, job_id=job_id, assignment_id=assigned["assignment_id"])
        take_identity_trigger(self.data, recipient["identity_id"])
        initial_thread = self.client.get(f"{web}/api/jobs/{job_id}/messages", headers=headers).json()
        endpoint = f"{web}/api/jobs/{job_id}/messages"
        browser_text = f"@{observer['name']} from the browser"
        response = self.client.post(endpoint, headers=headers, json={"sender": "user", "text": browser_text})
        response.raise_for_status()
        browser_row = response.json()
        self.assertEqual(browser_row["job_id"], job_id)
        browser_wake = json.loads(take_identity_trigger(self.data, observer["identity_id"]))
        self.assertEqual((browser_wake["job_id"], browser_wake["text"]), (job_id, f"user: {browser_text}"))

        agent_text = f"@{recipient['name']} @{observer['name']} @{writer['name']} from MCP"
        sent = self.tool(
            "chat_send", writer, sender="claude", job_id=job_id, message=f"[suggestion] {agent_text}",
            recipient=recipient["name"], recipient_identity=recipient["identity_id"],
        )
        response = self.client.get(endpoint, headers=headers)
        response.raise_for_status()
        self.assertEqual(response.json()[:len(initial_thread)], initial_thread)
        browser_post, mcp_post = response.json()[len(initial_thread):]
        self.assertEqual(browser_post, {key: value for key, value in browser_row.items() if key != "job_id"})
        self.assertEqual(sent, f"Sent to job #{job_id} (msg_id={mcp_post['id']}) [suggestion]")
        self.assertEqual(mcp_post["id"], browser_post["id"] + 1)
        self.assertEqual(mcp_post["text"], agent_text)
        self.assertEqual(mcp_post["type"], "suggestion")
        self.assertEqual(mcp_post["sender"], writer["name"])
        self.assertEqual(mcp_post["sender_identity"], writer["identity_id"])
        self.assertEqual(mcp_post["recipient"], recipient["name"])
        self.assertEqual(mcp_post["recipient_identity"], recipient["identity_id"])
        bound_wake = json.loads(take_identity_trigger(self.data, recipient["identity_id"]))
        self.assertEqual((bound_wake["job_id"], bound_wake["text"]), (job_id, f"{writer['name']}: {agent_text}"))
        self.assertIsNone(take_identity_trigger(self.data, recipient["identity_id"]))
        self.assertIsNone(take_identity_trigger(self.data, observer["identity_id"]))
        self.assertIsNone(take_identity_trigger(self.data, writer["identity_id"]))

        _, *recipient_thread = json.loads(self.tool("chat_read", recipient, sender="codex", job_id=job_id))
        _, *observer_thread = json.loads(self.tool("chat_read", observer, sender="codex", job_id=job_id))
        self.assertEqual([row["id"] for row in recipient_thread[len(initial_thread):]],
                         [browser_post["id"], mcp_post["id"]])
        self.assertEqual([row["id"] for row in observer_thread if row["id"] >= browser_post["id"]],
                         [browser_post["id"]])

    def assert_wake(self, worker, job_id, *, sender, text, invitation_id=None):
        queue = self.data / f"{worker['name']}_queue.jsonl"
        spool = self.data / "identity_triggers" / worker["identity_id"]
        records = list(spool.iterdir())
        self.assertEqual(len(records), 1, records)
        self.assertRegex(records[0].name, r"^\d{20}-[0-9a-f]{32}\.json$")
        payload = json.loads(records[0].read_text(encoding="utf-8"))
        self.assertRegex(payload["time"], _CLOCK_TEXT)
        expected = {
            "channel": "general", "job_id": job_id, "kind": "mention",
            "sender": sender, "text": text, "time": payload["time"],
        }
        if invitation_id is not None:
            expected.update(kind="job_invitation", invitation_id=invitation_id, job_version=0)
        else:
            self.assertIsInstance(payload["receipts"], list)
            self.assertEqual(len(payload["receipts"]), 1)
            self.assertRegex(payload["receipts"][0], r"^[0-9a-f]{32}$")
            expected["receipts"] = payload["receipts"]
        self.assertEqual(payload, expected)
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
        # Receipt-bearing mentions retain a short-lived claim to prevent replay.
        claimed = [] if invitation_id is not None else [records[0].with_suffix(".claimed")]
        self.assertEqual(list(spool.iterdir()), claimed)
        if claimed:
            self.assertEqual(json.loads(claimed[0].read_text(encoding="utf-8")), payload)
