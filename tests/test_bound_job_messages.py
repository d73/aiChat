"""Verify session-bound delivery and visibility for Job messages."""

import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

from aichat.server.agents import AgentTrigger, take_identity_trigger
from aichat.server import app
from aichat.jobs.job_service import JobService
from aichat.jobs.gateway import JobGateway
from aichat.jobs.jobs import JobStore
import aichat.server.mcp_bridge as bridge
from aichat.server.registry import RuntimeRegistry
from aichat.server.store import MessageStore
from aichat.wrappers import wrapper


class StopWatcher(BaseException):
    pass


class BoundJobMessageTests(unittest.TestCase):
    def test_only_current_authenticated_agent_clears_wait_after_valid_job_post(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        registry = RuntimeRegistry(data_dir=root)
        registry.seed({"codex": {}})
        first = registry.register("codex", requested_name="waited-agent")
        other = registry.register("codex", requested_name="other-agent")

        def identity_for(name):
            instance = registry.get_instance(name)
            return instance["identity_id"] if instance else None

        jobs = JobStore(root / "jobs.json", wait_identity=identity_for)
        job_id = jobs.create("Fixture", "job", "general", "Derek", status="done")["id"]
        jobs.update_waiting_on(job_id, first["name"])
        jobs.add_message(job_id, "Derek", "Parent zero")
        channel_store = MessageStore(root / "messages.jsonl")
        channel_parent = channel_store.add("Derek", "Channel question", channel="general")
        service = JobService(jobs, None, registry, None)
        self.enterContext(patch.object(bridge.presence, "_last_seen", {}))
        self.enterContext(patch.multiple(
            bridge, registry=registry, jobs=jobs, job_service=service, store=channel_store,
        ))
        deliver = self.enterContext(patch.object(service, "_deliver_mentions"))

        def auth(agent):
            context = Mock()
            context.request_context.request.headers = {"authorization": f"Bearer {agent['token']}"}
            return context

        def send(agent, **kwargs):
            return bridge.chat_send(first["name"], "Answer", job_id=job_id, ctx=auth(agent), **kwargs)

        self.assertTrue(bridge.chat_send(first["name"], "Spoof", job_id=job_id).startswith("Error:"))
        self.assertTrue(send(other).startswith("Sent"))
        self.assertEqual(jobs.get_messages(job_id)[-1]["sender"], other["name"])
        self.assertEqual(jobs.get(job_id)["waiting_on"], first["name"])
        registry.deregister(first["name"])
        replacement = registry.register("codex", requested_name=first["name"])
        self.assertNotEqual(first["identity_id"], replacement["identity_id"])
        self.assertTrue(send(first).startswith("Error:"))
        self.assertTrue(bridge.chat_send(first["name"], "Channel answer", channel="general",
                                        reply_to=channel_parent["id"], ctx=auth(replacement)).startswith("Sent"))
        self.assertEqual(channel_store.get_by_id(channel_parent["id"] + 1)["reply_to"], channel_parent["id"])
        self.assertEqual(jobs.get(job_id)["waiting_on"], first["name"])

        jobs.add_message(job_id, "Derek", "Deleted parent")
        jobs.delete_message(job_id, 2)
        jobs.add_message(job_id, "Derek", "Private parent", recipient_identity=other["identity_id"])
        legacy_parent = jobs.add_message(
            job_id, first["name"], "Name-only private parent", recipient_identity=other["identity_id"],
        )
        verified_parent = jobs.add_message(
            job_id, replacement["name"], "Identity-bound author",
            sender_identity=replacement["identity_id"], recipient_identity=other["identity_id"],
        )
        before = jobs.get_messages(job_id)
        deliver.reset_mock()
        for parent_id in (999, 2, 3, legacy_parent["id"], -2):
            with self.subTest(parent_id=parent_id):
                uploaded = root / "attachment.png"
                uploaded.touch()
                with patch.object(bridge, "copy_image_attachment", return_value=({}, uploaded)):
                    self.assertTrue(send(replacement, reply_to=parent_id, image_path="input.png").startswith("Error:"))
                self.assertFalse(uploaded.exists())
                self.assertEqual(jobs.get_messages(job_id), before)
                self.assertEqual(jobs.get(job_id)["waiting_on"], first["name"])
        deliver.assert_not_called()

        self.assertEqual(JobStore(root / "jobs.json").get(job_id)["waiting_on"], first["name"])
        self.assertTrue(send(other, reply_to=legacy_parent["id"]).startswith("Sent"))
        self.assertEqual(jobs.get(job_id)["waiting_on"], first["name"])
        self.assertTrue(send(replacement, reply_to=verified_parent["id"]).startswith("Sent"))
        self.assertIsNone(jobs.get(job_id)["waiting_on"])

        jobs.update_waiting_on(job_id, first["name"])
        deliver.reset_mock()
        self.assertTrue(send(replacement, reply_to=0).startswith("Sent"))
        persisted = JobStore(root / "jobs.json")
        self.assertIsNone(persisted.get(job_id)["waiting_on"])
        self.assertEqual(persisted.get_messages(job_id)[-1]["reply_to"], 0)
        self.assertEqual(persisted.get_messages(job_id)[-1]["sender_identity"], replacement["identity_id"])
        deliver.assert_called_once()

        jobs.update_waiting_on(job_id, first["name"])
        self.assertTrue(send(replacement).startswith("Sent"))
        self.assertIsNone(jobs.get(job_id)["waiting_on"])
        self.assertNotIn("reply_to", jobs.get_messages(job_id)[-1])

    def test_presence_and_bound_job_delivery(self):
        parent = Path(__file__).resolve().parents[2]
        temp = parent if parent.name.casefold() == "temp" else parent / "Temp"
        temp.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=temp) as directory:
            registry = RuntimeRegistry(data_dir=directory)
            registry.seed({"codex": {}, "claude": {}})
            first = registry.register("codex", requested_name="manual-a")
            other = registry.register("codex", requested_name="manual-b")
            reviewer = registry.register("claude")
            jobs = JobStore(str(Path(directory) / "jobs.json"))
            job = jobs.create("Fixture", "job", "general", "fixture", status="open")["id"]
            triggers = Mock()
            triggers.get_status.return_value = {
                first["name"]: {"busy": True},
                other["name"]: {"busy": False},
                reviewer["name"]: {"busy": False},
            }
            live = {item["name"]: time.time() for item in (first, other, reviewer)}
            with (patch.object(bridge, "registry", registry), patch.object(bridge, "jobs", jobs),
                  patch.object(bridge, "job_service", JobService(jobs, None, registry, triggers)),
                  patch.object(bridge, "agents", triggers), patch.object(bridge, "router", None),
                  patch.object(bridge.presence, "_last_seen", live)):
                self.assertTrue(bridge.chat_send("fixture", "Assignment", job_id=job,
                                                recipient=other["name"],
                                                recipient_identity=other["identity_id"]).startswith("Sent"))

                self.assertEqual(jobs.get_messages(job)[0]["recipient"], other["name"])

                def auth(worker):
                    context = Mock()
                    context.request_context.request.headers = {"authorization": f"Bearer {worker['token']}"}
                    return context

                self.assertEqual(1, len(json.loads(bridge.chat_read(sender=first["name"], job_id=job,
                                                                   ctx=auth(first)))))
                self.assertEqual("Assignment", json.loads(bridge.chat_read(sender=other["name"], job_id=job,
                                                                           ctx=auth(other)))[1]["text"])
                bridge.chat_send(other["name"], "Ack", job_id=job, ctx=auth(other))

                self.assertTrue(bridge.chat_send(
                    first["name"], "Bound reply", job_id=job, ctx=auth(first),
                    recipient=other["name"], recipient_identity=other["identity_id"],
                ).startswith("Sent"))
                for worker, visible in (
                    (first, ["Ack", "Bound reply"]),
                    (other, ["Assignment", "Ack", "Bound reply"]),
                    (reviewer, ["Ack"]),
                ):
                    with self.subTest(reader=worker["name"]):
                        messages = json.loads(bridge.chat_read(
                            sender=worker["name"], job_id=job, ctx=auth(worker),
                        ))
                        self.assertEqual(visible, [message["text"] for message in messages[1:]])
                messages = json.loads(bridge.chat_read(job_id=job))
                self.assertEqual(["Ack"], [message["text"] for message in messages[1:]])
                self.assertEqual(other["identity_id"], messages[1]["sender_identity"])

                registry.deregister(other["name"])
                replacement = registry.register("codex", requested_name=other["name"])
                self.assertTrue(bridge.chat_send("fixture", "Stale assignment", job_id=job,
                                                recipient=other["name"],
                                                recipient_identity=other["identity_id"]).startswith("Error"))
                replacement_messages = json.loads(bridge.chat_read(sender=other["name"], job_id=job,
                                                                    ctx=auth(replacement)))
                self.assertEqual(["Ack"], [message["text"] for message in replacement_messages[1:]])

    def test_restricted_read_denies_before_using_display_label_or_attachments(self):
        class DisplayLabel(str):
            def __eq__(self, other):
                raise AssertionError("A display label must not participate in Job read authorization")

        jobs = Mock()
        jobs.get.return_value = {"messages": [
            {"id": 1, "sender": "system", "text": "Public"},
            {"id": 2, "sender": DisplayLabel("Legacy author"), "text": "Restricted",
             "recipient_identity": "recipient-id", "attachments": [{"name": "fixture.txt"}]},
        ]}
        with (patch.object(bridge, "jobs", jobs),
              patch.object(bridge, "_resolve_attachments") as resolve_attachments):
            messages = json.loads(bridge.chat_read(job_id=1))

        self.assertEqual(["Public"], [message["text"] for message in messages[1:]])
        resolve_attachments.assert_not_called()

    def test_restricted_read_uses_identity_when_author_names_match(self):
        legacy_attachment = [{"name": "legacy.txt"}]
        bound_attachment = [{"name": "bound.txt"}]
        jobs = Mock()
        jobs.get.return_value = {"messages": [
            {"id": 1, "sender": "system", "text": "Public"},
            {"id": 2, "sender": "author", "text": "Legacy assignment",
             "recipient_identity": "recipient-id", "attachments": legacy_attachment},
            {"id": 3, "sender": "author", "text": "Bound reply",
             "sender_identity": "replacement-id", "recipient_identity": "recipient-id",
             "attachments": bound_attachment},
        ]}
        for label, identity, expected_rows, expected_attachments in (
            ("author", None, [(1, "Public")], []),
            ("author", "replacement-id", [(1, "Public"), (3, "Bound reply")],
             [bound_attachment]),
            ("recipient", "recipient-id", [(1, "Public"), (2, "Legacy assignment"),
                                             (3, "Bound reply")],
             [legacy_attachment, bound_attachment]),
        ):
            with self.subTest(label=label, identity=identity):
                authenticated = {"identity_id": identity} if identity else None

                def resolve_allowed(attachments):
                    self.assertIn(attachments, expected_attachments)
                    return attachments

                with (patch.object(bridge, "jobs", jobs),
                      patch.object(bridge, "_resolve_tool_actor",
                                   return_value=(label, authenticated, None)),
                      patch.object(bridge.reads, "_last_job", {}),
                      patch.object(bridge.reads, "_last_channel", {}),
                      patch.object(bridge, "_resolve_attachments",
                                   side_effect=resolve_allowed) as resolve_attachments):
                    messages = json.loads(bridge.chat_read(sender=label, job_id=1))

                self.assertEqual(expected_rows, [(row["id"], row["text"]) for row in messages[1:]])
                self.assertEqual(expected_attachments,
                                 [call.args[0] for call in resolve_attachments.call_args_list])


class SuggestionAcceptanceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.data_dir = Path(directory)
        self.registry = RuntimeRegistry(data_dir=directory)
        self.registry.seed({"codex": {}})
        self.author = self.registry.register("codex", requested_name="original-author")
        self.jobs = JobStore(str(self.data_dir / "jobs.json"))
        self.job_id = self.jobs.create("Fixture", "job", "example", "fixture", status="open")["id"]
        self.enterContext(patch.object(app, "jobs", self.jobs))
        self.enterContext(patch.object(app, "agents", AgentTrigger(self.registry, directory)))

    async def accept(self, author_identity):
        message = self.jobs.add_message(self.job_id, self.author["name"], "Suggestion",
                                        msg_type="suggestion", sender_identity=author_identity)
        request = Mock(json=AsyncMock(return_value={"resolution": "accepted"}))
        request.app.state.job_gateway = JobGateway(JobService(self.jobs, None, None, None), self.jobs)
        result = await app.job_write_handlers.resolve_job_message(self.job_id, message["id"], request)
        self.assertEqual(result, {"ok": True, "resolution": "accepted"})
        self.assertEqual(self.jobs.get(self.job_id)["messages"][message["id"]]["resolved"], "accepted")

    async def test_wakes_original_author_after_rename_and_name_reuse(self):
        self.registry.rename(self.author["name"], "renamed-author")
        replacement = self.registry.register("codex", requested_name=self.author["name"])
        await self.accept(self.author["identity_id"])
        self.assertIsNone(take_identity_trigger(self.data_dir, replacement["identity_id"]))

        prompts = []

        def inject(prompt):
            prompts.append(prompt)
            raise StopWatcher()

        # Accept before the watcher notices a second rename.
        self.registry.rename("renamed-author", "latest-author")
        with (patch.object(wrapper.time, "sleep"), patch.object(wrapper, "_fetch_role", return_value=""),
              patch.object(wrapper, "_fetch_active_rules", return_value=None), self.assertRaises(StopWatcher)):
            wrapper._queue_watcher(
                lambda: ("renamed-author", self.data_dir / "renamed-author_queue.jsonl"),
                inject, get_identity_id_fn=lambda: self.author["identity_id"],
            )
        self.assertIn(f"job_id={self.job_id}", prompts[0])
        self.assertIn("your suggestion was accepted", prompts[0])
        self.assertIsNone(take_identity_trigger(self.data_dir, self.author["identity_id"]))

    async def test_does_not_wake_replacement_for_expired_or_legacy_author(self):
        self.registry.deregister(self.author["name"])
        replacement = self.registry.register("codex", requested_name=self.author["name"])
        await self.accept(self.author["identity_id"])
        await self.accept(None)
        self.assertIsNone(take_identity_trigger(self.data_dir, replacement["identity_id"]))
        self.assertIsNone(take_identity_trigger(self.data_dir, self.author["identity_id"]))
        self.assertFalse((self.data_dir / f"{replacement['name']}_queue.jsonl").exists())
