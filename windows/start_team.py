"""Check CLI updates and start missing Codex, Claude, and Agy sessions."""

import argparse
import http.client
import importlib.util
import json
import os
import platform
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import time
import tempfile
from contextlib import closing, contextmanager
import urllib.error
from urllib.parse import urlsplit
import urllib.request
import webbrowser

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from dchatroom.common.config_loader import apply_cli_overrides, configured_port, load_config, web_ui_url
from dchatroom.common.rotation import TEAM_OUTPUT
from dchatroom.common.subprocess_helpers import run_hidden

AGENTS = ("codex", "claude", "antigravity")
LABELS = {"codex": "Codex", "claude": "Claude", "antigravity": "Agy"}


def read_json(url):
    request = urllib.request.Request(url, headers={"User-Agent": "agentchattr-team-launcher"})
    with urllib.request.urlopen(request, timeout=5) as response:
        return json.load(response)


def version_number(text):
    match = re.search(r"(?<!\d)(\d+\.\d+\.\d+)(?!\d)", text)
    if not match:
        raise ValueError("unrecognized version response")
    return tuple(map(int, match[1].split(".")))


def check_updates(commands, env):
    arch = "arm64" if platform.machine().lower() in ("arm64", "aarch64") else "amd64"
    sources = {
        "codex": ("https://api.github.com/repos/openai/codex/releases/latest", "tag_name"),
        "claude": ("https://api.github.com/repos/anthropics/claude-code/releases/latest", "tag_name"),
        # Manifest endpoint used by https://antigravity.google/cli/install.ps1.
        "antigravity": ("https://antigravity-cli-auto-updater-974169037036.us-central1.run.app"
                        f"/manifests/windows_{arch}.json", "version"),
    }
    for name, command in commands.items():
        installed = "unknown"
        try:
            result = run_hidden([command, "--version"], env=env, capture_output=True,
                                text=True, timeout=10, check=True)
            current = version_number(result.stdout)
            installed = ".".join(map(str, current))
            url, key = sources[name]
            latest = version_number(read_json(url)[key])
            state = "update available" if latest > current else "up to date or newer"
            available = ".".join(map(str, latest))
            print(f"{LABELS[name]}: installed {installed}; latest {available} ({state}).")
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
            print(f"{LABELS[name]}: installed {installed}; update check unavailable ({type(exc).__name__}); continuing.")


def process_inventory():
    # Query processes rather than persisted presence, which can be stale after a crash.
    script = ("$ErrorActionPreference='Stop'; Get-CimInstance Win32_Process | "
              "Select-Object ProcessId,Name,CommandLine | ConvertTo-Json -Compress")
    try:
        result = run_hidden(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                            capture_output=True, text=True, timeout=20, check=True)
        processes = json.loads(result.stdout)
        if isinstance(processes, dict):
            processes = [processes]
        if not isinstance(processes, list):
            raise ValueError("invalid process inventory")
        return processes
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise RuntimeError("Cannot inspect running agents; refusing to risk duplicate sessions.") from exc


def running_agents(processes, commands, unrelated=None):
    running = set()
    for process in processes:
        executable = (process.get("Name") or "").lower()
        line = (process.get("CommandLine") or "").replace("\\", "/").lower()
        for name, command in commands.items():
            cli = Path(command).stem.lower()
            # Only executable processes count: terminal shells may retain old command text.
            wrapper = (executable.startswith("python") and
                       re.search(r'(?<![\w-])wrapper(?:_api)?\.py"?\s+"?' + re.escape(name) + r'(?:"?\s|"?$)', line))
            native = executable == cli + ".exe"
            if name == "codex" and ("/app-server-daemon/" in line or
                                    re.search(r'(?:^|\s)app-server(?:\s|$)', line)):
                native = False
            node_cli = (executable == "node.exe" and
                        re.search(r'/(?:' + re.escape(cli) + r')(?:/bin/[^\s"]+|\.(?:js|cjs|mjs))(?:"|\s|$)', line))
            if name == "claude" and executable == "node.exe":
                node_cli = node_cli or re.search(r'/@anthropic-ai/claude-code/cli\.js(?:"|\s|$)', line)
            # Executable names alone also match Desktop, IDE, and unrelated CLI sessions.
            attached = False
            if name == "codex":
                attached = bool(re.search(r'(?<![\w.])mcp_servers\.agentchattr\.url\s*=', line))
            elif name == "claude":
                attached = bool(re.search(
                    r'--mcp-config(?:=|\s+)(?:"[^"\r\n]*agentchattr/[^"\r\n]*\.json"|'
                    r'[^\s"]*agentchattr/[^\s"]*\.json(?:\s|$))', line))
            # Agy uses a settings file without CLI arguments: only its wrapper proves membership.
            if wrapper or ((native or node_cli) and attached):
                running.add(name)
            elif (native or node_cli) and unrelated is not None:
                unrelated.add(name)
    return running


