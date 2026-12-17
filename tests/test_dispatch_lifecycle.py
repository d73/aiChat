"""Message delivery at the boundary between the MCP thread and the web loop."""
import asyncio
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from aichat.server import app
from aichat.server.store import MessageStore


class DispatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_web_and_worker_each_dispatch_once_on_web_loop(self):
        loop = asyncio.get_running_loop()
        dispatcher = app.message_dispatcher
        received = []
        done = asyncio.Event()

        async def deliver(msg):
            received.append((msg["id"], asyncio.get_running_loop()))
            if len(received) == 2:
                done.set()

        with patch.object(dispatcher, "_get_loop", return_value=loop), patch.object(dispatcher, "dispatch", deliver):
            dispatcher.on_store_message({"id": 1})
            await asyncio.to_thread(dispatcher.on_store_message, {"id": 2})
            await asyncio.wait_for(done.wait(), 2)
        self.assertEqual(received, [(1, loop), (2, loop)])

    async def test_shutdown_rejects_delivery_without_creating_a_coroutine(self):
        loop = asyncio.new_event_loop()
        loop.close()
        dispatcher = app.message_dispatcher
        with (patch.object(dispatcher, "_get_loop", return_value=loop),
              patch.object(dispatcher, "dispatch", new_callable=AsyncMock) as dispatch,
              patch.object(dispatcher, "_logger") as logger):
            await asyncio.to_thread(dispatcher.on_store_message, {"id": 67, "text": "private"})
            dispatch.assert_not_called()
            logger.warning.assert_called_once()
            self.assertNotIn("private", str(logger.warning.call_args))

    async def test_loop_closes_during_worker_submission(self):
        dispatcher = app.message_dispatcher
        loop = Mock(is_running=Mock(return_value=True), is_closed=Mock(return_value=True))
        loop.call_soon_threadsafe.side_effect = RuntimeError("Event loop is closed")
        with (patch.object(dispatcher, "_get_loop", return_value=loop),
              patch.object(dispatcher, "dispatch", new_callable=AsyncMock) as dispatch,
              patch.object(dispatcher, "_logger") as logger):
            await asyncio.to_thread(dispatcher.on_store_message, {"id": 68})
            loop.call_soon_threadsafe.assert_called_once()
            dispatch.assert_not_called()
            logger.warning.assert_called_once()

    def test_failed_callback_logs_no_payload_and_does_not_block_next_callback(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        store = MessageStore(root / "messages.jsonl")
        store.on_message(Mock(side_effect=ValueError("private exception")))
        next_callback = Mock()
        store.on_message(next_callback)
        with self.assertLogs("aichat.server.store", level="ERROR") as logs:
            saved = store.add("fixture", "private message")
        next_callback.assert_called_once_with(saved)
        self.assertIn(str(saved["id"]), logs.output[0])
        self.assertIn("ValueError", logs.output[0])
        self.assertNotIn("private", str(logs.output))
