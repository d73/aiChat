import unittest
from unittest.mock import Mock, patch

from aichat.server import mcp_bridge as bridge
from aichat.server.presence import PresenceTracker
from aichat.server.presence_monitor import PresenceMonitor


class PresenceMonitorTests(unittest.TestCase):
    def test_trackers_isolate_renames_and_protect_reconnected_identities(self):
        first, second = PresenceTracker(), PresenceTracker()
        first.start_registration_presence("worker", activity_known=True)
        self.assertTrue(first.set_active("worker", True))
        self.assertFalse(first.set_active("worker", True))
        first.set_needs_input("worker", True)
        first.rename("worker", "new")
        self.assertFalse(second.is_online("new"))
        self.assertFalse(second.consume_rename("worker"))
        self.assertTrue(first.consume_rename("worker"))
        self.assertFalse(first.consume_rename("worker"))
        self.assertFalse(first.purge("new", still_registered=lambda name: name == "new"))
        self.assertTrue(first.is_active("new"))
        self.assertTrue(first.is_needs_input("new"))
        self.assertTrue(first.purge("new"))
        self.assertIsNone(first.presence_state("new"))
        self.assertFalse(first.is_active("new"))
        self.assertFalse(first.is_needs_input("new"))

    def test_debounce_rename_crash_and_reconnection(self):
        presence, registry, leave = Mock(), Mock(), Mock()
        monitor = PresenceMonitor(presence)
        presence.is_needs_input.return_value = False
        presence.consume_rename.side_effect = lambda name: name == "old"
        registry.get_all_names.return_value = ["worker"]
        registry.is_registered.return_value = False
        presence.poll_presence.return_value = ({"worker", "old", "crash"}, set())
        self.assertTrue(monitor.poll(1, registry, set(), leave)[1])
        presence.poll_presence.return_value = (set(), set())
        self.assertTrue(monitor.poll(2, registry, {"crash"}, leave)[1])
        self.assertFalse(monitor.poll(3, registry, set(), leave)[1])
        leave.assert_called_once_with("worker")
        self.assertEqual(monitor.confirmed_offline, {"worker", "crash"})
        presence.poll_presence.return_value = ({"worker"}, set())
        monitor.poll(4, registry, set(), leave)
        self.assertEqual(monitor.confirmed_offline, {"crash"})
        presence.poll_presence.return_value = (set(), set())
        monitor.poll(5, registry, set(), leave)
        self.assertEqual(leave.call_count, 2)

    def test_poll_expires_stale_activity_and_offline_agents(self):
        activity = dict(fresh=True, offline=True, idle=True)
        with patch.multiple(bridge.presence, _last_seen=dict(fresh=100, idle=100), _activity=activity,
                            _activity_ts=dict(fresh=100, offline=100, idle=-1000)):
            self.assertEqual(bridge.presence.poll_presence(100), ({"fresh", "idle"}, {"fresh"}))
            self.assertEqual(activity, dict(fresh=True, offline=False, idle=False))
