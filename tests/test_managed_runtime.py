import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from aichat.server import mcp_bridge
from aichat.server.agent_status import build_snapshot
from aichat.wrappers import managed, wrapper


class RequestTests(unittest.IsolatedAsyncioTestCase):
    async def test_operator_only_and_one_answer(self):
        from aichat.server.web_routes.identity import IdentityHandlers
        from unittest.mock import AsyncMock
        agent = dict(identity_id="one", epoch=1, state="active")
        handlers = SimpleNamespace(runtime_requests={}, operator_for=lambda _:None,
                                   get_registry=lambda:SimpleNamespace(get_instance=lambda _:agent))
        item = dict(generation="session", id="req", detail="echo test", choices=["Deny","Allow once"],kind="approval")
        update = IdentityHandlers.update_runtime_request
        action = IdentityHandlers.runtime_action
        update(handlers, agent, item)
        req = SimpleNamespace(json=AsyncMock(return_value=dict(item=item, answer="Deny")))
        self.assertEqual((await action(handlers,"test",req)).status_code,403)
        handlers.operator_for = lambda _:"manager"
        self.assertEqual((await action(handlers,"test",req)).status_code,200)
        self.assertEqual((await action(handlers,"test",req)).status_code,409)
        self.assertEqual(update(handlers,agent,item)["answer"],"Deny")
        self.assertEqual(update(handlers,agent,item)["answer"], "Deny")
        self.assertIsNone(update(handlers,agent,None))
        update(handlers,agent,dict(item,id="different"))
        self.assertEqual((await action(handlers,"test",req)).status_code,409)
        agent["epoch"]=2
        self.assertEqual((await action(handlers,"test",req)).status_code,409)


