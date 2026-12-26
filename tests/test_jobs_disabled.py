"""Synthetic rooms exercise both sides of the startup capability."""
import json
from unittest.mock import patch

from fastapi.testclient import TestClient

from aichat.server import app as server

ORIGIN = "http://127.0.0.1:8338"


def configure(root, settings):
    folder = root / "config"
    folder.mkdir(exist_ok=True)
    (folder / "settings.json").write_text(json.dumps(settings))
    room = server.create_app().state.context
    with patch.object(server, "start_background_runners"), patch("aichat.server.mcp_bridge.set_app_context"):
        room.configure({"server": {"data_dir": str(root), "port": 8338}}, "fixture")
    return room


def client(room):
    return TestClient(room.app, base_url=ORIGIN, client=("127.0.0.1", 50000),
                      headers={"Origin": ORIGIN, "X-Session-Token": "fixture"})


def test_isolation_and_restore(tmp_path):
    root = tmp_path / "room"
    root.mkdir()
    original = configure(root, {})
    job = original.jobs.create("Hidden", "job", "general", "operator")
    before = (root / "jobs.json").read_bytes()
    off = configure(root, {"jobs_enabled": False})
    assert off.jobs is off.job_watchdog is off.app.state.job_gateway is off.app.state.job_service is None
    assert off._settings_payload()["jobs_enabled"] is False
    assert original._settings_payload()["jobs_enabled"] is True
    assert (root / "jobs.json").read_bytes() == before
    restored = configure(root, {})
    assert restored.jobs.get(job["id"])["uid"] == job["uid"]


def test_disabled_http_and_decisions(tmp_path):
    (tmp_path / "activities.json").write_text("[]")
    room = configure(tmp_path, {"jobs_enabled": False})
    assert (tmp_path / "activities.json").is_file()
    assert not (tmp_path / "jobs.json").exists()
    card = room.store.add("peer", "@user Choose", msg_type="decision", metadata={"choices": ["Yes", "No"]})
    room.store.add("peer", "Private title", msg_type="job_proposal",
                   metadata={"status": "accepted", "job_id": 70, "body": "Private body"})
    hidden = room.store.add("peer", "Hidden", msg_type="job_proposal")
    with client(room) as http:
        for method, path in [("GET", "/api/jobs"), ("PATCH", "/api/jobs/1"),
                             ("POST", "/api/jobs/1/messages"), ("DELETE", "/api/jobs/1"),
                             ("POST", f"/api/messages/{hidden['id']}/demote")]:
            reply = http.request(method, path, json={})
            assert reply.status_code == 403 and "disabled" in reply.text, reply.text
        history = http.get("/api/messages")
        assert "Hidden" not in history.text and "Private" not in history.text
        assert [row["text"] for row in history.json() if row["type"] == "job_created"] == ["Job #70"]
        assert "Choose" in http.get("/api/inbox").text
        result = http.post(f"/api/messages/{card['id']}/resolve_decision", json={"choice": "Yes"})
        assert result.status_code == 200, result.text
        assert "Choose" not in http.get("/api/inbox").text


def test_socket_has_no_job_snapshot_or_chat_fallback(tmp_path):
    room = configure(tmp_path, {"jobs_enabled": False})
    with client(room) as http, http.websocket_connect("ws://127.0.0.1:8338/ws?token=fixture") as ws:
        while True:
            frame = ws.receive_json()
            assert frame["type"] not in ("job", "jobs")
            if frame["type"] == "settings":
                assert frame["data"]["jobs_enabled"] is False
            if frame["type"] == "history_complete":
                break
        ws.send_json({"type": "message", "job_id": 3, "text": "do not post"})
        reply = ws.receive_json()
        while reply["type"] == "status":
            reply = ws.receive_json()
        assert "disabled" in reply["error"]
        assert not any(m["text"] == "do not post" for m in room.store.get_recent(20))


def test_off_background_and_rest_do_not_dispatch_jobs(tmp_path):
    room = configure(tmp_path, {"jobs_enabled": False})
    with patch.object(room, "require_jobs", side_effect=AssertionError("Job access")):
        assert room._make_background_check(tmp_path, None, None)()
        room._dispatch_wait_wakes()
    agent = {"name": "peer", "identity_id": "fixture", "base": "peer"}
    auth = {"Authorization": "Bearer synthetic"}
    with patch.object(room.registry, "resolve_token", return_value=agent), client(room) as http:
        for target in ({"job_id": 1}, {"job_uid": "test"}, {"metadata": {"job_id": 2}}):
            result = http.post("/api/send", json={"text": "reject", **target}, headers=auth)
            assert result.status_code == 403 and "disabled" in result.text, result.text
        result = http.post("/api/send", json={"text": "ordinary"}, headers=auth)
        assert result.status_code == 200, result.text
        assert [m["text"] for m in room.store.get_recent(10) if m["sender"] == "peer"] == ["ordinary"]
