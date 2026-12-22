"""Agent wrapper - runs the real interactive CLI with auto-trigger on @mentions.

Usage:
    python scripts/wrapper.py claude
    python scripts/wrapper.py codex
    python scripts/wrapper.py gemini
    python scripts/wrapper.py kimi
    python scripts/wrapper.py qwen

Cross-platform:
  - Windows: injects keystrokes via Win32 WriteConsoleInput (wrapper_windows.py)
  - Mac/Linux: injects keystrokes via tmux send-keys (wrapper_unix.py)

How it works:
  1. Starts the agent CLI in an interactive terminal.
  2. Watches the queue file in the background for @mentions from the chat room.
  3. When triggered, injects "use mcp to read #channel - you're mentioned, take appropriate action and respond".
  4. The agent picks up the prompt as if the user typed it.
"""

import json
import os
import re
import shutil
import sys
import threading
import time
from pathlib import Path

from aichat.paths import INSTALL_ROOT

from aichat.jobs.wake_queue import dispatch_managed, take_trigger
from aichat.common.config_loader import configured_port
from aichat.common.chat_ids import sanitize_chat_id
from aichat.common.role_labels import validate_role_label
from aichat.wrappers.wrapper_mcp import (
    SERVER_NAME as SERVER_NAME,
    VALID_INJECT_MODES as _VALID_INJECT_MODES,
    _write_json_mcp_settings as _write_json_mcp_settings,
    apply_mcp_inject as _apply_mcp_inject,
    get_server_url as _get_server_url,
    resolve_mcp_inject as _resolve_mcp_inject,
)

ROOT = INSTALL_ROOT

STARTUP_COLORS = {
    "black": "#000000",
    "blue": "#0000ff",
    "cyan": "#00ffff",
    "green": "#008000",
    "magenta": "#ff00ff",
    "orange": "#ffa500",
    "purple": "#800080",
    "red": "#ff0000",
    "white": "#ffffff",
    "yellow": "#ffff00",
}


def _resolve_activity_profile(agent: str, agent_cfg: dict) -> str:
    """Read the exact configured pattern directory name; blank uses shared rules."""
    from aichat.wrappers.pattern_loader import is_profile_name

    profile = agent_cfg.get("activity_profile", "")
    if profile != "" and not is_profile_name(profile):
        raise ValueError(f"[agents.{agent}] activity_profile must be a lowercase pattern directory name")
    return profile


def _ensure_gemini_folder_trusted(project_dir: Path) -> None:
    """Add project_dir as TRUST_FOLDER in ~/.gemini/trustedFolders.json.

    Gemini CLI blocks ALL MCPs (including system-settings ones) for untrusted
    folders. A more-specific TRUST_FOLDER entry overrides any parent-level
    DO_NOT_TRUST rule, so we always write the exact cwd we're launching in.
    Respects GEMINI_CLI_TRUSTED_FOLDERS_PATH env override if set.
    """
    trusted_path_env = os.environ.get("GEMINI_CLI_TRUSTED_FOLDERS_PATH", "")
    if trusted_path_env:
        trusted_file = Path(trusted_path_env)
    else:
        trusted_file = Path.home() / ".gemini" / "trustedFolders.json"

    try:
        data: dict = {}
        if trusted_file.exists():
            try:
                data = json.loads(trusted_file.read_text("utf-8"))
            except Exception:
                data = {}

        folder_key = str(project_dir)
        if data.get(folder_key) == "TRUST_FOLDER":
            return  # already trusted — nothing to do

        data[folder_key] = "TRUST_FOLDER"
        trusted_file.parent.mkdir(parents=True, exist_ok=True)
        trusted_file.write_text(json.dumps(data, indent=2) + "\n", "utf-8")
        print(f"  Trusted folder for Gemini MCPs: {folder_key}")
    except Exception as exc:
        print(f"  Warning: could not update Gemini trusted folders: {exc}")


def _build_provider_launch(
    agent: str,
    agent_cfg: dict,
    instance_name: str,
    data_dir: Path,
    proxy_url: str | None,
    extra_args: list[str],
    env: dict[str, str],
    *,
    token: str = "",
    mcp_cfg: dict | None = None,
    project_dir: Path | None = None,
    resolved_command: str | None = None,
) -> tuple[list[str], dict[str, str], dict[str, str], Path | None]:
    """Return provider-specific launch args/env/inject_env/settings_path.

    inject_env: env vars that must propagate INTO the agent process.  On
    Mac/Linux these are prefixed onto the tmux command via ``env VAR=val``
    because subprocess.run(env=...) only affects the tmux client binary.
    On Windows they are simply merged into the Popen env dict.
    """
    configured_args = agent_cfg.get("args", [])
    if not isinstance(configured_args, list) or not all(isinstance(arg, str) for arg in configured_args):
        raise ValueError(f"[agents.{agent}] args must be a list of strings")
    if (sys.platform == "win32" and resolved_command and
            Path(resolved_command).suffix.lower() in {".cmd", ".bat"} and
            any(any(ch in '&|<>^%!"(),;=\r\n' or ord(ch) < 32 for ch in arg)
                for arg in configured_args)):
        raise ValueError(f"[agents.{agent}] args contain unsafe characters for a Windows batch launcher")
    inject_cfg = _resolve_mcp_inject(agent, agent_cfg)
    mcp_args, inject_env, settings_path = _apply_mcp_inject(
        inject_cfg, instance_name, data_dir, proxy_url,
        token=token, mcp_cfg=mcp_cfg, project_dir=project_dir,
    )

    launch_args = [*mcp_args, *configured_args, *extra_args]
    launch_env = dict(env)

    return launch_args, launch_env, inject_env, settings_path


