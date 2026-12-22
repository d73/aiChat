from contextlib import ExitStack
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import UUID

from fastapi import FastAPI
from fastapi.testclient import TestClient

from aichat.server import app
from aichat.common.attachment_storage import copy_image_attachment
from aichat.server import mcp_bridge
from aichat.jobs.job_service import JobService
from aichat.jobs.jobs import JobStore
from aichat.server.store import MessageStore


class MCPImageLimitTests(unittest.TestCase):
    def test_http_channel_and_job_uploads_use_the_same_limit(self):
        with TemporaryDirectory() as directory, ExitStack() as stack:
            root = Path(directory)
            uploads = root / "uploads"
            config = {"images": {"upload_dir": str(uploads), "max_size_mb": 2 / 1024**2}}
            store = MessageStore(str(root / "chat.jsonl"))
            jobs = JobStore(str(root / "jobs.json"))
            job = jobs.create("Fixture", "job", "general", "fixture")
            small = root / "small.png"
            large = root / "large.png"
            small.write_bytes(b"ab")
            large.write_bytes(b"abc")

            stack.enter_context(patch.multiple(mcp_bridge.presence, _last_seen={}))
            for name, value in {
                "store": store, "jobs": jobs, "job_service": JobService(jobs, None, None, None),
                "config": config, "registry": None,
                "router": None, "agents": None, "_update_cursor": lambda *args: None,
            }.items():
                stack.enter_context(patch.object(mcp_bridge, name, value))
            stack.enter_context(patch.object(app, "config", config))
            api = FastAPI()
            api.include_router(app.messaging_router)
            client = stack.enter_context(TestClient(api))

            self.assertEqual(client.post("/api/upload", files={"file": (large.name, b"abc")}).status_code, 413)
            for target in ({"channel": "general"}, {"job_id": job["id"]}):
                result = mcp_bridge.chat_send("fixture", "large", image_path=str(large), **target)
                self.assertIn("file too large", result)
            # Simulate a write to the source between preflight and the copy.
            original_open = Path.open

            class GrowingImage(BytesIO):
                def read(self, size):
                    return super().read(min(size, 2))

            def open_with_growth(path, mode="r", *args, **kwargs):
                if path == small and mode == "rb":
                    return GrowingImage(b"abc")
                return original_open(path, mode, *args, **kwargs)

            with patch.object(Path, "open", open_with_growth):
                for target in ({"channel": "general"}, {"job_id": job["id"]}):
                    result = mcp_bridge.chat_send("fixture", "growing", image_path=str(small), **target)
                    self.assertEqual(result, f"file too large (max {2 / 1024**2} MB)")

            self.assertEqual(store.get_recent(), [])
            self.assertEqual(jobs.get(job["id"])["messages"], [])
            self.assertEqual(list(uploads.iterdir()), [])

            self.assertEqual(client.post("/api/upload", files={"file": (small.name, b"ab")}).status_code, 200)
            for target in ({"channel": "general"}, {"job_id": job["id"]}):
                result = mcp_bridge.chat_send("fixture", "small", image_path=str(small), **target)
                self.assertTrue(result.startswith("Sent"), result)
            self.assertEqual(store.get_recent()[0]["attachments"][0]["name"], small.name)
            self.assertEqual(jobs.get(job["id"])["messages"][0]["attachments"][0]["name"], small.name)
            self.assertEqual([file.read_bytes() for file in uploads.iterdir()], [b"ab"] * 3)


    def test_exclusive_copy_preserves_existing_file_at_destination(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.PNG"
            source.write_bytes(b"incoming")
            uploads = root / "uploads"
            uploads.mkdir()
            fixed_id = UUID(int=1)
            existing = uploads / f"{fixed_id.hex}.PNG"
            existing.write_bytes(b"existing")

            with patch("aichat.common.attachment_storage.uuid4", return_value=fixed_id):
                with self.assertRaises(FileExistsError):
                    copy_image_attachment(str(source), {"images": {"upload_dir": str(uploads)}})

            self.assertEqual(list(uploads.iterdir()), [existing])
            self.assertEqual(existing.read_bytes(), b"existing")
            self.assertEqual(source.read_bytes(), b"incoming")
