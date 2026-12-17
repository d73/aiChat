"""Direct interactive Windows startup. Quiet controls stay in server_ctl.ps1."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

from aichat.common.config_loader import configured_port, load_config
from aichat.common.web_ports import WebPortError, WebPortStore
from aichat.paths import INSTALL_ROOT as ROOT, logs_dir

if sys.platform != "win32":
    raise ImportError("windows_start only works on Windows")

from aichat.server.windows_launch_native import (
    CREATE_NO_WINDOW,
    ControlBusy,
    ProcessIdentity,
    checkout_lock,
    interactive_marker,
    is_checkout_server,
    is_descendant,
    listeners,
)

LOCK_NAME = "logs/server-control.lock"
START_TIMEOUT = 30
LOCAL_HOSTS = {"127.0.0.1", "localhost", "0.0.0.0"}
TOKEN = re.compile(r"[0-9a-f]{48}")
SECRET_NAMES = re.compile(r"TOKEN|SECRET|PASSWORD|PASSWD|API[_-]?KEY|CREDENTIAL|AUTHORIZATION", re.IGNORECASE)
EXCLUDED_ENV = {"PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "VIRTUAL_ENV"}
CONTROL = ROOT / "windows" / "server_ctl.ps1"
PYTHON_IMAGES = {Path(path).resolve() for path in (sys.executable, getattr(sys, "_base_executable", sys.executable))}


class LaunchError(RuntimeError):
    pass


class ForeignListener(LaunchError):
    pass


def child_environment():
    """Keep ordinary Windows/config overrides without forwarding shell secrets."""
    return {
        name: value for name, value in os.environ.items()
        if name.upper() not in EXCLUDED_ENV and not SECRET_NAMES.search(name)
        and not re.search(r"(?i)https?://[^\s/]+@", value)
    }


def status(port, *, reserve=False):
    import http.client

    headers = {"X-DChatroom-Startup-Reserve": "1"} if reserve else {}
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=0.35)
    try:
        connection.request("GET", "/startup/status", headers=headers)
        response = connection.getresponse()
        if response.status != 200:
            return None
        result = json.loads(response.read(4096))
        if (
            isinstance(result, dict) and result.get("service") == "dchatroom"
            and type(result.get("pid")) is int and result["pid"] > 0
            and isinstance(result.get("generation"), str) and TOKEN.fullmatch(result["generation"])
            and result.get("state") in ("starting", "ready", "failed")
            and type(result.get("tab")) is bool
        ):
            return result
    except (OSError, ValueError, http.client.HTTPException):
        pass
    finally:
        connection.close()
    return None


def owner(port, *, loopback_only):
    endpoints = listeners(port)
    if not endpoints:
        return None
    pids = {pid for pid, _ in endpoints}
    addresses = {address for _, address in endpoints}
    if len(pids) != 1 or not (addresses & {"127.0.0.1", "0.0.0.0"}):
        raise ForeignListener
    if loopback_only and addresses != {"127.0.0.1"}:
        raise ForeignListener
    return next(iter(pids))


def recheck(port, process, *, loopback_only):
    if not process.alive or owner(port, loopback_only=loopback_only) != process.pid:
        return False
    with ProcessIdentity(process.pid) as current:
        return current.alive and process.alive and current.created == process.created


def same_generation(seen, expected):
    return bool(seen and seen["pid"] == expected["pid"] and seen["generation"] == expected["generation"])


def use_tab(port, process, current, *, loopback_only):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if not current or current["pid"] != process.pid:
            raise LaunchError("Verified listener changed during tab activation.")
        if current.get("reconnecting"):
            time.sleep(0.04)
            update = status(port)
            if not same_generation(update, current):
                raise LaunchError("Verified listener changed during tab reconnect.")
            current = update
            continue
        if current["tab"]:
            return
        reservation = status(port, reserve=True)
        if not same_generation(reservation, current):
            raise LaunchError("Verified listener changed during reservation.")
        if reservation["tab"]:
            return
        key = reservation.get("reservation")
        if isinstance(key, str) and TOKEN.fullmatch(key):
            if not recheck(port, process, loopback_only=loopback_only):
                raise LaunchError("Verified listener changed before browser activation.")
            os.startfile(f"http://127.0.0.1:{port}/startup#{key}")
            return
        time.sleep(0.05)
    raise LaunchError("The browser tab could not be reserved.")


def wait_for_tab(port, process, initial, deadline):
    """Keep the checkout lock until the generation acknowledges or expires."""
    while time.monotonic() < deadline and process.alive:
        current = status(port)
        if same_generation(current, initial) and current["tab"]:
            return
        time.sleep(0.05)


def mcp_ready(mcp_port, pid):
    addresses = listeners(mcp_port)
    return bool(addresses) and {owner_pid for owner_pid, _ in addresses} == {pid}


def reuse(port, mcp_port, pid):
    with ProcessIdentity(pid) as process:
        if (process.image not in PYTHON_IMAGES or not is_checkout_server(process, ROOT)
                or not recheck(port, process, loopback_only=False)):
            raise ForeignListener
        initial = status(port)
        if (
            not initial or initial["pid"] != pid or initial["state"] != "ready"
            or not mcp_ready(mcp_port, pid)
        ):
            raise LaunchError("The existing aiChat server is not ready.")
        use_tab(port, process, initial, loopback_only=False)
        wait_for_tab(port, process, initial, time.monotonic() + 5)


def stop_attempt(child, process):
    if child.poll() is not None or not process.alive:
        return
    taskkill = Path(os.environ["SystemRoot"]) / "System32" / "taskkill.exe"
    subprocess.run(
        [str(taskkill), "/PID", str(child.pid), "/T", "/F"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=CREATE_NO_WINDOW, timeout=5,
    )
    child.wait(timeout=5)


def fresh_start(port, mcp_port, data_dir):
    command = [
        sys.executable, str(ROOT / "scripts/run.py"), "--interactive-start", "--managed-windows-port",
        "--capture-server-output", "split", "--startup-error-log", str(logs_dir(data_dir) / "server-startup.stderr.log"),
    ]
    child = subprocess.Popen(
        command, cwd=ROOT, env=child_environment(), stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=CREATE_NO_WINDOW, close_fds=True,
    )
    ready = False
    deadline = time.monotonic() + START_TIMEOUT
    try:
        process = ProcessIdentity(child.pid)
    except OSError:
        child.poll()
        if child.returncode is None:
            child.kill()
            child.wait(timeout=5)
        raise LaunchError("Could not retain the launched process identity.") from None
    with process:
        try:
            while time.monotonic() < deadline and child.poll() is None and process.alive:
                pid = owner(port, loopback_only=True)
                if pid is not None:
                    if not is_descendant(pid, process.pid):
                        raise ForeignListener
                    with ProcessIdentity(pid) as listener:
                        if (listener.image not in PYTHON_IMAGES or not listener.alive
                                or listener.created < process.created or not process.alive):
                            raise ForeignListener
                        initial = status(port)
                        if initial and initial["pid"] == pid and recheck(port, listener, loopback_only=True):
                            use_tab(port, listener, initial, loopback_only=True)
                            while time.monotonic() < deadline and process.alive and listener.alive:
                                current = status(port)
                                if same_generation(current, initial) and current["state"] == "ready":
                                    if mcp_ready(mcp_port, pid) and recheck(port, listener, loopback_only=True):
                                        wait_for_tab(port, listener, initial, min(deadline, time.monotonic() + 5))
                                        ready = True
                                        return
                                time.sleep(0.05)
                            break
                time.sleep(0.025)
            raise LaunchError("The local aiChat server could not be started.")
        finally:
            if not ready:
                stop_attempt(child, process)


def quiet_controller():
    powershell = Path(os.environ["SystemRoot"]) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    return subprocess.run(
        [str(powershell), "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(CONTROL), "start"],
        cwd=ROOT, stdin=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW,
    ).returncode


def launch_interactive():
    lock_path = ROOT / LOCK_NAME
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with interactive_marker(lock_path) as duplicate:
        if duplicate:
            print("An interactive aiChat start is already in progress.")
            return
        for recovered in (False, True):
            with checkout_lock(lock_path):
                config = load_config(ROOT)
                server = config.get("server", {})
                if server.get("host", "127.0.0.1") not in LOCAL_HOSTS:
                    raise LaunchError("Interactive startup requires an IPv4 loopback configuration.")
                port = configured_port(config)
                mcp_port = configured_port(config, "mcp", "http_port")
                if any(type(value) is not int or not 1 <= value <= 65535 for value in (port, mcp_port)):
                    raise LaunchError("The aiChat ports are invalid.")
                if not WebPortStore(ROOT).read().get("attempt"):
                    pid = owner(port, loopback_only=False)
                    if pid is not None:
                        reuse(port, mcp_port, pid)
                    else:
                        fresh_start(port, mcp_port, Path(server.get("data_dir", "./data")).resolve())
                    return
            # The existing controller owns interrupted restart reconciliation.
            # It acquires the same lock itself and never activates a browser here.
            if recovered or quiet_controller():
                raise LaunchError("The interrupted aiChat restart could not be recovered.")


def main():
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return quiet_controller()
    try:
        launch_interactive()
    except ForeignListener:
        print("Another service is using the configured port.", file=sys.stderr)
        return 1
    except ControlBusy:
        print("A aiChat stop, restart, or quiet start is already in progress.", file=sys.stderr)
        return 1
    except (OSError, ValueError, subprocess.SubprocessError, WebPortError, LaunchError):
        print("The local aiChat server could not be started.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