class NameInUseError(RuntimeError):
    """A requested identity is still held by another registration."""


def _register_instance(server_port: int, base: str, label: str | None = None,
                       name: str | None = None, *, role: str | None = None,
                       color: str | None = None) -> dict:
    import urllib.error
    import urllib.request

    if name is not None:
        requested_name = name.strip()
        name = sanitize_chat_id(requested_name)
        if label is None and name != requested_name:
            label = requested_name
    registration = {"base": base, "label": label}
    if name is not None:
        registration["name"] = name
    if role is not None:
        registration["role"] = role
    if color is not None:
        registration["color"] = color
    if os.environ.get("TERMGRID_BRIDGE_PORT") or os.environ.get("TERMGRID_BRIDGE_TOKEN"):
        # Mark activity unknown before registration makes the instance visible.
        registration["activity_known"] = False
    reg_body = json.dumps(registration).encode()
    reg_req = urllib.request.Request(
        f"http://127.0.0.1:{server_port}/api/register",
        method="POST",
        data=reg_body,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(reg_req, timeout=5) as reg_resp:
            result = json.loads(reg_resp.read())
    except urllib.error.HTTPError as exc:
        try:
            detail = json.loads(exc.read()).get('error', str(exc))
        except (ValueError, AttributeError):
            detail = str(exc)
        if exc.code == 409 and name is not None and detail == f"Name already in use: {name}":
            raise NameInUseError(detail) from exc
        raise RuntimeError(detail) from exc
    error = None
    if name is not None and result.get("name") != name:
        error = "Server did not assign the requested name"
    elif role is not None and result.get("role") != role:
        error = "Server did not apply the requested startup role"
    elif color is not None and result.get("color") != color:
        error = "Server did not apply the requested startup color"
    if error:
        # An older server may ignore registration fields it does not know.
        try:
            _retire_registration(server_port, result["name"], result["token"])
        except Exception:
            pass
        raise RuntimeError(f"{error}; update and restart aiChat")
    return result


def _register_at_startup(server_port, base, label, name, timeout=40, *, role=None, color=None):
    """Allow window-close grace, forced shutdown, and the identity lease to expire."""
    deadline = time.monotonic() + timeout
    announced = False
    while True:
        try:
            return _register_instance(server_port, base, label, name, role=role, color=color)
        except NameInUseError:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            if not announced:
                print(f"  Name {sanitize_chat_id(name)} is in use. Retrying for up to {timeout:g} seconds...", flush=True)
                announced = True
            time.sleep(min(1, remaining))


def _retire_registration(server_port: int, name: str, token: str) -> bool:
    """Best-effort retirement using at most two short loopback requests."""
    import urllib.error
    import urllib.request

    request = urllib.request.Request(
        f"http://127.0.0.1:{server_port}/api/deregister/{name}",
        method="POST",
        data=b"",
        headers=_auth_headers(token),
    )
    deadline = time.monotonic() + 5
    for attempt in range(2):
        timeout = min(2.5, deadline - time.monotonic())
        if timeout <= 0:
            return False
        try:
            urllib.request.urlopen(request, timeout=timeout).close()
            return True
        except urllib.error.HTTPError as exc:
            exc.close()
            if exc.code != 503:
                return False
            if attempt == 0:
                print("  Registration retirement returned HTTP 503. Retrying once.")
            else:
                print("  Registration retirement still unavailable (HTTP 503).")
        except Exception:
            return False
    return False


def _auth_headers(token: str, *, include_json: bool = False) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}"}
    if include_json:
        headers["Content-Type"] = "application/json"
    return headers


# ---------------------------------------------------------------------------
# Queue watcher
# ---------------------------------------------------------------------------

def _notify_recovery(data_dir: Path, agent_name: str):
    """Write a flag file that the server picks up and broadcasts as a system message."""
    try:
        flag = data_dir / f"{agent_name}_recovered"
        flag.write_text(agent_name, "utf-8")
    except Exception:
        pass


