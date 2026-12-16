"""Validate the stored filter before broadcasting any saved selection."""
import unittest

from aichat.server import app


class JobFilterPrefTests(unittest.TestCase):
    def test_selection_is_bounded_and_canonical(self):
        for value in ([], ["attention", "open", "open"], ["open", "done", "archived", "attention"]):
            with self.subTest(value=value):
                expected = [key for key in ("open", "done", "archived", "attention") if key in value]
                self.assertEqual(app._clean_ui_prefs({"job_filters": value}), {"job_filters": expected})

    def test_reject_invalid_or_mixed_values(self):
        for value in (True, "done", None, {}, [False], [[]], ["open", "alien"], ["open"] * 5):
            with self.subTest(value=value):
                self.assertEqual(app._clean_ui_prefs({"job_filters": value}), {})
