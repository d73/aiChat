"""Synthetic remaining writer checks. No server or external delivery."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from aichat.jobs.gateway import JobGateway
from aichat.jobs.job_service import JobService
from aichat.jobs.jobs import JobStore, prepare_jobs_path
from aichat.common.rotation import maintain, RotationLimits
from aichat.server.web_routes.jobs import JobWriteHandlers


class RemainingCommands(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "jobs.json"
        self.store = JobStore(self.path)
        self.gateway = JobGateway(JobService(self.store, None, None, None), self.store)
        self.key = self.store.create("First", "job", "general", "user")["id"]
        self.events = []
        self.store.on_change(lambda action, data: self.events.append(action))

    def test_bootstrap_only_moves_legacy_when_destination_absent(self):
        root = self.path.parent / "bootstrap"
        root.mkdir()
        legacy = root / "activities.json"
        legacy.write_bytes(b"[]")
        target = prepare_jobs_path(root)
        self.assertFalse(legacy.exists())
        legacy.write_bytes(b"[{}]")
        self.assertEqual(prepare_jobs_path(root), target)
        self.assertEqual((target.read_bytes(), legacy.read_bytes()), (b"[]", b"[{}]"))

    def test_rotation_delegates_once_and_skips_absent_jobs(self):
        chat = Mock()
        limits = RotationLimits(job_zip_retention_days=1)
        with patch.object(self.store, "rotate") as rotate, patch.object(self.store, "expire_archives") as expire:
            maintain(self.path.parent, chat, self.gateway, limits)
            maintain(self.path.parent, chat, None, limits)
            rotate.assert_called_once()
            expire.assert_called_once_with(rotate.call_args.args[1])
            self.assertEqual(chat.rotate.call_count, 2)

    async def test_metadata_and_delete(self):
        other = self.store.create("Second", "job", "general", "user")["id"]
        self.events.clear()
        with patch.object(self.store, "_save", wraps=self.store._save) as save:
            self.gateway.update_title(self.key, "Changed")
            self.assertEqual(save.call_count, 1)
            self.assertEqual(len(self.events), 1)
            self.gateway.reorder("open", [other, self.key])
            self.assertEqual(JobStore(self.path).get(self.key)["title"], "Changed")
            handlers = Mock(operator_for=Mock(return_value=None))
            request = Mock(query_params={"permanent": "true"})
            request.app.state.job_gateway = self.gateway
            before = self.path.read_bytes(), save.call_count, len(self.events)
            denied = await JobWriteHandlers.delete_job(handlers, self.key, request)
            self.assertEqual(denied.status_code, 403)
            self.assertEqual(before, (self.path.read_bytes(), save.call_count, len(self.events)))
            handlers.operator_for.return_value = "operator"
            request.query_params.clear()
            with patch.object(self.gateway, "update_status", wraps=self.gateway.update_status) as update:
                await JobWriteHandlers.delete_job(handlers, self.key, request)
                update.assert_called_once_with(self.key, "archived", cancel=True)
            request.query_params["permanent"] = "true"
            await JobWriteHandlers.delete_job(handlers, self.key, request)
            self.assertIsNone(JobStore(self.path).get(self.key))