_IDENTITY_HINT = (
    " (If this is a multi-instance session, reclaim your previous identity from "
    "your context window, NOT from the chat history before responding. If you "
    "didn't have one, tell the user to give you a name by clicking your status "
    "pill at the top.)"
)


def _needs_identity_hint(registration: dict, requested_name: str | None) -> bool:
    """Only unnamed secondary instances need the legacy recovery prompt."""
    return registration.get("slot", 1) > 1 and not requested_name


def _fetch_role(server_port: int, agent_name: str) -> str:
    """Fetch this agent's role from the server status endpoint."""
    try:
        import urllib.request
        req = urllib.request.Request(f"http://127.0.0.1:{server_port}/api/roles")
        with urllib.request.urlopen(req, timeout=3) as resp:
            roles = json.loads(resp.read())
        return roles.get(agent_name, "")
    except Exception:
        return ""


def _fetch_active_rules(server_port: int, token: str = "") -> dict | None:
    """Fetch active rules from the server."""
    try:
        import urllib.request
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        req = urllib.request.Request(f"http://127.0.0.1:{server_port}/api/rules/active", headers=headers)
        with urllib.request.urlopen(req, timeout=3) as resp:
            return json.loads(resp.read())
    except Exception:
        return None


def _report_rule_sync(server_port: int, agent_name: str, epoch: int, token: str = ""):
    """Report that this agent has seen rules at the given epoch."""
    try:
        import urllib.request
        body = json.dumps({"epoch": epoch}).encode()
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(
            f"http://127.0.0.1:{server_port}/api/rules/agent_sync/{agent_name}",
            method="POST",
            data=body,
            headers=headers,
        )
        urllib.request.urlopen(req, timeout=3)
    except Exception:
        pass


def _exchange_mention_recovery(port, name, token, identity, attempts, ready, reserved_id):
    import urllib.request

    body = json.dumps({"mention_recovery": {
        "identity_id": identity, "attempts": attempts, "ready": ready, "reserved_id": reserved_id,
    }}).encode()
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/heartbeat/{name}",
        method="POST", data=body, headers=_auth_headers(token, include_json=True),
    )
    with urllib.request.urlopen(request, timeout=3) as response:
        result = json.loads(response.read())
    return result.get("mention_wake"), result.get("mention_pending") is True


