import asyncio
import json
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from aichat.server import app
from aichat.server import mcp_bridge
from aichat.wrappers import pty_activity, wrapper
from aichat.server.agents import AgentTrigger
from aichat.server.registry import RuntimeRegistry


class ActivityStatusTests(unittest.TestCase):
    def setUp(self):
        mcp_bridge._activity.clear()
        mcp_bridge._activity_known.clear()
        mcp_bridge._presence.clear()
        mcp_bridge._needs_input_ts.clear()
        self.addCleanup(mcp_bridge._activity.clear)
        self.addCleanup(mcp_bridge._activity_known.clear)
        self.addCleanup(mcp_bridge._presence.clear)
        self.addCleanup(mcp_bridge._needs_input_ts.clear)

    def test_claude_usage_limit_reaches_the_attention_status(self):
        client = Mock()
        working_screen = [
            'The phrase "Usage limit reached" may appear here.',
            '✢ Pondering… (esc to interrupt)',
        ]
        client.screen.side_effect = [
            working_screen,
            ['│ Usage limit reached · resets 5pm (America/Los_Angeles) │', '❯'],
            working_screen,
        ]
        checker = pty_activity.get_activity_checker(client, agent_name="claude")
        agent = {'identity_id': 'claude-fixture', 'label': 'Claude', 'color': '#888'}
        registry = SimpleNamespace(get_all=lambda: {'claude': agent})
        trigger = AgentTrigger(registry)
        alerts = []

        async def body():
            return {'active': checker(), 'activity_known': True, 'needs_input': checker.needs_input()}

        async def broadcast_status():
            status = trigger.get_status()['claude']
            alerts.append((status['available'], status['busy'], status['needs_input']))

        request = SimpleNamespace(headers={}, json=body)
        with (
            patch.object(app, 'registry', None),
            patch.object(app, '_resolve_authenticated_agent', return_value=None),
            patch.object(app, '_extract_agent_token', return_value=None),
            patch.object(app, 'broadcast_status', new=broadcast_status),
        ):
            for _ in range(3):
                asyncio.run(app.heartbeat('claude', request))

        self.assertEqual(alerts, [(True, True, False), (True, False, True), (True, True, False)])

    def test_unknown_heartbeat_is_not_coerced_to_idle(self):
        async def body():
            return {'active': None, 'activity_known': False, 'needs_input': False}
        request = SimpleNamespace(headers={}, json=body)
        with patch.object(app, 'registry', None), patch.object(app, '_resolve_authenticated_agent', return_value=None), \
                patch.object(app, '_extract_agent_token', return_value=None), \
                patch.object(app, 'broadcast_status', new=AsyncMock()):
            response = asyncio.run(app.heartbeat('example', request))
        self.assertEqual(response['ok'], True)
        self.assertFalse(mcp_bridge.is_activity_known('example'))
        with tempfile.TemporaryDirectory() as data_dir:
            registry = RuntimeRegistry(data_dir)
            registry.seed({'example': {'label': 'Example', 'color': '#888'}})
            registry.register('example')
            status = AgentTrigger(registry, data_dir=data_dir).get_status()['example']
        self.assertTrue(status['available'])
        self.assertFalse(status['activity_known'])
        self.assertIsNone(status['busy'])
        self.assertNotIn('example', mcp_bridge._activity)

    def test_pty_registration_is_unknown_before_any_heartbeat(self):
        async def body():
            return {'base': 'example', 'activity_known': False}
        registry = SimpleNamespace(register=lambda base, label: {'name': 'example', 'state': 'active'})
        with patch.object(app, 'registry', registry), patch.object(app, '_event_loop', None):
            response = asyncio.run(app.register_agent(SimpleNamespace(json=body)))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(mcp_bridge.is_online('example'))
        self.assertFalse(mcp_bridge.is_activity_known('example'))

    def test_pty_wrapper_requests_unknown_on_registration_and_legacy_does_not(self):
        response = SimpleNamespace(read=lambda: b'{}')
        # A real context manager mock retains the Request for inspection.
        with patch('urllib.request.urlopen') as open_url:
            open_url.return_value.__enter__.return_value = response
            with patch.dict('os.environ', {'TERMGRID_BRIDGE_PORT': '1234'}, clear=True):
                wrapper._register_instance(8200, 'codex')
            self.assertIs(json.loads(open_url.call_args.args[0].data)['activity_known'], False)
            with patch.dict('os.environ', {}, clear=True):
                wrapper._register_instance(8200, 'codex')
            self.assertNotIn('activity_known', json.loads(open_url.call_args.args[0].data))

    def test_legacy_defaults_to_known_and_unknown_survives_rename(self):
        self.assertTrue(mcp_bridge.is_activity_known('old'))
        mcp_bridge.set_activity_known('old', False)
        with patch.object(mcp_bridge, '_save_cursors'):
            mcp_bridge.migrate_identity('old', 'new')
        self.assertFalse(mcp_bridge.is_activity_known('new'))
        with patch.object(mcp_bridge, '_save_cursors'):
            mcp_bridge.purge_identity('new')
        self.assertTrue(mcp_bridge.is_activity_known('new'))


class PresenceBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.maps = {name: {} for name in (
            '_presence', '_activity', '_activity_known', '_activity_ts', '_needs_input_ts',
        )}
        self.enterContext(patch.multiple(mcp_bridge, **self.maps))

    def test_status_flags_keep_exact_names_and_their_timeout_boundaries(self):
        now = 100
        with patch.object(mcp_bridge, 'time', SimpleNamespace(monotonic=lambda: now)):
            mcp_bridge._touch_presence('worker')
            mcp_bridge._touch_presence('Worker')
            mcp_bridge.set_active('worker', True)
            mcp_bridge.set_needs_input('worker', True)
            self.assertEqual(mcp_bridge.chat_who(), 'Online: worker, Worker')
            self.assertIsNone(mcp_bridge.presence_state('WORKER'))
            self.assertFalse(mcp_bridge.is_online('WORKER'))

            now = 100 + mcp_bridge.ACTIVITY_TIMEOUT
            self.assertTrue(mcp_bridge.is_active('worker'))
            now += 0.5
            self.assertFalse(mcp_bridge.is_active('worker'))
            self.assertIs(self.maps['_activity']['worker'], False)
            self.assertEqual(self.maps['_activity_ts']['worker'], 100)

            now = 100 + mcp_bridge.PRESENCE_TIMEOUT
            self.assertIs(mcp_bridge.presence_state('worker'), False)
            self.assertFalse(mcp_bridge.is_online('worker'))
            self.assertEqual(mcp_bridge.chat_who(), 'Nobody online.')
            now = 100 + mcp_bridge.NEEDS_INPUT_TIMEOUT
            self.assertTrue(mcp_bridge.is_needs_input('worker'))
            now += 0.5
            self.assertFalse(mcp_bridge.is_needs_input('worker'))
            self.assertIn('worker', self.maps['_needs_input_ts'])

    def test_rename_and_guarded_purge_use_the_live_maps_under_the_existing_lock(self):
        for state in self.maps.values():
            state['old'] = False
            state['new'] = True
            state['Old'] = True

        def is_registered(name):
            self.assertTrue(mcp_bridge._presence_lock.locked())
            return name == 'new'

        with patch.multiple(
            mcp_bridge, registry=SimpleNamespace(is_registered=is_registered), _cursors={}, _roles={},
            _last_read_channel={}, _last_read_job_id={}, _renamed_from=set(),
        ), patch.object(mcp_bridge, '_save_cursors'):
            mcp_bridge.migrate_identity('old', 'new')
            self.assertEqual(mcp_bridge._renamed_from, {'old'})
            self.assertFalse(mcp_bridge.purge_identity('new', require_unregistered=True))
            for state in self.maps.values():
                self.assertEqual(state, {'new': False, 'Old': True})
            self.assertTrue(mcp_bridge.purge_identity('new'))
            for state in self.maps.values():
                self.assertEqual(state, {'Old': True})
