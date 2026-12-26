import inspect
import json
from unittest.mock import Mock, patch

from aichat.jobs.wake_queue import dispatch_managed, spool_trigger, take_identity_trigger, take_trigger
from aichat.paths import config_dir
from aichat.server import mcp_bridge as bridge
from aichat.server.agents import AgentTrigger
from aichat.server.registry import RuntimeRegistry
from aichat.server.store import MessageStore


def switch(root, enabled):
    (config_dir(root) / "settings.json").write_text(json.dumps({"jobs_enabled": enabled}), encoding="utf-8")


def test_disabled_tools_and_stale_target_never_reach_store_or_chat():
    with patch.multiple(bridge, room_settings={"jobs_enabled": False}, jobs=Mock(), reads=Mock(),
                        _resolve_tool_actor=Mock(return_value=("worker", None, None)),
                        _assignment_actor=Mock(), registry=None):
        bridge.reads.reply_target.return_value = (7, None)
        for tool in bridge._ALL_TOOLS:
            if tool.__name__.startswith("job_"):
                args = {k: None for k, v in inspect.signature(tool).parameters.items()
                        if v.default is inspect.Parameter.empty}
                assert "Jobs are disabled" in tool(**args)
        assert "Jobs are disabled" in bridge.chat_read(job_id=7)
        for scope in ({}, {"job_id": 7}, {"job_uid": "uid", "channel": "general"}):
            assert "Jobs are disabled" in bridge.chat_send("worker", "private", **scope)
        assert not bridge.jobs.mock_calls
        bridge._assignment_actor.assert_not_called()


def test_identity_and_watchdog_restore_once(tmp_path):
    root = tmp_path / "data"
    queue = root / "identity_triggers" / "worker"
    switch(root, False)
    spool_trigger(queue, {"job_id": 7, "human_message_id": 1})
    spool_trigger(queue, {"channel": "alerts"}, alert_uid="escalation")
    spool_trigger(queue, {"channel": "general", "prompt": "decision_mail_claim"})
    assert json.loads(take_identity_trigger(root, "worker"))["channel"] == "general"
    assert take_identity_trigger(root, "worker") is None
    assert len(list(queue.glob("*.json"))) == 2
    jobs = Mock()
    AgentTrigger(Mock(), str(root)).dispatch_job_invitations(jobs)
    jobs.pending_assignment_deliveries.assert_not_called()
    switch(root, True)
    assert json.loads(take_identity_trigger(root, "worker"))["job_id"] == 7
    assert json.loads(take_identity_trigger(root, "worker"))["channel"] == "alerts"
    assert take_identity_trigger(root, "worker") is None


def test_legacy_and_named_queues_preserve_jobs(tmp_path):
    queue = tmp_path / "queue.jsonl"
    switch(tmp_path, False)
    spool_trigger(queue.with_suffix(".d"), {"job_id": 1})
    queue.write_text('{"job_id":2}\n{"channel":"chat"}\n', encoding="utf-8")
    assert take_trigger(queue) == {"channel": "chat"}
    assert take_trigger(queue) is None
    queue.write_text(json.dumps({"channel": "later"}), encoding="utf-8")
    assert take_trigger(queue) == {"channel": "later"}
    switch(tmp_path, True)
    assert take_trigger(queue)["job_id"] == 1
    assert take_trigger(queue)["job_id"] == 2
    assert take_trigger(queue) is None


def test_pause_between_claim_and_dispatch(tmp_path):
    queue = tmp_path / "queue.jsonl"
    spool_trigger(tmp_path / "identity_triggers" / "worker", {"job_id": 7})
    entry = take_trigger(queue, "worker", managed=True)
    switch(tmp_path, False)
    send = Mock()
    assert not dispatch_managed(queue, "worker", entry, send)
    send.assert_not_called()
    assert take_trigger(queue, "worker") is None
    switch(tmp_path, True)
    assert take_trigger(queue, "worker") == entry
    assert take_trigger(queue, "worker") is None


def test_authenticated_channel_and_decision_survive_disabled_jobs(tmp_path):
    registry = RuntimeRegistry(data_dir=tmp_path)
    registry.seed({"codex": {}})
    worker = registry.register("codex", requested_name="worker")
    ctx = Mock()
    ctx.request_context.request.headers = {"authorization": f"Bearer {worker['token']}"}
    store = MessageStore(tmp_path / "messages.jsonl")
    with patch.multiple(bridge, registry=registry, store=store, room_settings={"jobs_enabled": False},
                        reads=Mock()), patch.object(bridge.presence, "_last_seen", {}):
        bridge.reads.reply_target.return_value = (42, None)
        assert "disabled" in bridge.chat_send("worker", "private", ctx=ctx)
        link = store.add("owner", "Private title", msg_type="job_created", metadata={"job_id": 42})
        assert "disabled" in bridge.chat_send("worker", "private", channel="general", reply_to=link["id"], ctx=ctx)
        bridge.reads.cursor.return_value = None
        bridge.reads.record_read.return_value = 0
        result = bridge.chat_read(sender="worker", channel="general", ctx=ctx)
        assert "Private title" not in result and "Job #42" in result
        for choices, kind in (([], "chat"), (["Yes", "No"], "decision")):
            result = bridge.chat_send("worker", "public", choices=choices, channel="general", ctx=ctx)
            assert result.startswith("Sent")
            row = store.get_by_id(int(result.split("=")[1].rstrip(")")))
            assert row["sender_identity"] == worker["identity_id"]
            assert row["type"] == kind


def test_wait_uid_remains_with_producer_until_enabled(tmp_path):
    agents = AgentTrigger(Mock(), str(tmp_path))
    wake = dict(channel="general", job_id=3, text="ready", wake_uid="wait-3")
    switch(tmp_path, False)
    assert not agents.queue_job_wait_wake("worker", **wake)
    assert not list(tmp_path.rglob("watchdog-*"))
    switch(tmp_path, True)
    assert agents.queue_job_wait_wake("worker", **wake)
    assert agents.queue_job_wait_wake("worker", **wake)
    assert json.loads(take_identity_trigger(tmp_path, "worker"))["job_id"] == 3
    assert agents.queue_job_wait_wake("worker", **wake)
    assert take_identity_trigger(tmp_path, "worker") is None
