from aichat.server import app as room
from aichat.server.context import AppContext


def test_application_instances_do_not_share_runtime_state():
    first, second = room.create_app(), room.create_app()
    left, right = first.state.context, second.state.context
    assert isinstance(left, AppContext)
    assert first is left.app and second is right.app
    for key in ("config", "ws_clients", "room_settings", "_routing_refresh_lock",
                "agent_hats", "_away_state", "_websockets", "job_write_handlers",
                "message_dispatcher", "_agent_last_channel"):
        assert getattr(left, key) is not getattr(right, key)
    left.room_settings["channels"].append("first-only")
    assert "first-only" not in right.room_settings["channels"]
    left.jobs = object()
    assert left.job_write_handlers.get_jobs() is left.jobs
    assert right.job_write_handlers.get_jobs() is None
    left.set_shutdown_hook(lambda: None)
    assert right._shutdown_hook is None
    assert first is not room.app


def test_operator_tokens_are_scoped_to_each_application(tmp_path):
    from fastapi.testclient import TestClient
    from aichat.jobs.jobs import JobStore

    apps = [room.create_app(), room.create_app()]
    tokens = ["first-fixture", "second-fixture"]
    for i, app in enumerate(apps):
        context = app.state.context
        context.config = {"server": {"port": 8338}}
        context._install_security_middleware(tokens[i], context.config)
        context.jobs = JobStore(tmp_path / f"jobs-{i}.json")
    for i, app in enumerate(apps):
        jobs = app.state.context.jobs
        job = jobs.create("Fixture", "job", "general", "operator")
        msg = jobs.add_message(job["id"], "agent", "Pin this")
        path = f"/api/jobs/{job['id']}/messages/{msg['id']}/pin"
        body = {"job_uid": job["uid"], "state": "todo"}
        origin = "http://127.0.0.1:8338"
        with TestClient(app, base_url=origin, client=("127.0.0.1", 50000)) as client:
            for token in ("", tokens[1 - i]):
                headers = {"Origin": origin, "X-Session-Token": token}
                assert client.put(path, json=body, headers=headers).status_code == 403
                assert not jobs.get_messages(job["id"])[msg["id"]].get("pin_state")
            headers = {"Origin": origin, "X-Session-Token": tokens[i]}
            result = client.put(path, json=body, headers=headers)
            assert result.status_code == 200, result.text
            assert jobs.get_messages(job["id"])[msg["id"]]["pin_state"] == "todo"
