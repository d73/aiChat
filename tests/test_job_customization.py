"""Exercise customization only in temporary rooms with synthetic authority."""
from unittest.mock import Mock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from aichat.jobs.customization import JobCustomization, REQUEST
from aichat.jobs.jobs import JobStore
from aichat.server.web_routes.customization import build_router, operator_for


def room(root):
    return JobCustomization(JobStore(root / "jobs.json"), test_room=True,
                            channel="dtu", reviewer="reviewer")


def test_chat(tmp_path):
    app = FastAPI()
    app.state.jobs_enabled = True
    app.include_router(build_router())
    policy = room(tmp_path)
    with TestClient(app) as client:
        def post(action, **kwargs):
            return client.post("/api/jobs/customization", json=dict(channel="dtu", action=action, **kwargs))

        assert post("preview", text=REQUEST).status_code == 403
        app.state.job_customization = policy
        assert post("preview", text="approve everything").status_code == 400
        preview = post("preview", text=REQUEST).json()
        assert preview["version"] == 1 and not preview["can_activate"]
        rows = post("simulate").json()["simulation"]
        assert [(r["minute"], r["alerts"]) for r in rows] == [(0, 0), (29, 0), (30, 1)]
        assert not any(r["can_close"] for r in rows)
        assert post("activate", version=1, operator=True).status_code == 403
        assert not policy._path.exists()
        app.dependency_overrides[operator_for] = lambda: "operator"
        assert post("activate", version=1).json()["active"]
        assert post("activate", version=1).status_code == 409
        assert post("preview_undo").json()["version"] == 2
        app.dependency_overrides.clear()
        assert post("undo", version=2).status_code == 403
        assert room(tmp_path).active
        app.state.jobs_enabled = False
        assert post("simulate").status_code == 403


def activate(policy):
    policy.command(dict(channel="dtu", action="activate", version=1), operator="operator")


def create(policy):
    return policy.store.create("Design", "job", "dtu", "lead", assignee="owner",
                               status="done", **policy.creation("dtu", ["UI"]))


def review(policy, job, action, actor):
    return policy.store.review(job["id"], actor=actor, action=action, job_uid=job["uid"],
                               expected_version=job["lifecycle"]["version"])


def test_scope_timer_and_undo(tmp_path):
    policy = room(tmp_path)
    old = create(policy)
    activate(policy)
    assert not policy.creation("other", ["UI"])
    assert not policy.creation("dtu", ["build"])
    assert policy.store.get(old["id"])["workflow"]["id"] == "standard"
    job = create(policy)
    assert job["workflow"]["policy_version"] == 2
    job = review(policy, job, "request", "owner")
    with pytest.raises(PermissionError):
        review(policy, job, "approve", "owner")
    with pytest.raises(ValueError, match="approval"):
        policy.store.update_status(job["id"], "archived")
    alert = Mock()
    start = job["workflow"]["requested_at"]
    policy.tick(start + 1799, alert)
    alert.assert_not_called()
    policy.tick(start + 1800, alert)
    assert policy.store.get(job["id"])["workflow"]["overdue"]
    policy = room(tmp_path)
    policy.tick(start + 1801, alert)
    alert.assert_called_once_with(job["id"], "lead")
    job = review(policy, job, "approve", "reviewer")
    assert not job["workflow"]["overdue"]
    policy.store.add_message(job["id"], "owner", "reply")
    before = (tmp_path / "jobs.json").read_bytes()
    policy.command(dict(channel="dtu", action="undo", version=2), operator="operator")
    assert (tmp_path / "jobs.json").read_bytes() == before
    policy = room(tmp_path)
    assert create(policy)["workflow"]["id"] == "standard"
    saved = policy.store.get(job["id"])
    assert saved["workflow"]["state"] == "approved"
    assert saved["messages"][-1]["text"] == "reply"


def test_failed_activation(tmp_path):
    policy = room(tmp_path)
    with patch("aichat.jobs.customization.atomic_write_text", side_effect=OSError):
        with pytest.raises(OSError):
            activate(policy)
    assert not policy.active and policy.version == 1
    assert not room(tmp_path).active


def test_recovery_and_second_cycle(tmp_path):
    policy = room(tmp_path)
    activate(policy)
    job = review(policy, create(policy), "request", "owner")
    when = job["workflow"]["requested_at"] + 1800
    alert = Mock()
    with patch.object(policy.store, "deliver_review", side_effect=InterruptedError):
        with pytest.raises(InterruptedError):
            policy.tick(when, alert)
    policy = room(tmp_path)
    policy.tick(when, alert)
    alert.assert_called_once_with(job["id"], "lead")
    job = review(policy, job, "request_changes", "reviewer")
    job = review(policy, job, "request", "owner")
    when = job["workflow"]["requested_at"] + 1800
    alert.side_effect = OSError
    with pytest.raises(OSError):
        policy.tick(when, alert)
    room(tmp_path).tick(when + 1, alert)
    assert alert.call_count == 2


def test_undo_keeps_open_review_and_stale_versions_fail(tmp_path):
    policy = room(tmp_path)
    activate(policy)
    job = review(policy, create(policy), "request", "owner")
    policy.command(dict(channel="dtu", action="undo", version=2), operator="operator")
    with pytest.raises(RuntimeError):
        activate(policy)
    with pytest.raises(ValueError, match="approval"):
        policy.store.update_status(job["id"], "archived")
    alert = Mock()
    policy.tick(job["workflow"]["requested_at"] + 1800, alert)
    alert.assert_called_once_with(job["id"], "lead")
