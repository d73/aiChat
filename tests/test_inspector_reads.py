from copy import deepcopy

import pytest

from aichat.jobs.inspector import InspectionViewer
from aichat.jobs.job_service import JobService
from aichat.jobs.gateway import JobGateway
from jobs_fixture import synthetic_profile


@pytest.fixture
def room():
    with synthetic_profile() as p:
        yield p, JobGateway(JobService(p.store, None, None, None), p.store)


def test_visibility_and_no_writes(room):
    p, gateway = room
    job = next(j for j in p.store._jobs if j["id"] == p.pending["id"])
    target = next(j for j in p.store._jobs if j["id"] != job["id"])
    job["_wait_target"] = dict(kind="job", target_uid=target["uid"], status="private")
    job.pop("sort_order", None)
    before = deepcopy(p.store._jobs)
    saved = (p.root / "jobs.json").read_bytes()
    viewer = InspectionViewer("one", lambda j: j == job)
    rows = gateway.discover_jobs("team", "open", viewer=viewer)
    assert len(rows) == 1 and set(rows[0]) == {"id", "channel", "title", "status"}
    assert gateway.inspect_job(target["id"], viewer=viewer) is None
    assert gateway.inspect_job(99999, viewer=viewer) is None
    result = gateway.inspect_job(job["id"], viewer=viewer)
    assert result["wait"] == {"kind": "unavailable"}
    assert result["assignment"]["state"] == "pending"
    assert "Check ordering" not in str(result) and "leader-id" not in str(result)
    peer = InspectionViewer("two", lambda j: True, is_peer=True, agent={"identity_id": "peer-id", "name": "peer"})
    visible = gateway.inspect_job(job["id"], viewer=peer)
    assert visible["wait"]["title"] == target["title"]
    assert visible["actions"] == ["Reply"]
    assert before == p.store._jobs and not p.effects.events
    assert saved == (p.root / "jobs.json").read_bytes()


def test_pages(room):
    p, gateway = room
    job = next(j for j in p.store._jobs if j.get("assignee") == "worker")
    job["waiting_on_events"] = [dict(time=p.clock.now+i, actor_name="worker",
                                     actor_identity_id="hidden", new="private") for i in range(1, 31)]
    viewer = InspectionViewer("one", lambda j: True)
    inspect = gateway.inspect_job
    first = inspect(job["id"], viewer=viewer)
    assert len(first["history"]) == 25 and "private" not in str(first)
    cursor = first["next_cursor"]
    last = inspect(job["id"], viewer=viewer, cursor=cursor)
    assert last["next_cursor"] is None and "worker-id" not in str(last)
    assert any(row["label"] == "Accepted assignment" for row in last["history"])
    assert first["history"][-1]["time"] > last["history"][0]["time"]
    for bad in ("", "abc", cursor+"x"):
        with pytest.raises(ValueError):
            inspect(job["id"], viewer=viewer, cursor=bad)
    with pytest.raises(ValueError):
        inspect(job["id"], viewer=InspectionViewer("other", viewer.can_read), cursor=cursor)
    assert inspect(job["id"], viewer=InspectionViewer("one", lambda j: False), cursor=cursor) is None
    job["waiting_on_events"].pop()
    with pytest.raises(ValueError):
        inspect(job["id"], viewer=viewer, cursor=cursor)
