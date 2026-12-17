"""Message delivery at the boundary between the MCP thread and the web loop."""
import asyncio
from pathlib import Path
import tempfile
import threading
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

    async def test_worker_failure_omits_exception_text(self):
        dispatcher = app.message_dispatcher
        loop = asyncio.get_running_loop()
        reported = asyncio.Event()

        async def fail(msg):
            raise ValueError(msg["text"])

        with (patch.object(dispatcher, "_get_loop", return_value=loop),
              patch.object(dispatcher, "dispatch", fail),
              patch.object(dispatcher, "_logger") as logger):
            logger.error.side_effect = logger.exception.side_effect = lambda *_: reported.set()
            await asyncio.to_thread(dispatcher.on_store_message, {"id": 69, "text": "private"})
            await asyncio.wait_for(reported.wait(), 2)
            logger.exception.assert_not_called()
            logger.error.assert_called_once()
            self.assertEqual(logger.error.call_args.args[1:], (69, "ValueError"))
            self.assertFalse(logger.error.call_args.kwargs)

    def test_loop_discards_accepted_worker_callback_at_stop(self):
        dispatcher = app.message_dispatcher
        loop = asyncio.new_event_loop()
        stopping = threading.Event()
        release = threading.Event()

        def stop():
            loop.stop()
            stopping.set()
            release.wait(3)

        with (patch.object(dispatcher, "_get_loop", return_value=loop),
              patch.object(dispatcher, "dispatch", new_callable=AsyncMock) as dispatch,
              patch.object(dispatcher, "_logger") as logger):
            loop.call_soon(stop)
            thread = threading.Thread(target=loop.run_forever)
            thread.start()
            try:
                self.assertTrue(stopping.wait(2))
                dispatcher.on_store_message({"id": 70, "text": "private"})
            finally:
                release.set()
                thread.join(3)
                loop.close()
            dispatch.assert_not_called()
            logger.warning.assert_called_once()
            self.assertEqual(logger.warning.call_args.args[1:], (70,))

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
