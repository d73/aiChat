import json

import pytest

from aichat.jobs.jobs import JobStore


def create(store):
    return store.create("Sample", "job", "general", "lead", assignee="worker", status="done",
                        workflow="independent_review", reviewer="reviewer")


def decide(store, job, action, actor):
    return store.review(job["id"], actor=actor, action=action, job_uid=job["uid"],
                        expected_version=job["lifecycle"]["version"], note="test")


def test_restart_changes_staleness_and_close(tmp_path):
    path = tmp_path / "jobs.json"
    store = JobStore(path)
    job = create(store)
    requested = decide(store, job, "request", "worker")
    with pytest.raises(PermissionError):
        decide(store, requested, "approve", "worker")
    with pytest.raises(ValueError):
        decide(store, job, "approve", "reviewer")
    changed = decide(store, requested, "request_changes", "reviewer")
    with pytest.raises(PermissionError):
        decide(store, changed, "approve", "reviewer")
    store = JobStore(path)
    again = decide(store, changed, "request", "worker")
    assert again["workflow"]["cycle"] == 2
    approved = decide(store, again, "approve", "reviewer")
    store = JobStore(path)
    assert store.get(job["id"])["workflow"] == approved["workflow"]
    with pytest.raises(ValueError):
        store.close_as_peer(job["id"], actor={"name": "worker", "identity_id": "a"},
                            is_peer=False, expected_version=4, channel=None)
    assert store.update_status(job["id"], "archived")["status"] == "archived"


def test_bypass_and_rollback(tmp_path, monkeypatch):
    path = tmp_path / "jobs.json"
    store = JobStore(path)
    job = create(store)
    key = job["id"]
    original = path.read_bytes()
    for attempt in (
        lambda: store.update_status(key, "archived"),
        lambda: store.update_status(key, "archived", cancel=True),
        lambda: store.transition_job(key, "complete", actor="lead", actor_kind="human",
                                     expected_uid=job["uid"], expected_version=0, operation_id="test"),
        lambda: store.close_as_peer(key, channel=None, actor={"name": "lead", "identity_id": "b"},
                                    is_peer=True, expected_version=0),
        lambda: store.update_assignee(key, "REVIEWER"),
    ):
        with pytest.raises(ValueError):
            attempt()

    def fail():
        raise OSError("disk full")
    monkeypatch.setattr(store, "_save", fail)
    with pytest.raises(OSError):
        decide(store, job, "request", "worker")
    assert store.get(key)["workflow"] == job["workflow"]
    assert path.read_bytes() == original


def test_pinned_legacy_and_reassignment(tmp_path):
    path = tmp_path / "jobs.json"
    store = JobStore(path)
    legacy = store.create("Old", "job", "general", "lead")
    records = json.loads(path.read_text())
    assert "workflow" not in records[0]
    path.write_text(json.dumps(records))
    store = JobStore(path)
    assert store.get(legacy["id"])["workflow"]["id"] == "standard"
    assert store.update_status(legacy["id"], "archived")["status"] == "archived"
    with pytest.raises(ValueError):
        store.create("Self", "job", "general", "lead", assignee="worker",
                     workflow="independent_review", reviewer="Worker")
    job = create(store)
    requested = decide(store, job, "request", "worker")
    decide(store, requested, "approve", "reviewer")
    assert store.update_assignee(job["id"], "other")["workflow"]["state"] == "idle"
    with pytest.raises(ValueError):
        store.update_status(job["id"], "archived")


def test_registration_reuse(tmp_path):
    store = JobStore(tmp_path / "jobs.json", wait_identity=lambda name: name + "-id")
    job = create(store)
    def review(actor, identity, action, version):
        return store.review(job["id"], actor=actor, identity=identity, action=action,
                            expected_version=version, job_uid=job["uid"])
    review("worker", "worker-id", "request", 0)
    with pytest.raises(PermissionError):
        review("reviewer", "replacement", "approve", 1)
    assert review("reviewer", "reviewer-id", "approve", 1)["workflow"]["state"] == "approved"


def test_web_contract(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from unittest.mock import Mock
    from aichat.jobs.gateway import JobGateway
    from aichat.jobs.job_service import JobService
    from aichat.server.web_routes.jobs import JobWriteHandlers, build_router

    store = JobStore(tmp_path / "jobs.json")
    app = FastAPI()
    app.state.job_gateway = JobGateway(JobService(store, None, None, None), store)
    actor = Mock(return_value="worker")
    handlers = JobWriteHandlers(Mock(), Mock(), Mock(), Mock(), Mock(), Mock(), actor, Mock(), Mock(), Mock())
    app.include_router(build_router(handlers, missing_job=Mock()))
    client = TestClient(app)
    app.state.job_customization = Mock()
    app.state.job_customization.creation.return_value = dict(
        workflow="independent_review", reviewer="reviewer", workflow_scope="UI", workflow_policy_version=2)
    response = client.post("/api/jobs", json=dict(title="Demo", assignee="worker", channel="general", tags=["UI"]))
    job = response.json()
    app.state.job_customization.creation.assert_called_once_with("general", ["UI"])
    assert job["workflow"]["policy_version"] == 2
    restored = JobStore(tmp_path / "jobs.json").get(job["id"])
    assert restored["tags"] == job["tags"] == ["UI"]
    assert restored["workflow"]["policy_version"] == 2
    url = "/api/jobs/" + str(job["id"])
    assert client.patch(url, json={"status": "done"}).status_code == 200
    assert client.patch(url, json={"status": "archived"}).status_code == 409
    assert client.delete(url).status_code == 409
    assert client.get(url + "/review").json()["actions"] == ["request"]
    payload = dict(job_uid=job["uid"], expected_version=1, action="request")
    assert client.post(url + "/review", json=payload).status_code == 200
    payload.update(expected_version=2, action="approve", actor="reviewer")
    assert client.post(url + "/review", json=payload).status_code == 403
    actor.return_value = "reviewer"
    assert client.post(url + "/review", json=payload).status_code == 200
    assert client.patch(url, json={"status": "archived"}).status_code == 200


def test_archived_approval_is_history_only(tmp_path):
    store = JobStore(tmp_path / "jobs.json")
    approved = decide(store, decide(store, create(store), "request", "worker"), "approve", "reviewer")
    restored = store.create("Imported", "job", "general", "lead", assignee="worker",
                            status="done", archived_workflow=approved["workflow"])
    assert restored["workflow"]["history"] == approved["workflow"]["history"]
    with pytest.raises(ValueError):
        store.update_status(restored["id"], "archived")


def test_tags_are_detached_and_validated_before_save(tmp_path):
    path = tmp_path / "jobs.json"
    store = JobStore(path)
    tags = [" UI ", "bug", "bug"]
    job = store.create("Tagged", "job", "general", "lead", tags=tags)
    tags.clear()
    job["tags"].clear()
    assert store.get(job["id"])["tags"] == ["UI", "bug"]
    before = path.read_bytes()
    for invalid in ("UI", [None], ["  "], [1]):
        with pytest.raises(ValueError):
            store.create("Invalid", "job", "general", "lead", tags=invalid)
    assert path.read_bytes() == before
