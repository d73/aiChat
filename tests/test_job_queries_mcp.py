import asyncio
import json
import tempfile
import unittest
from unittest.mock import Mock, patch

from aichat.server import mcp_bridge as bridge
from aichat.server.registry import RuntimeRegistry


class JobQueryTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.registry = RuntimeRegistry(data_dir=root)
        self.registry.seed({"codex": {}})
        self.peer = self.registry.register("codex", requested_name="reader")
        self.ctx = Mock()
        self.ctx.request_context.request.headers = {"authorization": "Bearer " + self.peer["token"]}
        self.gateway = Mock()
        self.enterContext(patch.multiple(bridge, registry=self.registry, job_gateway=self.gateway,
                                         room_settings={}, reads=Mock()))
        self.touch = self.enterContext(patch.object(bridge.presence, "touch_presence"))

    def test_tools(self):
        schemas = {t.name: set(t.inputSchema["properties"]) for t in asyncio.run(bridge.mcp_http.list_tools())}
        self.assertEqual(schemas["job_discover"], {"channel", "status"})
        self.assertEqual(schemas["job_inspect"], {"job_id", "cursor"})

    def test_peer_and_cursor(self):
        items = [{"id": 4, "title": "Example", "channel": "dev", "status": "open"}]
        self.gateway.discover_jobs.return_value = items
        self.assertEqual(json.loads(bridge.job_discover("dev", "open", self.ctx)), items)
        args, kwargs = self.gateway.discover_jobs.call_args
        self.assertEqual(args, ("dev", "open"))
        viewer = kwargs["viewer"]
        self.assertTrue(viewer.is_peer)
        self.assertFalse(viewer.is_operator)
        self.assertEqual(viewer.agent["identity_id"], self.peer["identity_id"])
        self.assertNotIn("token", viewer.agent)
        detail = {"summary": items[0], "history": [], "next_cursor": None}
        self.gateway.inspect_job.return_value = detail
        self.assertEqual(json.loads(bridge.job_inspect(4, "page", self.ctx)), detail)
        args, kwargs = self.gateway.inspect_job.call_args
        self.assertEqual(args, (4,))
        self.assertEqual(kwargs["cursor"], "page")
        self.assertEqual(kwargs["viewer"].key, viewer.key)
        self.gateway.inspect_job.return_value = None
        self.assertEqual(bridge.job_inspect(5, ctx=self.ctx), "Error: Job unavailable.")
        self.gateway.inspect_job.side_effect = ValueError("private")
        self.assertIn("Refresh", bridge.job_inspect(4, "bad", self.ctx))
        self.touch.assert_not_called()
        self.assertFalse(bridge.reads.mock_calls)

    def test_disabled_missing_and_retired(self):
        bridge.room_settings["jobs_enabled"] = False
        self.assertEqual(bridge.job_discover(ctx=self.ctx), bridge._JOBS_DISABLED)
        bridge.room_settings.clear()
        self.assertIn("authenticated", bridge.job_inspect(1))
        self.registry.deregister(self.peer["name"], reclaimable=True)
        self.assertIn("authenticated", bridge.job_inspect(1, ctx=self.ctx))
        self.assertFalse(self.registry.active_peer_for_token(self.peer["token"]))
        self.assertFalse(self.gateway.mock_calls)

    def test_real_gateway_browser_and_peer(self):
        from pathlib import Path
        from test_jobs_disabled import client, configure

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        room = configure(root, {})
        job = room.jobs.create("Package", "private body", "general", "operator")
        path = root / "jobs.json"
        with client(room) as http, patch.object(bridge, "job_gateway", room.app.state.job_gateway):
            before = (path.stat().st_mtime_ns, path.read_bytes())
            browser = http.get(f"/api/jobs/{job['id']}/inspect").json()
            rows = json.loads(bridge.job_discover("general", ctx=self.ctx))
            self.assertEqual(rows, [browser["summary"]])
            for _ in range(2):
                raw = bridge.job_inspect(job["id"], ctx=self.ctx)
                self.assertNotIn("private body", raw)
                self.assertNotIn(job["uid"], raw)
                peer = json.loads(raw)
                for field in ("summary", "assignment", "wait", "history", "next_cursor"):
                    self.assertEqual(peer[field], browser[field])
                self.assertNotIn("Start Job", peer["actions"])
            self.assertEqual(before, (path.stat().st_mtime_ns, path.read_bytes()))
