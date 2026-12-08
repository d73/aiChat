"""The room preference stores only Off or Highlight."""

import unittest

from dchatroom.server.app import _clean_ui_prefs


class MentionAlertsPrefTests(unittest.TestCase):
    def test_accepts_explicit_off_and_highlight(self):
        for mode in ("off", "highlight"):
            prefs = {"channel_attention": "flash", "mention_alerts": mode}
            with self.subTest(mode=mode):
                self.assertEqual(_clean_ui_prefs(prefs), prefs)

    def test_ignores_unknown_or_browser_only_modes(self):
        for value in ("browser", "sound", "flash", "", None, False, ["highlight"]):
            with self.subTest(value=value):
                self.assertEqual(_clean_ui_prefs({"mention_alerts": value}), {})
