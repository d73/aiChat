import os
import socket
import subprocess
import sys
import threading
import unittest
from contextlib import ExitStack
from unittest.mock import patch

from dchatroom.wrappers import wrapper_pty
from dchatroom.common.pty_bridge import receive_frame, send_frame

TOKEN = "synthetic-bridge-token"


class ControlRecoveryTests(unittest.TestCase):
    def exercise(self, after_eof, *, normal_exit=False, expect_stop=True):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            listener.settimeout(3)
            env = {
                "TERMGRID_BRIDGE_PORT": str(listener.getsockname()[1]),
                "TERMGRID_BRIDGE_TOKEN": TOKEN,
            }
            child_started = threading.Event()
            finished = threading.Event()
            children = []
            errors = []
            provider_id = [None]
            real_popen = subprocess.Popen

            def accept(stack, *, authenticate=True):
                connection = stack.enter_context(listener.accept()[0])
                connection.settimeout(3)
                self.assertEqual(
                    receive_frame(connection), {"type": "hello", "token": TOKEN}
                )
                if authenticate:
                    send_frame(connection, {"type": "ready"})
                return connection

            def bridge():
                try:
                    with ExitStack() as stack:
                        accept(stack)  # Injection connection.
                        control = accept(stack)
                        self.assertEqual(
                            receive_frame(control), {"type": "wait_shutdown"}
                        )
                        self.assertTrue(child_started.wait(3))
                        control.close()
                        after_eof(stack, listener, accept, children[0], finished)
                except Exception as exc:  # noqa: BLE001 - Report fixture thread errors to unittest.
                    errors.append(exc)

            def launch(*args, **kwargs):
                child = real_popen(
                    *args,
                    **kwargs,
                    stdin=subprocess.PIPE,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                children.append(child)
                child_started.set()
                return child

            def wrapper():
                try:
                    wrapper_pty.run_agent(
                        sys._base_executable,
                        ["-c", "import sys; sys.stdin.read()"],
                        ".",
                        {**os.environ},
                        None,
                        "test",
                        True,
                        lambda _: None,
                        pid_holder=provider_id,
                    )
                except Exception as exc:  # noqa: BLE001 - Report wrapper thread errors to unittest.
                    errors.append(exc)
                finally:
                    finished.set()

            server = threading.Thread(target=bridge, daemon=True)
            runner = threading.Thread(target=wrapper, daemon=True)
            with (
                patch.dict(os.environ, env),
                patch.object(wrapper_pty.subprocess, "Popen", launch),
                patch.object(
                    wrapper_pty, "stop_provider", wraps=wrapper_pty.stop_provider
                ) as stop,
                patch.object(wrapper_pty, "_CONTROL_RECOVERY_SECONDS", 0.8),
                patch.object(wrapper_pty, "_CONTROL_ATTEMPT_SECONDS", 0.2),
                patch.object(wrapper_pty, "_CONTROL_RETRY_SECONDS", 0.03),
            ):
                server.start()
                runner.start()
                try:
                    self.assertTrue(finished.wait(5), errors)
                    server.join(3)
                    self.assertFalse(server.is_alive())
                    self.assertEqual(errors, [])
                    self.assertEqual(len(children), 1)
                    self.assertIsNotNone(children[0].poll())
                    self.assertIsNone(provider_id[0])
                    if expect_stop:
                        stop.assert_called_once_with(children[0])
                    else:
                        stop.assert_not_called()
                    if normal_exit:
                        self.assertEqual(children[0].returncode, 0)
                    self.assertFalse(
                        any(
                            thread.name == "termgrid-pty-control"
                            for thread in threading.enumerate()
                        )
                    )
                finally:
                    for child in children:
                        if child.poll() is None:
                            child.kill()
                        child.wait(timeout=3)
                        child.stdin.close()
                    listener.close()
                    runner.join(3)
                    server.join(3)

    def test_shutdown_after_same_bridge_recovery_stops_owned_provider(self):
        def after_eof(stack, listener, accept, child, finished):
            recovered = accept(stack)
            self.assertEqual(receive_frame(recovered), {"type": "wait_shutdown"})
            self.assertIsNone(child.poll())
            self.assertFalse(finished.is_set())
            send_frame(recovered, {"type": "shutdown"})

        self.exercise(after_eof)

    def test_exhausted_recovery_stops_owned_provider(self):
        def after_eof(stack, listener, accept, child, finished):
            listener.close()
            self.assertTrue(finished.wait(3))

        with self.assertLogs("dchatroom.wrappers.wrapper_pty", "WARNING") as logs:
            self.exercise(after_eof)
        self.assertIn("could not be recovered", logs.output[0])

    def test_replacement_never_gets_control_subscription(self):
        def after_eof(stack, listener, accept, child, finished):
            listener.settimeout(0.15)
            attempts = 0
            while not finished.is_set():
                try:
                    rejected = accept(stack, authenticate=False)
                except (TimeoutError, ConnectionError):
                    # The final attempt can reach the listener just as its deadline expires.
                    continue
                # TermGrid closes on authentication failure when its token changed.
                rejected.close()
                attempts += 1
            self.assertGreater(attempts, 0)

        with self.assertLogs("dchatroom.wrappers.wrapper_pty", "WARNING"):
            self.exercise(after_eof)

    def test_normal_provider_exit_cancels_an_incomplete_reconnect(self):
        def after_eof(stack, listener, accept, child, finished):
            pending = accept(stack, authenticate=False)
            pending.sendall(b"\x00")  # Partial handshake frame.
            child.stdin.close()
            self.assertTrue(finished.wait(3))
            self.assertEqual(pending.recv(1), b"")

        with self.assertNoLogs("dchatroom.wrappers.wrapper_pty", "WARNING"):
            self.exercise(after_eof, normal_exit=True, expect_stop=False)

    def test_normal_exit_closes_a_recovered_subscription(self):
        def after_eof(stack, listener, accept, child, finished):
            recovered = accept(stack)
            self.assertEqual(receive_frame(recovered), {"type": "wait_shutdown"})
            child.stdin.close()
            self.assertTrue(finished.wait(3))
            self.assertEqual(recovered.recv(1), b"")

        with self.assertNoLogs("dchatroom.wrappers.wrapper_pty", "WARNING"):
            self.exercise(after_eof, normal_exit=True, expect_stop=False)

    def test_immediate_eof_after_reauth_does_not_extend_deadline(self):
        def after_eof(stack, listener, accept, child, finished):
            listener.settimeout(0.15)
            attempts = 0
            while not finished.is_set():
                try:
                    recovered = accept(stack)
                    self.assertEqual(receive_frame(recovered), {"type": "wait_shutdown"})
                except (TimeoutError, ConnectionError):
                    continue
                recovered.close()
                attempts += 1
            self.assertGreater(attempts, 1)

        with self.assertLogs("dchatroom.wrappers.wrapper_pty", "WARNING"):
            self.exercise(after_eof)
