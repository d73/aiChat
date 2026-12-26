import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from aichat.jobs.jobs import JobStore
from aichat.server.store import MessageStore
from aichat.server.web_routes.messaging import build_router


class InboxTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.chat = MessageStore(root / "messages.jsonl")
        self.jobs = JobStore(root / "jobs.json", message_store=self.chat)
        app = FastAPI()
        app.state.job_service = Mock()
        app.state.job_service.list_jobs.side_effect = lambda *_: self.jobs.list_all()
        app.include_router(build_router(
            lambda: None, get_config=dict, get_store=lambda: self.chat, get_archive_stores=Mock(),
            get_room_settings=lambda: {"username": "Derek"}, resolve_agent_token=Mock(),
            missing_message=Mock(), archive_imported=Mock(),
            operator_for=lambda r: r.headers.get("x-session-token") == "fixture", broadcast_clear=Mock(),
        ))
        self.client = self.enterContext(TestClient(app))

    def items(self):
        response = self.client.get("/api/inbox", headers={"x-session-token": "fixture"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "no-store")
        return response.json()

    def test_dismiss_survives_store_reload(self):
        self.chat.add("dev", "@Derek approve?", msg_type="decision", metadata={"choices": ["YES"]})
        job = self.jobs.create("Review", "body", "general", "dev")
        self.jobs.add_message(job["id"], "dev", "@Derek review", msg_type="suggestion")
        keys = [[i["job"], i["id"], i["timestamp"]] for i in self.items()]
        self.assertEqual(len(keys), 2)
        self.assertEqual(self.client.post("/api/inbox", json=keys).status_code, 403)
        self.assertEqual(len(self.items()), 2)
        headers = {"x-session-token": "fixture"}
        self.assertEqual(self.client.post("/api/inbox", json=keys, headers=headers).json(), [])
        self.chat = MessageStore(self.chat._path)
        self.assertEqual(self.items(), [])
        self.chat.add("newteam", "@Derek approve?", msg_type="decision", metadata={"choices": ["YES"]})
        self.assertEqual([i["sender"] for i in self.items()], ["newteam"])

    def test_mentions_and_replies(self):
        self.assertEqual(self.client.get("/api/inbox").status_code, 403)
        for text in ("@Derek-2", "`@Derek`", "name@Derek", "@Derek2"):
            self.chat.add("dev", text, msg_type="decision", metadata={"choices": ["YES", "NO"]})
        for choices in ([], None, "YES", [""]):
            self.chat.add("dev", "@Derek invalid", msg_type="decision", metadata={"choices": choices})
        self.chat.add("dev", "@Derek plain text")
        decision = dict(msg_type="decision", metadata={"choices": ["YES", "NO"]})
        first = self.chat.add("dev", "@derek one", **decision)
        second = self.chat.add("dev", "@Derek two", channel="other", **decision)
        self.chat.add("dev", "@Derek done", msg_type="decision", metadata={"resolved": True, "choices": ["YES", "NO"]})
        self.chat.add("Derek", "unrelated")
        self.chat.add("other", "reply", reply_to=first["id"])
        self.assertEqual([i["id"] for i in self.items()], [first["id"], second["id"]])
        self.chat.add("Derek", "done", reply_to=first["id"])
        self.assertEqual([i["id"] for i in self.items()], [second["id"]])

    def test_closed_job_still_surfaces_new_mentions_and_dismissal_clears_them(self):
        job = self.jobs.create("Review", "body", "general", "dev")
        self.jobs.update_status(job["id"], "archived")
        self.jobs.add_message(job["id"], "dev", "@Derek review", msg_type="suggestion")
        item, = self.items()
        self.assertEqual(item["job"], job["id"])
        self.jobs.resolve_message(job["id"], item["id"], "dismissed")
        self.assertEqual(self.items(), [])

    def test_job_reply_and_decisions(self):
        job = self.jobs.create("Review", "body", "general", "dev")
        self.jobs.add_message(job["id"], "dev", "@Derek review", msg_type="suggestion")
        self.chat.add("dev", "@Derek approve?", msg_type="decision", metadata={"choices": ["YES", "NO"]})
        rows = self.items()
        self.assertEqual([row["job"] for row in rows], [job["id"], None])
        self.assertEqual(rows[0]["choices"], ["Dismiss", "Accept"])
        self.assertEqual(rows[1]["choices"], ["YES", "NO"])
        self.jobs.add_message(job["id"], "Derek", "done")
        self.assertEqual(len(self.items()), 1)
        self.jobs.add_message(job["id"], "dev", "@Derek again")
        self.assertEqual([row["job"] for row in self.items()], [None])

    def test_plain_job_mention_does_not_mask_pending_choices(self):
        job = self.jobs.create("Review", "body", "general", "dev")
        for text in ("one", "two"):
            self.jobs.add_message(job["id"], "dev", "@Derek " + text, msg_type="suggestion")
        self.jobs.add_message(job["id"], "dev", "@Derek plain")
        self.assertEqual([item["summary"] for item in self.items()], ["@Derek one", "@Derek two"])
        self.jobs.add_message(job["id"], "Derek", "answered")
        self.assertEqual(self.items(), [])
