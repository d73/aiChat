"""Regression tests for retired creation routes and historical Jobs."""
import asyncio
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from threading import Barrier
from unittest.mock import AsyncMock, Mock, patch

from fastapi.testclient import TestClient

from aichat.server import app
from aichat.server import archive
from aichat.server import mcp_bridge
from aichat.jobs.job_service import JobService
from aichat.jobs.gateway import JobGateway
from aichat.jobs.jobs import JobStore
from aichat.server.registry import RuntimeRegistry
from aichat.server.router import Router
from aichat.server.store import MessageStore


class BrowserRequest:
    def __init__(self, payload, headers=None):
        self.app = app.app
        self.payload = payload
        self.headers = headers or {}

    async def json(self):
        return self.payload


class JobProposalAcceptanceTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.job_path = root / "jobs.json"
        self.msg_path = root / "messages.jsonl"
        self.jobs = JobStore(str(self.job_path))
        self.messages = MessageStore(str(self.msg_path))
        self.registry = RuntimeRegistry(str(root))
        self.registry.seed({"codex": {}})
        self.writer = self.registry.register("codex", requested_name="writer")
        self.settings = {"channels": ["general", "tools", "notes"], "username": "Derek"}
        stack.enter_context(patch.multiple(app, jobs=self.jobs, store=self.messages,
                                           registry=self.registry, room_settings=self.settings,
                                           _broadcast=AsyncMock()))
        stack.enter_context(patch.multiple(mcp_bridge, store=self.messages, registry=self.registry))
        stack.enter_context(patch.object(mcp_bridge.presence, "touch_presence"))

    def message(self, text="Keep the selected row visible.", channel="tools", **fields):
        return self.messages.add("Derek", text, channel=channel, sender_kind="human", **fields)

    def historical_proposal(self, source):
        proposal = self.messages.add(
            "writer", "Job proposal", msg_type="job_proposal", channel=source["channel"],
            metadata={"title": "Keep row visible", "body": "**Preserve** the full context.",
                      "source_msg_id": source["id"], "source_msg_uid": source["uid"]},
        )
        job = self.jobs.create(
            "Keep row visible", "job", source["channel"], "Derek", anchor_msg_id=proposal["id"],
            source_msg_id=source["id"], from_proposal=True, proposal_author="writer",
        )
        proposal = self.messages.update_message(proposal["id"], {"metadata": {
            **proposal["metadata"], "status": "accepted", "job_id": job["id"], "job_uid": job["uid"],
        }})
        return proposal, job

    def test_retired_http_creation_routes_leave_job_and_message_state_unchanged(self):
        source = self.message()
        proposal, _job = self.historical_proposal(source)
        snapshots = self.job_path.read_bytes(), self.msg_path.read_bytes()
        event = Mock()
        self.jobs.on_change(event)
        browser = TestClient(app.app)
        with patch.object(app, "session_token", "fixture-session"):
            for path, payload, statuses in (
                ("/api/jobs", {"title": "Direct"}, (405,)),
                ("/api/jobs", {"title": "Forged", "created_by": "leader"}, (405,)),
                ("/api/jobs", {"title": "Proposal", "anchor_msg_id": proposal["id"]}, (405,)),
                ("/api/jobs/proposal-requests", {"writer_base": "codex", "source_msg_id": source["id"]}, (404, 405)),
                ("/api/trigger-agent", {"agent": "writer", "source_msg_id": source["id"]}, (404, 405)),
            ):
                with self.subTest(path=path, payload=payload):
                    for headers in ({}, {"X-Session-Token": "fixture-session"}):
                        response = browser.post(path, json=payload, headers=headers)
                        self.assertIn(response.status_code, statuses)
                        self.assertEqual((self.job_path.read_bytes(), self.msg_path.read_bytes()), snapshots)
                        event.assert_not_called()
        self.assertEqual(len(self.jobs.list_all()), 1)

    def test_archive_remaps_the_source_of_an_accepted_proposal(self):
        source = self.message()
        proposal, original = self.historical_proposal(source)

        with tempfile.TemporaryDirectory() as directory:
            dest_root = Path(directory)
            dest_messages = MessageStore(str(dest_root / "messages.jsonl"))
            dest_jobs = JobStore(str(dest_root / "jobs.json"))
            dest_messages.add("Derek", "Existing message", channel="tools")
            report = archive.import_archive(
                archive.build_export(self.messages, self.jobs, None, None),
                dest_messages, dest_jobs, None, None, ["general", "tools", "notes"],
                can_restore_jobs=lambda: True,
            )
            self.assertTrue(report["ok"])
            imported = {message["uid"]: message for message in dest_messages.get_recent()}
            imported_source = imported[source["uid"]]
            self.assertNotEqual(imported_source["id"], source["id"])
            job = dest_jobs.get_for_source(imported_source["id"])
            self.assertEqual(job["uid"], original["uid"])
            self.assertEqual(job["lifecycle"]["managed_by"], "manual")
            self.assertEqual(job["anchor_msg_id"], imported[proposal["uid"]]["id"])
            self.assertEqual(imported[proposal["uid"]]["metadata"]["job_id"], job["id"])
            self.assertEqual(imported[proposal["uid"]]["metadata"]["source_msg_id"], imported_source["id"])

    def test_read_and_reopen_a_historical_job_preserves_the_proposal_and_source(self):
        source = self.message()
        proposal, job = self.historical_proposal(source)
        self.jobs.add_message(job["id"], "writer", "Existing thread text")
        self.jobs.update_status(job["id"], "done")
        closed = self.jobs.update_status(job["id"], "archived")
        base = f"/api/jobs/{job['id']}"
        browser = TestClient(app.app)
        service = JobService(self.jobs, None, None, None)
        self.enterContext(patch.multiple(app.app.state, job_service=service,
                                         job_gateway=JobGateway(service, self.jobs), create=True))
        self.assertEqual(browser.get(base).json()["anchor_msg_id"], proposal["id"])
        self.assertEqual(browser.get(f"{base}/messages").json()[0]["text"], "Existing thread text")
        requested = browser.post(f"{base}/reopen-requests", json={
            "job_uid": job["uid"], "expected_version": closed["lifecycle"]["version"], "reason": "Recheck",
        })
        self.assertEqual(requested.status_code, 200, requested.text)
        request = requested.json()["request"]
        with patch.object(app.job_write_handlers, "operator_for", return_value="Derek"):
            result = browser.post(f"{base}/reopen-requests/{request['id']}/decision", json={
                "job_uid": job["uid"], "expected_version": request["job_version"], "decision": "approve",
            })
        self.assertEqual(result.status_code, 200, result.text)
        updated = self.jobs.get(job["id"])
        self.assertEqual(updated["lifecycle"]["core_id"], "core.active")
        self.assertEqual(updated["anchor_msg_id"], proposal["id"])
        self.assertEqual(updated["source_msg_id"], source["id"])
        self.assertEqual(self.messages.get_by_id(proposal["id"]), proposal)

    def test_concurrent_creates_commit_only_one_job_for_a_source(self):
        source = self.message()
        start = Barrier(2)

        def create(title):
            start.wait(timeout=5)
            return self.jobs.create(title, "job", "tools", "Derek", source_msg_id=source["id"])

        with ThreadPoolExecutor(max_workers=2) as worker:
            first, second = worker.map(create, ("First", "Second"))
        self.assertEqual(first["uid"], second["uid"])
        self.assertEqual(len(JobStore(str(self.job_path)).list_all()), 1)

    def test_non_assignee_job_reply_uses_job_id_alone(self):
        reviewer = self.registry.register("codex", requested_name="reviewer")
        job = self.jobs.create("Review", "job", "tools", "Derek", assignee=self.writer["name"], status="open")
        service = JobService(self.jobs, Router([]), self.registry, Mock())
        ctx = Mock()
        ctx.request_context.request.headers = {"authorization": f"Bearer {reviewer['token']}"}

        with patch.multiple(mcp_bridge, jobs=self.jobs, job_service=service):
            sent = mcp_bridge.chat_send("reviewer", "Review complete", job_id=job["id"], ctx=ctx)
            self.assertTrue(sent.startswith("Sent to job"), sent)

            for scope in (
                {"job_uid": job["uid"]},
                {"job_channel": job["channel"]},
                {"job_uid": job["uid"], "job_channel": job["channel"]},
            ):
                with self.subTest(scope=scope):
                    rejected = mcp_bridge.chat_send(
                        "reviewer", "Review complete", job_id=job["id"], ctx=ctx, **scope
                    )
                    self.assertEqual(
                        rejected,
                        "Error: the selected Job is outside this sender's scope. "
                        "For an ordinary Job reply, retry with job_id alone.",
                    )

        self.assertEqual([row["text"] for row in self.jobs.get_messages(job["id"])], ["Review complete"])

    def test_manual_job_mentions_keep_the_job_context_over_http_and_mcp(self):
        reviewer = self.registry.register("codex", requested_name="reviewer")
        job = self.jobs.create("Review", "job", "tools", "Derek", assignee=self.writer["name"], status="open")
        router = Router([reviewer["name"]])
        agents = Mock()
        service = JobService(self.jobs, router, self.registry, agents)
        gateway = JobGateway(service, self.jobs)
        with (
            patch.multiple(app.app.state, job_service=service, job_gateway=gateway, create=True),
            patch.multiple(mcp_bridge, jobs=self.jobs, job_service=service, job_gateway=gateway,
                           router=router, agents=agents),
        ):
            response = asyncio.run(app.job_write_handlers.post_job_message(job["id"], BrowserRequest({
                "sender": "Derek", "text": "@reviewer HTTP check",
            })))
            self.assertEqual(response["text"], "@reviewer HTTP check")
            agents.trigger_sync.assert_called_once_with(
                "reviewer", message="Derek: @reviewer HTTP check", channel="tools", job_id=job["id"],
                identity_id=reviewer["identity_id"], receipt=agents.mentions.history.sent.return_value,
            )
            agents.trigger_sync.reset_mock()

            ctx = Mock()
            ctx.request_context.request.headers = {"authorization": f"Bearer {self.writer['token']}"}
            options = {"job_id": job["id"], "job_uid": job["uid"], "ctx": ctx}
            rejected = mcp_bridge.chat_send("writer", "@reviewer Wrong scope", job_channel="notes", **options)
            self.assertIn("outside this sender's scope", rejected)
            agents.trigger_sync.assert_not_called()

            sent = mcp_bridge.chat_send("writer", "@reviewer MCP check", job_channel="tools", **options)
            self.assertTrue(sent.startswith("Sent to job"), sent)
            agents.trigger_sync.assert_called_once_with(
                "reviewer", message="writer: @reviewer MCP check", channel="tools", job_id=job["id"],
                identity_id=reviewer["identity_id"], receipt=agents.mentions.history.sent.return_value,
            )


if __name__ == "__main__":
    unittest.main()
