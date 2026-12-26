from copy import deepcopy
from types import SimpleNamespace

import pytest

from aichat.jobs.inspector_policy import allowed_actions
from aichat.jobs.job_lifecycle import ACTIVE, TODO, CLOSED


def snapshot(core=ACTIVE, state="accepted"):
    return dict(channel="demo", lifecycle=dict(core_id=core, version=2), assignee="worker",
                assignment=dict(assignee_identity_id="a", assignee_name="worker",
                                assigned_by_identity_id="b", state=state))


def viewer(identity=None, name="worker", peer=False, operator=False):
    agent = dict(identity_id=identity, name=name) if identity else None
    return SimpleNamespace(agent=agent, is_peer=peer, is_operator=operator)


@pytest.mark.parametrize("actor,expected", [
    (viewer(), []),
    (viewer("a"), ["Reply", "Change wait"]),
    (viewer("replacement"), ["Reply"]),
    (viewer("b", "lead", True), ["Reply", "Change wait", "Close Job"]),
    (viewer("c", "peer", True), ["Reply", "Close Job"]),
])
def test_active(actor, expected):
    job = snapshot()
    before = deepcopy((job, actor))
    for _ in range(2):
        assert allowed_actions(job, actor) == expected
    assert (job, actor) == before


def test_pending():
    job = snapshot(TODO, "pending")
    assert allowed_actions(job, viewer("a")) == ["Reply", "Accept", "Decline"]
    assert allowed_actions(job, viewer("b", peer=True)) == ["Reply", "Reassign"]
    assert allowed_actions(job, viewer("c", peer=True)) == ["Reply"]


def test_recipient_and_fence():
    job = dict(snapshot(), waiting_on="helper")
    helper = viewer("c", "helper")
    assert "Change wait" in allowed_actions(job, helper)
    job["_wait_target"] = {"kind": "job"}
    assert allowed_actions(job, helper) == ["Reply"]
    job["_quota_offer"] = {"state": "pending"}
    assert allowed_actions(job, viewer("a")) == []


def test_operator_and_closed():
    operator = viewer(operator=True)
    assert "Close Job" in allowed_actions(snapshot(), operator)
    job = snapshot(CLOSED)
    job["lifecycle"]["close_outcome"] = "completed"
    assert allowed_actions(job, operator) == ["Request reopen"]
    assert allowed_actions(job, viewer("a", peer=True)) == []


def test_stale_invitation_and_paused_assigner():
    job = snapshot(TODO, "pending")
    job["assignment"]["invalidated"] = True
    assert allowed_actions(job, viewer("a")) == ["Reply"]
    job = dict(snapshot(), quota_fallback={"episode": "pause"})
    assert allowed_actions(job, viewer("b", "lead", True)) == ["Reply"]
