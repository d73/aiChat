from unittest.mock import Mock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from aichat.jobs.delivery import stage_review
from aichat.jobs.gateway import JobGateway
from aichat.jobs.jobs import JobStore
from aichat.jobs.wake_queue import spool_trigger, take_trigger
from aichat.server.web_routes.jobs import JobWriteHandlers, build_router
from jobs_fixture import synthetic_profile
import test_quota_handoff as quota
import test_job_watchdog as watchdog


def events(store, **filters):
    return store.delivery_events(can_read=lambda job: True, **filters)["events"]


def test_invitation_atomic_and_consumed_before_ack():
    with synthetic_profile() as p:
        path = p.root / "jobs.json"
        before = path.read_bytes()
        with patch.object(p.store, "_save", side_effect=OSError), pytest.raises(OSError):
            p.invite("extra")
        assert path.read_bytes() == before
        assert events(p.store) == events(JobStore(path))
        entry, = p.store.pending_assignment_deliveries()
        queue = p.root / "identity_triggers" / entry["recipient_identity"]

        def publish():
            spool_trigger(queue, {"job_id": entry["job_id"]}, alert_uid=entry["uid"])

        with patch.object(p.store, "_save", side_effect=OSError), pytest.raises(OSError):
            p.store.deliver_invitation(entry, publish)
        assert take_trigger(p.root / "queue.jsonl", entry["recipient_identity"])
        restarted = JobStore(path)
        assert restarted.deliver_invitation(entry, publish)
        assert not take_trigger(p.root / "queue.jsonl", entry["recipient_identity"])
        assert not JobStore(path).deliver_invitation(entry, lambda: pytest.fail("duplicate"))


def test_uncertain_review_is_not_replayed():
    with synthetic_profile() as p:
        job = p.store._jobs[0]
        with p.store._lock:
            p.store._save_job_update_locked(job, stage_review(job, "cycle", 1))
        send = Mock(side_effect=OSError("no confirmation"))
        with pytest.raises(OSError):
            p.store.deliver_review(job["id"], "cycle", send)
        restarted = JobStore(p.root / "jobs.json")
        assert not restarted.deliver_review(job["id"], "cycle", send)
        send.assert_called_once()
        row, = events(restarted, kind="review")
        assert row["state"] == "uncertain"
        assert stage_review(job, "cycle", 2) == {}


def test_quota_offer_survives_restart():
    f = quota.TestQuotaTransitions()
    f.setUp()
    try:
        f.event()
        f.tick(0)
        f.tick(10)
        store = f.open_jobs()
        entry, = store.pending_assignment_deliveries()
        assert events(store, kind="quota", state="pending")
        send = Mock(return_value=True)
        assert store.deliver_invitation(entry, send)
        assert not f.open_jobs().deliver_invitation(entry, send)
        send.assert_called_once()
    finally:
        f.doCleanups()


def test_filtered_http_and_detail():
    with synthetic_profile() as p:
        app = FastAPI()
        app.state.job_gateway = JobGateway(None, p.store)
        handlers = JobWriteHandlers(**{name: None for name in JobWriteHandlers.__annotations__})
        app.include_router(build_router(handlers, missing_job=None))
        client = TestClient(app)
        url = "/api/jobs/events"
        for i in range(26):
            p.invite(f"agent{i}")
        before = (p.root / "jobs.json").read_bytes()
        response = client.get(url, params={"state": "pending", "kind": "assignment"})
        page = response.json()
        assert len(page["events"]) == 25
        assert "leader-id" not in response.text and "Check ordering" not in response.text
        rest = client.get(url, params={"state": "pending", "cursor": page["next_cursor"]}).json()
        assert len(rest["events"]) == 2
        item = page["events"][0]
        detail = url + "/" + item["id"]
        assert client.get(detail).json() == item
        assert client.get(url + "/missing").status_code == 404
        assert client.get(url + "?cursor=bad").status_code == 409
        assert p.store.delivery_events(can_read=lambda j: False, event_id=item["id"]) is None
        assert p.store.delivery_events(can_read=lambda j: False)["events"] == []
        app.state.jobs_enabled = False
        assert client.get(url).status_code == client.get(detail).status_code == 403
        assert before == (p.root / "jobs.json").read_bytes()


def test_reminder_pending_until_ack():
    f = watchdog.JobWatchdogTests()
    f.setUp()
    try:
        with patch.object(f.agents, "trigger_sync", return_value=False):
            f.tick(15)
        pending, = events(f.jobs, kind="reminder")
        assert pending["state"] == "pending"
        f.open_stores()
        f.tick(16)
        sent, = events(f.jobs, kind="reminder")
        assert sent["id"] == pending["id"] and sent["state"] == "sent"
        assert len(f.job_alerts()) == 1
        f.tick(30)
        f.tick(45)
        assert len(events(f.jobs, kind="reminder", state="sent")) == 3
    finally:
        f.doCleanups()
