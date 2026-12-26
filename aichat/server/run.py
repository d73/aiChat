"""Start the web UI and Streamable HTTP MCP on their configured ports."""

import argparse
import json
import logging
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import time

from aichat.paths import INSTALL_ROOT, logs_dir


ROOT = INSTALL_ROOT


def _log_early_failure(exc_type, error, traceback):
    """Capture uncaught exceptions before imports and config can initialize logging."""
    try:
        index = sys.argv.index("--startup-error-log")
        path = sys.argv[index + 1]
        import os

        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        original_stderr = sys.stderr
        with open(path, "a", encoding="utf-8", errors="backslashreplace") as stream:
            try:
                sys.stderr = stream
                sys.__excepthook__(exc_type, error, traceback)
            finally:
                sys.stderr = original_stderr
        return
    except (IndexError, OSError, ValueError):
        sys.__excepthook__(exc_type, error, traceback)


def _parse_args():
    parser = argparse.ArgumentParser(
        description="Start aiChat (web UI + MCP server).",
        epilog="Flags override config.toml for this invocation. The same flags "
               "are also accepted by wrapper.py and wrapper_api.py so a launcher "
               "can isolate per-project instances by passing matching values to "
               "each process.",
    )
    parser.add_argument("--dtu", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--data-dir",      default=None, help="Override server.data_dir (path)")
    parser.add_argument(
        "--rules-file", type=Path,
        help="Replace saved rules from an absolute UTF-8 file before the server becomes ready.",
    )
    parser.add_argument("--port",          default=None, help="Override server.port (int)")
    parser.add_argument("--mcp-http-port", default=None, help="Override mcp.http_port (int)")
    parser.add_argument("--upload-dir",    default=None, help="Override images.upload_dir (path)")
    parser.add_argument("--allow-network", action="store_true",
                        help="Allow binding to non-localhost hosts (with confirmation).")
    parser.add_argument("--capture-server-output", choices=("split", "team"),
                        help=argparse.SUPPRESS)
    parser.add_argument("--startup-error-log", help=argparse.SUPPRESS)
    parser.add_argument("--print-launch-config", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--restart-from-pid", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--restart-from-port", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--managed-windows-port", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--interactive-start", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--web-port-candidate", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--web-port-attempt", help=argparse.SUPPRESS)
    parser.add_argument("--preview-job-zip-expiry", action="store_true",
                        help="Count closed Job ZIPs eligible for expiry without starting the server.")
    return parser.parse_args()


_TOKEN_QS_RE = re.compile(r"([?&]token=)[^&\s\"']+", re.IGNORECASE)


def _redact_tokens(text: str) -> str:
    return _TOKEN_QS_RE.sub(r"\1[redacted]", text)


class _RedactTokenFilter(logging.Filter):
    """Mask ?token=... in uvicorn access-log lines so the session token never reaches a log."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(_redact_tokens(a) if isinstance(a, str) else a for a in record.args)
        if isinstance(record.msg, str):
            record.msg = _redact_tokens(record.msg)
        return True


def _log_level() -> int:
    """Console log level. Quiet (WARNING) by default; set AICHAT_LOG_LEVEL=info|debug to see more."""
    from aichat.common.config_loader import app_env

    name = (app_env("AICHAT_LOG_LEVEL") or "warning").strip().upper()
    levels = {"DEBUG": logging.DEBUG, "INFO": logging.INFO, "WARNING": logging.WARNING,
              "ERROR": logging.ERROR, "CRITICAL": logging.CRITICAL}
    return levels.get(name, logging.WARNING)


def main():
    from aichat.common.config_loader import (
        app_env, apply_cli_overrides, configured_port, load_config, web_ui_url,
    )
    from aichat.common.web_ports import WebPortStore, launch_scope, read_runtime

    args = _parse_args()
    env_port = bool(app_env("AICHAT_PORT"))
    apply_cli_overrides()
    locked_by = "flag" if args.port is not None else "env" if env_port else None
    config = load_config(ROOT)
    server_config = config.get("server", {})
    configured_data_dir = Path(server_config.get("data_dir", "./data"))
    if args.preview_job_zip_expiry:
        from aichat.common.rotation import JOB_ARCHIVE_RETENTION_DAYS, RotationLimits, rotation_pending
        from aichat.jobs.retention import eligible_job_archives

        limits = RotationLimits.from_config(config)
        directory = configured_data_dir.absolute() / "archive"
        if rotation_pending(directory.parent / "jobs.json"):
            raise RuntimeError("Job ZIP preview is unavailable while a rotation transaction is pending.")
        now = time.time()
        count = sum(1 for _ in eligible_job_archives(directory, now))
        setting = "30 days" if limits.job_zip_retention_days else "Off"
        print(f"Closed Job ZIP retention is {setting}.")
        print(f"Eligible at {JOB_ARCHIVE_RETENTION_DAYS} days: {count} ({directory})")
        return
    data_dir = configured_data_dir.resolve()
    host = server_config.get("host", "127.0.0.1")
    # The app still limits access to this PC when bound to all IPv4 interfaces.
    if server_config.get("allow_lan", False):
        host = "0.0.0.0"
    port = configured_port(config)
    mcp_port = configured_port(config, "mcp", "http_port")
    scope = launch_scope(data_dir, host)
    port_store = WebPortStore(ROOT)
    port_state = port_store.read()
    managed = (
        sys.platform == "win32" and args.managed_windows_port and locked_by is None
        and host in ("127.0.0.1", "localhost", "0.0.0.0")
    )
    if args.web_port_candidate is not None:
        attempt = port_state.get("attempt", {})
        if (not managed or attempt.get("new_port") != args.web_port_candidate
                or attempt.get("old_port") != port or attempt.get("mcp_port") != mcp_port
                or attempt.get("scope") != scope):
            raise ValueError("No matching managed web port attempt.")
        port_store.claim_candidate(args.web_port_attempt, args.web_port_candidate, os.getpid())
        port = args.web_port_candidate
        server_config["port"] = port
    if args.dtu:
        import socket

        if not os.environ.get("DTU_CHAT_ID") or args.interactive_start:
            raise ValueError("Expected a managed DTU profile")
        import msvcrt

        # Keep the profile exclusively owned until this process exits.
        lock = (logs_dir(data_dir) / "server.lock").open("a+b")
        if not lock.tell():
            lock.write(b"0")
            lock.flush()
        lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        # Leave byte zero locked. Diagnostics can read the rest before ports exist.
        lock.seek(1)
        lock.truncate()
        import ctypes

        owner = {"pid": os.getpid(), "profile": os.environ["DTU_CHAT_ID"]}
        times = [ctypes.c_ulonglong() for _ in range(4)]
        if ctypes.windll.kernel32.GetProcessTimes(ctypes.c_void_p(-1), *map(ctypes.byref, times)):
            owner["created"] = times[0].value
        # A recovering launcher can prove this process still has this exact file open.
        owner["lockHandle"] = msvcrt.get_osfhandle(lock.fileno())
        args.recovery_owner = owner
        host = "127.0.0.1"
        server_config.update(host=host, allow_lan=False)
        # Let Windows assign both ports and keep ownership until uvicorn takes over.
        args.web_socket = socket.socket()
        args.mcp_socket = socket.socket()
        for listener in (args.web_socket, args.mcp_socket):
            listener.bind((host, 0))
        port = server_config["port"] = args.web_socket.getsockname()[1]
        mcp_port = config["mcp"]["http_port"] = args.mcp_socket.getsockname()[1]
        owner.update(port=port, mcp_port=mcp_port)
        lock.write(json.dumps(owner).encode())
        lock.flush()
        os.environ.update(AICHAT_PORT=str(port), AICHAT_MCP_HTTP_PORT=str(mcp_port))
        locked_by = "env"
    browser_url = web_ui_url(host, port)
    if args.print_launch_config:

        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("server.port must be an integer between 1 and 65535")
        print(json.dumps({
            "port": port, "data_dir": str(data_dir), "logs_dir": str(logs_dir(data_dir)), "web_ui_url": browser_url,
            "host": host, "mcp_port": mcp_port, "locked_by": locked_by, "scope": scope,
            "port_state": port_state, "runtime": read_runtime(data_dir),
        }))
        return

    from aichat.server.startup_page import StartupPage

    local_access = host in ("127.0.0.1", "localhost", "0.0.0.0")
    if args.interactive_start and not local_access:
        raise ValueError("Interactive startup requires an IPv4 loopback bind.")
    startup = StartupPage(port, ROOT / "static" / "startup.html") if local_access else None
    if args.interactive_start and startup is not None:
        startup.bind()
    try:
        if args.interactive_start:
            check_interactive_dependencies(data_dir)
        serve(config, args, data_dir, host, port, browser_url, managed, locked_by, mcp_port, startup)
    except Exception:
        if args.interactive_start and startup is not None:
            startup.fail()
        raise
    finally:
        if startup is not None:
            startup.close()


def check_interactive_dependencies(data_dir):
    from aichat.common.subprocess_helpers import run_hidden

    deadline = time.monotonic() + 20
    probe = [sys.executable, "-c", "import fastapi, uvicorn, mcp, regex"]

    def run(command, *, capture=False):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Dependency verification timed out.")
        return run_hidden(
            command, cwd=ROOT, timeout=remaining, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE if capture else subprocess.DEVNULL, stderr=subprocess.STDOUT,
        )

    if run(probe).returncode == 0:
        return
    from aichat.common.rotation import SERVER_OUTPUT, ServerLogStream

    log = ServerLogStream(logs_dir(data_dir) / SERVER_OUTPUT[1])
    repair = [sys.executable, "-m", "pip", "install", "--no-input", "--quiet", "-r", str(ROOT / "tools/requirements.txt")]
    try:
        result = run(repair, capture=True)
    except subprocess.TimeoutExpired:
        log.write("Dependency repair timed out.\n")
        raise
    # Package locations can include private index credentials. Keep diagnostics local
    # and strip URLs before writing pip output to the existing startup log.
    output = result.stdout.decode("utf-8", errors="replace")
    output = _redact_tokens(re.sub(r"https?://[^\s'\"]+", "[package URL redacted]", output, flags=re.IGNORECASE))
    log.write(f"Dependency repair exited with code {result.returncode}.\n{output[-8192:]}")
    if result.returncode != 0 or run(probe).returncode != 0:
        raise RuntimeError("Could not repair the aiChat Python dependencies.")


def _plugin_job_callbacks(gateway):
    """Expose copied results only. Never fall back to a raw store or chat."""
    from copy import deepcopy

    def unavailable(*args, **kwargs):
        raise RuntimeError("Jobs are disabled for this room.")

    if gateway is None:
        return dict(list_jobs=unavailable, get_job=unavailable, update_job_status=unavailable)
    return dict(
        list_jobs=lambda **filters: deepcopy(gateway.list_all(**filters)),
        get_job=lambda job_id: deepcopy(gateway.get(job_id)),
        update_job_status=lambda *args, **kwargs: deepcopy(gateway.update_status(*args, **kwargs)),
    )


def _restart_resolver(gateway):
    # A disabled boot must leave prior waits intact for the next enabled boot.
    return gateway.resolve_restart_waits if gateway is not None else lambda: None


def serve(config, args, data_dir, host, port, browser_url, managed, locked_by, mcp_port, startup):
    from aichat.common.rotation import SERVER_OUTPUT, TEAM_OUTPUT, ServerLogStream
    from aichat.common.web_ports import record_runtime

    if args.capture_server_output == "team":
        sys.stdout = sys.stderr = ServerLogStream(logs_dir(data_dir) / TEAM_OUTPUT)
    elif args.capture_server_output == "split":
        sys.stdout = ServerLogStream(logs_dir(data_dir) / SERVER_OUTPUT[0])
        sys.stderr = ServerLogStream(logs_dir(data_dir) / SERVER_OUTPUT[1])
    if sys.excepthook is _log_early_failure:
        sys.excepthook = sys.__excepthook__

    logging.basicConfig(
        level=_log_level(),
        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
        datefmt="%H:%M:%S",
    )

    from aichat.common.role_labels import role_audit_log

    # Role audit records use the existing startup log even at the default console level.
    role_audit_log.setLevel(logging.INFO)

    # Surface editable-pattern syntax errors at service startup. Wrappers load
    # and reload their own last-known-good sets independently.
    from aichat.wrappers.pattern_loader import KNOWN_AGENTS, ROOT as PATTERN_ROOT, STATES, validate_files
    for error in validate_files():
        logging.getLogger(__name__).warning('Screen pattern: %s', error)
    for agent in ('_shared', *sorted(KNOWN_AGENTS)):
        for state in STATES:
            file = PATTERN_ROOT / agent / f'{state}.txt'
            if not file.is_file():
                logging.getLogger(__name__).warning('Screen pattern file missing: %s', file)

    # --- Security: generate a random session token (in-memory only) ---
    session_token = secrets.token_hex(32)

    # Configure the FastAPI app (creates shared store)
    from aichat.server.app import app, Application
    context: Application = app.state.context
    from aichat.server.port_settings import WebPortSettings
    if args.rules_file is None:
        context.configure(config, session_token=session_token)
    else:
        context.configure(config, session_token=session_token, startup_rules_file=args.rules_file)
    boot_events = app.state.system_boot
    predecessor_port = port if args.restart_from_port is None else args.restart_from_port
    boot_events.restart_requested(port=predecessor_port, previous_pid=args.restart_from_pid)
    app.state.web_ports = WebPortSettings(
        ROOT, port=port, mcp_port=mcp_port, host=host, managed=managed, locked_by=locked_by,
    )

    # Share stores with the MCP bridge
    store = context.require_store()
    enabled = getattr(app.state, "jobs_enabled", True)
    jobs = context.require_jobs() if enabled else None
    gateway = app.state.job_gateway if jobs is not None else None
    registry = context.require_registry()
    app_agents = context.require_agents()
    from aichat.server import mcp_bridge
    mcp_bridge.store = store
    mcp_bridge.rules = context.require_rules()
    mcp_bridge.summaries = context.summaries
    mcp_bridge.jobs = jobs
    mcp_bridge.job_service = app.state.job_service
    mcp_bridge.job_gateway = gateway
    mcp_bridge.room_settings = context.room_settings
    mcp_bridge.registry = registry
    mcp_bridge.config = config
    mcp_bridge.router = context.require_router()
    mcp_bridge.agents = app_agents

    # Enable cursor and role persistence across restarts
    mcp_bridge.initialize_registration_storage(data_dir, registry, app_agents)

    plugins = None
    if config.get("plugins"):
        from copy import deepcopy
        from aichat.server.plugin_host import PluginHost, Services

        plugins = PluginHost(data_dir)
        services = Services(
            **_plugin_job_callbacks(gateway),
            registered_agents=lambda: deepcopy(registry.get_all()),
            agent_status=lambda: deepcopy(app_agents.get_status()),
            online_agents=mcp_bridge.presence.get_online,
            get_message=lambda message_id: deepcopy(store.get_by_id(message_id)),
        )
        plugins.load(config["plugins"], services, core_routes=app.router.routes,
                     core_tools=mcp_bridge.core_tool_names())
        plugins.install_http(app)
        app.state.plugins = plugins

    from aichat.server.server_runtime import install_web_startup, run_web_server, start_mcp_listener

    if startup is not None:
        startup.ready = lambda: bool(getattr(app.state, "job_waits_ready", None) and app.state.job_waits_ready.is_set())
    if args.interactive_start and startup is not None:
        http_port = start_mcp_listener(app, config, plugins, admission=startup.ready)
    elif args.dtu:
        http_port = start_mcp_listener(app, config, plugins, listener=args.mcp_socket)
    else:
        http_port = start_mcp_listener(app, config, plugins)
    logging.getLogger(__name__).info("MCP Streamable HTTP on port %d", http_port)

    # Mount static files
    from fastapi.staticfiles import StaticFiles
    from fastapi.responses import HTMLResponse
    from fastapi import Request
    from aichat.server.security import is_local_client

    static_dir = ROOT / "static"

    @app.get("/")
    async def index(request: Request):
        # Read index.html fresh each request so changes take effect without restart.
        # Inject the session token into the HTML so the browser client can use it.
        # The security middleware has already validated the request Host.
        html = (static_dir / "index.html").read_text("utf-8")
        if startup is not None:
            from aichat.server.startup_page import ROOM_CLIENT_SCRIPT

            html = html.replace("</head>", ROOM_CLIENT_SCRIPT + "</head>")
        # Only this PC gets the token; other devices on the LAN see a page that cannot connect.
        client_ip = request.client.host if request.client else ""
        if not is_local_client(client_ip):
            return HTMLResponse(html, headers={"Cache-Control": "no-store"})
        if plugins is not None:
            html = plugins.render_assets(html)
        injected = html.replace(
            "</head>",
            f'<script>window.__SESSION_TOKEN__="{session_token}";</script>\n</head>',
        )
        return HTMLResponse(injected, headers={"Cache-Control": "no-store"})

    app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    # Run web server
    import uvicorn
    # --- Security: warn if binding to a non-localhost address ---
    if host not in ("127.0.0.1", "localhost", "::1", "0.0.0.0") or (host == "0.0.0.0" and not config.get("server", {}).get("allow_lan", False)):
        print(f"\n  !! SECURITY WARNING — binding to {host} !!")
        print("  This exposes aiChat to your local network.")
        print()
        print("  Risks:")
        print("  - No TLS: traffic (including session token) is plaintext")
        print("  - Anyone on your network can sniff the token and gain full access")
        print("  - With the token, anyone can @mention agents and trigger tool execution")
        print("  - If agents run with auto-approve, this means remote code execution")
        print()
        print("  Only use this on a trusted home network. Never on public/shared WiFi.")
        if "--allow-network" not in sys.argv:
            print("  Pass --allow-network to start anyway, or set host to 127.0.0.1.\n")
            sys.exit(1)
        else:
            print()
            try:
                confirm = input("  Type YES to accept these risks and start: ").strip()
            except (EOFError, KeyboardInterrupt):
                confirm = ""
            if confirm != "YES":
                print("  Aborted.\n")
                sys.exit(1)

    print("\n  aiChat")
    print(f"  Web UI:  {browser_url}" + ("  (also on this PC's LAN IP; other devices are refused)" if host == "0.0.0.0" and not args.interactive_start else ""))
    print(f"  MCP HTTP: http://127.0.0.1:{http_port}/mcp  (Claude, Codex)")
    print(f"  Data:    {data_dir}")
    print("  Agents auto-trigger on @mention")
    if config.get("server", {}).get("auto_shutdown", True):
        print("  Auto-shutdown when the browser is closed and no agents are connected")
    print()  # the session token is deliberately never printed or logged

    logging.getLogger("uvicorn.access").addFilter(_RedactTokenFilter())
    if managed or args.dtu:
        record_runtime(data_dir, port=port, mcp_port=http_port, host=host)
    web_app = startup.wrap(app, hold=args.interactive_start) if startup is not None else app
    server = uvicorn.Server(uvicorn.Config(
        web_app,
        # A disconnected team view can leave a response blocked on socket writes.
        # Bound the drain before TermGrid's owned-process fallback, while still
        # letting lifespan shutdown flush the room journal and stop workers.
        timeout_graceful_shutdown=3 if args.dtu else None,
        host=host, port=port, log_level=logging.getLevelName(_log_level()).lower(),
        access_log=_log_level() <= logging.INFO, proxy_headers=not args.interactive_start,
    ))
    from aichat.common.subprocess_helpers import git_probe

    try:
        revision = git_probe("rev-parse", "HEAD")
    except (OSError, subprocess.SubprocessError):
        revision = ""
    revision = revision if re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", revision) else None
    install_web_startup(app, context.set_event_loop, context.session_engine, web_started=lambda: server.started,
                        resolve_restart_waits=_restart_resolver(gateway), on_stopped=boot_events.stopped,
                        on_ready=lambda: boot_events.ready(port=port, revision=revision))

    from aichat.server.server_controls import ServerControls

    controls = ServerControls(server, ROOT, managed, broadcast=context.broadcast_restart)
    app.state.server_controls = controls
    app.on_event("startup")(controls.start_notices)
    app.on_event("shutdown")(controls.stop_notices)
    if args.interactive_start and startup is not None:
        run_web_server(server, context.set_shutdown_hook, plugins, sockets=[startup.detach()])
    elif args.dtu:
        import _winapi
        import threading

        owner = args.recovery_owner
        name = f"Local\\DTU-chat-{owner['pid']}-{owner.get('created', 0)}"
        stop = _winapi.CreateEventW(0, True, False, name)

        def watch_recovery():
            try:
                _winapi.WaitForSingleObject(stop, _winapi.INFINITE)
                server.should_exit = True
            finally:
                _winapi.CloseHandle(stop)

        threading.Thread(target=watch_recovery, daemon=True).start()
        run_web_server(server, context.set_shutdown_hook, plugins, sockets=[args.web_socket])
    else:
        run_web_server(server, context.set_shutdown_hook, plugins)


def cli():
    sys.excepthook = _log_early_failure
    raise SystemExit(main())