class ManagedTests(unittest.TestCase):
    def test_dispatch_requeues_only_confirmed_unsent(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from aichat.server.agents import dispatch_managed, take_trigger

        with TemporaryDirectory() as folder:
            queue = Path(folder) / "test.jsonl"
            entry = {"kind":"mention", "channel":"test"}
            self.assertFalse(dispatch_managed(queue, "one", entry, lambda: False))
            self.assertEqual(take_trigger(queue,"one"), entry)
            with self.assertRaises(TimeoutError):
                dispatch_managed(queue, "one", entry, Mock(side_effect=TimeoutError))
            self.assertIsNone(take_trigger(queue,"one"))
            (queue.parent / "quota-wake-state.json").write_text('{"one":true}', encoding="utf-8")
            send = Mock()
            self.assertFalse(dispatch_managed(queue, "one", entry, send))
            send.assert_not_called()
            self.assertIsNone(take_trigger(queue,"one"))
            (queue.parent / "quota-wake-state.json").write_text('{"one":false}', encoding="utf-8")
            self.assertEqual(take_trigger(queue,"one"), entry)

    def test_busy_delivery_preserves_each_human_message_and_leaves_agent_wake(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from aichat.server.agents import _spool_trigger, take_trigger

        with TemporaryDirectory() as folder:
            queue = Path(folder) / "test.jsonl"
            spool = queue.parent / "identity_triggers" / "one"
            agent = dict(kind="mention", channel="test", text="agent: hello")
            _spool_trigger(spool, agent)
            for number in (10, 11):
                _spool_trigger(spool, dict(agent, human_message_id=number, text=f"user: {number}"))
            for number in (10, 11):
                entry = take_trigger(queue, "one", managed=True, direct_only=True)
                self.assertEqual(entry["text"], f"user: {number}")
            self.assertIsNone(take_trigger(queue, "one", managed=True, direct_only=True))
            self.assertEqual(take_trigger(queue, "one", managed=True), agent)

    def test_busy_chat_requires_runtime_support(self):
        session = managed.Managed(None)
        session.state = dict(state="working", busy=True, ready=False)
        session.observed = time.monotonic()
        session._command = Mock(return_value="queued")
        self.assertFalse(session.submit("hello", delivery_id="chat-1"))
        session.state["chatReady"] = True
        self.assertFalse(session.submit("agent"))
        self.assertTrue(session.submit("hello", delivery_id="chat-1"))
        session._command.assert_called_once_with("managed_send", session.state, action="chat", text="hello", delivery_id="chat-1")

    def test_no_screen_or_inject(self):
        client = SimpleNamespace(lock=threading.Lock(), socket=Mock())
        session = managed.Managed(client)
        state = dict(version=1, type="managed", generation="abc", revision=2, state="idle",
                     ready=True, busy=False, result="ok")
        with patch.object(managed,"send_frame") as send, patch.object(managed,"receive_frame") as receive:
            receive.return_value = state
            session.exchange("managed_snapshot")
            self.assertTrue(session.input_ready())
            receive.return_value = dict(state, state="working", busy=True, ready=False,
                                        revision=3, result="queued")
            self.assertTrue(session.submit("hello"))
            self.assertFalse(session.submit("duplicate"))
            self.assertEqual(send.call_args.args[1]["type"], "managed_send")
            self.assertEqual(send.call_args.args[1]["revision"], 2)
            receive.return_value = state
            with self.assertRaises(ConnectionError):
                session.exchange("managed_snapshot")

    def test_timeout_retires_channel_before_another_send(self):
        client = SimpleNamespace(lock=threading.Lock(), socket=Mock())
        connection = client.socket
        session = managed.Managed(client)
        with patch.object(managed, "send_frame") as send, patch.object(managed, "receive_frame", side_effect=TimeoutError):
            with self.assertRaises(ConnectionError):
                session.exchange("managed_send")
            with self.assertRaises(ConnectionError):
                session.exchange("managed_snapshot")
            send.assert_called_once()
            connection.close.assert_called_once()
            self.assertFalse(session.input_ready())

    def test_status_expiry_and_incident(self):
        session = managed.Managed(None)
        session.state = dict(state="idle",busy=False,ready=False,incident="auth")
        session.observed = time.monotonic()
        self.assertFalse(session.input_ready())
        self.assertTrue(session.needs_input())
        self.assertEqual(session.label(), "Sign-in required")
        session.observed -= 4
        self.assertIsNone(session())
        self.assertEqual(session.label(), "Status unavailable")

    def test_status_no_wake(self):
        state = {"test":mcp_bridge.StatusPresence(online=True,active=True)}
        for label in ("Rate-Limited","Blocked on You","Working","Sign-in required"):
            text, requests = build_snapshot(["test"],state,[],"general",managed={"test":label})
            self.assertIn(label,text)
            self.assertFalse(requests)

    def test_public_activity_labels_and_heartbeat_changes(self):
        from aichat.server.agents import AgentTrigger

        name = "activity-fixture"
        self.addCleanup(mcp_bridge.purge_identity, name)
        session = managed.Managed(None)
        session.observed = time.monotonic()
        session.state = dict(state="working", busy=True, activity="running_tests")
        trigger = SimpleNamespace(
            _registry=SimpleNamespace(get_instance=lambda _: {"identity_id": name}),
            on_leave=Mock(return_value=False),
            quota_pause=lambda _: None,
        )
        label = session.label()
        self.assertEqual(label, "Working · running tests")
        self.assertTrue(mcp_bridge.presence.report_managed_status(name, label))
        self.assertFalse(mcp_bridge.presence.report_managed_status(name, label))
        self.assertFalse(mcp_bridge.presence.report_managed_status(name, "Working · private\nargument"))
        self.assertEqual(mcp_bridge.presence.managed_status(name), label)
        self.assertTrue(AgentTrigger.is_available(trigger, name))
        trigger.on_leave.return_value = True
        self.assertFalse(AgentTrigger.is_available(trigger, name))
        trigger.on_leave.return_value = False

        session.state.update(activity="waiting_for_approval", needsInput=True)
        self.assertEqual(session.label(), "Waiting for approval")
        self.assertTrue(mcp_bridge.presence.report_managed_status(name, session.label()))
        self.assertFalse(AgentTrigger.is_available(trigger, name))
        session.state.update(state="idle", busy=False, needsInput=False)
        self.assertEqual(session.label(), "Idle")
        session.state["incident"] = "quota"
        self.assertEqual(session.label(), "Rate-Limited")

    def test_wrapper_protocol_arguments(self):
        args, extra = wrapper._parse_wrapper_args(["claude"],["claude","--managed-runtime","--inherit-cwd","--","--model","demo"])
        self.assertTrue(args.managed_runtime)
        self.assertEqual(extra,["--model","demo"])