def inspect_agents(commands):
    unrelated = set()
    active = running_agents(process_inventory(), commands, unrelated)
    for name in AGENTS:
        if name in unrelated - active:
            print(f"{LABELS[name]}: another app or CLI session was found outside the team; "
                  "it will not block team startup.")
    return active


@contextmanager
def startup_lock():
    import msvcrt
    # Per-user, across checkouts. Windows releases the byte lock even after a crash.
    path = Path(tempfile.gettempdir()) / "agentchattr-team-start.lock"
    with path.open("a+b") as handle:
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise RuntimeError("Another team launcher is starting. Try again when it finishes.") from exc
        try:
            yield
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


def find_conemu(env):
    """Return the ConEmu executable path, or None to fall back to plain consoles."""
    override = env.get("AGENTCHATTR_CONEMU")
    if override:
        return override if Path(override).is_file() else None
    for base in (env.get("ProgramFiles"), env.get("ProgramFiles(x86)")):
        if base:
            for exe in ("ConEmu64.exe", "ConEmu.exe"):
                candidate = Path(base) / "ConEmu" / exe
                if candidate.is_file():
                    return str(candidate)
    return shutil.which("ConEmu64.exe", path=env.get("PATH")) or shutil.which("ConEmu.exe", path=env.get("PATH"))


class MaintenanceWarning:
    def __init__(self):
        self.shown = False

    def show(self):
        if not self.shown:
            print("dChatroom maintenance error: Log and history cleanup is failing. "
                  "Check the server log for details.", file=sys.stderr, flush=True)
            self.shown = True


def _server_ready(url, warning):
    endpoint = urlsplit(url)
    with closing(http.client.HTTPConnection(endpoint.hostname, endpoint.port, timeout=1)) as connection:
        try:
            connection.request("GET", "/api/ready")
            response = connection.getresponse()
            if response.status != 200:
                return False
            payload = json.loads(response.read(4096))
            ready = (isinstance(payload, dict) and payload.get("service") == "agentchattr"
                     and payload.get("ready") is True)
            if ready:
                degraded = payload.get("degraded")
                if isinstance(degraded, list) and "data_maintenance" in degraded:
                    warning.show()
            return ready
        except (OSError, ValueError, http.client.HTTPException):
            return False


def _server_listening(url):
    endpoint = urlsplit(url)
    try:
        with socket.create_connection((endpoint.hostname, endpoint.port), timeout=1):
            return True
    except OSError:
        return False


def _ensure_wrapper_server(argv):
    apply_cli_overrides(argv)
    port = configured_port(load_config(ROOT))
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("server.port must be an integer between 1 and 65535")
    url = f"http://127.0.0.1:{port}"
    warning = MaintenanceWarning()
    if _server_ready(url, warning):
        print(f"dChatroom is already ready at {url}.")
        return 0
    if _server_listening(url):
        raise RuntimeError(f"The listener at {url} is not ready. Check the selected server.")
    result = run_hidden([
        "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
        "-File", str(ROOT / "windows" / "server_ctl.ps1"), "start",
    ], cwd=ROOT)
    if result.returncode:
        raise RuntimeError("Server startup failed. See details above.")
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if _server_ready(url, warning):
            return 0
        time.sleep(0.5)
    raise RuntimeError(f"dChatroom did not become ready at {url}. Check the server output.")


def server_session_token(url, warning):
    if not _server_ready(url, warning):
        return None
    try:
        # The local page supplies the session token. Keep it in memory and
        # send it only as an HTTP header to the selected loopback server.
        with urllib.request.urlopen(url, timeout=1) as response:
            marker = re.search(rb'window\.__SESSION_TOKEN__="([0-9a-f]{64})";', response.read())
        return marker.group(1).decode("ascii") if marker else None
    except (OSError, urllib.error.URLError):
        return None


