"""Phase-two attachment continuity fixture using only a disposable install."""

import json
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from dchatroom.common.rotation import DAY, RotationLimits, archived_attachment_messages
from dchatroom.common.upload_layout import UploadLayoutError
from dchatroom.jobs.jobs import JobStore
from dchatroom.mail.attachments import PNG_SIGNATURE, read_verified_pngs, verify_card_pngs
from dchatroom.server import app, mcp_bridge
from dchatroom.server.store import MessageStore
from tools.migrate_upload_layout import migrate


class UploadContinuityTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.old = self.root / "uploads"
        self.old.mkdir()
        self.data = self.root / "data"
        self.data.mkdir()
        self.current = self.data / "uploads"
        self.messages = MessageStore(str(self.data / "dchatroom_log.jsonl"))
        self.messages.upload_dir = self.old
        self.jobs = JobStore(str(self.data / "jobs.json"), message_store=self.messages)
        self.config = {"server": {"port": 8300, "data_dir": str(self.data)}}
        self.instances = [{"data_dir": str(self.data), "upload_dir": None}]
        api = FastAPI()
        api.include_router(app.messaging_router)
        stack.enter_context(patch("dchatroom.common.upload_layout.INSTALL_ROOT", self.root))
        for module, attrs in (
            (app, {"app": api, "config": self.config, "store": self.messages, "registry": None}),
            (mcp_bridge, {"config": self.config, "store": self.messages, "jobs": self.jobs, "registry": None}),
        ):
            for name, value in attrs.items():
                stack.enter_context(patch.object(module, name, value))
        app._install_security_middleware("attachment-fixture", self.config)
        self.client = stack.enter_context(TestClient(api, base_url="http://127.0.0.1:8300",
                                                     client=("127.0.0.1", 50300)))
        self.headers = {"X-Session-Token": "attachment-fixture"}

    def add_upload(self, name, payload):
        response = self.client.post("/api/upload",
                                    files={"file": (name, payload, "image/png")},
                                    headers=self.headers)
        self.assertEqual(response.status_code, 200)
        return response.json()

    def read_http(self, attachment, payload):
        response = self.client.get(attachment["url"], headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, payload)

    def check_refs(self, live, archived, payload_a, payload_b, location):
        self.read_http(live, payload_a)
        self.read_http(archived, payload_b)

        records = json.loads(mcp_bridge.chat_read(channel="general"))
        resolved = next(item["attachments"][0] for item in records if item.get("attachments"))
        self.assertEqual(resolved["url"], live["url"])
        resolved_path = Path(resolved["file_path"])
        self.assertEqual(resolved_path, location / live["url"].rsplit("/", 1)[-1])
        self.assertEqual(resolved_path.read_bytes(), payload_a)

        archive_messages = archived_attachment_messages(self.data / "archive", "jobs")
        self.assertTrue(any(archived["url"] == reference["url"]
                            for message in archive_messages for reference in message.get("attachments", [])))
        verified = verify_card_pngs({"id": 1, "attachments": [resolved]}, location)
        send = Mock()
        send(attachments=read_verified_pngs(verified, location))
        self.assertEqual(send.call_args.kwargs["attachments"][0].content, payload_a)

    def test_shared_http_mcp_archive_and_mail_follow_selected_root(self):
        payload_a, payload_b, payload_c = (PNG_SIGNATURE + content for content in (b"live", b"archived", b"later"))
        live, archived = self.add_upload("live.png", payload_a), self.add_upload("archived.png", payload_b)
        self.messages.add("tester", "attachment A", attachments=[live])
        now = 1_800_000_000
        with patch("dchatroom.jobs.jobs.time.time", return_value=now - 8 * DAY):
            job = self.jobs.create("Fixture", "task", "general", "tester", status="archived")
            self.jobs.add_message(job["id"], "tester", "attachment B", attachments=[archived])
        self.assertIsNotNone(self.jobs.rotate(RotationLimits(), now))

        self.check_refs(live, archived, payload_a, payload_b, self.old)
        migrate(self.root, self.instances, apply=True, writers_stopped=True)
        self.check_refs(live, archived, payload_a, payload_b, self.current)
        later = self.add_upload("later.png", payload_c)
        self.read_http(later, payload_c)
        migrate(self.root, self.instances, rollback=True, writers_stopped=True)
        self.check_refs(live, archived, payload_a, payload_b, self.old)
        self.read_http(later, payload_c)

    def test_unavailable_authoritative_root_and_other_instance_refuse_http_and_mcp(self):
        upload = self.add_upload("attachment.png", PNG_SIGNATURE + b"fixture")
        migrate(self.root, self.instances, apply=True, writers_stopped=True)
        second = self.root / "other-data"
        second.mkdir()
        with patch.dict(self.config["server"], {"data_dir": str(second)}):
            with self.assertRaisesRegex(UploadLayoutError, "different instance"):
                self.client.get(upload["url"], headers=self.headers)
            with self.assertRaisesRegex(UploadLayoutError, "different instance"):
                mcp_bridge._resolve_attachments([upload])
        self.current.rename(self.root / "unavailable-destination")
        with self.assertRaisesRegex(UploadLayoutError, "is missing"):
            self.client.get(upload["url"], headers=self.headers)
        with self.assertRaisesRegex(UploadLayoutError, "is missing"):
            mcp_bridge._resolve_attachments([upload])
