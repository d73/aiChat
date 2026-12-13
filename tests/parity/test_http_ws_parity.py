"""Characterize browser and agent traffic against the current web server.

Set DCHATROOM_PARITY_TEMP to an existing scratch directory and run
python -m unittest discover -s tests/parity -p test_http_ws_parity.py -v.
"""

import io
import json
import os
import tempfile
import time
import unittest
import zipfile
from pathlib import Path

from http_ws_fixtures import web_server, web_socket
from dchatroom.jobs.jobs import JobStore
from dchatroom.server.store import MessageStore

SCRATCH = os.environ.get("DCHATROOM_PARITY_TEMP")
SNAPSHOT = (
    "log_status",
    "settings",
    "agents",
    "base_colors",
    "todos",
    "rules",
    "hats",
    "jobs",
    "schedules",
)


@unittest.skipUnless(SCRATCH, "set DCHATROOM_PARITY_TEMP to opt in to child-process parity tests")
class HttpWebSocketParityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory(dir=SCRATCH))).resolve()

    def payload(self, response, status: int = 200):
        self.assertEqual(response.status_code, status, response.text if response.status_code != 200 else "")
        return response.json()

    def event(self, ws, expected: str, known: tuple[str, ...] = ()) -> dict:
        deadline = time.monotonic() + 5
        while (remaining := deadline - time.monotonic()) > 0:
            frame = json.loads(ws.recv(timeout=remaining))
            if frame["type"] == "message" and frame["data"].get("system_event"):
                if expected == "system_message":
                    return frame
                continue
            if frame["type"] in known:
                continue
            self.assertEqual(frame["type"], expected, frame)
            return frame
        self.fail(f"Timed out waiting for {expected!r}")

    def snapshot(self, ws, history: list[dict] | None = None) -> dict:
        frames = {name: self.event(ws, name, ("status",))["data"] for name in SNAPSHOT}
        if history:
            self.assertEqual(self.event(ws, "history", ("status",)), {"type": "history", "messages": history})
        self.assertEqual(
            self.event(ws, "history_complete", ("status",)),
            {
                "type": "history_complete",
                "has_more": {"general": False, "system": False},
            },
        )
        self.assertIsInstance(self.event(ws, "status")["data"], dict)
        return frames

    def assert_fields(self, value: dict, expected: dict) -> None:
        self.assertEqual({key: value[key] for key in expected}, expected)

    def test_system_channel_reads_and_rejects_ordinary_writes(self):
        data = self.folder / "data"
        data.mkdir()
        store = MessageStore(data / "dchatroom_log.jsonl")
        public = store.add("user", "Ordinary chat")
        event = store.append_system_event("boot:fixture", category="server", action="ready")
        with web_server(self.folder) as http, web_socket(http) as ws:
            settings = self.snapshot(ws, [public, event])["settings"]
            self.assertEqual(settings["channels"][:2], ["general", "system"])
            self.assertEqual(self.payload(http.get("/api/messages", params={"channel": " SYSteM "})), [event])
            self.assertEqual(self.payload(http.get(f"/api/messages/{event['id']}")), event)

            for frame in (
                {"type": "message", "channel": " SyStEm ", "text": "forged @fixture"},
                {"type": "message", "channel": "general", "reply_to": event["id"], "text": "redirect"},
                {"type": "rule_propose", "channel": "System", "text": "forged rule"},
                {"type": "channel_create", "name": " GENERAl "},
                {"type": "channel_rename", "old_name": "general", "new_name": "system"},
                {"type": "channel_delete", "name": "System"},
                {"type": "channel_archive", "name": "system"},
                {"type": "channel_hide", "name": "system"},
                {"type": "channel_reorder", "order": ["system", "general"]},
                {"type": "update_settings", "data": {"channels": ["system", "general"]}},
            ):
                ws.send(json.dumps(frame))
                self.event(ws, "channel_error", ("status",))
            ws.send(json.dumps({"type": "todo_add", "id": event["id"]}))
            ws.send(json.dumps({"type": "delete", "ids": [event["id"]]}))
            ws.send(json.dumps({"type": "load_earlier", "channel": "system", "before_id": event["id"] + 1, "limit": 1}))
            self.assertEqual(self.event(ws, "history_earlier", ("status",))["messages"], [event])

            self.payload(http.post("/api/jobs", json={"title": "Forged", "channel": "System"}), 403)
            self.payload(http.post("/api/jobs", json={"title": "Redirect", "anchor_msg_id": event["id"]}), 403)
            registration = self.payload(http.post("/api/register", json={"base": "codex", "name": "fixture-system"}))
            registered = self.event(ws, "system_message", ("agents", "status", "log_status"))["data"]
            self.assertEqual(registered["system_event"], {
                "category": "agents", "action": "registered", "actor": "agent", "agent": "fixture-system",
            })
            for private in (registration["token"], registration["identity_id"]):
                self.assertNotIn(private, json.dumps(registered))
            self.payload(http.post("/api/send", json={"text": "forged", "channel": "SYSTEM"},
                                   headers={"Authorization": f"Bearer {registration['token']}"}), 403)
            self.payload(http.post("/api/history/clear", json={"channel": "system"},
                                   headers={"X-Forwarded-For": "127.0.0.1"}), 403)
            self.assertEqual(self.payload(http.get("/api/messages", params={"channel": "system"})),
                             [event, registered])
            self.assertEqual(self.payload(http.post("/api/history/clear", json={"channel": "system"})),
                             {"ok": True, "channel": "system"})
            self.assertEqual(self.payload(http.get("/api/messages", params={"channel": "system"})), [])
            self.assertEqual(self.payload(http.get(f"/api/messages/{public['id']}")), public)

    def test_registration_agent_send_and_websocket_mention(self) -> None:
        with web_server(self.folder) as http, web_socket(http) as ws:
            self.assertEqual(self.snapshot(ws)["agents"], {})
            self.assertEqual(self.payload(http.post("/api/register", json={}), 400), {"error": "base is required"})
            agent = self.payload(http.post("/api/register", json={"base": "codex", "name": "fixture-worker"}))
            self.assert_fields(agent, {"name": "fixture-worker", "base": "codex", "state": "active", "slot": 1})
            self.assertTrue(agent["token"])
            self.assertTrue(agent["identity_id"])
            roster = self.event(ws, "agents")["data"]
            self.assertEqual(
                roster,
                {"fixture-worker": {key: agent[key] for key in ("identity_id", "base", "label", "color", "state")}},
            )
            self.assertTrue(self.event(ws, "status")["data"][agent["name"]]["available"])

            self.assertEqual(
                self.payload(http.post("/api/send", json={"text": "hello"}), 401),
                {
                    "error": "missing Authorization: Bearer <token>",
                },
            )
            first = self.payload(
                http.post(
                    "/api/send",
                    json={"text": "hello"},
                    headers={
                        "Authorization": f"Bearer {agent['token']}",
                    },
                )
            )
            self.assert_fields(
                first,
                {
                    "sender": "fixture-worker",
                    "sender_kind": "agent",
                    "sender_identity": agent["identity_id"],
                    "sender_base": "codex",
                    "text": "hello",
                    "channel": "general",
                    "type": "chat",
                },
            )
            self.assertEqual(self.event(ws, "message", ("status", "log_status"))["data"], first)

            text = "@fixture-worker follow up"
            ws.send(json.dumps({"type": "message", "sender": "user", "text": text, "reply_to": first["id"]}))
            second = self.event(ws, "message", ("status", "log_status"))["data"]
            self.assert_fields(
                second,
                {
                    "id": first["id"] + 1,
                    "sender": "user",
                    "sender_kind": "human",
                    "text": text,
                    "reply_to": first["id"],
                    "channel": "general",
                    "type": "chat",
                },
            )
            self.assertEqual(self.payload(http.get("/api/messages?channel=general")), [first, second])
            self.assertEqual(self.payload(http.get("/api/messages?channel=general&limit=1")), [second])
            self.assertEqual(self.payload(http.get(f"/api/messages?since_id={second['id']}&channel=general")), [])
            self.assertEqual(self.payload(http.get(f"/api/messages/{second['id']}")), second)
            self.assertEqual(self.payload(http.get("/api/messages/9999"), 404), {"error": "message not found"})
            self.assert_mention(agent["identity_id"], second["id"], text)

    def test_rules_over_http_and_websocket(self) -> None:
        with web_server(self.folder) as http, web_socket(http) as ws:
            self.assertEqual(self.snapshot(ws)["rules"], [])
            agent = self.payload(http.post("/api/register", json={"base": "codex", "name": "fixture-worker"}))
            bearer = {"Authorization": f"Bearer {agent['token']}", "X-Session-Token": ""}
            denied = {"error": "forbidden: invalid or missing session token"}
            self.assertEqual(self.payload(http.get("/api/rules", headers=bearer), 403), denied)
            self.assertEqual(
                self.payload(http.post("/api/messages/1/resolve_rule_proposal", headers=bearer), 403),
                denied,
            )

            ws.send(json.dumps({"type": "rule_propose", "text": "Shared rule", "initial_status": "active"}))
            rule = self.event(ws, "rule", ("agents", "status"))
            self.assertEqual(rule["action"], "propose")
            self.assertEqual(self.payload(http.get("/api/rules")), [rule["data"]])
            active = self.payload(http.get("/api/rules/active", headers=bearer))
            self.assertEqual(
                active, {"epoch": 1, "rules": ["Shared rule"], "audience": [], "refresh_interval": 10},
            )

            name = agent["name"]
            sync_path = f"/api/rules/agent_sync/{name}"
            self.assertEqual(
                self.payload(http.post(sync_path, content="{", headers=bearer), 400),
                {"error": "invalid json"},
            )
            self.assertEqual(
                self.payload(http.post(sync_path, json={"epoch": 1}, headers=bearer)),
                {"ok": True},
            )
            self.assertEqual(
                self.payload(http.get("/api/rules/freshness")),
                {"epoch": 1, "agents": {name: {"last_epoch": 1, "status": "fresh"}}},
            )

            self.assertEqual(self.payload(http.post("/api/rules/remind")), {"ok": True})
            reminder = {"type": "rules_remind", "data": {}}
            self.assertEqual(self.event(ws, "rules_remind", ("status",)), reminder)
            ws.send(json.dumps({"type": "rule_remind"}))
            self.assertEqual(self.event(ws, "rules_remind", ("status",)), reminder)
            self.assertEqual(
                self.payload(http.get("/api/rules/freshness")),
                {"epoch": 3, "agents": {name: {"last_epoch": 1, "status": "stale"}}},
            )

    def assert_mention(self, identity: str, message_id: int, text: str) -> None:
        queue = self.folder / "data" / "identity_triggers" / identity
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            entries = list(queue.glob("*.json"))
            if entries:
                (entry,) = entries
                self.assert_fields(
                    json.loads(entry.read_text(encoding="utf-8")),
                    {
                        "kind": "mention",
                        "channel": "general",
                        "mention_id": message_id,
                        "sender": "user",
                        "text": f"user: {text}",
                    },
                )
                return
            time.sleep(0.025)
        self.fail("WebSocket mention was not routed to the registered identity")

    def create_job(self, http, ws) -> dict:
        job = self.payload(http.post("/api/jobs", json={"title": "Parity Job", "body": "Test thread"}))
        self.assert_fields(job, {"title": "Parity Job", "body": "Test thread", "status": "open", "channel": "general"})
        self.assertEqual(job["lifecycle"]["core_id"], "core.todo")
        self.assertEqual(
            self.event(ws, "job", ("status", "log_status")),
            {
                "type": "job",
                "action": "create",
                "data": job,
            },
        )
        self.assert_fields(
            self.event(ws, "message", ("status", "log_status"))["data"],
            {
                "type": "job_created",
                "text": "Job created: Parity Job",
                "metadata": {"job_id": job["id"]},
            },
        )
        return job

    def post_job_reply(self, http, ws, job: dict) -> dict:
        endpoint = f"/api/jobs/{job['id']}/messages"
        reply = self.payload(http.post(endpoint, json={"text": "  thread reply  ", "sender": "user"}))
        self.assert_fields(reply, {"id": 0, "job_id": job["id"], "text": "thread reply", "sender": "user"})
        self.assertEqual(
            self.event(ws, "job", ("status",)),
            {
                "type": "job",
                "action": "message",
                "data": {"job_id": job["id"], "message": reply},
            },
        )
        stored = {key: value for key, value in reply.items() if key != "job_id"}
        self.assertEqual(self.payload(http.get(endpoint)), [stored])
        return stored

    def test_job_list_detail_and_thread_post(self) -> None:
        with web_server(self.folder) as http, web_socket(http) as ws:
            self.assertEqual(self.snapshot(ws)["jobs"], [])
            self.assertEqual(self.payload(http.get("/api/jobs/9999"), 404), {"error": "Job not found"})
            job = self.create_job(http, ws)
            self.assertEqual(self.payload(http.get("/api/jobs?channel=general&status=open")), [job])
            self.assertEqual(self.payload(http.get("/api/jobs?channel=other")), [])
            self.assertEqual(self.payload(http.get(f"/api/jobs/{job['id']}")), job)
            self.assertEqual(
                self.payload(http.post(f"/api/jobs/{job['id']}/messages", json={}), 400),
                {
                    "error": "text or attachments required",
                },
            )
            self.post_job_reply(http, ws, job)

    def test_job_reads_use_storage_loaded_by_configure(self) -> None:
        data = self.folder / "data"
        data.mkdir()
        jobs = JobStore(str(data / "jobs.json"))
        job = jobs.create("Preconfigured job", "", "general", "user")
        job_id = job["id"]
        jobs.add_message(job_id, "user", "Saved before server startup")
        detail = f"/api/jobs/{job_id}"

        with web_server(self.folder) as http:
            self.assertEqual(self.payload(http.get("/api/jobs")), [jobs.get(job_id)])
            self.assertEqual(self.payload(http.get(detail)), jobs.get(job_id))
            self.assertEqual(self.payload(http.get(f"{detail}/messages")), jobs.get_messages(job_id))
            self.assertEqual(self.payload(http.get("/api/jobs/9999"), 404), {"error": "Job not found"})
            self.assertEqual(self.payload(http.get("/api/jobs/9999/messages"), 404), {"error": "not found"})

    def create_schedule(self, http, ws) -> dict:
        send_at = int(time.time()) + 86400
        schedule = self.payload(
            http.post(
                "/api/schedules",
                json={
                    "prompt": "scheduled reminder",
                    "targets": ["codex"],
                    "spec": "every 1d",
                    "one_shot": True,
                    "send_at": send_at,
                },
            )
        )
        self.assert_fields(
            schedule,
            {
                "prompt": "scheduled reminder",
                "targets": ["codex"],
                "channel": "general",
                "interval_seconds": 86400,
                "one_shot": True,
                "next_run": send_at,
                "active": True,
                "daily_at": None,
                "last_run": None,
            },
        )
        self.assertEqual(
            self.event(ws, "schedule", ("status",)),
            {
                "type": "schedule",
                "action": "create",
                "data": schedule,
            },
        )
        return schedule

    def test_history_export_and_import_round_trip(self) -> None:
        source = self.folder / "source"
        target = self.folder / "target"
        source.mkdir()
        target.mkdir()

        with web_server(source) as http, web_socket(http) as ws:
            self.snapshot(ws)
            ws.send(json.dumps({"type": "message", "sender": "user", "text": "Parent café"}))
            parent = self.event(ws, "message", ("status", "log_status"))["data"]
            ws.send(json.dumps({
                "type": "message", "sender": "user", "text": "Reply", "reply_to": parent["id"],
            }))
            reply = self.event(ws, "message", ("status", "log_status"))["data"]
            job = self.create_job(http, ws)
            attachment = self.payload(http.post("/api/upload", files={"file": ("note.txt", b"file fixture")}))
            thread = self.payload(http.post(
                f"/api/jobs/{job['id']}/messages", json={"text": "Attachment", "attachments": [attachment]},
            ))
            self.assertEqual(http.get(attachment["url"], headers={"X-Session-Token": "denied"}).status_code, 403)
            self.assertEqual(http.get(attachment["url"]).content, b"file fixture")
            self.assertEqual(http.get("/api/export", headers={"X-Session-Token": "denied"}).status_code, 403)
            response = http.get("/api/export")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["content-type"], "application/zip")
            blob = response.content

        with zipfile.ZipFile(io.BytesIO(blob)) as archive:
            self.assertEqual(archive.namelist(), [
                "manifest.json", "messages.jsonl", "jobs.json", "rules.json", "summaries.json",
            ])
            manifest = json.loads(archive.read("manifest.json"))
            self.assertEqual(manifest["schema_version"], 1)
            self.assertEqual(manifest["counts"], {"messages": 3, "jobs": 1, "rules": 0, "summaries": 0})
            self.assertFalse(manifest["attachments_included"])
            messages = archive.read("messages.jsonl").splitlines()
            self.assertEqual([json.loads(line)["id"] for line in messages][:2], [parent["id"], reply["id"]])
            self.assertEqual(json.loads(messages[1])["reply_to_uid"], json.loads(messages[0])["uid"])
            (exported_job,) = json.loads(archive.read("jobs.json"))
            self.assertEqual(exported_job["uid"], job["uid"])
            self.assertEqual(exported_job["messages"][0]["uid"], thread["uid"])
            self.assertEqual(exported_job["messages"][0]["attachments"], [attachment])

        with web_server(target) as http, web_socket(http) as ws:
            self.snapshot(ws)
            files = {"file": ("history.zip", blob, "application/zip")}
            self.assertEqual(http.post("/api/import", files=files, headers={"X-Session-Token": "denied"}).status_code, 403)
            report = self.payload(http.post("/api/import", files=files))
            self.assertEqual(self.event(ws, "reload", ("status", "log_status")), {"type": "reload"})
            self.assertTrue(report["ok"])
            self.assertEqual(report["sections"]["messages"]["created"], 3)
            imported = self.payload(http.get("/api/messages?channel=general"))
            restored_parent, restored_reply = imported[:2]
            self.assertEqual(restored_parent["text"], "Parent café")
            self.assertEqual(restored_reply["reply_to"], restored_parent["id"])
            (restored_job,) = self.payload(http.get("/api/jobs"))
            self.assertEqual(restored_job["uid"], job["uid"])
            self.assertEqual(restored_job["messages"][0]["attachments"], [attachment])
            self.assertEqual(http.get(attachment["url"]).status_code, 404)

    def test_session_draft_run_and_template_persist_across_restart(self) -> None:
        api = "/api/sessions"
        denied = {"error": "forbidden: invalid or missing session token"}
        draft_request = {"agent": "fixture-worker", "description": "Review the fixture"}
        template = {
            "name": "Fixture review",
            "description": "Review a fixture.",
            "roles": ["reviewer"],
            "phases": [
                {"name": "Review", "participants": ["reviewer"], "prompt": "Review it.", "is_output": True},
            ],
        }
        with web_server(self.folder) as http, web_socket(http) as ws:
            self.snapshot(ws)
            agent = self.payload(http.post("/api/register", json={"base": "codex", "name": "fixture-worker"}))
            bearer = {"Authorization": f"Bearer {agent['token']}", "X-Session-Token": ""}
            for method, route in (
                ("GET", "templates"), ("GET", "active"), ("GET", "active-all"),
                ("POST", "start"), ("POST", "1/end"), ("POST", "request-draft"),
                ("POST", "save-draft"), ("DELETE", "templates/code-review"),
            ):
                with self.subTest(method=method, route=route):
                    self.assertEqual(self.payload(http.request(method, f"{api}/{route}", headers=bearer), 403), denied)

            self.assertIsNone(self.payload(http.get(f"{api}/active")))
            self.assertEqual(self.payload(http.get(f"{api}/active-all")), [])
            self.assertEqual(
                self.payload(http.post(f"{api}/request-draft", json={"agent": agent["name"]}), 400),
                {"error": "agent and description required"},
            )
            self.assertEqual(self.payload(http.post(f"{api}/request-draft", json=draft_request)), {"ok": True})
            notice = self.event(ws, "message", ("agents", "status", "log_status"))["data"]
            self.assertEqual(notice["text"], "Requested session draft from @fixture-worker. Wait for a proposal.")

            self.payload(http.post("/api/send", headers=bearer, json={"text": "```session\ninvalid json\n```"}))
            invalid = self.event(ws, "message", ("status", "log_status"))["data"]
            self.assert_fields(invalid, {"type": "session_draft", "sender": "system"})
            self.assert_fields(invalid["metadata"], {"valid": False, "revision": 1, "proposed_by": agent["name"]})
            self.assertEqual(
                self.payload(http.post(f"{api}/save-draft", json={"message_id": invalid["id"]}), 400),
                {"error": "draft is not valid"},
            )

            draft_ref = invalid["metadata"]["draft_id"]
            revision = f"Revision [{draft_ref}]\n```session\n{json.dumps(template)}\n```"
            self.payload(http.post("/api/send", headers=bearer, json={"text": revision}))
            draft = self.event(ws, "message", ("status", "log_status"))["data"]
            self.assert_fields(draft, {"type": "session_draft", "sender": "system"})
            self.assert_fields(draft["metadata"], {"valid": True, "revision": 2, "draft_id": draft_ref})
            template_id = f"draft-{draft_ref}"
            self.assertEqual(draft["metadata"]["template"], {**template, "id": template_id})
            self.assertEqual(
                self.payload(http.post(f"{api}/save-draft", json={"message_id": draft["id"]})),
                {"ok": True, "template_id": template_id},
            )
            custom_template = {**template, "id": template_id, "is_custom": True}
            self.assertIn(custom_template, self.payload(http.get(f"{api}/templates")))

            body = {"draft_message_id": draft["id"], "goal": "Ship the fixture"}
            run = self.payload(http.post(f"{api}/start", json=body))
            self.assert_fields(run, {"template_id": template_id, "cast": {"reviewer": agent["name"]}})
            self.assertNotIn("inline_template", run)
            for action in ("create", "update"):
                event = self.event(ws, "session", ("status", "log_status"))
                self.assertEqual((event["action"], event["data"]["id"]), (action, run["id"]))
                self.assertNotIn("inline_template", event["data"])
            for message_type in ("session_start", "session_phase"):
                banner = self.event(ws, "message", ("status", "log_status"))["data"]
                self.assertEqual((banner["type"], banner["metadata"]["session_id"]), (message_type, run["id"]))
            self.assertEqual(
                self.payload(http.post(f"{api}/start", json=body), 409),
                {"error": "could not start session (one may already be active)"},
            )
            active = self.payload(http.get(f"{api}/active"))
            self.assert_fields(active, {"id": run["id"], "phase_name": "Review", "waiting_on": agent["name"]})
            self.assertEqual(self.payload(http.get(f"{api}/active-all")), [active])

        with web_server(self.folder) as http, web_socket(http) as ws:
            self.snapshot(ws, self.payload(http.get("/api/messages")))
            self.assertIn(custom_template, self.payload(http.get(f"{api}/templates")))
            self.assert_fields(self.payload(http.get(f"{api}/active")),
                               {"id": run["id"], "phase_name": "Review", "waiting_on": agent["name"]})
            end = f"{api}/{run['id']}/end"
            self.assert_fields(self.payload(http.post(end)), {"id": run["id"], "state": "interrupted"})
            banner = self.event(ws, "message", ("status", "log_status"))["data"]
            self.assertEqual((banner["type"], banner["metadata"]["session_id"]), ("session_end", run["id"]))
            event = self.event(ws, "session", ("status", "log_status"))
            self.assertEqual((event["action"], event["data"]["id"]), ("interrupt", run["id"]))
            self.assertEqual(self.payload(http.post(end), 404), {"error": "session not found or already ended"})
            self.assertIsNone(self.payload(http.get(f"{api}/active")))
            self.assertEqual(self.payload(http.delete(f"{api}/templates/{template_id}")),
                             {"ok": True, "template_id": template_id})
            self.assertNotIn(custom_template, self.payload(http.get(f"{api}/templates")))
            self.assertEqual(self.payload(http.delete(f"{api}/templates/code-review"), 404),
                             {"error": "template not found or not custom"})

    def test_schedule_create_toggle_and_delete(self) -> None:
        with web_server(self.folder) as http, web_socket(http) as ws:
            self.assertEqual(self.snapshot(ws)["schedules"], [])
            self.assertEqual(
                self.payload(http.post("/api/schedules", json={}), 400),
                {
                    "error": "prompt, targets, and spec are required",
                },
            )
            schedule = self.create_schedule(http, ws)
            endpoint = f"/api/schedules/{schedule['id']}"
            self.assertEqual(self.payload(http.get("/api/schedules")), [schedule])
            paused = self.payload(http.patch(f"{endpoint}/toggle"))
            self.assertEqual(paused, {**schedule, "active": False})
            self.assertEqual(
                self.event(ws, "schedule", ("status",)),
                {
                    "type": "schedule",
                    "action": "update",
                    "data": paused,
                },
            )
            self.assertEqual(self.payload(http.delete(endpoint)), {"ok": True})
            self.assertEqual(
                self.event(ws, "schedule", ("status",)),
                {
                    "type": "schedule",
                    "action": "delete",
                    "data": paused,
                },
            )
            self.assertEqual(self.payload(http.get("/api/schedules")), [])

    def test_restart_replays_history_and_persisted_jobs_and_schedules(self) -> None:
        with web_server(self.folder) as http, web_socket(http) as ws:
            self.snapshot(ws)
            ws.send(json.dumps({"type": "message", "text": "save across restart"}))
            first = self.event(ws, "message", ("status", "log_status"))["data"]
            job = self.create_job(http, ws)
            job_path = f"/api/jobs/{job['id']}"
            reply = self.post_job_reply(http, ws, job)
            saved_job = self.payload(http.get(job_path))
            schedule = self.create_schedule(http, ws)
            history = self.payload(http.get("/api/messages?channel=general"))
            self.assertEqual([message["type"] for message in history], ["chat", "job_created"])
            self.assertEqual(history[0], first)

        with web_server(self.folder) as http, web_socket(http) as ws:
            frames = self.snapshot(ws, history)
            self.assertEqual(frames["jobs"], [saved_job])
            self.assertEqual(frames["schedules"], [schedule])
            self.assertEqual(self.payload(http.get("/api/messages?channel=general")), history)
            self.assertEqual(self.payload(http.get(job_path)), saved_job)
            self.assertEqual(self.payload(http.get(f"{job_path}/messages")), [reply])
            self.assertEqual(self.payload(http.get("/api/schedules")), [schedule])
            ws.send(json.dumps({"type": "message", "text": "live after restart"}))
            after = self.event(ws, "message", ("status", "log_status"))["data"]
            self.assert_fields(after, {"id": history[-1]["id"] + 1, "text": "live after restart"})
