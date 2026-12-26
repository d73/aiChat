"""Saved history must stay distinguishable from live chat and presence updates."""
import asyncio
import json
import sys
import tempfile
import unittest
from starlette.datastructures import Headers
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from aichat.server import app
from fastapi import WebSocketDisconnect
from aichat.server.store import MessageStore


class HistoryDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.messages = MessageStore(str(root / 'messages.jsonl'))
        empty = Mock()
        empty.list_all.return_value = []
        empty.list_jobs.return_value = []
        self.stack.enter_context(patch.object(app.app.state, 'job_gateway', empty, create=True))
        empty.channel_activity.return_value = {}
        agents = Mock()
        agents.get_status.return_value = {}
        router = Mock()
        router.is_paused.return_value = False
        self.settings = {'channels': ['general', 'work'], 'history_limit': 'all'}
        for name, value in {'store': self.messages, 'rules': empty, 'jobs': empty,
                            'schedules': empty, 'registry': None, 'config': {},
                            'agents': agents, 'router': router,
                            'room_settings': self.settings, 'session_token': 'test',
                            'ws_clients': set()}.items():
            self.stack.enter_context(patch.object(app, name, value))

    def read_connection(self, interrupt=False, events=()):
        frames = []
        incoming = iter(events)
        class Socket:
            query_params = {'token': 'test'}
            headers = Headers({"host": "127.0.0.1:8338"})
            client = SimpleNamespace(host='127.0.0.1')
            interrupted = False
            async def accept(self): pass
            async def receive_text(self):
                event = next(incoming, None)
                if event is None:
                    raise WebSocketDisconnect()
                return json.dumps(event)
            async def send_text(socket, raw):
                event = json.loads(raw)
                frames.append(event)
                if interrupt and event['type'] == 'history' and not socket.interrupted:
                    socket.interrupted = True
                    # A normal presence update and new message arrive mid-replay.
                    await app.broadcast_status()
                    live = self.messages.add('Ben', 'Live message', channel='work')
                    await app.broadcast(live)
        asyncio.run(app.websocket_endpoint(Socket()))
        self.assertFalse(app.ws_clients)
        return frames

    def test_invalid_saved_limit_still_completes_history(self):
        from aichat.server.room_settings import normalize_loaded

        self.settings['history_limit'] = 'oops'
        normalize_loaded(self.settings)
        frames = self.read_connection()
        self.assertIn('history_complete', [frame['type'] for frame in frames])

    def test_live_message_and_status_do_not_change_history_boundary(self):
        saved = [self.messages.add('Ben', f'Message {i}', channel='work' if i % 2 else 'general',
                                  timestamp=100 + i, _bulk=True) for i in range(205)]
        frames = self.read_connection(interrupt=True)
        batches = [f['messages'] for f in frames if f['type'] == 'history']
        self.assertEqual([len(b) for b in batches], [100, 100, 5])
        self.assertEqual([m for batch in batches for m in batch], saved)
        end = next(i for i, f in enumerate(frames) if f['type'] == 'history_complete')
        self.assertTrue(any(f['type'] == 'status' for f in frames[:end]))
        live = [f['data'] for f in frames if f['type'] == 'message']
        self.assertEqual([m['text'] for m in live], ['Live message'])
        self.assertEqual(sum(f['type'] == 'history_complete' for f in frames), 1)
        self.assertEqual(len(self.messages.get_recent(1000)), 206)

    def test_empty_history_still_completes(self):
        frames = self.read_connection()
        self.assertFalse(any(f['type'] == 'history' for f in frames))
        self.assertEqual(sum(f['type'] == 'history_complete' for f in frames), 1)

    def test_disconnect_during_initialization_clears_browser_client(self):
        class Socket:
            query_params = {'token': 'test'}
            headers = Headers({"host": "127.0.0.1:8338"})
            client = SimpleNamespace(host='127.0.0.1')

            async def accept(self):
                pass

            async def send_text(self, raw):
                raise WebSocketDisconnect()

        asyncio.run(app.websocket_endpoint(Socket()))
        self.assertEqual(asyncio.run(app.get_browser_clients()), {'count': 0})

    def test_channel_rename_sends_settings_with_the_transition(self):
        self.settings['archived_channels'] = ['work']
        original = self.messages.add('Ben', 'Keep this message', channel='work')
        reply = self.messages.add('Jo', 'Keep this reply', channel='work', reply_to=original['id'])
        self.stack.enter_context(patch.object(app, '_save_settings'))
        self.stack.enter_context(patch('aichat.server.mcp_bridge.reads.rename_channel'))

        frames = self.read_connection(events=[
            {'type': 'channel_rename', 'old_name': 'work', 'new_name': 'renamed'},
        ])
        self.assertEqual(sum(f['type'] == 'settings' for f in frames), 1)
        [rename] = [f for f in frames if f['type'] == 'channel_renamed']
        self.assertEqual((rename['old_name'], rename['new_name']), ('work', 'renamed'))
        self.assertEqual(rename['data']['channels'], ['general', 'renamed'])
        self.assertEqual(rename['data']['archived_channels'], ['renamed'])
        self.assertEqual(self.messages.get_recent(10, channel='renamed'), [
            dict(original, channel='renamed'), dict(reply, channel='renamed'),
        ])

    def test_expanded_channel_names_on_create_and_rename(self):
        valid = ['A', 'b' * 20, 'c' * 64, 'D' * 100, '.Config', '_release.v2', '123', '__proto__']
        invalid = [
            '', 'a' * 101, 'team/channel', 'team\\channel', '.', '..',
            'release.GIT', 'release.WiKi', 'bad name', 'K', 'line\n', 42,
        ]
        self.stack.enter_context(patch.object(app, '_save_settings'))
        self.stack.enter_context(patch('aichat.server.mcp_bridge.reads.rename_channel'))
        events = [{'type': 'channel_create', 'name': name} for name in valid + invalid]
        events += [{'type': 'channel_create', 'name': '.CONFIG'}]
        events += [
            {'type': 'channel_rename', 'old_name': 'work', 'new_name': name}
            for name in [*invalid, '.CONFIG', 'General']
        ]
        events += [{'type': 'channel_rename', 'old_name': 'Work', 'new_name': 'Next.Release_v2'}]
        self.messages.add('Ben', 'Keep this history', channel='work')

        frames = self.read_connection(events=events)

        [rename] = [frame for frame in frames if frame['type'] == 'channel_renamed']
        self.assertEqual(rename['new_name'], 'next.release_v2')
        self.assertEqual(
            self.settings['channels'], ['general', 'next.release_v2', *[name.lower() for name in valid]],
        )
        self.assertEqual(self.messages.get_recent(10, channel='next.release_v2')[0]['text'], 'Keep this history')
        self.assertEqual(self.messages.get_recent(10, channel='work'), [])

    def test_channel_create_archive_restore_and_delete_broadcast_settings(self):
        keep = self.messages.add('Ben', 'Keep general history', channel='general')
        self.messages.add('Ben', 'Remove only this channel', channel='work')
        save = self.stack.enter_context(patch.object(app, '_save_settings'))
        cursor = self.stack.enter_context(patch('aichat.server.mcp_bridge.reads.delete_channel'))
        archive = {'type': 'channel_archive', 'name': ' Work '}

        frames = self.read_connection(events=[
            {'type': 'channel_create', 'name': ' General '},
            {'type': 'channel_create', 'name': 'bad name'},
            {'type': 'channel_create', 'name': ' Release '},
            {'type': 'channel_rename', 'old_name': 'general', 'new_name': 'reserved'},
            {'type': 'channel_delete', 'name': 'general'},
            {'type': 'channel_archive', 'name': 'general'},
            archive,
            {**archive, 'archived': False},
            archive,
            {'type': 'channel_delete', 'name': ' WORK '},
            {'type': 'channel_delete', 'name': 'work'},
        ])

        updates = [f['data'] for f in frames if f['type'] == 'settings'][1:]
        self.assertEqual([(u['channels'], u.get('archived_channels', [])) for u in updates], [
            (['general', 'work', 'release'], []),
            (['general', 'work', 'release'], ['work']),
            (['general', 'work', 'release'], []),
            (['general', 'work', 'release'], ['work']),
            (['general', 'release'], []),
        ])
        self.assertEqual(save.call_count, 5)
        self.assertEqual(self.messages.get_recent(channel='general'), [keep])
        self.assertEqual(self.messages.get_recent(channel='work'), [])
        app.agents.mentions.delete_channel.assert_called_once_with('work')
        cursor.assert_called_once_with('work')

    def test_channel_delete_attempts_cursor_and_save_after_mention_write_failure(self):
        self.settings['archived_channels'] = ['work']
        steps = Mock()
        steps.mentions.side_effect = OSError('mention state write failed')
        self.messages.add('Ben', 'To delete', channel='work')
        self.stack.enter_context(patch.object(app.agents.mentions, 'delete_channel', steps.mentions))
        self.stack.enter_context(patch('aichat.server.mcp_bridge.reads.delete_channel', steps.cursor))
        self.stack.enter_context(patch.object(app, '_save_settings', steps.save))
        with self.assertLogs(app.log, level='ERROR'):
            frames = self.read_connection(events=[{'type': 'channel_delete', 'name': 'work'}])

        self.assertEqual([call[0] for call in steps.mock_calls], ['mentions', 'cursor', 'save'])
        updates = [f['data'] for f in frames if f['type'] == 'settings']
        self.assertEqual(updates[-1]['channels'], ['general'])
        self.assertEqual(updates[-1]['archived_channels'], [])
        self.assertEqual(self.messages.get_recent(channel='work'), [])

    def test_cancelled_initialization_clears_browser_client(self):
        async def run_connection():
            sending = asyncio.Event()

            class Socket:
                query_params = {'token': 'test'}
                headers = Headers({"host": "127.0.0.1:8338"})
                client = SimpleNamespace(host='127.0.0.1')

                async def accept(self):
                    pass

                async def send_text(self, raw):
                    sending.set()
                    await asyncio.Future()

            task = asyncio.create_task(app.websocket_endpoint(Socket()))
            await asyncio.wait_for(sending.wait(), 1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertEqual(await app.get_browser_clients(), {'count': 0})

        asyncio.run(run_connection())

    def test_history_setting_is_applied_per_channel_without_deleting_messages(self):
        self.settings['history_limit'] = '3'
        for i in range(12):
            self.messages.add('Ben', f'Message {i}', channel='work' if i % 2 else 'general',
                              timestamp=100 + i, _bulk=True)
        frames = self.read_connection()
        saved = [m for f in frames if f['type'] == 'history' for m in f['messages']]
        self.assertEqual([m['id'] for m in saved], list(range(6, 12)))
        self.assertEqual(len(self.messages.get_recent(1000)), 12)


if __name__ == '__main__':
    unittest.main()