def _queue_watcher(get_identity_fn, inject_fn, *, is_multi_instance: bool = False, trigger_flag=None,
                   server_port: int | None = None, get_token_fn=None, refresh_interval: int = 10,
                   get_identity_id_fn=None, input_ready=None, managed=False, chat_ready=None):
    """Poll queue file and inject an MCP read task when triggered."""
    if server_port is None:
        server_port = configured_port({})

    first_mention = True
    last_rules_revision = None
    trigger_count = 0
    recovery_identity = None
    attempts = {}
    followup = None
    pending_followup = False
    next_recovery_poll = 0
    last_injection = float("-inf")
    while True:
        try:
            name, queue_file = get_identity_fn()
            identity_id = get_identity_id_fn() if get_identity_id_fn else ""
            if attempts and get_token_fn and identity_id == recovery_identity and time.monotonic() >= next_recovery_poll:
                next_recovery_poll = time.monotonic() + 5
                try:
                    _, pending_followup = _exchange_mention_recovery(
                        server_port, name, get_token_fn(), identity_id, list(attempts.values()), False, None,
                    )
                except (OSError, ValueError):
                    pass
                else:
                    attempts.clear()
                    next_recovery_poll = 0
            direct_only = managed and (input_ready is None or not input_ready())
            if managed and (not identity_id or (direct_only and not (chat_ready and chat_ready()))):
                time.sleep(.25)
                continue
            entry = (take_trigger(queue_file, identity_id, managed=True, direct_only=direct_only)
                     if managed else take_trigger(queue_file, identity_id))
            if identity_id and get_token_fn and get_identity_id_fn:
                if recovery_identity != identity_id:
                    recovery_identity = identity_id
                    attempts.clear()
                    followup = None
                    pending_followup = False
                    next_recovery_poll = 0
                now = time.monotonic()
                ready = input_ready is not None and entry is None and now - last_injection >= 3 and input_ready()
                if entry is None and now >= next_recovery_poll and (attempts or (ready and (pending_followup or followup))):
                    next_recovery_poll = now + 5
                    try:
                        recovered, pending_followup = _exchange_mention_recovery(
                            server_port, name, get_token_fn(), identity_id,
                            list(attempts.values()), ready, followup["message_id"] if followup else None,
                        )
                    except (OSError, ValueError):
                        pass  # Keep queued reports for the next exchange.
                    else:
                        attempts.clear()
                        if ready:
                            followup = recovered
                            if followup and input_ready is not None and input_ready() and get_identity_id_fn() == identity_id:
                                entry, followup = {**followup, "mention_followup": True}, None
            if entry is not None:
                is_followup = entry.get("mention_followup") is True
                # Signal activity before injecting, including while the CLI is thinking.
                if trigger_flag is not None:
                    trigger_flag[0] = True
                if not is_followup and not (managed and "human_message_id" in entry):
                    time.sleep(0.5)

                channel = entry.get("channel", "general")
                job_id = entry.get("job_id")
                custom_prompt = entry.get("prompt")
                direct = managed and "human_message_id" in entry and entry.get("text") and not custom_prompt
                if direct:
                    target = f"job_id={job_id}" if job_id else f"#{channel}"
                    receipt = next(iter(entry.get("receipts", [])), None)
                    delivery_id = f"chat-{receipt}" if receipt else f"chat-{job_id or 0}-{entry['human_message_id']}"
                    prompt = (f"aiChat {target}, message #{entry['human_message_id']}. "
                              f"Use MCP to read context and respond in {target}.\n{entry['text']}")
                elif isinstance(custom_prompt, str) and custom_prompt.strip():
                    prompt = custom_prompt.strip()
                elif entry.get("kind") == "suggestion_accepted" and job_id:
                    prompt = f"use mcp to read job_id={job_id} - your suggestion was accepted, take appropriate action and respond"
                elif job_id:
                    prompt = f"use mcp to read job_id={job_id} - you're mentioned in a job thread, take appropriate action and respond"
                elif is_followup:
                    message_id = entry["message_id"]
                    since_id = message_id - 1 or -1
                    prompt = (
                        f"use mcp to read #{channel} - you're mentioned in message #{message_id}, take appropriate action and respond. "
                        f"If the default read does not include that message, use chat_read for #{channel} with since_id={since_id}."
                    )
                else:
                    prompt = f"use mcp to read #{channel} - you're mentioned, take appropriate action and respond"

                # Use current identity (may have changed via rename)
                current_name, _ = get_identity_fn()
                role = _fetch_role(server_port, current_name)
                if role:
                    prompt += f"\n\nROLE: {role}"

                # Smart rules injection: first trigger, epoch change, or periodic refresh
                _token = get_token_fn() if get_token_fn else ""
                rules_data = _fetch_active_rules(server_port, _token)
                rules_revision = None
                trigger_count += 1
                if rules_data:
                    # Use server-side refresh_interval (live from settings UI)
                    ri = rules_data.get("refresh_interval", refresh_interval)
                    revision = rules_data["epoch"], tuple(rules_data.get("audience", ()))
                    need_inject = revision != last_rules_revision or (ri > 0 and trigger_count % ri == 0)
                    if need_inject:
                        if rules_data["rules"]:
                            rules_text = "; ".join(rules_data["rules"])
                            prompt += f"\n\nRULES:\n{rules_text}"
                        elif last_rules_revision is not None:
                            prompt += "\n\nRULES:\nNo active rules apply."
                        rules_revision = revision

                if first_mention and is_multi_instance:
                    prompt += _IDENTITY_HINT
                    first_mention = False
                # Flatten to single line — multi-line text triggers paste
                # detection in CLIs (Claude Code shows "[Pasted text +N]")
                # which can break injection of long session prompts
                accepted = False
                unconfirmed = False
                try:
                    if managed and (get_identity_id_fn is None or get_identity_id_fn() != identity_id):
                        continue
                    if managed:
                        delivered = dispatch_managed(queue_file, identity_id, entry, lambda: (
                            inject_fn(prompt, delivery_id=delivery_id) if direct else inject_fn(prompt)
                        ))
                    else:
                        delivered = inject_fn(prompt.replace("\n", " "))
                except Exception as exc:
                    unconfirmed = True
                    from aichat.common.pty_bridge import prompt_delivery_diagnostic

                    # A lost acknowledgement can follow a successful paste.
                    stage, reason, exception_type = prompt_delivery_diagnostic(exc)
                    print("  [wrapper] Prompt delivery was not confirmed; check the agent before resending. "
                          f"(stage={stage}, reason={reason}, exception={exception_type})", flush=True)
                else:
                    accepted = delivered is not False
                    # tmux reports unconfirmed delivery with False instead of raising.
                    if accepted and rules_revision is not None:
                        last_rules_revision = rules_revision
                        _report_rule_sync(server_port, current_name, rules_revision[0], _token)
                last_injection = time.monotonic()
                message_id = entry.get("message_id" if is_followup else "mention_id")
                keys = entry.get("receipts", [])
                # A managed refusal was requeued. An ambiguous managed send is
                # reported for manual recovery without scheduling an automatic wake.
                if (identity_id and get_token_fn and (keys or type(message_id) is int)
                        and (accepted or unconfirmed or not managed)):
                    attempts[(channel, message_id, tuple(keys))] = {
                        "message_id": message_id, "accepted": accepted, "receipts": keys,
                        "final": managed or is_followup or input_ready is None,
                    }
                    next_recovery_poll = 0
        except Exception:
            pass

        time.sleep(1)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def _parse_wrapper_args(agent_names, argv=None):
    import argparse

    def role_label(value):
        try:
            return validate_role_label(value)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(str(exc)) from exc

    def startup_color(value):
        value = value.lower()
        if value in STARTUP_COLORS:
            return STARTUP_COLORS[value]
        if re.fullmatch(r"hex:[0-9a-f]{6}", value):
            return "#" + value[4:]
        if re.fullmatch(r"rgb:[0-9]+-[0-9]+-[0-9]+", value):
            channels = [channel.lstrip("0") or "0" for channel in value[4:].split("-")]
            if all(len(channel) <= 3 and int(channel) <= 255 for channel in channels):
                return "#" + "".join(f"{int(channel):02x}" for channel in channels)
        raise argparse.ArgumentTypeError(
            "use a supported color name, hex:0022af, or rgb:0-34-175 (channels 0–255)"
        )

    parser = argparse.ArgumentParser(description="Agent wrapper with chat auto-trigger")
    parser.add_argument("agent", choices=agent_names, help=f"Agent to wrap ({', '.join(agent_names)})")
    parser.add_argument(
        "--inherit-cwd", action="store_true",
        help="Use the wrapper's working directory for the agent and project MCP setup",
    )
    parser.add_argument("--managed-runtime", action="store_true", help="Use TermGrid protocol v1")
    parser.add_argument("--no-restart", action="store_true", help="Do not restart on exit")
    parser.add_argument("--label", type=str, default=None, help="Custom display label")
    parser.add_argument("--name", type=str, default=None, help="Requested name (converted to a lowercase chat ID)")
    parser.add_argument("--role", type=role_label, metavar="ROLE", help="Set the agent's chat role on startup")
    parser.add_argument(
        "--color", type=startup_color, metavar="COLOR",
        help=f"Set the startup color: {', '.join(STARTUP_COLORS)} (case-insensitive), hex:0022af, or rgb:0-34-175",
    )
    # Per-project isolation flags (must match the server's flags so wrappers
    # launched separately connect to the right instance). Values are consumed
    # by apply_cli_overrides() above; listing here so --help shows them.
    parser.add_argument("--data-dir",      default=None, help="Override server.data_dir (path)")
    parser.add_argument("--port",          default=None, help="Override server.port (int)")
    parser.add_argument("--mcp-http-port", default=None, help="Override mcp.http_port (int)")
    parser.add_argument("--upload-dir",    default=None, help="Override images.upload_dir (path)")
    argv = sys.argv[1:] if argv is None else argv
    if "--" in argv:
        separator = argv.index("--")
        args, extra = parser.parse_known_args(argv[:separator])
        return args, extra + argv[separator + 1:]
    return parser.parse_known_args(argv)


