from contextlib import nullcontext
import socket
import struct
import os
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import patch, Mock

from pty_bridge import MAX_FRAME, BridgeClient, receive_frame, send_frame
import wrapper_pty


class FramingTests(unittest.TestCase):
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

    @patch('wrapper_pty.subprocess.Popen')
    @patch('wrapper_pty.BridgeClient')
    @patch('wrapper_pty.threading.Thread')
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

    def test_control_eof_does_not_prevent_provider_start(self):
        env = {'TERMGRID_BRIDGE_PORT': '1234', 'TERMGRID_BRIDGE_TOKEN': 'fixture'}
        injection, screen, control = Mock(), Mock(), Mock()
        process = Mock()
        process.poll.return_value = 0
        with (
            patch.dict('os.environ', env),
            patch.object(wrapper_pty, 'BridgeClient', side_effect=[injection, screen, control]),
            patch.object(wrapper_pty, 'receive_frame', side_effect=ConnectionError('bridge EOF')),
            patch.object(wrapper_pty.threading, 'Thread') as thread,
            patch.object(wrapper_pty.subprocess, 'Popen', return_value=process) as popen,
        ):
            thread.return_value.start.side_effect = lambda: thread.call_args.kwargs['target']()
            wrapper_pty.run_agent('worker', [], '.', {}, None, 'worker', True, Mock())

        popen.assert_called_once()
        process.terminate.assert_not_called()
        for client in (injection, screen, control):
            client.close.assert_called_once()

    def test_screen_poll_rejects_invalid_or_oversized_snapshots(self):
        with patch.object(BridgeClient, '_connect'):
            client = BridgeClient(1234, 'secret')
        client.socket = Mock()
        with patch('pty_bridge.send_frame'), patch('pty_bridge.receive_frame', return_value={
            'type': 'screen', 'valid': True, 'rows': ['x' * 501],
        }):
            self.assertIsNone(client.screen())
        with patch('pty_bridge.send_frame'), patch('pty_bridge.receive_frame', return_value={
            'type': 'screen', 'valid': True, 'rows': ['ready'],
        }):
            self.assertEqual(client.screen(), ['ready'])

    def test_authentication_failure_is_rejected(self):
        left, right = socket.socketpair()
        self.addCleanup(right.close)
        with patch('pty_bridge.socket.create_connection', return_value=left), patch('pty_bridge.receive_frame', return_value={'type': 'denied'}):
            with self.assertRaises(ConnectionError):
                BridgeClient(1234, 'secret')

    def test_disconnected_bridge_retry_is_bounded(self):
        with patch.object(BridgeClient, '_connect'):
            client = BridgeClient(1234, 'secret', retry_timeout=2)
        now = [0.0]
        with patch.object(client, '_connect', side_effect=OSError('offline')), \
             patch('pty_bridge.time.monotonic', side_effect=lambda: now[0]), \
             patch('pty_bridge.time.sleep', side_effect=lambda seconds: now.__setitem__(0, now[0] + seconds)):
            with self.assertRaises(TimeoutError):
                client.inject('test')
        self.assertLessEqual(now[0], 2)
