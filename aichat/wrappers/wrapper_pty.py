"""Run a normal wrapped agent while termgrid owns the ConPTY input stream."""
from contextlib import ExitStack, suppress
import logging
import os
import signal
import socket
import subprocess
import threading
import time

from aichat.common.pty_bridge import BridgeClient, receive_frame, send_frame
from aichat.wrappers.restart_policy import RestartPolicy

log = logging.getLogger(__name__)

_CONTROL_RECOVERY_SECONDS = 3.0
_CONTROL_ATTEMPT_SECONDS = 0.25
_CONTROL_RETRY_SECONDS = 0.15


def stop_provider(process):
    """Bound provider shutdown so the wrapper can still deregister."""
    process.terminate()
    try:
        process.wait(timeout=1)
    except subprocess.TimeoutExpired:
        process.kill()
        try:
            process.wait(timeout=.5)
        except subprocess.TimeoutExpired:
            pass  # TermGrid's job-object fallback will close remaining processes.


def _watch_control(control, lock, cancelled, stopping):
    """Wait for shutdown, allowing a bounded outage on the original bridge."""
    deadline = None
    while not cancelled.is_set():
        listening_since = None
        try:
            with lock:
                if cancelled.is_set():
                    return
                if control.socket is None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    control.reconnect_control(min(_CONTROL_ATTEMPT_SECONDS, remaining))
                connection = control.socket
            connection.settimeout(_CONTROL_ATTEMPT_SECONDS)
            send_frame(connection, {'type': 'wait_shutdown'})
            connection.settimeout(None)
            listening_since = time.monotonic()
            if receive_frame(connection) != {'type': 'shutdown'}:
                raise ConnectionError('unexpected PTY control response')
            if not cancelled.is_set():
                stopping.set()
            return
        except (OSError, ValueError):
            with lock:
                if cancelled.is_set():
                    return
                control.close()
            now = time.monotonic()
            # A handshake immediately followed by EOF must not restart the clock.
            if (deadline is None or (
                listening_since is not None and now - listening_since >= _CONTROL_RECOVERY_SECONDS
            )):
                deadline = now + _CONTROL_RECOVERY_SECONDS
            remaining = deadline - now
            if remaining <= 0:
                break
            cancelled.wait(min(_CONTROL_RETRY_SECONDS, remaining))
    if not cancelled.is_set():
        log.warning("TermGrid PTY control could not be recovered; stopping the provider.")
        stopping.set()


def run_agent(command, extra_args, cwd, env, queue_file, agent, no_restart, start_watcher,
              strip_env=None, pid_holder=None, session_name=None, inject_env=None,
              inject_delay=.3, enter_backend='console_input', set_activity_checker=None,
              activity_agent='unknown', trigger_flag=None):
    port = int(os.environ['TERMGRID_BRIDGE_PORT'])
    token = os.environ['TERMGRID_BRIDGE_TOKEN']
    stopping = threading.Event()
    control_cancelled = threading.Event()
    control_lock = threading.Lock()
    shutdown_thread = None
    cleanup = ExitStack()
    try:
        # Ctrl+C is delivered to every process on the console. Let the CLI
        # handle turn cancellation without interrupting our launch or cleanup.
        interrupted = False

        def on_interrupt(*_):
            nonlocal interrupted
            interrupted = True

        if threading.current_thread() is threading.main_thread():
            previous = signal.signal(signal.SIGINT, on_interrupt)
            cleanup.callback(signal.signal, signal.SIGINT, previous)

        def wait_for_restart(delay):
            deadline = time.monotonic() + delay
            while not interrupted and not stopping.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return
                stopping.wait(min(.1, remaining))

        client = BridgeClient(port, token)
        cleanup.callback(client.close)
        screen_client = BridgeClient(port, token, connect=False)
        cleanup.callback(screen_client.close)
        control = BridgeClient(port, token)

        def close_control():
            control_cancelled.set()
            try:
                with control_lock:
                    if control.socket is not None:
                        with suppress(OSError):
                            control.socket.shutdown(socket.SHUT_RDWR)
                    control.close()
            finally:
                if shutdown_thread is not None:
                    shutdown_thread.join(timeout=1)

        cleanup.callback(close_control)
        watcher = threading.Thread(
            target=_watch_control, args=(control, control_lock, control_cancelled, stopping),
            name="termgrid-pty-control", daemon=True,
        )
        watcher.start()
        shutdown_thread = watcher
        if set_activity_checker is not None:
            from aichat.wrappers.pty_activity import get_activity_checker
            checker = get_activity_checker(screen_client, activity_agent, trigger_flag)
            cleanup.callback(set_activity_checker, None)
            set_activity_checker(checker)
        child_env = {**env, **(inject_env or {})}
        child_env.pop('TERMGRID_BRIDGE_TOKEN', None)
        child_env.pop('TERMGRID_BRIDGE_PORT', None)
        start_watcher(client.inject)
        restart = RestartPolicy()
        while not stopping.is_set():
            if interrupted:
                raise SystemExit(130)
            started_at = time.monotonic()
            process = subprocess.Popen([command] + extra_args, cwd=cwd, env=child_env)
            if pid_holder is not None:
                pid_holder[0] = process.pid
            while process.poll() is None:
                if stopping.wait(.1):
                    break
                if interrupted and process.poll() is None:
                    interrupted = False  # CLI consumed Ctrl+C and is still running.
            if stopping.is_set() and process.poll() is None:
                stop_provider(process)
            if pid_holder is not None:
                pid_holder[0] = None
            if interrupted or process.returncode in (130, 0xC000013A, -1073741510):
                raise SystemExit(130)
            if no_restart or stopping.is_set():
                break
            restart.wait_before_restart(
                started_at, f"{agent.capitalize()} exited (code {process.returncode}).", wait_for_restart,
            )
    except BaseException:
        try:
            cleanup.close()
        except Exception:
            log.exception("Error cleaning up the PTY wrapper.")
        raise
    else:
        cleanup.close()