def _termgrid_bridge_enabled():
    bridge_port = os.environ.get("TERMGRID_BRIDGE_PORT")
    bridge_token = os.environ.get("TERMGRID_BRIDGE_TOKEN")
    if bridge_port is None and bridge_token is None:
        return False
    if sys.platform != "win32" or not bridge_port or not bridge_token:
        raise RuntimeError("Incomplete or unsupported termgrid PTY bridge configuration")
    if not 1 <= int(bridge_port) <= 65535:
        raise ValueError("TermGrid PTY bridge port must be between 1 and 65535")
    return True


def _prepare_platform_launch(
    *, assigned_name, provider, activity_profile, trigger_flag, set_activity_checker, agent_cfg,
):
    """Select the runner and prepare the arguments unique to its platform."""
    pid_holder = [None]
    options: dict = {"pid_holder": pid_holder}

    if sys.platform == "win32":
        from aichat.wrappers.wrapper_windows import get_activity_checker, run_agent

        options["enter_backend"] = agent_cfg.get("enter_backend", "console_input")

        set_activity_checker(get_activity_checker(
            pid_holder, agent_name=activity_profile, trigger_flag=trigger_flag,
        ))
    else:
        from aichat.wrappers.wrapper_unix import get_activity_checker, run_agent

        session_name = f"aichat-{assigned_name}"
        set_activity_checker(get_activity_checker(
            session_name, trigger_flag=trigger_flag, provider=provider, agent_name=activity_profile,
        ))
        options["session_name"] = session_name

    return run_agent, options