def server_registrations(url, token):
    request = urllib.request.Request(
        f"{url}/api/launcher/registrations", headers={"X-Session-Token": token}
    )
    try:
        with urllib.request.urlopen(request, timeout=1) as response:
            payload = json.load(response)
    except urllib.error.HTTPError as exc:
        if 500 <= exc.code < 600:
            raise ConnectionError("AgentChattr registration status is temporarily unavailable.") from exc
        raise RuntimeError("Cannot read registrations from the selected AgentChattr server. "
                           "Update or restart it before starting the team.") from exc
    except OSError as exc:
        raise ConnectionError("Cannot reach the selected AgentChattr server for registration status.") from exc
    except ValueError as exc:
        raise RuntimeError("The selected AgentChattr server returned invalid registration status.") from exc
    bases = payload.get("registered_bases") if isinstance(payload, dict) else None
    if not isinstance(bases, list) or not all(isinstance(base, str) for base in bases):
        raise RuntimeError("The selected AgentChattr server returned invalid registration status.")
    return set(bases)


def main():
    if sys.argv[1:2] == ["--ensure-wrapper-server"]:
        try:
            sys.exit(_ensure_wrapper_server(sys.argv[2:]))
        except (OSError, RuntimeError, ValueError) as error:
            sys.exit(str(error))

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Check setup without starting anything")
    args = parser.parse_args()
    if os.name != "nt":
        raise RuntimeError("Use this launcher on Windows.")

    # Explorer can inherit PATH from before agy was installed.
    env = os.environ.copy()
    extra_bins = [Path(env.get("LOCALAPPDATA", "")) / "agy" / "bin",
                  Path.home() / ".local" / "bin"]
    env["PATH"] = os.pathsep.join(map(str, extra_bins)) + os.pathsep + env.get("PATH", "")
    env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"

    config = load_config(ROOT)
    commands = {}
    for name in AGENTS:
        agent = config.get("agents", {}).get(name)
        if not agent:
            raise RuntimeError(f"Agent {name!r} is missing from config.toml.")
        command = agent.get("command", name)
        commands[name] = shutil.which(command, path=env.get("PATH"))
        if not commands[name]:
            raise RuntimeError(f"{name}: {command!r} is not installed/on PATH. Install and sign in first.")
    for module in ("fastapi", "uvicorn", "mcp"):
        if importlib.util.find_spec(module) is None:
            raise RuntimeError(f"Missing dependency {module}. Run start_team.bat to install dependencies.")

    host = config.get("server", {}).get("host", "127.0.0.1")
    if host not in ("127.0.0.1", "localhost"):
        raise RuntimeError("This launcher requires server.host = 127.0.0.1 or localhost.")
    port = int(configured_port(config))
    url = web_ui_url(host, port)
    check_updates(commands, env)
    if args.check:
        active = inspect_agents(commands)
        for name in AGENTS:
            print(f"{LABELS[name]}: {'already running' if name in active else 'ready to start'}.")
        print(f"Setup OK: {url}; Codex, Claude, Agy. No sessions started.")
        return

    with startup_lock():
        data_dir = ROOT / config.get("server", {}).get("data_dir", "./data")
        maintenance_warning = start_team(url, env, commands, data_dir=data_dir)
    _pause_after_team_launch(maintenance_warning)


