from types import SimpleNamespace
import unittest
from unittest.mock import patch

from aichat.server.app import Application


class SettingsUpdateTests(unittest.TestCase):
    def test_failed_save(self):
        self.check_rollback({})

    def test_failed_save_with_away(self):
        self.check_rollback({"away": {"on": True}})

    def check_rollback(self, extra):
        app = Application()
        app.router = SimpleNamespace(max_hops=4)
        shared = app.room_settings
        before = shared.copy()
        names = app._loaded_pill_order_names
        revision = app._away_state.revision
        with patch.object(app, "_save_settings", side_effect=OSError("disk full")), self.assertRaises(OSError):
            app._update_room_settings({"title": "new", "max_agent_hops": 9, "agent_pill_order": ["a" * 32],
                                       "ui_prefs": {"mention_alerts": "off"}, **extra})
        assert app.room_settings is shared and shared == before
        assert app._loaded_pill_order_names is names
        assert app._away_state.revision == revision
        assert app.router.max_hops == 4


    def test_overflowing_numbers_do_not_interrupt_other_edits(self):
        app = Application()
        values = {key: float("inf") for key in ("max_agent_hops", "inactive_hours", "rules_refresh_interval")}
        before = app.room_settings.copy()
        with patch.object(app, "_save_settings") as save:
            app._update_room_settings({**values, "title": "  Saved  "})
        save.assert_called_once()
        assert app.room_settings == {**before, "title": "Saved"}
