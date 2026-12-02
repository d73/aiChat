import unittest
from unittest.mock import Mock, call, patch

from dchatroom.wrappers import wrapper_pty

from dchatroom.wrappers.pty_activity import get_activity_checker


class ActivityTests(unittest.TestCase):
    def test_unknown_is_not_idle_and_valid_patterns_drive_state(self):
        client = Mock()
        client.screen.side_effect = [None, ['initial'], ['working'], ['permission'], None, ['done'], None]
        patterns = Mock()
        patterns.classify.side_effect = [(None, None), ('working', None), ('needs_input', None), ('idle', None)]
        check = get_activity_checker(client, pattern_store=patterns)
        self.assertIsNone(check())
        self.assertIsNone(check())
        self.assertTrue(check())
        self.assertFalse(check())
        self.assertTrue(check.needs_input())
        self.assertFalse(check.input_ready())
        self.assertIsNone(check())
        self.assertFalse(check.needs_input())
        self.assertFalse(check())
        self.assertTrue(check.input_ready())
        self.assertIsNone(check())
        self.assertFalse(check.input_ready())

    def test_unclassified_first_screen_stays_unknown_until_quiet(self):
        client = Mock()
        client.screen.return_value = ['unchanged']
        patterns = Mock()
        patterns.classify.return_value = (None, None)
        check = get_activity_checker(client, pattern_store=patterns)
        for _ in range(5):
            self.assertIsNone(check())
        self.assertFalse(check())
        self.assertFalse(check.input_ready())

    def test_unavailable_classifier_remains_unknown(self):
        client = Mock()
        client.screen.return_value = ['screen']
        patterns = Mock()
        patterns.classify.return_value = ('unavailable', None)
        self.assertIsNone(get_activity_checker(client, pattern_store=patterns)())

    def test_queue_trigger_alone_does_not_claim_activity(self):
        client = Mock()
        client.screen.return_value = None
        trigger = [True]
        check = get_activity_checker(client, trigger_flag=trigger, pattern_store=Mock())
        self.assertIsNone(check())
        self.assertFalse(trigger[0])

    def test_unclassified_activity_counts_added_and_removed_cells_and_quiets_at_five_polls(self):
        short = ['b' * 9]
        extended = [*short, 'x' * 10]
        client = Mock()
        client.screen.side_effect = [['a' * 9], short, extended, short, *([short] * 5)]
        patterns = Mock()
        patterns.classify.return_value = (None, None)
        check = get_activity_checker(client, pattern_store=patterns)

        self.assertEqual([check() for _ in range(9)], [None, None, True, True, True, True, True, True, False])
        self.assertFalse(check.input_ready())

    def test_classifier_failure_discards_the_previous_activity_snapshot(self):
        client = Mock()
        client.screen.side_effect = [['working'], ['error'], ['*' * 40], ['*' * 40]]
        patterns = Mock()
        patterns.classify.side_effect = [('working', None), RuntimeError('classification failed'),
                                         (None, None), (None, None)]
        check = get_activity_checker(client, pattern_store=patterns)

        self.assertEqual([check() for _ in range(4)], [True, None, None, None])
        self.assertFalse(check.needs_input())
        self.assertFalse(check.input_ready())

    def test_wrapper_uses_screen_client_and_does_not_infer_work_from_trigger_flag(self):
        injection, screen, control = Mock(), Mock(), Mock()
        trigger_flag = [True]
        rows = iter([None, ['initial'], ['working'], ['ready']])

        def poll_screen():
            self.assertFalse(trigger_flag[0])
            return next(rows)

        screen.screen.side_effect = poll_screen
        patterns = Mock()
        patterns.classify.side_effect = [(None, None), ('working', None), ('idle', None)]
        process = Mock()
        process.poll.return_value = 0
        set_checker = Mock()

        def observe_checker(inject):
            self.assertIs(inject, injection.inject)
            check = set_checker.call_args.args[0]
            self.assertIsNone(check())
            trigger_flag[0] = True
            self.assertIsNone(check())
            self.assertTrue(check())
            self.assertFalse(check())
            self.assertTrue(check.input_ready())

        fixture_env = {'TERMGRID_BRIDGE_PORT': '1234', 'TERMGRID_BRIDGE_TOKEN': 'fixture'}
        with (
            patch.dict('os.environ', fixture_env, clear=True),
            patch.object(wrapper_pty, 'BridgeClient', side_effect=[injection, screen, control]) as bridge,
            patch.object(wrapper_pty.threading, 'Thread'),
            patch.object(wrapper_pty.subprocess, 'Popen', return_value=process),
            patch('dchatroom.wrappers.pty_activity.PatternStore', return_value=patterns) as pattern_store,
        ):
            wrapper_pty.run_agent(
                'fixture-agent', [], '.', {}, None, 'fixture', True, observe_checker,
                set_activity_checker=set_checker, activity_agent='codex', trigger_flag=trigger_flag,
            )

        self.assertEqual(bridge.call_args_list[1], call(1234, 'fixture', connect=False))
        pattern_store.assert_called_once_with('codex')
        self.assertEqual(set_checker.call_count, 2)
        self.assertEqual(set_checker.call_args, call(None))
