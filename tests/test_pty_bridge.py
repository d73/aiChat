from contextlib import nullcontext, redirect_stdout
from io import StringIO
from pathlib import Path
import signal
import socket
import struct
import os
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import patch, Mock

from aichat.common.pty_bridge import (
    MAX_FRAME, BridgeClient, PromptDeliveryUnconfirmed, prompt_delivery_diagnostic, receive_frame, send_frame,
)
from aichat.wrappers import wrapper, wrapper_pty


class FramingTests(unittest.TestCase):
    def test_interrupt_exit_and_restart_delay_do_not_relaunch(self):
        original = signal.getsignal(signal.SIGINT)
        for code in (130, 0xC000013A, -1073741510, 1):
            with (
                self.subTest(code=code),
                patch.dict(os.environ, {"TERMGRID_BRIDGE_PORT": "1234", "TERMGRID_BRIDGE_TOKEN": ""}),
                patch.object(wrapper_pty, "BridgeClient") as bridge,
                patch.object(wrapper_pty.threading, "Thread"),
                patch.object(wrapper_pty.subprocess, "Popen") as launch,
                patch.object(threading.Event, "wait", side_effect=lambda _: signal.raise_signal(signal.SIGINT)) as wait,
                redirect_stdout(StringIO()) as output,
                self.assertRaises(SystemExit) as stopped,
            ):
                process = launch.return_value
                process.poll.return_value = process.returncode = code
                pid = [None]
                wrapper_pty.run_agent("fake", [], ".", {}, None, "fake", False, Mock(), pid_holder=pid)
            self.assertEqual(stopped.exception.code, 130)
            self.assertEqual(wait.call_count, int(code == 1))
            self.assertEqual("Restarting" in output.getvalue(), code == 1)
            self.assertIsNone(pid[0])
            self.assertEqual(bridge.return_value.close.call_count, 3)
            launch.assert_called_once()
            self.assertIs(signal.getsignal(signal.SIGINT), original)

    def test_provider_timeout_escalates_without_blocking_cleanup(self):
        process = Mock()
        process.wait.side_effect = [subprocess.TimeoutExpired('provider', 1), subprocess.TimeoutExpired('provider', .5)]
        wrapper_pty.stop_provider(process)
        process.terminate.assert_called_once()
        process.kill.assert_called_once()
        self.assertEqual(process.wait.call_count, 2)

    def test_shutdown_stops_child_and_returns_from_wrapper_loop(self):
        listener = socket.socket()
        listener.bind(('127.0.0.1', 0))
        listener.listen()
        self.addCleanup(listener.close)
        ready, stop = threading.Event(), threading.Event()
        connections = []

        def server():
            try:
                for _ in range(2):
                    conn, _ = listener.accept()
                    connections.append(conn)
                    self.assertEqual(receive_frame(conn)['token'], 'secret')
                    send_frame(conn, {'type': 'ready'})
                self.assertEqual(receive_frame(connections[1]), {'type': 'wait_shutdown'})
                ready.set()
                stop.wait(10)
                send_frame(connections[1], {'type': 'shutdown'})
            finally:
                for conn in connections:
                    conn.close()

        server_thread = threading.Thread(target=server, daemon=True)
        server_thread.start()
        result = []
        child_pid = [None]
        env = os.environ | {'TERMGRID_BRIDGE_TOKEN': 'secret', 'TERMGRID_BRIDGE_PORT': str(listener.getsockname()[1])}
        popen = subprocess.Popen

        def launch_hidden(*args, **kwargs):
            return popen(*args, **kwargs, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))

        def run():
            try:
                with patch.dict('os.environ', env), patch.object(wrapper_pty.subprocess, 'Popen', launch_hidden):
                    wrapper_pty.run_agent(sys.executable, ['-c', 'import time; time.sleep(60)'], '.', env,
                                          None, 'test', False, lambda callback: None, pid_holder=child_pid)
                result.append('returned')
            except Exception as exc:
                result.append(exc)

        runner = threading.Thread(target=run, daemon=True)
        runner.start()
        try:
            self.assertTrue(ready.wait(5))
            deadline = time.monotonic() + 5
            while child_pid[0] is None and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertIsNotNone(child_pid[0])
            stop.set()
            runner.join(5)
            self.assertFalse(runner.is_alive())
            self.assertEqual(result, ['returned'])
            self.assertIsNone(child_pid[0])
        finally:
            stop.set()
            runner.join(5)
            server_thread.join(5)

    def test_round_trip_and_length_limit(self):
        left, right = socket.socketpair()
        self.addCleanup(left.close)
        self.addCleanup(right.close)
        send_frame(left, {'type': 'hello', 'token': 'test'})
        self.assertEqual(receive_frame(right), {'type': 'hello', 'token': 'test'})
        left.sendall(struct.pack('!I', MAX_FRAME + 1))
        with self.assertRaises(ValueError):
            receive_frame(right)

    @patch('aichat.wrappers.wrapper_pty.subprocess.Popen')
    @patch('aichat.wrappers.wrapper_pty.BridgeClient')
    @patch('aichat.wrappers.wrapper_pty.threading.Thread')
    def test_bridge_secret_is_not_passed_to_agent(self, thread, client_type, popen):
        process = Mock()
        process.poll.return_value = 0
        popen.return_value = process
        injection, screen, control = Mock(), Mock(), Mock()
        client_type.side_effect = [injection, screen, control]
        env = {'TERMGRID_BRIDGE_TOKEN': 'secret', 'TERMGRID_BRIDGE_PORT': '1234', 'OTHER': 'ok'}
        with patch.dict('os.environ', env, clear=True):
            wrapper_pty.run_agent('claude', [], '.', dict(env), None, 'claude', True, lambda callback: None)
        sent_env = popen.call_args.kwargs['env']
        self.assertNotIn('TERMGRID_BRIDGE_TOKEN', sent_env)
        self.assertNotIn('TERMGRID_BRIDGE_PORT', sent_env)
        self.assertEqual(sent_env['OTHER'], 'ok')
        injection.close.assert_called_once()
        screen.close.assert_called_once()
        control.close.assert_called_once()
        thread.return_value.join.assert_called_once_with(timeout=1)

    def test_each_failed_acquisition_closes_only_previously_acquired_clients(self):
        env = {'TERMGRID_BRIDGE_PORT': '1234', 'TERMGRID_BRIDGE_TOKEN': 'fixture'}
        for stage, count in (('injection', 0), ('screen', 1), ('control', 2)):
            with self.subTest(stage=stage):
                acquired = [Mock() for _ in range(count)]
                error = ConnectionError(stage)
                watcher = Mock()
                with (
                    patch.dict('os.environ', env),
                    patch.object(wrapper_pty, 'BridgeClient', side_effect=[*acquired, error]) as bridge,
                    patch.object(wrapper_pty.threading, 'Thread') as thread,
                    patch.object(wrapper_pty.subprocess, 'Popen') as popen,
                    self.assertRaises(ConnectionError) as raised,
                ):
                    wrapper_pty.run_agent('worker', [], '.', {}, None, 'worker', True, watcher)

                self.assertIs(raised.exception, error)
                self.assertEqual(bridge.call_count, count + 1)
                for client in acquired:
                    client.close.assert_called_once()
                thread.assert_not_called()
                watcher.assert_not_called()
                popen.assert_not_called()

    def test_setup_failures_release_all_clients_and_preserve_original_error(self):
        env = {'TERMGRID_BRIDGE_PORT': '1234', 'TERMGRID_BRIDGE_TOKEN': 'fixture'}
        for stage in ('control_thread', 'activity', 'queue_watcher', 'spawn'):
            with self.subTest(stage=stage):
                error = RuntimeError(stage)
                injection, screen, control = Mock(), Mock(), Mock()
                set_activity, watcher = Mock(), Mock()
                with (
                    patch.dict('os.environ', env),
                    patch.object(wrapper_pty, 'BridgeClient', side_effect=[injection, screen, control]),
                    patch.object(wrapper_pty.threading, 'Thread') as thread,
                    patch.object(wrapper_pty.subprocess, 'Popen') as popen,
                ):
                    failures = {
                        'control_thread': thread.return_value.start,
                        'activity': set_activity,
                        'queue_watcher': watcher,
                        'spawn': popen,
                    }
                    failures[stage].side_effect = [error, None] if stage == 'activity' else error
                    if stage == 'spawn':
                        screen.close.side_effect = OSError('cleanup failed')
                    with self.assertLogs(wrapper_pty.__name__) if stage == 'spawn' else nullcontext():
                        with self.assertRaises(RuntimeError) as raised:
                            wrapper_pty.run_agent('worker', [], '.', {}, None, 'worker', True, watcher,
                                                  set_activity_checker=set_activity)

                self.assertIs(raised.exception, error)
                for client in (injection, screen, control):
                    client.close.assert_called_once()
                control.socket.shutdown.assert_called_once_with(socket.SHUT_RDWR)
                if stage == 'control_thread':
                    set_activity.assert_not_called()
                    thread.return_value.join.assert_not_called()
                else:
                    self.assertEqual(set_activity.call_count, 2)
                    self.assertIsNone(set_activity.call_args.args[0])
                    thread.return_value.join.assert_called_once_with(timeout=1)
                self.assertEqual(popen.call_count, int(stage == 'spawn'))

    def test_screen_poll_rejects_invalid_or_oversized_snapshots(self):
        with patch.object(BridgeClient, '_connect'):
            client = BridgeClient(1234, 'secret')
        client.socket = Mock()
        with patch('aichat.common.pty_bridge.send_frame'), patch('aichat.common.pty_bridge.receive_frame', return_value={
            'type': 'screen', 'valid': True, 'rows': ['x' * 501],
        }):
            self.assertIsNone(client.screen())
        with patch('aichat.common.pty_bridge.send_frame'), patch('aichat.common.pty_bridge.receive_frame', return_value={
            'type': 'screen', 'valid': True, 'rows': ['ready'],
        }):
            self.assertEqual(client.screen(), ['ready'])

    def test_authentication_failure_is_rejected(self):
        left, right = socket.socketpair()
        self.addCleanup(right.close)
        with patch('aichat.common.pty_bridge.socket.create_connection', return_value=left), patch('aichat.common.pty_bridge.receive_frame', return_value={'type': 'denied'}):
            with self.assertRaises(ConnectionError):
                BridgeClient(1234, 'secret')

    def test_control_handshake_deadline_covers_partial_reads(self):
        client = BridgeClient(1234, 'fixture', connect=False)
        connection = Mock()
        now = [0.0]

        def read_part(_size):
            now[0] += 0.1
            return b'\x00'

        connection.recv.side_effect = read_part
        with (
            patch('aichat.common.pty_bridge.socket.create_connection', return_value=connection),
            patch('aichat.common.pty_bridge.time.monotonic', side_effect=lambda: now[0]),
            self.assertRaisesRegex(TimeoutError, 'bridge handshake timed out'),
        ):
            client.reconnect_control(timeout=0.25)
        self.assertEqual(connection.recv.call_count, 3)
        self.assertIsNone(client.socket)
        connection.close.assert_called_once()

    def test_injection_accepts_the_legacy_acknowledgement(self):
        client = BridgeClient(1234, 'fixture', connect=False)
        client.socket = Mock()
        sent = []

        def record(_socket, frame):
            sent.append(frame)

        with (
            patch('aichat.common.pty_bridge.send_frame', side_effect=record),
            patch('aichat.common.pty_bridge.receive_frame',
                  side_effect=lambda _socket: {'type': 'accepted', 'id': sent[-1]['id']}),
        ):
            client.inject('fixture')
        self.assertIs(sent[0]['failure_details'], True)
        self.assertEqual(len(sent), 1)

    def test_failure_details_and_legacy_eof_preserve_retry_window_and_id(self):
        cases = (
            ('composer', 'composer_readiness_timeout', 'RuntimeError'),
            ('paste', 'paste_readiness_timeout', 'RuntimeError'),
            ('interactive', 'interactive_cancel', 'RuntimeError'),
            ('injection', 'unknown', 'ValueError'),
            ('acknowledgement', 'bridge_no_ack', 'TimeoutError'),
        )
        for stage, reason, exception in cases:
            with self.subTest(reason=reason):
                client = BridgeClient(1234, 'fixture', retry_timeout=3, connect=False)
                now = [0.0]
                sent = []

                def connect(**_kwargs):
                    client.socket = Mock()

                def record(_socket, frame):
                    sent.append(frame)

                def reply(_socket):
                    if reason == 'bridge_no_ack' or len(sent) > 1:
                        raise ConnectionError('legacy EOF')
                    return {'type': 'unconfirmed', 'id': sent[-1]['id'], 'stage': stage,
                            'reason': reason, 'exception_type': exception}

                with (
                    patch.object(client, '_connect', side_effect=connect),
                    patch('aichat.common.pty_bridge.send_frame', side_effect=record),
                    patch('aichat.common.pty_bridge.receive_frame', side_effect=reply),
                    patch('aichat.common.pty_bridge.time.monotonic', side_effect=lambda: now[0]),
                    patch('aichat.common.pty_bridge.time.sleep', side_effect=lambda delay: now.__setitem__(0, now[0] + delay)),
                    self.assertRaises(PromptDeliveryUnconfirmed) as raised,
                ):
                    client.inject('fixture')
                self.assertEqual(prompt_delivery_diagnostic(raised.exception), (stage, reason, exception))
                self.assertEqual(now[0], 3)
                self.assertEqual(len(sent), 3)
                self.assertEqual({frame['id'] for frame in sent}, {sent[0]['id']})

    def test_banner_uses_fixed_diagnostics_without_prompt_or_exception_text(self):
        class StopWatcher(BaseException):
            pass

        private = 'private fixture prompt and message'
        cases = (
            (PromptDeliveryUnconfirmed('paste_readiness_timeout', 'RuntimeError'),
             'stage=paste, reason=paste_readiness_timeout, exception=RuntimeError'),
            (PromptDeliveryUnconfirmed(),
             'stage=acknowledgement, reason=bridge_no_ack, exception=TimeoutError'),
            (PromptDeliveryUnconfirmed(private, private),
             'stage=injection, reason=unknown, exception=Exception'),
            (RuntimeError(private), 'stage=injection, reason=unknown, exception=RuntimeError'),
        )
        for exc, expected in cases:
            with self.subTest(expected=expected):
                output = StringIO()
                with (
                    patch.object(wrapper, 'take_trigger', side_effect=[{'prompt': private}, StopWatcher()]),
                    patch.object(wrapper, '_fetch_role', return_value=''),
                    patch.object(wrapper, '_fetch_active_rules', return_value=None),
                    patch.object(wrapper.time, 'sleep'),
                    redirect_stdout(output),
                    self.assertRaises(StopWatcher),
                ):
                    wrapper._queue_watcher(lambda: ('fixture', Path('unused.jsonl')), Mock(side_effect=exc),
                                           server_port=1234)
                self.assertIn('Prompt delivery was not confirmed', output.getvalue())
                self.assertIn(expected, output.getvalue())
                self.assertNotIn(private, output.getvalue())

    def test_disconnected_bridge_retry_is_bounded(self):
        with patch.object(BridgeClient, '_connect'):
            client = BridgeClient(1234, 'secret', retry_timeout=2)
        now = [0.0]
        with patch.object(client, '_connect', side_effect=OSError('offline')), \
             patch('aichat.common.pty_bridge.time.monotonic', side_effect=lambda: now[0]), \
             patch('aichat.common.pty_bridge.time.sleep', side_effect=lambda seconds: now.__setitem__(0, now[0] + seconds)):
            with self.assertRaises(TimeoutError):
                client.inject('test')
        self.assertLessEqual(now[0], 2)