def _is_explorer_team_launch():
    # Python's Windows venv launcher can sit between this process and cmd.exe.
    script = f"""$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$process = Get-CimInstance Win32_Process -Filter 'ProcessId = {os.getppid()}'
if ($process.Name -in @('python.exe', 'pythonw.exe', 'py.exe')) {{
    $process = Get-CimInstance Win32_Process -Filter "ProcessId = $($process.ParentProcessId)"
}}
if ($process.Name -ne 'cmd.exe') {{ exit 1 }}
$parent = Get-CimInstance Win32_Process -Filter "ProcessId = $($process.ParentProcessId)"
if ($parent.Name -ne 'explorer.exe') {{ exit 1 }}
$process.CommandLine
"""
    try:
        result = run_hidden(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, encoding="utf-8", errors="replace", timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    if result.returncode:
        return False

    # Explorer runs a batch file through cmd /c. A terminal script or a
    # shell with a persistent /k command must never be held open here.
    match = re.fullmatch(r'(?:"[^"]+"|\S+)\s+(?:/[ds]\s+)*/c\s+(.+)', result.stdout.strip(), re.IGNORECASE)
    if match is None:
        return False
    command = match[1].strip()
    if command.startswith('""') and command.endswith('"'):
        command = command[1:-1].strip()
    return os.path.normcase(command.strip('"')) == os.path.normcase(str(ROOT / "windows" / "start_team.bat"))


def _pause_after_team_launch(maintenance_warning):
    if not maintenance_warning or os.environ.get("AGENTCHATTR_NO_PAUSE") == "1":
        return
    if not all(stream and stream.isatty() for stream in (sys.stdin, sys.stdout, sys.stderr)):
        return
    if _is_explorer_team_launch():
        try:
            input("Press Enter to close...")
        except (EOFError, OSError):
            return


def _plan_agent_console(name, *, root, python, comspec, conemu):
    """Build the command line and process options for an agent terminal."""
    wrapper_args = [python, str(root / "wrapper.py"), name]
    if name == "codex":
        # Avoid the shared background server and use automatic approval review.
        wrapper_args += ["--", "--no-daemon", "--approve-for-me"]
    command = subprocess.list2cmdline(wrapper_args)
    shell = subprocess.list2cmdline([comspec])
    # cmd /k keeps errors visible in the interactive console.
    inner = f'{shell} /d /s /k "{command}"'
    if conemu:
        return f'"{conemu}" -Single -run {inner} -new_console:d:"{root.as_posix()}":t:"{LABELS[name]}"', {}
    return inner, {"creationflags": subprocess.CREATE_NEW_CONSOLE}


def start_team(url, env, commands, *, data_dir=None):
    # Fail closed before starting the server if process inspection is unavailable.
    inspect_agents(commands)

    warning = MaintenanceWarning()
    token = server_session_token(url, warning)
    if not token:
        if _server_listening(url):
            raise RuntimeError(f"The listener at {url} is not ready for team startup.")
        print(f"Starting agentchattr at {url}...", flush=True)
        log_path = (data_dir if data_dir is not None else ROOT / "data") / TEAM_OUTPUT
        server = subprocess.Popen(
            [sys.executable, "-u", str(ROOT / "run.py"), "--capture-server-output", "team",
             "--startup-error-log", str(log_path)],
            cwd=ROOT, env=env, stdin=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        deadline = time.monotonic() + 30
        while not token:
            if server.poll() is not None or time.monotonic() >= deadline:
                raise RuntimeError(f"Server did not become ready. See {log_path}")
            time.sleep(0.5)
            token = server_session_token(url, warning)
        print(f"agentchattr is ready at {url}.")
    else:
        print(f"Reusing the server at {url}")

    conemu = find_conemu(env)
    print(f"Opening agent terminals in {'ConEmu' if conemu else 'separate console windows'}.")
    for name in AGENTS:
        if name in server_registrations(url, token):
            print(f"{LABELS[name]}: already registered with this server; skipped.")
            continue
        print(f"Launching {LABELS[name]}...", flush=True)
        command, process_options = _plan_agent_console(
            name, root=ROOT, python=sys.executable, comspec=env.get("COMSPEC", "cmd.exe"), conemu=conemu,
        )
        console = subprocess.Popen(command, cwd=ROOT, env=env, **process_options)
        # ConEmu hands the tab to the running window and its launcher can exit
        # immediately. Registration is the confirmation in either window mode.
        deadline = time.monotonic() + 15
        while True:
            try:
                if name in server_registrations(url, token):
                    break
            except ConnectionError:
                # Startup already began, so keep polling this child within
                # the original deadline instead of treating it as missing.
                pass
            if (not conemu and console.poll() is not None) or time.monotonic() >= deadline:
                raise RuntimeError(f"Cannot confirm {LABELS[name]} startup. "
                                   "No registration was confirmed on this server. "
                                   "Check its terminal before retrying.")
            time.sleep(1)
        print(f"{LABELS[name]}: started and registered with this server.")
    webbrowser.open(url)
    print("Use @mentions in chat to invite the agents into a conversation.")
    print("Run this launcher again to start only missing agents.")
    return warning.shown


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
