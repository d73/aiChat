import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from aichat.jobs.gateway import JobGateway
from aichat.jobs.job_service import JobService

import aichat.server.mcp_bridge as bridge
from aichat.server.agents import AgentTrigger, dispatch_managed, take_trigger
from aichat.jobs.jobs import JobStore
from aichat.server.registry import RuntimeRegistry
from aichat.server.store import MessageStore


class JobAssignmentMcpTests(unittest.TestCase):
    def setUp(self):
        self.data = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.registry = RuntimeRegistry(data_dir=str(self.data))
        self.registry.seed({"codex": {}})
        self.leader = self.registry.register("codex", requested_name="leader")
        self.worker = self.registry.register("codex", requested_name="worker")
        self.other = self.registry.register("codex", requested_name="other")
        self.path = self.data / "jobs.json"
        self.jobs = JobStore(str(self.path))
        self.agents = AgentTrigger(self.registry, str(self.data))
        self.enterContext(patch.multiple(bridge.presence, _last_seen={}, _activity={}, _activity_ts={}, _needs_input_ts={}))
        for name, value in {
            "registry": self.registry, "jobs": self.jobs, "agents": self.agents,
            "room_settings": {"channels": ["general", "dev"]},
        }.items():
            self.enterContext(patch.object(bridge, name, value))
        self.enterContext(patch.object(bridge.roles, "_roles", {"leader": "leader", "worker": "worker", "other": "worker"}))
        self.enterContext(patch.multiple(bridge.reads, _last_job={}, _last_channel={}))

    def context(self, agent):
        ctx = Mock()
        ctx.request_context.request.headers = {"authorization": f"Bearer {agent['token']}"}
        return ctx

    def assign(self, actor=None, **scope):
        return json.loads(bridge.job_assign(
            self.worker["name"], "Run the fixture.", ctx=self.context(actor or self.leader), **scope,
        ))

    def take_wake(self, agent):
        return take_trigger(self.data / f"{agent['name']}_queue.jsonl", agent["identity_id"])

    def test_independent_job_review(self):
        invite = self.assign(title="Review", workflow="independent_review", reviewer="other")
        key = invite["job_id"]
        worker = self.context(self.worker)
        bridge.job_accept(key, invite["assignment_id"], ctx=worker)
        job = self.jobs.get(key)
        self.assertIn("Error", bridge.job_close(key, 1, ctx=worker))
        self.assertIn("awaiting_review", bridge.job_review(key, job["uid"], 1, "request", ctx=worker))
        self.assertIn("Error", bridge.job_review(key, job["uid"], 2, "approve", ctx=worker))
        self.assertIn("approved", bridge.job_review(key, job["uid"], 2, "approve", ctx=self.context(self.other)))
        self.assertIn("completed", bridge.job_close(key, 3, ctx=worker))

    def test_only_active_peer_can_create_and_reused_name_grants_no_access(self):
        on_change = Mock()
        self.jobs.on_change(on_change)
        error = "Error: an active peer registration is required to create a Job."
        self.assertIn("authenticated", bridge.job_assign("worker", "Work", title="Unverified"))
        with patch.object(self.registry._instances["leader"], "state", "pending"):
            self.assertEqual(error, bridge.job_assign(
                "worker", "Work", title="Pending registration", ctx=self.context(self.leader),
            ))
        self.assertFalse(self.jobs.list_all())
        self.assertFalse(self.path.exists())
        self.assertFalse(self.jobs.pending_assignment_deliveries())
        on_change.assert_not_called()

        spec = "# Outcome\n\n" + "- Verify **the full spec**.\n" * 80
        first = self.assign(title="Leader created", spec=spec)
        self.assertEqual(len(self.jobs.list_all()), 1)
        self.assertEqual(first["state"], "pending")
        thread = json.loads(bridge.chat_read(job_id=first["job_id"], ctx=self.context(self.worker)))
        self.assertEqual(thread[1]["id"], thread[0]["spec_message_id"])
        self.assertEqual(thread[1]["text"], spec)
        snapshot = self.path.read_bytes()
        deliveries = self.jobs.pending_assignment_deliveries()
        on_change.reset_mock()
        self.registry.deregister("leader")
        self.assertIn("authenticated", bridge.job_assign(
            "worker", "Work", title="Inactive", ctx=self.context(self.leader),
        ))
        self.assertEqual(self.path.read_bytes(), snapshot)
        self.assertEqual(self.jobs.pending_assignment_deliveries(), deliveries)
        self.assertEqual(len(self.jobs.list_all()), 1)
        on_change.assert_not_called()

        self.assertTrue(bridge.job_assign(
            "other", "Other agent's Job", job_id=first["job_id"], ctx=self.context(self.other),
        ).startswith("Error"))
        self.registry.deregister("leader")
        replacement = self.registry.register("codex", requested_name="leader")
        self.assertTrue(bridge.job_assign(
            "other", "Reused creator name", job_id=first["job_id"], ctx=self.context(replacement),
        ).startswith("Error"))
        self.registry.deregister("worker")
        replacement = self.registry.register("codex", requested_name="worker")
        self.assertTrue(bridge.job_accept(first["job_id"], first["assignment_id"],
                                          ctx=self.context(replacement)).startswith("Error"))
        self.assertEqual(first["assignment_id"], self.jobs.get(first["job_id"])["assignment"]["assignment_id"])

    def test_peer_can_open_job_with_no_title_or_grant(self):
        with patch.object(bridge.roles, "_roles", {}):
            result = self.assign(actor=self.other, title="Created by peer")
        self.assertEqual(result["state"], "pending")

    def test_create_with_decision_links_commits_before_invitation_dispatch(self):
        messages = MessageStore(self.data / "messages.jsonl")
        jobs = JobStore(self.path, message_store=messages)
        card = messages.add("leader", "Choose", msg_type="decision", channel="dev", metadata={"choices": ["Yes"]})
        link = {"message_id": card["id"], "message_uid": card["uid"]}
        leader_ctx, worker_ctx = self.context(self.leader), self.context(self.worker)

        def accept_on_dispatch(store):
            [job] = store.list_all()
            [persisted] = json.loads(self.path.read_bytes())
            self.assertEqual(persisted["decision_cards"], [link])
            result = bridge.job_accept(job["id"], job["assignment"]["assignment_id"], ctx=worker_ctx)
            self.assertEqual(json.loads(result)["status"], "core.active")

        with (patch.object(bridge, "jobs", jobs),
              patch.object(bridge.roles, "_roles", {"leader": "leader", "worker": "worker"}),
              patch.object(self.agents, "dispatch_job_invitations", side_effect=accept_on_dispatch) as dispatch):
            self.assertIn("stale", bridge.job_assign(
                "worker", "Work", title="Stale", channel="dev",
                decision_cards=[dict(link, message_uid="stale")], ctx=leader_ctx,
            ))
            self.assertFalse(jobs.list_all())
            dispatch.assert_not_called()
            result = self.assign(title="Authorized", channel="dev", decision_cards=[link])
            self.assertEqual(result["decision_cards"], [link])
            dispatch.assert_called_once_with(jobs)
            self.assertIn("job_set_decision_cards", bridge.job_assign(
                "worker", "Work", job_id=result["job_id"], decision_cards=[], ctx=leader_ctx,
            ))
            current = jobs.get(result["job_id"])
            closed = json.loads(bridge.job_close(current["id"], current["lifecycle"]["version"], ctx=leader_ctx))
            self.assertEqual(closed["status"], "core.closed")
            self.assertNotIn("closed_by_job", messages.get_by_id(card["id"])["metadata"])

    def test_disabled_lifecycle_never_dispatches(self):
        with patch.multiple(bridge, room_settings={"jobs_enabled": False}, jobs=None, job_gateway=None):
            with patch.object(self.agents, "dispatch_job_invitations") as dispatch:
                self.assertEqual(bridge.job_assign("worker", "Work", title="Example", ctx=self.context(self.leader)),
                                 "Error: Jobs are disabled.")
                self.assertEqual(bridge.job_accept(1, "id", ctx=self.context(self.worker)),
                                 "Error: Jobs are disabled.")
                dispatch.assert_not_called()

    def test_bound_invitation_and_retry_after_committed_acceptance(self):
        gateway = JobGateway(JobService(self.jobs, None, None, None), self.jobs)
        self.enterContext(patch.object(bridge, "job_gateway", gateway))
        worker_ctx = self.context(self.worker)
        bridge.presence.touch_presence("worker")
        invited = self.assign(title="Example", channel="dev")
        job_id, assignment_id = invited["job_id"], invited["assignment_id"]
        self.assertEqual("core.todo", invited["status"])
        self.assertEqual("pending", invited["state"])
        wake = self.take_wake(self.worker)
        self.assertEqual((job_id, "dev"), (wake["job_id"], wake["channel"]))
        self.assertIsNone(self.take_wake(self.other))
        header = json.loads(bridge.chat_read(job_id=job_id, ctx=worker_ctx))[0]
        self.assertEqual({"state": "pending", "assignment_id": assignment_id}, header["assignment"])
        self.assertEqual(1, len(json.loads(bridge.chat_read(job_id=job_id, ctx=self.context(self.other)))))
        self.assertTrue(bridge.job_accept(job_id, assignment_id, ctx=self.context(self.other)).startswith("Error"))
        self.assertTrue(bridge.job_accept(job_id, assignment_id, channel="general", ctx=worker_ctx).startswith("Error"))

        committed = bridge.job_accept(job_id, assignment_id, ctx=worker_ctx)
        reloaded = JobStore(str(self.path))
        restored = JobGateway(JobService(reloaded, None, None, None), reloaded)
        with patch.multiple(bridge, jobs=reloaded, job_gateway=restored):
            retried = bridge.job_accept(job_id, assignment_id, ctx=worker_ctx)
        self.assertEqual(committed, retried)
        accepted = json.loads(retried)
        self.assertEqual("core.active", accepted["status"])
        self.assertEqual("accepted", accepted["state"])
        self.assertEqual("Run the fixture.", accepted["instructions"])
        stored = reloaded.get_messages(job_id)
        self.assertEqual([assignment_id, accepted["dispatch_id"]], [message["uid"] for message in stored])
        self.assertEqual(self.worker["identity_id"], stored[-1]["recipient_identity"])
        self.assertIsNone(self.take_wake(self.worker))

    def test_decline_preserves_todo_and_stale_assignment_is_rejected(self):
        pending = self.assign(title="Example", channel="dev")
        job_id = pending["job_id"]
        worker_ctx = self.context(self.worker)
        decline = json.loads(bridge.job_decline(job_id, pending["assignment_id"], "Busy", ctx=worker_ctx))
        self.assertEqual("core.todo", decline["status"])
        self.assertEqual("declined", decline["state"])
        replacement = self.assign(job_id=job_id)
        self.assertNotEqual(pending["assignment_id"], replacement["assignment_id"])
        self.assertTrue(bridge.job_accept(job_id, pending["assignment_id"], ctx=worker_ctx).startswith("Error"))

    def test_assignment_spec_validation_preserves_legacy_instruction_limits(self):
        leader_ctx = self.context(self.leader)
        for instructions, spec, error in (
            ("x" * 201, "Spec", "200 characters"),
            ("Summary", " \n\t", "nonblank"),
            ("x" * 1001, None, "1000 characters"),
        ):
            with self.subTest(error=error):
                result = bridge.job_assign("worker", instructions, title="Invalid", ctx=leader_ctx, spec=spec)
                self.assertIn(error, result)
        self.assertEqual(self.jobs.list_all(), [])
        assigned = json.loads(bridge.job_assign("worker", "x" * 1000, title="Legacy", ctx=leader_ctx))
        job = self.jobs.get(assigned["job_id"])
        self.assertEqual(job["assignment"]["instructions"], "x" * 1000)
        self.assertEqual(len(job["messages"]), 1)

    def test_reassignment_dispatches_only_when_spec_changes(self):
        bridge.presence.touch_presence("worker")
        assigned = self.assign(title="Original", spec="Original spec")
        job_id = assigned["job_id"]
        self.assertEqual(self.take_wake(self.worker)["job_id"], job_id)

        revised = self.assign(job_id=job_id, spec="Revised spec")
        self.assertNotEqual(assigned["assignment_id"], revised["assignment_id"])
        self.assertEqual(self.take_wake(self.worker)["job_id"], job_id)
        with patch.object(self.jobs, "_save") as save:
            self.assertEqual(self.assign(job_id=job_id, spec="Revised spec"), revised)
        save.assert_not_called()
        self.assertIsNone(self.take_wake(self.worker))

        thread = json.loads(bridge.chat_read(job_id=job_id, ctx=self.context(self.worker)))
        self.assertEqual(len(thread), 5)
        self.assertEqual(thread[0]["spec_message_id"], thread[3]["id"])
        self.assertEqual([thread[1]["text"], thread[3]["text"]], ["Original spec", "Revised spec"])
        self.assertIn(f"message #{thread[3]['id']}", thread[4]["text"])
        self.assertIn("Run the fixture.", thread[4]["text"])

    def test_failed_spec_writes_emit_no_events_or_wakes(self):
        bridge.presence.touch_presence("worker")
        on_change = Mock()
        self.jobs.on_change(on_change)
        leader_ctx = self.context(self.leader)
        with (patch.object(self.jobs, "_save", side_effect=OSError("disk unavailable")),
              self.assertLogs("aichat.server.mcp_bridge", "ERROR")):
            result = bridge.job_assign("worker", "Summary", title="Failed", ctx=leader_ctx, spec="Full spec")
        self.assertIn("could not be saved", result)
        self.assertEqual(self.jobs.list_all(), [])
        self.assertFalse(self.path.exists())
        on_change.assert_not_called()
        self.assertIsNone(self.take_wake(self.worker))

        assigned = self.assign(title="Committed", spec="Original spec")
        self.assertEqual(self.take_wake(self.worker)["job_id"], assigned["job_id"])
        on_change.reset_mock()
        original = self.path.read_bytes()
        with (patch.object(self.jobs, "_save", side_effect=OSError("disk unavailable")),
              self.assertLogs("aichat.server.mcp_bridge", "ERROR")):
            result = bridge.job_assign("worker", "Summary", job_id=assigned["job_id"], ctx=leader_ctx, spec="Revised")
        self.assertIn("could not be saved", result)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(self.jobs.get(assigned["job_id"]), JobStore(self.path).get(assigned["job_id"]))
        on_change.assert_not_called()
        self.assertIsNone(self.take_wake(self.worker))

    def test_reassignment_drops_old_invitation_but_preserves_reviewer_mention(self):
        bridge.presence.touch_presence("worker")
        bridge.presence.touch_presence("other")
        first = self.assign(title="Reassign before dequeue")
        job_id = first["job_id"]
        self.agents.trigger_sync("worker", channel="general", job_id=job_id,
                                 identity_id=self.worker["identity_id"])
        next_assignment = json.loads(bridge.job_assign(
            "other", "Take over", job_id=job_id, ctx=self.context(self.leader)))
        self.assertEqual(self.take_wake(self.worker)["kind"], "mention")
        self.assertIsNone(self.take_wake(self.worker))
        current = self.take_wake(self.other)
        self.assertEqual(current["invitation_id"], next_assignment["assignment_id"])
        self.assertIsNone(self.take_wake(self.other))
        send = Mock(return_value=True)
        self.assertTrue(dispatch_managed(self.data / "other_queue.jsonl", self.other["identity_id"], current, send))
        send.assert_called_once()

    def test_reassignment_cannot_commit_inside_managed_send(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event

        bridge.presence.touch_presence("worker")
        first = self.assign(title="Serialize")
        invitation = self.take_wake(self.worker)
        writing = Event()
        original_write = self.jobs._write_text

        def write(path, text):
            writing.set()
            original_write(path, text)

        with patch.object(self.jobs, "_write_text", side_effect=write), ThreadPoolExecutor(max_workers=1) as pool:
            pending = []

            def send():
                pending.append(pool.submit(self.jobs.update_assignee, first["job_id"], "other"))
                self.assertTrue(writing.wait(3))
                with self.assertRaises(TimeoutError):
                    pending[0].result(timeout=.15)
                self.assertEqual(json.loads(self.path.read_bytes())[0]["assignee"], "worker")
                return True

            self.assertTrue(dispatch_managed(self.data / "worker_queue.jsonl", self.worker["identity_id"],
                                             invitation, send))
            pending[0].result(timeout=5)
            self.assertEqual(self.jobs.get(first["job_id"])["assignee"], "other")

    def test_recheck_after_dequeue_and_same_worker_replacement(self):
        bridge.presence.touch_presence("worker")
        first = self.assign(title="Recheck")
        original = self.take_wake(self.worker)
        queue = self.data / "worker_queue.jsonl"
        identity = self.worker["identity_id"]
        send = Mock(return_value=True)
        self.assertFalse(dispatch_managed(queue, identity, dict(original, job_version=-1), send))
        self.assertFalse(dispatch_managed(queue, self.other["identity_id"], original, send))
        revised = self.assign(job_id=first["job_id"], spec="New instructions")
        self.assertNotEqual(first["assignment_id"], revised["assignment_id"])
        self.assertFalse(dispatch_managed(queue, identity, original, send))
        current = self.take_wake(self.worker)
        self.jobs.update_assignee(first["job_id"], "other")
        self.assertFalse(dispatch_managed(queue, identity, current, send))
        send.assert_not_called()
        self.assertIsNone(self.take_wake(self.worker))

    def test_pending_invitation_survives_publish_failure_restart_and_reconnect(self):
        bridge.presence.touch_presence("worker")
        with (patch.object(self.agents, "trigger_sync", side_effect=OSError("test write failure")),
              self.assertLogs("aichat.server.agents", "ERROR")):
            invited = self.assign(title="Deferred")
        self.assertIsNone(self.take_wake(self.worker))
        self.registry.deregister("worker", reclaimable=True)
        reloaded = JobStore(str(self.path))
        replay = AgentTrigger(self.registry, str(self.data))
        replay.dispatch_job_invitations(reloaded)
        self.assertIsNone(self.take_wake(self.worker))
        self.assertEqual(self.worker["identity_id"], self.registry.resolve_token(self.worker["token"])["identity_id"])
        with patch.object(bridge.presence, "is_active", return_value=True):
            replay.dispatch_job_invitations(reloaded)
        self.assertIsNone(self.take_wake(self.worker))
        replay.dispatch_job_invitations(reloaded)
        self.assertEqual(invited["job_id"], self.take_wake(self.worker)["job_id"])
        replay.dispatch_job_invitations(reloaded)
        self.assertIsNone(self.take_wake(self.worker))

    def test_manual_job_changes_remove_actionable_invitation(self):
        for change in (lambda job_id: self.jobs.update_assignee(job_id, "other"),
                       lambda job_id: self.jobs.update_status(job_id, "done")):
            invited = self.assign(title="Manual change")
            job_id, assignment_id = invited["job_id"], invited["assignment_id"]
            change(job_id)
            worker_ctx = self.context(self.worker)
            thread = json.loads(bridge.chat_read(job_id=job_id, ctx=worker_ctx))
            self.assertNotIn("assignment", thread[0])
            self.assertTrue(bridge.job_accept(job_id, assignment_id, ctx=worker_ctx).startswith("Error"))
            self.assertTrue(bridge.job_decline(job_id, assignment_id, ctx=worker_ctx).startswith("Error"))


class JobAssignmentToolRegistrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_streamable_http_registers_tools_without_caller_fields(self):
        tools = {tool.name: tool.inputSchema for tool in await bridge.mcp_http.list_tools()}
        for name in ("job_assign", "job_accept", "job_decline"):
            self.assertIn(name, tools)
            self.assertTrue({"sender", "ctx", "identity_id"}.isdisjoint(tools[name]["properties"]))
        self.assertIn("spec", tools["job_assign"]["properties"])
        self.assertNotIn("spec", tools["job_assign"]["required"])
        self.assertIn("decision_cards", tools["job_assign"]["properties"])
        self.assertNotIn("decision_cards", tools["job_assign"]["required"])
