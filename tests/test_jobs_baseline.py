"""Jobs G0.3 contracts. Run as a module for local median milliseconds."""
import json
import tempfile
import unittest
from pathlib import Path
from statistics import median
from time import perf_counter
from unittest.mock import Mock, patch

from aichat.jobs.jobs import JobStore
from aichat.jobs.read_gateway import JobReadGateway
from aichat.jobs.job_service import JobService
from aichat.server import mcp_bridge as bridge
from aichat.server.registry import RuntimeRegistry
from aichat.server.store import MessageStore


class JobBaseline(unittest.TestCase):
    def test_followup_and_wakes(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        registry = RuntimeRegistry(data_dir=root)
        registry.seed({"codex": {}})
        writer = registry.register("codex", requested_name="writer")
        for name in ("a2", "a3"):
            registry.register("codex", requested_name=name)
        jobs = JobStore(root / "jobs.json")
        jobs.create("Other", "job", "general", "user")
        key = jobs.create("Active", "job", "general", "user", status="done")["id"]
        router, wake = Mock(), Mock(mentions=None)
        router.get_targets.return_value = ["a2", "a2", "a3", "unknown", "writer"]
        wake.is_available.side_effect = lambda name: name == "a2"
        service = JobService(jobs, router, registry, wake)
        ctx = Mock()
        ctx.request_context.request.headers = {"authorization": f"Bearer {writer['token']}"}
        self.enterContext(patch.multiple(bridge, jobs=jobs, job_service=service, job_gateway=JobReadGateway(service),
                                         registry=registry, store=MessageStore(root / "chat.jsonl")))
        self.enterContext(patch.multiple(bridge.reads, _last_job={}, _last_channel={}))
        self.enterContext(patch.object(bridge.presence, "_last_seen", {}))
        header, = json.loads(bridge.chat_read(sender="writer", job_id=key, ctx=ctx))
        self.assertEqual((header["job_id"], header["lifecycle"]["core_id"]), (key, "core.active"))
        with patch.object(bridge.job_gateway, "get_job") as select:
            rejected = bridge.chat_read(sender="codex", job_id=1)
            self.assertTrue(rejected.startswith("Error:"))
            select.assert_not_called()
        self.assertNotIn("codex", bridge.reads._last_job)
        failed = bridge.chat_read(sender="writer", job_id=9999, ctx=ctx)
        self.assertTrue(failed.startswith("Error:"), failed)
        self.assertEqual(bridge.reads._last_job["writer"], key)
        body = "@a2 @a2 @a3 @unknown @writer"
        reply = bridge.chat_send("writer", body, ctx=ctx)
        self.assertTrue(reply.startswith("Sent"), reply)
        self.assertEqual([m["text"] for m in jobs.get_messages(key)], [body])
        self.assertEqual([c.args[0] for c in wake.is_available.call_args_list], ["a2", "a3", "unknown"])
        wake.trigger_sync.assert_called_once_with("a2", message="writer: " + body,
                                                  channel="general", job_id=key)


def measure(size):
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "jobs.json"
        store = JobStore(path)
        for i in range(size):
            key = store.create(str(i), "job", "general", "user", status="done")["id"]
        seed = path.read_bytes()
        samples = {name: [] for name in ("startup", "list", "mutation", "delivery")}
        for _ in range(7):
            path.write_bytes(seed)
            start = perf_counter()
            store = JobStore(path)
            loaded = perf_counter()
            rows = store.list_all()
            listed = perf_counter()
            message = store.add_message(key, "user", "@a2 check")
            saved = perf_counter()
            router, wake = Mock(), Mock(mentions=None)
            router.get_targets.return_value = ["a2"]
            service = JobService(store, router, None, wake)
            begin = perf_counter()
            service._deliver_mentions(key, "user", "@a2 check", None, message, False)
            end = perf_counter()
            wake.trigger_sync.assert_called_once()
            assert len(rows) == size
            for series, elapsed in zip(samples.values(), (loaded-start, listed-loaded, saved-listed, end-begin)):
                series.append(elapsed * 1000)
        print(size, {k: round(median(v), 3) for k, v in samples.items()})


if __name__ == "__main__":
    for count in (10, 100):
        measure(count)
