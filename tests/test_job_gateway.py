"""Synthetic G1.1 transport parity and reversible read selection."""
import json
import unittest
from statistics import median
from timeit import repeat
from unittest.mock import AsyncMock, Mock, patch

from aichat.jobs.job_service import JobService
from aichat.jobs.gateway import JobGateway
from aichat.server import mcp_bridge as bridge
from aichat.server.app import Application
from aichat.server.web_routes import messaging
from aichat.server.web_routes.jobs import build_router, JobWriteHandlers
from aichat.server.web_socket import WebSocketTransport
from jobs_fixture import synthetic_profile


class GatewayTests(unittest.IsolatedAsyncioTestCase):
    async def test_transports(self):
        with synthetic_profile() as p:
            source = JobService(p.store, None, None, None)
            gateway = JobGateway(source, p.store)
            server = Application()
            request = Mock(app=server.app)
            request.app.state.job_gateway = gateway
            request.app.state.job_service = source
            router = build_router(Mock(spec=JobWriteHandlers), missing_job=lambda key, msg: (404, msg))
            routes = {r.name: r.endpoint for r in router.routes if "GET" in r.methods}
            spy = Mock(wraps=source)
            chat = Mock()
            chat.inbox_candidates.return_value = []
            chat.filter_inbox.return_value = []
            inbox_router = messaging.build_router(
                lambda: None, get_config=dict, get_store=lambda: chat, get_archive_stores=Mock(),
                get_room_settings=dict, resolve_agent_token=Mock(), missing_message=Mock(),
                archive_imported=Mock(), operator_for=lambda r: True, broadcast_clear=Mock())
            inbox = next(r.endpoint for r in inbox_router.routes if r.name == "inbox")
            self.enterContext(patch.multiple(bridge, jobs=p.store, job_gateway=gateway))
            with patch.object(gateway, "_reader", spy):
                self.assertEqual(inbox(request).status_code, 200)
                self.assertEqual(server.message_dispatcher._list_active_jobs(), p.store.list_all(status="done"))
                header = json.loads(bridge.chat_read(job_id=p.active_id))[0]
                self.assertEqual(header["job_id"], p.active_id)
                for channel, status in [("", ""), ("team", "done"), ("team", "core.active"),
                                        ("absent", ""), ("", "invalid")]:
                    result = await routes["get_jobs"](request, channel, status)
                    self.assertEqual(result, p.store.list_all(channel or None, status or None))
                self.assertEqual(await routes["get_job"](p.active_id, request), p.store.get(p.active_id))
                self.assertEqual(await routes["get_job"](9999, request), (404, "Job not found"))
                messages = routes["get_job_messages"]
                self.assertEqual(await messages(p.todo["id"], request), [])
                self.assertEqual(await messages(9999, request), (404, "not found"))
                transport = Mock(send_frame=AsyncMock())
                empty = Mock()
                empty.list_all.return_value = []
                store = Mock()
                store.log_status.return_value = {}
                store.get_todos.return_value = {}
                store.get_todo_summaries.return_value = []
                await WebSocketTransport.initialize(
                    transport, None, store=store, settings_payload=dict, delivery_events=list,
                    registry=None, config={}, rules=empty, agent_hats={}, job_reads=gateway,
                    schedules=empty, room_settings={"channels": []}, broadcast_status=AsyncMock())
                frames = [json.loads(c.args[1]) for c in transport.send_frame.call_args_list]
                self.assertEqual([f for f in frames if f["type"] == "jobs"],
                                 [{"type": "jobs", "data": p.store.list_all()}])
                self.assertEqual(spy.list_jobs.call_count, 8)
                self.assertEqual(spy.get_job.call_count, 3)
                self.assertEqual(p.effects.events, [])

                key = p.pending["id"]
                self.assertEqual((await routes["get_job"](key, request))["status"], "open")
                p.accept(p.pending, "reviewer")
                receipt = p.pending["assignment"]["assignment_id"]
                self.assertTrue(p.deliver(receipt))
            before = list(p.effects.events)
            spy.reset_mock()
            self.assertEqual((await routes["get_job"](key, request))["status"], "done")
            self.assertEqual(await routes["get_jobs"](request), p.store.list_all())
            self.assertEqual(json.loads(bridge.chat_read(job_id=key))[0]["lifecycle"]["core_id"],
                             "core.active")
            self.assertFalse(p.deliver(receipt))
            self.assertEqual(p.effects.events, before)
            self.assertEqual(spy.mock_calls, [])


if __name__ == "__main__":
    with synthetic_profile() as p:
        gateway = JobGateway(JobService(p.store, None, None, None), p.store)
        for size in (10, 100):
            while len(p.store.list_all()) < size:
                p.store.create("sample", "job", "team", "leader")
            for name, fn in {
                "direct list": p.store.list_all,
                "gateway list": lambda: gateway.list_jobs("", ""),
                "direct get": lambda: p.store.get(p.active_id),
                "gateway get": lambda: gateway.get_job(p.active_id),
            }.items():
                print(size, name, round(median(repeat(fn, number=50, repeat=7))*20000, 2), "us")