def main():
    import urllib.error
    import urllib.request

    from aichat.common.config_loader import apply_cli_overrides, load_config

    # Apply AICHAT_* overrides (from CLI flags or env) BEFORE loading
    # config so the wrapper connects to the same data_dir/ports as a server
    # launched with matching flags.
    apply_cli_overrides()
    config = load_config(ROOT)
    args, extra = _parse_wrapper_args(list(config.get("agents", {})))

    agent = args.agent
    agent_cfg = config.get("agents", {}).get(agent, {})
    # Ordinary shells also inherit a pane ID. Only bridge credentials and the protocol flag signal agent launch.
    bridged = _termgrid_bridge_enabled()
    if bridged != args.managed_runtime:
        raise ValueError("TermGrid requires a managed protocol connection. Update both applications.")
    if bridged:
        if (not args.inherit_cwd or agent_cfg.get("args")
                or agent_cfg.get("strip_env") or agent not in ("claude", "codex", "antigravity")
                or agent_cfg.get("command", agent) != ("agy" if agent == "antigravity" else agent)):
            raise ValueError("Managed runtime requires a matching TermGrid workspace and recipe options")
        agent_cfg = dict(agent_cfg, mcp_inject="proxy_flag", mcp_transport="http")
    cwd = agent_cfg.get("cwd", ".")
    if args.inherit_cwd:
        project_dir = Path.cwd().resolve()
        cwd = project_dir
    else:
        project_dir = (ROOT / cwd).resolve()
    command = agent_cfg.get("command", agent)
    data_dir = ROOT / config.get("server", {}).get("data_dir", "./data")
    data_dir.mkdir(parents=True, exist_ok=True)
    server_port = configured_port(config)
    mcp_cfg = config.get("mcp", {})

    try:
        inject_cfg = _resolve_mcp_inject(agent, agent_cfg)
        transport = inject_cfg.get("mcp_transport", agent_cfg.get("mcp_transport", "http"))
        server_url = _get_server_url(mcp_cfg, transport)
        activity_profile = _resolve_activity_profile(agent, agent_cfg)
    except ValueError as exc:
        print(f"  Error: {exc}")
        sys.exit(1)
    provider = agent_cfg.get("provider", "")
    inject_mode = inject_cfg.get("mcp_inject", "")
    if inject_mode and inject_mode not in _VALID_INJECT_MODES:
        print(f"  Error: unknown mcp_inject mode '{inject_mode}' for agent '{agent}'.")
        print(f"  Valid modes: {', '.join(sorted(_VALID_INJECT_MODES))}")
        sys.exit(1)
    needs_proxy = inject_mode in ("proxy_flag", "")

    resolved = shutil.which(command)
    if not resolved:
        print(f"  Error: '{command}' not found on PATH.")
        print("  Install it first, then try again.")
        sys.exit(1)
    command = resolved

    try:
        registration = _register_at_startup(
            server_port, agent, args.label, args.name, role=args.role, color=args.color,
        )
    except Exception as exc:
        print(f"  Registration failed ({exc}).")
        print("  Wrapper cannot continue without a registered identity.")
        sys.exit(1)

    assigned_name = registration["name"]
    assigned_token = registration["token"]
    _identity_lock = threading.Lock()
    _identity = {
        "name": assigned_name,
        "queue": data_dir / f"{assigned_name}_queue.jsonl",
        "token": assigned_token,
        "id": registration.get("identity_id", ""),
    }

    def get_identity():
        with _identity_lock:
            return _identity["name"], _identity["queue"]

    def get_token():
        with _identity_lock:
            return _identity["token"]

    def get_identity_id():
        with _identity_lock:
            return _identity["id"]

    proxy = None
    launch_failed = False
    try:
        print(f"  Registered as: {assigned_name} (slot.{registration['base']}.{registration['slot']})")

        proxy_url = None

        if needs_proxy:
            from aichat.wrappers.mcp_proxy import McpIdentityProxy

            upstream_base, _, path = server_url.rpartition("/")
            proxy_path = f"/{path}"

            pending_proxy = McpIdentityProxy(
                upstream_base=upstream_base,
                upstream_path=proxy_path,
                agent_name=assigned_name,
                instance_token=assigned_token,
            )
            if pending_proxy.start() is False:
                print("  Failed to start MCP proxy.")
                sys.exit(1)
            proxy = pending_proxy
            proxy_url = f"{proxy.url}{proxy_path}"

        # Rewrite MCP config when token/name changes (e.g. after 409 re-register).
        # Most CLIs won't re-read mid-session, but the file is correct for next restart.
        def _rewrite_mcp_config(instance_name: str, new_token: str):
            if not inject_mode or needs_proxy:
                return  # proxy-based agents don't have config files to rewrite
            try:
                _apply_mcp_inject(
                    inject_cfg, instance_name, data_dir, proxy_url,
                    token=new_token, mcp_cfg=mcp_cfg,
                    project_dir=project_dir,
                )
            except Exception:
                pass

        def set_runtime_identity(new_name: str | None = None, new_token: str | None = None,
                                 new_identity_id: str | None = None):
            with _identity_lock:
                old_name = _identity["name"]
                old_token = _identity["token"]
                changed = False
                if new_name and new_name != old_name:
                    _identity["name"] = new_name
                    _identity["queue"] = data_dir / f"{new_name}_queue.jsonl"
                    changed = True
                if new_token and new_token != old_token:
                    _identity["token"] = new_token
                    changed = True
                if new_identity_id is not None:
                    _identity["id"] = new_identity_id
                current_name = _identity["name"]
                current_token = _identity["token"]

            if changed and proxy is not None:
                proxy.agent_name = current_name
                proxy.token = current_token
            if changed:
                if new_name and new_name != old_name:
                    print(f"  Identity updated: {old_name} -> {new_name}")
                if new_token and new_token != old_token:
                    print(f"  Session refreshed for @{current_name}")
                _rewrite_mcp_config(current_name, current_token)

            return changed

        queue_file = _identity["queue"]

        strip_vars = {"CLAUDECODE"} | set(agent_cfg.get("strip_env", []))
        env = {k: v for k, v in os.environ.items() if k not in strip_vars}

        # Gemini: ensure the project directory is trusted so MCPs are allowed.
        # Gemini blocks ALL MCPs for untrusted folders — even system-settings ones.
        if provider == "gemini":
            _ensure_gemini_folder_trusted(project_dir)

        launch_args, env, inject_env, mcp_settings_path = _build_provider_launch(
            agent=agent,
            agent_cfg=agent_cfg,
            instance_name=assigned_name,
            data_dir=data_dir,
            proxy_url=proxy_url,
            extra_args=extra,
            env=env,
            token=assigned_token,
            mcp_cfg=mcp_cfg,
            project_dir=project_dir,
            resolved_command=command,
        )

        print(f"  === {assigned_name.capitalize()} Chat Wrapper ===")
        if not needs_proxy:
            print(f"  MCP: direct connect ({inject_mode}) with bearer auth")
            if mcp_settings_path:
                print(f"  Config: {mcp_settings_path}")
        elif proxy_url:
            print(f"  Local MCP proxy: {proxy_url}")
        print(f"  @{assigned_name} mentions auto-inject MCP reads")
        print(f"  Starting {command} in {cwd}...\n")

        def _heartbeat():
            while True:
                current_name, _ = get_identity()
                current_token = get_token()
                url = f"http://127.0.0.1:{server_port}/api/heartbeat/{current_name}"
                try:
                    req = urllib.request.Request(
                        url,
                        method="POST",
                        data=b"",
                        headers=_auth_headers(current_token),
                    )
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        resp_data = json.loads(resp.read())
                    server_name = resp_data.get("name", current_name)
                    if server_name != current_name:
                        set_runtime_identity(server_name)
                except urllib.error.HTTPError as exc:
                    if exc.code == 409:
                        if args.managed_runtime:
                            # Never rebind a running provider's MCP proxy to a new registration.
                            with _identity_lock:
                                _identity["id"] = ""
                            return
                        try:
                            replacement = _register_instance(
                                server_port, agent, args.label, current_name if args.name else None,
                                color=args.color,
                            )
                            set_runtime_identity(replacement["name"], replacement["token"],
                                                 replacement.get("identity_id", ""))
                            _notify_recovery(data_dir, replacement["name"])
                        except Exception:
                            pass
                    time.sleep(5)
                    continue
                except Exception:
                    time.sleep(5)
                    continue

                time.sleep(5)

        _watcher_inject_fn = None
        _watcher_thread = None
        _is_multi_instance = _needs_identity_hint(registration, args.name)
        _trigger_flag = [False]  # shared: queue watcher sets True, activity checker reads
        _refresh_interval = 10  # default; overridden per-trigger by server settings
        watcher_kwargs = {
            "is_multi_instance": _is_multi_instance, "trigger_flag": _trigger_flag,
            "server_port": server_port,
            "get_token_fn": get_token, "refresh_interval": _refresh_interval,
            "get_identity_id_fn": get_identity_id,
        }

        def start_watcher(inject_fn):
            nonlocal _watcher_inject_fn, _watcher_thread
            _watcher_inject_fn = inject_fn
            _watcher_thread = threading.Thread(
                target=_queue_watcher,
                args=(get_identity, inject_fn),
                kwargs=watcher_kwargs,
                daemon=True,
            )
            _watcher_thread.start()

        def _watcher_monitor():
            nonlocal _watcher_thread
            while True:
                time.sleep(5)
                if _watcher_thread and not _watcher_thread.is_alive() and _watcher_inject_fn:
                    _watcher_thread = threading.Thread(
                        target=_queue_watcher,
                        args=(get_identity, _watcher_inject_fn),
                        kwargs=watcher_kwargs,
                        daemon=True,
                    )
                    _watcher_thread.start()
                    current_name, _ = get_identity()
                    _notify_recovery(data_dir, current_name)

        _activity_checker = None
        _ready_sample = None

        def _set_activity_checker(checker):
            nonlocal _activity_checker
            _activity_checker = checker

        def input_ready():
            sample = _ready_sample
            if not sample or sample[0] is not _activity_checker:
                return False
            _, since, observed_at = sample
            return observed_at - since >= 2 and time.monotonic() - observed_at <= 2

        watcher_kwargs["input_ready"] = input_ready
        watcher_kwargs["managed"] = args.managed_runtime
        if args.managed_runtime:
            watcher_kwargs["chat_ready"] = lambda: bool(_activity_checker and _activity_checker.chat_ready())

        def _activity_monitor():
            nonlocal _ready_sample
            last_active = None
            last_known = None
            last_report_time = 0
            last_needs = False
            last_label = None
            REPORT_INTERVAL = 3  # re-send state every 3s while active (keeps server lease fresh)
            while True:
                time.sleep(1)
                checker = _activity_checker
                if not checker:
                    _ready_sample = None
                    continue
                try:
                    active = checker()
                    known = active is not None
                    label = checker.label() if args.managed_runtime else None
                    needs = bool(getattr(checker, "needs_input", lambda: False)())
                    now = time.monotonic()
                    previously_ready = _ready_sample
                    if active is False and not needs and getattr(checker, "input_ready", lambda: False)():
                        since = now
                        if (previously_ready and previously_ready[0] is checker
                                and now - previously_ready[2] <= 2):
                            since = previously_ready[1]
                        _ready_sample = (checker, since, now)
                    else:
                        _ready_sample = None
                    # Send on state change, periodically while active (refresh lease),
                    # or periodically while idle (keep presence alive)
                    IDLE_REPORT_INTERVAL = 8  # keep-alive while idle
                    should_send = (
                        active != last_active
                        or known != last_known
                        or needs != last_needs
                        or label != last_label
                        or ((active or needs) and now - last_report_time >= REPORT_INTERVAL)
                        or (not active and now - last_report_time >= IDLE_REPORT_INTERVAL)
                    )
                    if should_send:
                        current_name, _ = get_identity()
                        current_token = get_token()
                        url = f"http://127.0.0.1:{server_port}/api/heartbeat/{current_name}"
                        report = {"active": active, "activity_known": known, "needs_input": needs}
                        if args.managed_runtime:
                            if checker is not _activity_checker or not get_identity_id():
                                continue
                            report["managed_status"] = label
                            report["runtime_request"] = checker.pending()
                            if known:
                                report["quota_binding"] = checker.state.get("quota_binding")
                        body = json.dumps(report).encode()
                        req = urllib.request.Request(
                            url,
                            method="POST",
                            data=body,
                            headers=_auth_headers(current_token, include_json=True),
                        )
                        resp = urllib.request.urlopen(req, timeout=5)
                        if args.managed_runtime:
                            answer = json.loads(resp.read(32768)).get("runtime_answer")
                            if answer and not checker.resolve(answer):
                                print("  [wrapper] Request changed. Check the TermGrid pane.", flush=True)
                        last_active = active
                        last_known = known
                        last_needs = needs
                        last_label = label
                        last_report_time = now
                except Exception:
                    _ready_sample = None

        standalone = None
        if not bridged:
            run_agent, platform_kwargs = _prepare_platform_launch(
                assigned_name=assigned_name,
                provider=provider,
                activity_profile=activity_profile,
                trigger_flag=_trigger_flag,
                set_activity_checker=_set_activity_checker,
                agent_cfg=agent_cfg,
            )

            run_kwargs: dict = dict(
                command=command,
                extra_args=launch_args,
                cwd=cwd,
                env=env,
                queue_file=queue_file,
                agent=agent,
                no_restart=args.no_restart,
                start_watcher=start_watcher,
                strip_env=list(strip_vars),
                inject_env=inject_env,
                inject_delay=agent_cfg.get("inject_delay", 0.3),
                **platform_kwargs,
            )
            standalone = (run_agent, run_kwargs)

        threading.Thread(target=_heartbeat, daemon=True).start()
        threading.Thread(target=_watcher_monitor, daemon=True).start()
        threading.Thread(target=_activity_monitor, daemon=True).start()
        if standalone is None:
            from aichat.wrappers.managed import run_managed
            run_managed(proxy_url, start_watcher, _set_activity_checker, get_identity_id, server_port)
        else:
            run_agent, run_kwargs = standalone
            run_agent(**run_kwargs)
    except BaseException:
        launch_failed = True
        raise
    finally:
        try:
            with _identity_lock:
                current_name, current_token = _identity["name"], _identity["token"]
            if _retire_registration(server_port, current_name, current_token):
                print(f"  Deregistered {current_name}")
        except Exception:
            pass

        if proxy is not None:
            try:
                proxy.stop()
            except Exception:
                if not launch_failed:
                    raise
                print("  Failed to stop the MCP proxy during cleanup.")

    print("  Wrapper stopped.")
