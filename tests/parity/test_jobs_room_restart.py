"""Exercise a real isolated room through enabled, disabled and restored startup."""
import json
import os
import tempfile
import unittest
from pathlib import Path

from aichat.jobs.jobs import JobStore
from http_ws_fixtures import web_server, web_socket


@unittest.skipUnless(os.environ.get("AICHAT_PARITY_TEMP"), "requires isolated parity scratch")
class JobsRoomRestart(unittest.TestCase):
    def test_room_retains_jobs_and_agent_chat(self):
        temp = tempfile.TemporaryDirectory(dir=os.environ["AICHAT_PARITY_TEMP"])
        root = Path(self.enterContext(temp)).resolve()
        data = root / "data"
        data.mkdir()
        store = JobStore(data / "jobs.json")
        job = store.create("Retained work", "", "general", "user")
        store.add_message(job["id"], "user", "original reply")
        url = f"/api/jobs/{job['id']}"
        with web_server(root) as http:
            original = http.get(url).json()
            thread = http.get(url + "/messages").json()
            self.assertEqual(thread[-1]["text"], "original reply")

        settings = root / "config" / "settings.json"
        settings.parent.mkdir(exist_ok=True)

        def switch(enabled):
            config = json.loads(settings.read_bytes()) if settings.exists() else {}
            config["jobs_enabled"] = enabled
            settings.write_text(json.dumps(config), encoding="utf-8")

        switch(False)
        saved = (data / "jobs.json").read_bytes()
        with web_server(root) as http, web_socket(http) as ws:
            frames = {}
            for _ in range(40):
                event = json.loads(ws.recv(timeout=5))
                if event["type"] == "history_complete":
                    break
                frames[event["type"]] = event.get("data")
            else:
                self.fail("chat did not initialize")
            self.assertIs(frames["settings"]["jobs_enabled"], False)
            self.assertFalse(frames.get("jobs"))
            for response in (
                http.get("/api/jobs"), http.get(url), http.get(url + "/messages"),
                http.patch(url, json={"title": "forbidden"}),
                http.post(url + "/messages", json={"text": "must stay private"}),
            ):
                self.assertEqual(response.status_code, 403)
                self.assertIn("job", response.json()["detail"].lower())
            agent = http.post("/api/register", json={"base": "codex", "name": "fixture-worker"}).json()
            result = http.post("/api/send", json={"text": "ordinary reply"},
                               headers={"Authorization": f"Bearer {agent['token']}"})
            self.assertEqual(result.status_code, 200)
            self.assertEqual(result.json()["sender_identity"], agent["identity_id"])
            self.assertEqual(http.get("/api/inbox").status_code, 200)
        self.assertEqual((data / "jobs.json").read_bytes(), saved)

        switch(True)
        with web_server(root) as http:
            self.assertEqual(http.get(url).json(), original)
            self.assertEqual(http.get(url + "/messages").json(), thread)
            history = http.get("/api/messages", params={"channel": "general"}).json()
            self.assertEqual([m["text"] for m in history if m.get("sender") == "fixture-worker"],
                             ["ordinary reply"])
            self.assertFalse(any(m.get("text") == "must stay private" for m in history))
