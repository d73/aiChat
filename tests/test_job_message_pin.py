"""Job message pins stay scoped, durable, and operator-only."""

from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from aichat.jobs.jobs import JobStore
from aichat.server.operator_auth import verify_operator
from aichat.server.store import MessageStore
from aichat.server.web_routes.jobs import JobWriteHandlers, build_router


class JobMessagePinTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.root / "jobs.json"
        self.channel_store = MessageStore(str(self.root / "messages.jsonl"))
        self.jobs = JobStore(self.path, message_store=self.channel_store)
        self.job = self.jobs.create("First", "job", "general", "operator")
        self.other_job = self.jobs.create("Second", "job", "general", "operator")
        self.channel_id = self.channel_store.add("someone", "Channel message")["id"]
        for target in (self.job, self.other_job):
            for number in range(self.channel_id + 1):
                message = self.jobs.add_message(target["id"], "someone", f"Job message {number}")
                self.assertEqual(message["id"], number)
        self.assertTrue(self.channel_store.add_todo(self.channel_id))
        self.assertTrue(self.channel_store.complete_todo(self.channel_id))

        def missing_job(job_id, message="Job not found"):
            return JSONResponse({"error": message}, status_code=404)

        self.events = []
        self.jobs.on_change(lambda action, data: self.events.append((action, data, self.path.read_bytes())))
        handlers = JobWriteHandlers(
            get_store=lambda: self.channel_store,
            get_jobs=lambda: self.jobs,
            get_registry=lambda: None,
            get_agents=Mock(),
            get_watchdog=Mock(),
            get_username=lambda: "operator",
            operator_for=partial(verify_operator, config={}, session_token="test-session",
                                 room_username="operator"),
            missing_job=missing_job,
            missing_message=Mock(),
            broadcast=Mock(),
        )
        app = FastAPI()
        app.include_router(build_router(handlers, missing_job=missing_job))
        self.client = self.enterContext(TestClient(app, client=("127.0.0.1", 50000)))
        self.headers = {"x-session-token": "test-session"}

    def url(self, msg_id=0):
        return f"/api/jobs/{self.job['id']}/messages/{msg_id}/pin"

    def pin(self, state, msg_id=0):
        return self.client.put(
            self.url(msg_id), headers=self.headers, json={"job_uid": self.job["uid"], "state": state},
        )

    def test_pin_cycle_persists_without_touching_same_numbered_messages(self):
        msg_id = self.channel_id
        channel_todos = (self.root / "todos.json").read_bytes()
        channel_messages = self.channel_store.get_todos()
        other_messages = self.jobs.get_messages(self.other_job["id"])

        for state in ("todo", "done", None):
            response = self.pin(state, msg_id)
            self.assertEqual(response.status_code, 200, response.text)
            target = {"job_id": self.job["id"], "job_uid": self.job["uid"], "message_id": msg_id, "state": state}
            self.assertEqual(response.json(), target)
            self.assertEqual(self.events[-1], ("message_pin", target, self.path.read_bytes()))
            messages = JobStore(self.path).get_messages(self.job["id"])
            if state is None:
                self.assertNotIn("pin_state", messages[msg_id])
            else:
                self.assertEqual(messages[msg_id]["pin_state"], state)
        self.assertEqual(len(self.events), 3)
        self.assertEqual(self.jobs.get_messages(self.other_job["id"]), other_messages)
        self.assertEqual(self.channel_store.get_todos(), channel_messages)
        self.assertEqual((self.root / "todos.json").read_bytes(), channel_todos)

    def test_denial_validation_and_idempotence_do_not_write_or_notify(self):
        self.assertEqual(self.pin("todo").status_code, 200)
        self.assertEqual(self.jobs.get_messages(self.job["id"])[0]["pin_state"], "todo")
        self.events.clear()
        body = {"job_uid": self.job["uid"], "state": "done"}
        with patch.object(self.jobs, "_save", side_effect=AssertionError("unexpected save")):
            self.assertEqual(self.client.put(self.url(), json=body).status_code, 403)
            proxied = {**self.headers, "forwarded": "for=127.0.0.1"}
            self.assertEqual(self.client.put(self.url(), headers=proxied, json=body).status_code, 403)
            self.assertEqual(self.client.put(self.url(), headers=self.headers, content="{").status_code, 400)
            for invalid in ([], {"job_uid": self.job["uid"]}, {**body, "state": []}, {**body, "state": "bad"}):
                self.assertEqual(self.client.put(self.url(), headers=self.headers, json=invalid).status_code, 400)
            stale = {**body, "job_uid": self.other_job["uid"]}
            self.assertEqual(self.client.put(self.url(), headers=self.headers, json=stale).status_code, 409)
            self.assertEqual(self.pin("done", msg_id=999).status_code, 404)
            self.assertEqual(self.pin("todo").status_code, 200)
        self.assertEqual(self.events, [])

    def test_failed_save_rolls_back_and_delete_clears_pins(self):
        before = self.path.read_bytes()
        with (
            patch.object(self.jobs, "_save", side_effect=OSError("write failed")),
            self.assertRaisesRegex(OSError, "write failed"),
        ):
            self.pin("todo")
        self.assertEqual(self.events, [])
        self.assertEqual(self.path.read_bytes(), before)
        self.assertNotIn("pin_state", self.jobs.get_messages(self.job["id"])[0])

        self.assertEqual(self.pin("todo").status_code, 200)
        self.jobs.delete_message(self.job["id"], 0)
        self.events.clear()
        message = JobStore(self.path).get_messages(self.job["id"])[0]
        self.assertTrue(message["deleted"])
        self.assertNotIn("pin_state", message)
        self.assertEqual(self.pin("done").status_code, 404)
        self.assertEqual(self.events, [])

    def transition(self, job, event, operation_id):
        return self.jobs.transition_job(
            job["id"], event, actor="operator", actor_kind="human", expected_uid=job["uid"],
            expected_version=job["lifecycle"]["version"], operation_id=operation_id,
        )

    def test_closed_job_retains_pins_until_permanent_deletion(self):
        self.assertEqual(self.pin("todo").status_code, 200)
        started = self.transition(self.job, "start", "start")
        closed = self.transition(started, "complete", "first-close")
        self.events.clear()
        self.assertEqual(self.pin(None).status_code, 409)
        self.assertEqual(self.events, [])
        self.assertEqual(JobStore(self.path).get_messages(self.job["id"])[0]["pin_state"], "todo")
        scope = {"expected_uid": self.job["uid"], "expected_version": closed["lifecycle"]["version"]}
        request = self.jobs.request_reopen(
            self.job["id"], requester="operator", reason="Continue work", **scope,
        )["request"]
        self.jobs.decide_reopen(
            self.job["id"], request["id"], actor="operator", role="owner", decision="approve", **scope,
        )
        self.assertEqual(self.pin("done").status_code, 200)
        self.transition(self.jobs.get(self.job["id"]), "complete", "second-close")
        self.assertIsNotNone(self.jobs.delete(self.job["id"]))
        self.assertIsNone(JobStore(self.path).get_messages(self.job["id"]))
        self.assertEqual(self.pin("todo").status_code, 404)
