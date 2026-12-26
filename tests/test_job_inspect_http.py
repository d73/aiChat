"""Browser inspection transport against the G2 gateway contract."""
from unittest.mock import Mock

from aichat.jobs.inspector import InspectionViewer

from test_jobs_disabled import client, configure


def test_inspect_browser(tmp_path, monkeypatch):
    room = configure(tmp_path, {})
    job = room.jobs.create("Title", "private body", "general", "operator")
    before = (tmp_path / "jobs.json").read_bytes()
    url = f"/api/jobs/{job['id']}/inspect"
    snapshot = {"summary": {"id": job["id"]}, "history": [], "next_cursor": None}
    inspect = Mock(side_effect=[snapshot, snapshot, None, None, ValueError("private")])
    monkeypatch.setattr(room.app.state.job_gateway, "inspect_job", inspect)
    with client(room) as http:
        listing = http.get("/api/jobs?channel=general")
        assert listing.json()[0]["id"] == job["id"]
        assert listing.headers["cache-control"] == "no-store"
        response = http.get(url)
        assert response.json() == snapshot
        assert response.headers["cache-control"] == "no-store"
        operator = inspect.call_args.kwargs["viewer"]
        assert isinstance(operator, InspectionViewer) and operator.is_operator and operator.can_read(job)
        assert inspect.call_args.args == (job["id"],)
        assert inspect.call_args.kwargs["cursor"] is None
        http.headers["X-Forwarded-For"] = "127.0.0.1"
        assert http.get(url + "?cursor=a%2Bb&is_operator=true").json() == snapshot
        reader = inspect.call_args.kwargs["viewer"]
        assert not reader.is_operator and not reader.is_peer and reader.agent is None
        assert reader.key != operator.key and inspect.call_args.kwargs["cursor"] == "a+b"
        denied = http.get(url)
        missing = http.get("/api/jobs/99999/inspect")
        assert denied.status_code == missing.status_code == 404
        assert denied.content == missing.content
        stale = http.get(url + "?cursor=bad")
        assert stale.status_code == 409 and "private" not in stale.text
        del http.headers["X-Session-Token"]
        lost = http.get(url)
        assert lost.status_code == 403 and inspect.call_count == 5
        for reply in (denied, missing, stale, lost):
            assert reply.headers["cache-control"] == "no-store"
    assert (tmp_path / "jobs.json").read_bytes() == before


def test_inspect_disabled(tmp_path):
    with client(configure(tmp_path, {"jobs_enabled": False})) as http:
        response = http.get("/api/jobs/1/inspect")
        assert response.status_code == 403 and "disabled" in response.text
        assert response.headers["cache-control"] == "no-store"


def test_inspect_payload(tmp_path):
    room = configure(tmp_path, {})
    job = room.jobs.create("Title", "private body", "general", "operator")
    before = (tmp_path / "jobs.json").read_bytes()
    url = f"/api/jobs/{job['id']}/inspect"
    with client(room) as http:
        response = http.get(url)
        assert response.status_code == 200
        assert response.json()["summary"]["title"] == "Title"
        assert "private body" not in response.text and job["uid"] not in response.text
        assert http.get(url).json() == response.json()
        assert http.get(url + "?cursor=bad").status_code == 409
        assert http.get("/api/jobs/99999/inspect").status_code == 404
    assert (tmp_path / "jobs.json").read_bytes() == before
