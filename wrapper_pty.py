"""Run a normal wrapped agent while termgrid owns the ConPTY input stream."""
from contextlib import ExitStack, suppress
import logging
import os
import socket
import subprocess
import threading
import time

from pty_bridge import BridgeClient, receive_frame, send_frame
from restart_policy import RestartPolicy

log = logging.getLogger(__name__)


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


def run_agent(command, extra_args, cwd, env, queue_file, agent, no_restart, start_watcher,
              strip_env=None, pid_holder=None, session_name=None, inject_env=None,
              inject_delay=.3, enter_backend='console_input', set_activity_checker=None,
              activity_agent='unknown', trigger_flag=None):
    port = int(os.environ['TERMGRID_BRIDGE_PORT'])
    token = os.environ['TERMGRID_BRIDGE_TOKEN']
    stopping = threading.Event()
    shutdown_thread = None
    cleanup = ExitStack()
    try:
        client = BridgeClient(port, token)
        cleanup.callback(client.close)
        screen_client = BridgeClient(port, token, connect=False)
        cleanup.callback(screen_client.close)
        control = BridgeClient(port, token)

        def close_control():
            try:
                if control.socket is not None:
                    with suppress(OSError):
                        control.socket.shutdown(socket.SHUT_RDWR)
                control.close()
            finally:
                if shutdown_thread is not None:
                    shutdown_thread.join(timeout=1)

        cleanup.callback(close_control)
        control_socket = control.socket

        def watch_shutdown():
            try:
                control_socket.settimeout(None)
                send_frame(control_socket, {'type': 'wait_shutdown'})
                if receive_frame(control_socket) == {'type': 'shutdown'}:
                    stopping.set()
            except (OSError, ConnectionError, ValueError):
                pass

        watcher = threading.Thread(target=watch_shutdown, daemon=True)
        watcher.start()
        shutdown_thread = watcher
        if set_activity_checker is not None:
            from pty_activity import get_activity_checker
            checker = get_activity_checker(screen_client, activity_agent, trigger_flag)
            cleanup.callback(set_activity_checker, None)
            set_activity_checker(checker)
        child_env = {**env, **(inject_env or {})}
        child_env.pop('TERMGRID_BRIDGE_TOKEN', None)
        child_env.pop('TERMGRID_BRIDGE_PORT', None)
        start_watcher(client.inject)
        restart = RestartPolicy()
        while not stopping.is_set():
            started_at = time.monotonic()
            process = subprocess.Popen([command] + extra_args, cwd=cwd, env=child_env)
            if pid_holder is not None:
                pid_holder[0] = process.pid
            while process.poll() is None and not stopping.wait(.1):
                pass
            if stopping.is_set() and process.poll() is None:
                stop_provider(process)
            if pid_holder is not None:
                pid_holder[0] = None
            if no_restart or stopping.is_set():
                break
            restart.wait_before_restart(
                started_at, f"{agent.capitalize()} exited (code {process.returncode}).", stopping.wait,
            )
    except BaseException:
        try:
            cleanup.close()
        except Exception:
            log.exception("Error cleaning up the PTY wrapper.")
        raise
    else:
        cleanup.close()
