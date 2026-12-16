"""The synced channel_attention UI pref accepts only its three modes."""
import unittest

from aichat.server import app


class ChannelAttentionPrefTests(unittest.TestCase):
    def test_shortcuts_and_highlight_color(self):
        for key in ('Ctrl+Enter', 'Shift+Alt+Enter', 'Ctrl+Shift+Alt+Enter'):
            prefs = {'attention_color': '#aAbBcC', 'composer_shortcuts': key + '|Enter'}
            self.assertEqual(app._clean_ui_prefs(prefs), prefs)
        for value in (None, [], 'Enter|Enter', 'Meta+Enter|Enter', 'Enter', 'Ctrl+Ctrl+Enter|Enter'):
            self.assertEqual(app._clean_ui_prefs({'composer_shortcuts': value}), {})
        for value in (None, [], 'red', '#abc', '#11223344'):
            self.assertEqual(app._clean_ui_prefs({'attention_color': value}), {})

    def test_accepts_known_modes(self):
        for mode in ('off', 'highlight', 'flash'):
            self.assertEqual(app._clean_ui_prefs({'channel_attention': mode}), {'channel_attention': mode})

    def test_rejects_unknown_values(self):
        for value in ('glow', '', None, 1, ['flash']):
            self.assertEqual(app._clean_ui_prefs({'channel_attention': value}), {})


if __name__ == '__main__':
    unittest.main()
