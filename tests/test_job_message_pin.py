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
from aichat.jobs.gateway import JobGateway
from aichat.jobs.job_service import JobService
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
        self.handlers = JobWriteHandlers(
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
        app.state.job_service = JobService(self.jobs, None, None, None)
        app.state.job_gateway = JobGateway(app.state.job_service, self.jobs)
        app.include_router(build_router(self.handlers, missing_job=missing_job))
        self.app = app
        self.client = self.enterContext(TestClient(app, client=("127.0.0.1", 50000)))
        self.headers = {"x-session-token": "test-session"}

    def url(self, msg_id=0):
        return f"/api/jobs/{self.job['id']}/messages/{msg_id}/pin"

    def pin(self, state, msg_id=0):
        return self.client.put(
            self.url(msg_id), headers=self.headers, json={"job_uid": self.job["uid"], "state": state},
        )

    def test_reply_link_is_local_durable_and_validated_before_delivery(self):
        service = self.app.state.job_service
        service._deliver_mentions = Mock()
        job_id = self.job["id"]
        url = f"/api/jobs/{job_id}/messages"

        def send(**fields):
            return self.client.post(url, json={"text": "child", **fields}, headers=self.headers)

        pair = {"reply_to": 0, "reply_job_uid": self.job["uid"]}
        before = self.path.read_bytes()
        for bad in (None, False, "0", -1, 0.0):
            self.assertEqual(send(**{**pair, "reply_to": bad}).status_code, 400)
        self.assertEqual(send(reply_to=0).status_code, 400)
        self.assertEqual(send(reply_job_uid=self.job["uid"]).status_code, 400)
        self.assertEqual(send(reply_to=0, reply_job_uid=self.other_job["uid"]).status_code, 409)
        self.assertEqual(send(reply_to=999, reply_job_uid=self.job["uid"]).status_code, 409)
        self.assertEqual(before, self.path.read_bytes())
        self.assertFalse(self.events)
        service._deliver_mentions.assert_not_called()
        child = send(**pair).json()
        self.assertEqual(child["reply_to"], 0)
        self.assertNotIn("reply_job_uid", child)
        self.jobs.delete_message(job_id, 0)
        before = self.path.read_bytes()
        self.assertEqual(send(**pair).status_code, 409)
        self.assertEqual(before, self.path.read_bytes())
        service._deliver_mentions.assert_called_once()
        self.assertEqual(JobStore(self.path).get_messages(job_id)[-1]["reply_to"], 0)
        self.jobs.delete_message(job_id, child["id"])
        self.assertNotIn("reply_to", self.jobs.get_messages(job_id)[-1])
        self.assertNotIn("reply_to", send().json())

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

    def pinned_upload_message(self):
        self.channel_store.upload_dir = self.root / "uploads"
        self.channel_store.upload_dir.mkdir()
        upload = self.channel_store.upload_dir / "job-message.png"
        upload.write_bytes(b"test upload")
        message = self.jobs.add_message(
            self.job["id"], "operator", "Pinned message",
            attachments=[{"url": f"/uploads/{upload.name}"}],
        )
        msg_id = message["id"]
        self.assertEqual(self.pin("todo", msg_id).status_code, 200)
        self.events.clear()
        return msg_id, upload

    def test_delete_requires_operator_before_job_store_access(self):
        msg_id, upload = self.pinned_upload_message()
        job_id = self.job["id"]
        url = f"/api/jobs/{job_id}/messages/{msg_id}"
        self.check_job_delete_denied(job_id, url, upload)

    def test_job_archive_and_permanent_delete_require_operator(self):
        _, upload = self.pinned_upload_message()
        job_id = self.job["id"]
        url = f"/api/jobs/{job_id}"
        self.check_job_delete_denied(job_id, url, upload)
        response = self.client.delete(url, headers=self.headers)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(JobStore(self.path).get(job_id)["lifecycle"]["core_id"], "core.closed")
        self.assertEqual(upload.read_bytes(), b"test upload")
        self.events.clear()
        self.check_job_delete_denied(job_id, url + "?permanent=true", upload)
        response = self.client.delete(url + "?permanent=true", headers=self.headers)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIsNone(JobStore(self.path).get(job_id))
        self.assertFalse(upload.exists())

    def check_job_delete_denied(self, job_id, url, upload):
        remote = self.enterContext(TestClient(self.app, client=("192.0.2.1", 50001)))
        cases = [
            ("no session", self.client, {}),
            ("invalid session", self.client, {"x-session-token": "invalid"}),
            ("nonlocal client", remote, self.headers),
            ("agent credentials", self.client, {**self.headers, "x-agent-token": "fixture-agent"}),
            ("forwarded identity", self.client, {**self.headers, "forwarded": "for=127.0.0.1"}),
        ]
        before = self.path.read_bytes()
        messages = self.jobs.get_messages(job_id)
        with patch.object(self.handlers, "get_jobs", side_effect=AssertionError("unexpected JobStore access")):
            for name, client, headers in cases:
                with self.subTest(name=name, url=url):
                    response = client.delete(url, headers=headers)
                    self.assertEqual(response.status_code, 403, response.text)
                    self.assertEqual(response.json(), {"error": "operator access required"})
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.jobs.get_messages(job_id), messages)
        self.assertEqual(self.events, [])
        self.assertEqual(upload.read_bytes(), b"test upload")

    def test_operator_delete_soft_deletes_and_clears_pin(self):
        msg_id, upload = self.pinned_upload_message()
        job_id = self.job["id"]
        url = f"/api/jobs/{job_id}/messages/{msg_id}"
        response = self.client.delete(url, headers=self.headers)
        payload = {"job_id": job_id, "message_id": msg_id}
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {"ok": True, **payload})
        message = JobStore(self.path).get_messages(job_id)[msg_id]
        self.assertTrue(message["deleted"])
        self.assertEqual(message["text"], "")
        self.assertEqual(message["attachments"], [])
        self.assertNotIn("pin_state", message)
        self.assertFalse(upload.exists())
        self.assertEqual(self.events, [("message_delete", payload, self.path.read_bytes())])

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
