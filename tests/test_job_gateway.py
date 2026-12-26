"""Synthetic G1.1 transport parity and reversible read selection."""
import json
import unittest
from statistics import median
from timeit import repeat
from unittest.mock import AsyncMock, Mock, patch

from aichat.jobs import read_gateway as reads
from aichat.server.web_routes.jobs import build_router, JobWriteHandlers
from aichat.server.web_socket import WebSocketTransport
from jobs_fixture import synthetic_profile


class GatewayTests(unittest.IsolatedAsyncioTestCase):
    async def test_transports(self):
        with synthetic_profile() as p:
            source = reads.legacy(p.store)
            request = Mock()
            request.app.state.job_service = source
            router = build_router(Mock(spec=JobWriteHandlers), missing_job=lambda key, msg: (404, msg))
            routes = {r.name: r.endpoint for r in router.routes if "GET" in r.methods}
            spy = Mock(wraps=source)
            select = reads.gateway
            with patch.object(reads, "gateway", side_effect=lambda original: select(original, override=spy)):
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
                    registry=None, config={}, rules=empty, agent_hats={}, jobs=p.store,
                    schedules=empty, room_settings={"channels": []}, broadcast_status=AsyncMock())
                frames = [json.loads(c.args[1]) for c in transport.send_frame.call_args_list]
                self.assertEqual([f for f in frames if f["type"] == "jobs"],
                                 [{"type": "jobs", "data": p.store.list_all()}])
                self.assertEqual(spy.list_jobs.call_count, 6)
                self.assertEqual(spy.get_job.call_count, 2)
            self.assertEqual(p.effects.events, [])

    def test_revert_after_change(self):
        with synthetic_profile() as p:
            source = reads.legacy(p.store)
            alternate = Mock(wraps=source)
            selected = reads.gateway(source, override=alternate)
            self.assertEqual(selected.get_job(p.pending["id"])["status"], "open")
            p.accept(p.pending, "reviewer")
            receipt = p.pending["assignment"]["assignment_id"]
            self.assertTrue(p.deliver(receipt))
            before = list(p.effects.events)
            rollback = reads.gateway(source)
            self.assertIs(rollback, source)
            self.assertEqual(rollback.get_job(p.pending["id"])["status"], "done")
            self.assertEqual(rollback.list_jobs("", ""), p.store.list_all())
            self.assertFalse(p.deliver(receipt))
            self.assertEqual(p.effects.events, before)
            alternate.get_job.assert_called_once()


if __name__ == "__main__":
    with synthetic_profile() as p:
        for size in (10, 100):
            while len(p.store.list_all()) < size:
                p.store.create("sample", "job", "team", "leader")
            for name, fn in {
                "direct list": p.store.list_all,
                "gateway list": lambda: reads.gateway(reads.legacy(p.store)).list_jobs("", ""),
                "direct get": lambda: p.store.get(p.active_id),
                "gateway get": lambda: reads.gateway(reads.legacy(p.store)).get_job(p.active_id),
            }.items():
                print(size, name, round(median(repeat(fn, number=50, repeat=7))*20000, 2), "us")
