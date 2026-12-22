import asyncio
import json
import os
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from aichat.server import app
from aichat.server import mcp_bridge
from aichat.wrappers import wrapper
from aichat.server.agents import AgentTrigger, take_trigger
from aichat.server.mention_history import MentionHistory
from aichat.server.mention_recovery import MentionRecovery
from aichat.server.registry import RuntimeRegistry
from aichat.server.router import Router
from aichat.server.store import MessageStore


class StopWatcher(BaseException):
    pass


class MentionRecoveryStateTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.recovery = MentionRecovery(self.root)

    def test_claim_prunes_stale_rows_and_preserves_channel_order_across_restart(self):
        identity = "worker"
        stale_first = {"id": 9, "channel": "moved"}
        first = {"id": 11, "channel": "first"}
        second = {"id": 10, "channel": "second"}
        messages = {row["id"]: row for row in (stale_first, first, second)}
        for message_id, channel in ((9, "stale"), (11, "first"), (10, "second")):
            self.recovery.track(identity, channel, message_id)
            self.recovery.terminal_attempt(identity, message_id, False)
        self.recovery.track("other", "stale", 9)
        self.assertEqual({"channel": "first", "message_id": 11}, self.recovery.claim(identity, messages.get))

        reopened = MentionRecovery(self.root)
        self.assertTrue(reopened.has_pending_followup(identity))
        self.assertEqual({"channel": "first", "message_id": 11}, reopened.claim(identity, messages.get, reserved_id=11))
        self.assertEqual({"channel": "second", "message_id": 10}, reopened.claim(identity, messages.get))
        self.assertFalse(reopened.has_pending_followup(identity))
        rows = json.loads((self.root / "mention_recovery.json").read_text(encoding="utf-8"))
        self.assertEqual([(identity, "first"), (identity, "second"), ("other", "stale")],
                         [(row["identity"], row["channel"]) for row in rows])
        self.assertIs(rows[0]["mention"]["terminal_accepted"], False)

    def test_failed_claim_can_retry_but_failed_delivery_honors_receipt_in_memory(self):
        identity = "worker"
        message = {"id": 5, "channel": "general", "sender_kind": "human"}
        get_message = {5: message}.get
        self.recovery.track(identity, "general", 5)
        self.recovery.terminal_attempt(identity, 5, False)
        with patch("aichat.server.mention_recovery.atomic_write_text", side_effect=OSError("storage unavailable")):
            with self.assertRaises(OSError):
                self.recovery.claim(identity, get_message)
            self.assertTrue(self.recovery.has_pending_followup(identity))
            with self.assertRaises(OSError):
                self.recovery.delivered(identity, [message])
            self.recovery.track(identity, "general", 5)
            self.assertFalse(self.recovery.has_pending_followup(identity))

        # A restart can only restore the last durable state.
        reopened = MentionRecovery(self.root)
        self.assertEqual({"channel": "general", "message_id": 5}, reopened.claim(identity, get_message))


    def test_receipt_transitions_persist_after_retrying_failed_write(self):
        history = self.recovery.history
        key = history.sent("worker", "general", 1, human=True)
        transitions = {
            "delivered": lambda: history.attempt("worker", [key], True),
            "seen": lambda: history.observe("worker", [{"id": 1}]),
            "replied": lambda: history.reply("worker", "general", 2),
        }
        for field, transition in transitions.items():
            with self.subTest(field=field):
                with patch.object(history, "_save", side_effect=OSError("receipt store unavailable")):
                    if field == "replied":
                        with self.assertLogs("aichat.server.mention_history", "ERROR"):
                            transition()
                    else:
                        with self.assertRaises(OSError):
                            transition()
                current, = history.snapshot()
                self.assertIn(field, current)
                self.assertNotIn(field, MentionHistory(self.root).snapshot()[0])
                transition()
                self.assertEqual(current, MentionHistory(self.root).snapshot()[0])


class MentionRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.store = MessageStore(str(self.root / "messages.jsonl"))
        self.registry = RuntimeRegistry(data_dir=str(self.root))
        self.registry.seed({"codex": {}})
        self.worker = self.registry.register("codex", requested_name="worker")
        self.other = self.registry.register("codex", requested_name="other")
        self.trigger = AgentTrigger(self.registry, str(self.root))
        self.queue = self.root / "worker_queue.jsonl"
        self.identity = self.worker["identity_id"]
        self.enterContext(patch.multiple(
            app, store=self.store, registry=self.registry, agents=self.trigger,
            router=Router(["worker", "other"], default_mention="worker"), session_engine=None,
            room_settings={"username": "human"}, ws_clients=set(), _event_loop=None,
        ))
        self.enterContext(patch.object(mcp_bridge.presence, "_last_seen", {}))
        self.enterContext(patch.multiple(
            mcp_bridge, store=self.store, registry=self.registry, agents=self.trigger,
        ))
        self.enterContext(patch.multiple(mcp_bridge.reads, _cursors={}, _empty_reads={}, _path=None, _last_channel={}, _last_job={}))
        self.enterContext(patch.object(mcp_bridge.presence, "is_online", return_value=True))

    def read(self, worker=None, *, resync=False, **kwargs):
        worker = worker or self.worker
        tool = mcp_bridge.chat_resync if resync else mcp_bridge.chat_read
        with patch.object(mcp_bridge, "_extract_agent_token", return_value=worker["token"]):
            raw = tool(worker["name"], **kwargs)
        position = raw.find("[{")
        return [message["id"] for message in json.loads(raw[position:])] if position >= 0 else []

    def send(self, text="@worker work", *, channel="general"):
        message = self.store.add("human", text, channel=channel, sender_kind="human")
        asyncio.run(app._handle_new_message(message))
        return message["id"]

    def resolve_decision(self):
        card = self.store.add("worker", "Approve?", msg_type="decision", sender_kind="agent",
                              sender_identity=self.identity, metadata={"choices": ["Yes"]})
        request = Mock(headers={}, client=None, json=AsyncMock(return_value={"choice": "Yes"}))
        with patch.object(app.job_write_handlers, "operator_for", return_value="Derek"):
            self.assertTrue(asyncio.run(app.job_write_handlers.resolve_decision(card["id"], request))["ok"])
        decision, = self.store.get_since(card["id"])
        asyncio.run(app._handle_new_message(decision))
        return decision["id"]

    def exchange(self, attempts=(), ready=False, *, worker=None, identity=None, reserved_id=None, include_pending=False):
        worker = worker or self.worker
        request = SimpleNamespace(
            headers={"authorization": f"Bearer {worker['token']}"},
            json=AsyncMock(return_value={"mention_recovery": {
                "identity_id": identity or worker["identity_id"],
                "attempts": list(attempts),
                "ready": ready,
                "reserved_id": reserved_id,
            }}),
        )
        response = asyncio.run(app.heartbeat(worker["name"], request))
        wake = response.get("mention_wake")
        return (wake, response.get("mention_pending", False)) if include_pending else wake

    def take(self):
        return take_trigger(self.queue, self.identity)

    def test_decision_reply_tracks_only_author_without_automatic_recovery(self):
        client = self.receipt_client()
        decision = self.resolve_decision()
        wake = self.take()
        self.assertNotIn("mention_id", wake)

        def receipt():
            row, = client.get("/api/mention-receipts").json()
            self.assertEqual(("worker", decision), (row["name"], row["message"]))
            return row

        row = receipt()
        self.assertEqual("sent", row["state"])
        self.assertEqual([row["key"]], wake["receipts"])
        self.assertIsNone(self.exchange([dict(accepted=True, receipts=wake["receipts"])], ready=True))
        self.assertIn(decision, self.read(self.other, channel="general"))
        self.assertEqual("delivered", receipt()["state"])
        self.assertIn(decision, self.read(channel="general"))
        self.assertEqual("seen", receipt()["state"])

    def test_decision_and_same_channel_mentions_coalesce_without_losing_newest_id(self):
        self.send("context")
        self.read(channel="general")
        decision = self.resolve_decision()
        first = self.send("@worker first")
        second = self.send("@worker second")
        self.assertEqual(second, self.take()["mention_id"])
        self.assertIsNone(self.take())
        card = self.store.get_by_id(decision)["reply_to"]
        self.assertEqual([card, decision, first, second], self.read(channel="general"))
        self.assertIsNone(self.exchange([{"message_id": second, "accepted": True}], ready=True))

    def test_decisions_custom_prompts_and_default_routing_are_not_recovered(self):
        decision = self.resolve_decision()
        implicit = self.send("default routing")
        self.trigger.trigger_sync("worker", prompt="Special task", mention_id=implicit)
        self.assertNotIn("mention_id", self.take())
        self.assertEqual("Special task", self.take()["prompt"])
        self.assertIsNone(self.take())
        self.assertIsNone(self.exchange(
            [{"message_id": item, "accepted": False} for item in (decision, implicit)], ready=True,
        ))

    def test_paging_and_other_registration_do_not_ack_unreturned_watermark(self):
        self.send("context")
        self.read(channel="general")
        first = self.send("@worker @other shared")
        second = self.send("@worker next")
        self.assertEqual(second, self.take()["mention_id"])
        self.assertIsNone(self.exchange([{"message_id": second, "accepted": True}]))
        self.assertEqual([first], self.read(channel="general", limit=1))
        self.assertIn(second, self.read(self.other, channel="general"))
        self.assertIsNone(self.exchange(ready=True, worker=self.other, identity=self.identity))
        later = self.send("unaddressed latest")
        self.assertEqual([later], self.read(channel="general", resync=True, limit=1))
        self.assertIsNone(self.exchange(ready=True))
        self.assertIn(second, self.read(channel="general", since_id=first))
        self.assertIsNone(self.exchange(ready=True))

    def test_exact_read_before_async_routing_does_not_resurrect_message(self):
        message = self.store.add("human", "@worker first", sender_kind="human")
        self.assertIn(message["id"], self.read(channel="general"))
        asyncio.run(app._handle_new_message(message))
        self.assertEqual(message["id"], self.take()["mention_id"])
        self.assertIsNone(self.exchange([{"message_id": message["id"], "accepted": True}], ready=True))

    def test_attempt_and_once_only_followup_survive_reload_until_delivery(self):
        message_id = self.send()
        self.assertEqual(message_id, self.take()["mention_id"])
        self.assertIsNone(self.exchange(ready=True))
        self.assertIsNone(self.exchange([{"message_id": message_id, "accepted": False}]))
        self.trigger.mentions = MentionRecovery(self.root)
        self.assertEqual({"channel": "general", "message_id": message_id}, self.exchange(ready=True))
        self.assertEqual({"channel": "general", "message_id": message_id},
                         self.exchange(ready=True, reserved_id=message_id))
        self.trigger.mentions = MentionRecovery(self.root)
        self.assertIsNone(self.exchange(ready=True))
        self.assertIn(message_id, self.read(channel="general"))
        self.assertIsNone(self.exchange(ready=True, reserved_id=message_id))
        self.assertEqual([], json.loads((self.root / "mention_recovery.json").read_text()))

    def test_channel_migration_and_stale_registration_cleanup(self):
        message_id = self.send(channel="old")
        self.take()
        self.store.rename_channel("old", "new")
        self.trigger.mentions.rename_channel("old", "new")
        self.assertEqual({"channel": "new", "message_id": message_id}, self.exchange(
            [{"message_id": message_id, "accepted": False}], ready=True,
        ))
        self.trigger.mentions.delete_channel("new")
        deleted = self.send(channel="removed")
        self.take()
        self.store.delete([deleted])
        self.assertIsNone(self.exchange([{"message_id": deleted, "accepted": True}], ready=True))

        self.send()
        self.registry.deregister("worker", reclaimable=True)
        self.trigger.mentions.prune(self.registry.get_identity_ids)
        state = self.root / "mention_recovery.json"
        self.assertEqual(self.identity, json.loads(state.read_text())[0]["identity"])
        self.registry.resolve_token(self.worker["token"])
        self.registry.deregister("worker")
        replacement = self.registry.register("codex", requested_name="worker")
        self.assertIsNone(self.exchange(ready=True, worker=replacement))
        self.trigger.mentions.prune(self.registry.get_identity_ids)
        self.assertEqual([], json.loads(state.read_text()))

    def receipt_client(self):
        from aichat.server.web_routes.mention_receipts import build_router
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        room = SimpleNamespace(agents=self.trigger, registry=self.registry, store=self.store,
                               _away_operator=lambda request: request.headers.get("x-test") == "operator")
        api = FastAPI()
        api.include_router(build_router(room))
        return self.enterContext(TestClient(api, headers={"x-test": "operator"}))

    def test_offline_queue_survives_restart_without_replay_and_manual_reminder_is_once(self):
        client = self.receipt_client()
        url = "/api/mention-receipts"
        self.trigger.mentions.history.clock = lambda: 0
        with patch.object(mcp_bridge.presence, "is_online", return_value=False):
            message_id = self.send()
            self.trigger.mentions = MentionRecovery(self.root)
            self.trigger.mentions.history.clock = lambda: 31
            row, = client.get(url).json()
            self.assertEqual(("offline", "not_delivered", -1), (row["reason"], row["warning"], row["remaining"]))
            path = url + "/" + row["key"]
            self.assertEqual(403, client.post(path, headers={"x-test": ""}).status_code)
            self.assertTrue(client.post(path).json()["pending"])
        wake = self.take()
        self.assertEqual([row["key"]], wake["receipts"])
        self.assertIsNone(self.take())
        attempt = dict(message_id=message_id, accepted=True, receipts=wake["receipts"])
        self.exchange([attempt], worker=self.other)
        self.assertEqual("sent", client.get(url).json()[0]["state"])
        self.exchange([attempt])
        self.trigger.mentions = MentionRecovery(self.root)
        self.assertIsNone(self.exchange(ready=True))
        self.trigger.mentions.history.clock = lambda: 150
        self.assertEqual(409, client.post(path).status_code)
        self.trigger.mentions.history.clock = lambda: 151
        self.assertEqual("delivered", client.get(url).json()[0]["state"])
        for _ in range(2):
            self.assertEqual(200, client.post(path).status_code)
        self.assertEqual([row["key"]], self.take()["receipts"])
        self.assertIsNone(self.take())
        self.read(channel="general")
        self.assertEqual("seen", client.get(url).json()[0]["state"])
        self.assertNotIn("@worker work", (self.root / "mention_receipts.json").read_text())

    def test_working_receipts_are_queued_with_leave_and_quota_precedence(self):
        from aichat.server.agent_status import WORKING_ACTIVITY_LABELS

        history = self.trigger.mentions.history
        history.clock = lambda: 0
        self.send()
        history.clock = lambda: 1
        client = self.receipt_client()
        url = "/api/mention-receipts"

        with (patch.object(mcp_bridge.presence, "is_online", return_value=True),
              patch.object(mcp_bridge.presence, "managed_status", return_value="Idle") as status):
            row, = client.get(url).json()
            self.assertEqual(("", "sent"), (row["reason"], row["state"]))

            for label in ("Working", *WORKING_ACTIVITY_LABELS.values()):
                with self.subTest(label=label):
                    status.return_value = label
                    row, = client.get(url).json()
                    self.assertEqual(("busy", "queued"), (row["reason"], row["state"]))

            with patch.object(self.trigger, "quota_pause", return_value={"reason": "quota"}):
                row, = client.get(url).json()
                self.assertEqual(("quota_paused", "quota_paused"), (row["reason"], row["state"]))
                with patch.object(self.trigger, "on_leave", return_value=True):
                    row, = client.get(url).json()
                    self.assertEqual(("on_leave", "on_leave"), (row["reason"], row["state"]))

    def test_named_agent_on_leave_has_no_warning_or_wake(self):
        self.registry.seed({"codex": {"status": "on_leave"}})
        history = self.trigger.mentions.history
        history.clock = lambda: 0
        self.send()
        history.clock = lambda: 600

        client = self.receipt_client()
        url = "/api/mention-receipts"
        row, = client.get(url).json()
        self.assertEqual("worker", row["name"])
        self.assertEqual("on_leave", row["state"])
        self.assertIsNone(row["warning"])
        self.assertIsNone(row["remaining"])
        self.assertEqual(409, client.post(f"{url}/{row['key']}").status_code)
        self.assertIsNone(self.take())

    def test_resend_survives_unreported_dequeue_without_duplicating_a_queued_or_claimed_wake(self):
        client = self.receipt_client()
        self.trigger.mentions.history.clock = lambda: 0
        self.send()
        key, = [row["key"] for row in self.trigger.mentions.history.snapshot()]
        path = f"/api/mention-receipts/{key}"
        self.trigger.mentions.history.clock = lambda: 600
        self.assertEqual({"ok": True, "pending": True}, client.post(path).json())

        self.assertEqual([key], self.take()["receipts"])
        self.assertIsNone(self.take())
        self.trigger.mentions = MentionRecovery(self.root)
        self.trigger.mentions.history.clock = lambda: 600
        self.assertEqual({"ok": True, "pending": True}, client.post(path).json())
        self.assertIsNone(self.take())

        claim, = (self.root / "identity_triggers" / self.identity).glob("*.claimed")
        during_slow_delivery = time.time() - 35
        os.utime(claim, (during_slow_delivery, during_slow_delivery))
        self.assertEqual({"ok": True, "pending": True}, client.post(path).json())
        os.utime(claim, (0, 0))
        self.assertIsNone(self.exchange(ready=True))
        self.assertEqual({"ok": True, "pending": False}, client.post(path).json())
        self.assertEqual({"ok": True, "pending": True}, client.post(path).json())
        retry = self.take()
        self.assertEqual([key], retry["receipts"])
        self.assertIn("@worker work", retry["text"])
        self.assertEqual(0, retry["human_message_id"])
        self.assertIsNone(self.take())

    def test_channel_receipt_write_failure_preserves_saved_message_and_wake(self):
        history = self.trigger.mentions.history
        with self.assertLogs("aichat.server.mention_history", "ERROR"), patch.object(
            history, "_save", side_effect=OSError("receipt store unavailable"),
        ):
            message_id = self.send()
        self.assertEqual("@worker work", self.store.get_by_id(message_id)["text"])
        wake = self.take()
        self.assertEqual(message_id, wake["mention_id"])
        self.assertNotIn("receipts", wake)
        self.assertEqual([], history.snapshot())

    def test_job_receipt_write_failure_preserves_saved_message_and_wake(self):
        from aichat.jobs.job_service import JobService
        from aichat.jobs.jobs import JobStore

        jobs = JobStore(str(self.root / "jobs.json"))
        job = jobs.create("Receipts", "job", "general", "human")
        service = JobService(jobs, app.router, self.registry, self.trigger)
        history = self.trigger.mentions.history
        with self.assertLogs("aichat.server.mention_history", "ERROR"), patch.object(
            history, "_save", side_effect=OSError("receipt store unavailable"),
        ):
            saved = service.post_message_sync(
                job["id"], "human", "@worker work", attachments=None, msg_type="chat", verified_operator=True,
            )
        self.assertEqual(saved["id"], jobs.get(job["id"])["messages"][-1]["id"])
        wake = self.take()
        self.assertEqual(job["id"], wake["job_id"])
        self.assertNotIn("receipts", wake)
        self.assertEqual([], history.snapshot())

    def test_busy_managed_watcher_delivers_text_with_stable_receipt(self):
        number = self.send("@worker fix this")
        row, = self.trigger.mentions.history.snapshot()
        inject = Mock(return_value=True)
        with (
            patch.object(wrapper, "time", SimpleNamespace(sleep=Mock(side_effect=StopWatcher), monotonic=lambda: 1)),
            patch.object(wrapper, "_fetch_role", return_value=""),
            patch.object(wrapper, "_fetch_active_rules", return_value=None),
            self.assertRaises(StopWatcher),
        ):
            wrapper._queue_watcher(lambda: ("worker", self.queue), inject, managed=True,
                                   get_identity_id_fn=lambda: self.identity,
                                   input_ready=lambda: False, chat_ready=lambda: True)
        inject.assert_called_once()
        self.assertIn(f"#general, message #{number}", inject.call_args.args[0])
        self.assertIn("@worker fix this", inject.call_args.args[0])
        self.assertEqual(inject.call_args.kwargs["delivery_id"], "chat-" + row["key"])
        self.assertIsNone(self.take())

    def test_merged_wake_keeps_all_receipts_and_only_returned_ids_are_seen(self):
        self.send()
        self.send()
        entry = self.take()
        self.assertEqual(2, len(entry["receipts"]))
        self.exchange([dict(entry, accepted=True, message_id=entry["mention_id"])])
        self.read(channel="general", limit=1)
        first, second = self.trigger.mentions.history.snapshot()
        self.assertIn("delivered", first)
        self.assertNotIn("seen", first)
        self.assertIn("seen", second)

    def test_failed_terminal_attempt_only_keeps_latest_automatic_retry_pending(self):
        self.send()
        message_id = self.send()
        wake = self.take()
        attempt = dict(message_id=message_id, accepted=False, receipts=wake["receipts"])

        followup = self.exchange([attempt], ready=True)
        self.assertEqual(message_id, followup["message_id"])
        history = self.trigger.mentions.history
        self.assertEqual([False, True], [row["pending"] for row in history.snapshot()])

        self.exchange([dict(message_id=message_id, accepted=False, final=True)])
        self.assertEqual([False, False], [row["pending"] for row in history.snapshot()])
        self.assertIsNone(self.exchange(ready=True, reserved_id=message_id))

    def test_unconfirmed_job_attempt_allows_a_manual_retry(self):
        history = self.trigger.mentions.history
        history.clock = lambda: 0
        key = history.sent(self.identity, "general", 1, job="job-uid", job_id=1, human=True)
        self.exchange([dict(accepted=False, receipts=[key])])
        history.clock = lambda: 31
        self.assertEqual("queued", self.trigger.queue_reminder(self.identity, key))
        self.assertEqual("pending", self.trigger.queue_reminder(self.identity, key))
        self.assertEqual([key], self.take()["receipts"])
        self.assertIsNone(self.take())

    def test_job_read_is_scoped_filtered_and_monotonic(self):
        from aichat.server.mention_history import project
        book = self.trigger.mentions.history
        keys = [book.sent(self.identity, "general", 1, job=uid, human=False) for uid in ("a", "b", "")]
        book.sent(self.identity, "general", 2, job="a", human=True)
        job = dict(uid="a", channel="general", messages=[
            dict(id=1, sender="other", text="public"),
            dict(id=2, sender="other", text="private", recipient_identity=self.other["identity_id"]),
        ])
        with patch.object(mcp_bridge, "jobs", SimpleNamespace(get=lambda _: job)):
            self.read(job_id=3)
        self.assertEqual([True, False, False, False], ["seen" in row for row in book.snapshot()])
        book.reply(self.identity, "general", 2, "a")
        book.attempt(self.identity, keys, True)
        rows = book.snapshot()
        self.assertEqual("replied", project(rows[0], 1e12)["state"])
        self.assertIsNone(project(rows[1], 1e12)["warning"])
        for reason in ("quota_paused", "on_leave"):
            self.assertIsNone(project(rows[3], 1e12, reason)["warning"])
            self.assertEqual(reason, project(rows[3], 1e12, reason)["state"])

    def run_fake_cli(self, queues_busy_input):
        self.send("context")
        self.read(channel="general")
        first = self.send("@worker first")
        second = None
        pending = []
        inputs = []
        reads = []
        polls = 0
        now = 0
        ready = False

        def inject(prompt):
            inputs.append(prompt)
            if len(inputs) == 1:
                reads.extend(self.read(channel="general"))
            elif len(inputs) == 2:
                if queues_busy_input:
                    pending.append(prompt)
                else:
                    return False
            else:
                self.assertTrue(ready)
                self.assertIn(f"message #{second}", prompt)
                reads.extend(self.read(channel="general"))

        def sleep(seconds):
            nonlocal polls, now, second, ready
            now += seconds
            if seconds != 1:
                return
            polls += 1
            if polls == 1:
                second = self.send("@worker second")
            if polls == 8:
                self.assertEqual(2, len(inputs), "unknown/busy input must suppress recovery")
                now += 180
                if pending:
                    reads.extend(self.read(channel="general"))
                ready = True
            if polls == 25:
                raise StopWatcher

        def exchange(_port, _name, _token, identity, attempts, ready, reserved_id):
            return self.exchange(attempts, ready, identity=identity, reserved_id=reserved_id, include_pending=True)

        with (
            patch.object(wrapper, "time", SimpleNamespace(sleep=sleep, monotonic=lambda: now)),
            patch.object(wrapper, "_fetch_role", return_value=""),
            patch.object(wrapper, "_fetch_active_rules", return_value=None),
            patch.object(wrapper, "_exchange_mention_recovery", side_effect=exchange),
            self.assertRaises(StopWatcher),
        ):
            wrapper._queue_watcher(lambda: ("worker", self.queue), inject,
                                   get_identity_id_fn=lambda: self.identity,
                                   get_token_fn=lambda: self.worker["token"], input_ready=lambda: ready)
        self.assertEqual([first, second], reads)
        self.assertEqual(2 if queues_busy_input else 3, len(inputs))

    def test_busy_cli_that_queues_input_needs_no_followup(self):
        self.run_fake_cli(queues_busy_input=True)

    def test_busy_cli_that_discards_input_gets_one_ready_followup(self):
        self.run_fake_cli(queues_busy_input=False)

    def test_idle_wrapper_without_an_attempt_never_polls_recovery(self):
        clock = Mock()
        clock.monotonic.side_effect = range(0, 60, 5)
        clock.sleep.side_effect = [None] * 9 + [StopWatcher()]
        with (
            patch.object(wrapper, "time", clock),
            patch.object(wrapper, "_exchange_mention_recovery") as exchange,
            self.assertRaises(StopWatcher),
        ):
            wrapper._queue_watcher(lambda: ("worker", self.queue), Mock(),
                                   get_identity_id_fn=lambda: self.identity,
                                   get_token_fn=lambda: self.worker["token"], input_ready=lambda: True)
        exchange.assert_not_called()


if __name__ == "__main__":
    unittest.main()
