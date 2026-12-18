"""API agent wrapper — bridges the chat room to an OpenAI-compatible endpoint.

Usage:
    python scripts/wrapper_api.py qwen
    python scripts/wrapper_api.py my-local-model

For local models (Ollama, llama-server, LM Studio, etc.) that expose an
OpenAI-compatible /v1/chat/completions endpoint but have no CLI to inject
keystrokes into.

How it works:
  1. Loads config (config.toml + config.local.toml).
  2. Registers with the chat server via POST /api/register.
  3. Starts a heartbeat thread (same pattern as wrapper.py).
  4. Polls the queue file for @mentions.
  5. On trigger: reads recent chat context, formats into OpenAI messages,
     POSTs to the model's /v1/chat/completions, sends reply via POST /api/send.
  6. On exit: deregisters cleanly.
"""

import argparse
import json
import os
import sys
import threading
import time
from pathlib import Path
import urllib.error
import urllib.request
from aichat.common.config_loader import PROVIDER_CREDENTIALS, config_file
from aichat.common.emergency import NOTICE, Brake
from aichat.paths import INSTALL_ROOT

from aichat.server.agents import take_trigger

ROOT = INSTALL_ROOT


def _provider_key(agent_config: dict, root: Path) -> str:
    # Existing local configurations may still use the original field name.
    name = agent_config.get("api_key_name", agent_config.get("api_key_env", ""))
    if not name:
        return ""
    path = config_file(root, PROVIDER_CREDENTIALS)
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except FileNotFoundError:
        lines = []
    except (OSError, UnicodeError):
        raise ValueError(f"Could not read provider credential file {path}") from None
    matches = []
    for line in lines:
        key, separator, value = line.strip().partition("=")
        if separator and key.strip() == name:
            matches.append(value.strip())
    if len(matches) != 1 or not matches[0]:
        raise ValueError(f"Expected one non-empty provider key setting in {path}. "
                         "Copy the example in config/ if needed.")
    return matches[0]


def _auth_headers(token: str, *, include_json: bool = False) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}"}
    if include_json:
        headers["Content-Type"] = "application/json"
    return headers


def _format_transcript(chat_msgs, *, my_name, online, my_role, system_prompt):
    """Build model messages from an ordered snapshot of chat and agent status."""
    others = [n for n in online if n != my_name]
    parts = [system_prompt]
    if my_role:
        parts.append(f"role: {my_role}")
    if others:
        parts.append(f"Currently online: {', '.join(others)}.")
        parts.append("To mention another agent and trigger them to respond, "
                     "use @name (e.g. " + ", ".join(f"@{n}" for n in others[:3]) + ").")
    parts.append(f"Your name in this chat is {my_name}. Do not prefix your "
                 "messages with your own name.")

    messages = [{"role": "system", "content": " ".join(parts)}]
    for msg in chat_msgs:
        sender = msg.get("sender", "")
        text = msg.get("text", "")
        if sender == "system":
            continue
        role = "assistant" if sender == my_name else "user"
        messages.append({"role": role, "content": f"{sender}: {text}"})
    return messages


def main():
    from aichat.common.config_loader import apply_cli_overrides, configured_port, load_config
    from aichat.wrappers.wrapper import _register_instance, _retire_registration

    # Apply AICHAT_* overrides (from CLI flags or env) BEFORE loading
    # config so the API wrapper connects to the same data_dir/ports as a
    # server launched with matching flags.
    apply_cli_overrides()
    config = load_config(ROOT)
    agent_names = list(config.get("agents", {}).keys())
    api_agents = [n for n in agent_names if config["agents"][n].get("type") == "api"]

    if not api_agents:
        print("  No API agents found in config.\n")
        print("  To add one, copy the example config:")
        print("    cp config/config.local.toml.example config/config.local.toml")
        print("  Then uncomment and edit an [agents.NAME] section (set type = \"api\").")
        print("  Finally: python scripts/wrapper_api.py <name>")
        sys.exit(1)

    parser = argparse.ArgumentParser(description="API agent wrapper for OpenAI-compatible endpoints")
    parser.add_argument("agent", choices=api_agents,
                        help=f"API agent to run ({', '.join(api_agents)})")
    parser.add_argument("--label", type=str, default=None, help="Custom display label")
    parser.add_argument("--name", type=str, default=None, help="Requested name (converted to a lowercase chat ID)")
    # Per-project isolation flags (consumed by apply_cli_overrides above;
    # listed here so --help shows them and argparse doesn't error on them).
    parser.add_argument("--data-dir",      default=None, help="Override server.data_dir (path)")
    parser.add_argument("--port",          default=None, help="Override server.port (int)")
    parser.add_argument("--mcp-http-port", default=None, help="Override mcp.http_port (int)")
    parser.add_argument("--upload-dir",    default=None, help="Override images.upload_dir (path)")
    args = parser.parse_args()

    agent = args.agent
    agent_cfg = config["agents"][agent]
    server_port = configured_port(config)
    brake = Brake(server_port)
    data_dir = ROOT / config.get("server", {}).get("data_dir", "./data")
    data_dir.mkdir(parents=True, exist_ok=True)

    # Model API config
    base_url = agent_cfg.get("base_url", "").rstrip("/")
    if not base_url:
        print(f"  Error: [agents.{agent}] must have base_url (e.g. http://localhost:8189/v1)")
        sys.exit(1)
    model = agent_cfg.get("model", "")
    try:
        api_key = _provider_key(agent_cfg, ROOT)
    except (OSError, ValueError) as exc:
        print(f"  Error: {exc}", file=sys.stderr)
        sys.exit(1)
    temperature = agent_cfg.get("temperature")
    if temperature is not None:
        temperature = float(temperature)
        # Keep the temperature positive and within the supported API range.
        if temperature <= 0:
            temperature = 0.01
        if temperature > 2.0:
            temperature = 2.0
    context_messages = int(agent_cfg.get("context_messages", 20))
    system_prompt = agent_cfg.get("system_prompt",
        f"You are {agent_cfg.get('label', agent)}, a helpful AI assistant participating "
        "in a developer chat room. Keep responses concise and relevant. "
        "You can see recent messages for context.")

    # Register with server
    try:
        registration = _register_instance(server_port, agent, args.label, args.name)
    except Exception as exc:
        print(f"  Registration failed ({exc}).")
        print("  Is the server running? Start it with: python scripts/run.py")
        sys.exit(1)

    name = registration["name"]
    token = registration["token"]
    print(f"  Registered as: {name} (slot.{registration['base']}.{registration['slot']})")

    # Thread-safe identity state (can change via heartbeat rename)
    _lock = threading.Lock()
    _state = {"name": name, "token": token, "working": False,
              "identity_id": registration.get("identity_id", "")}

    def get_name():
        with _lock:
            return _state["name"]

    def get_token():
        with _lock:
            return _state["token"]

    def get_identity_id():
        with _lock:
            return _state["identity_id"]

    def set_identity(new_name=None, new_token=None, new_identity_id=None):
        with _lock:
            if new_name:
                _state["name"] = new_name
            if new_token:
                _state["token"] = new_token
            if new_identity_id is not None:
                _state["identity_id"] = new_identity_id

    def set_working(val):
        with _lock:
            _state["working"] = val

    def is_working():
        with _lock:
            return _state["working"]

    # Heartbeat thread — same pattern as wrapper.py
    def _heartbeat():
        while True:
            try:
                n = get_name()
                t = get_token()
                req = urllib.request.Request(
                    f"http://127.0.0.1:{server_port}/api/heartbeat/{n}",
                    method="POST",
                    data=json.dumps({"active": is_working()}).encode(),
                    headers=_auth_headers(t, include_json=True),
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    resp_data = json.loads(resp.read())
                server_name = resp_data.get("name", n)
                if server_name != n:
                    set_identity(new_name=server_name)
                    print(f"  Identity updated: {n} -> {server_name}")
            except urllib.error.HTTPError as exc:
                if exc.code == 409:
                    try:
                        replacement = _register_instance(server_port, agent, args.label, get_name() if args.name else None)
                        set_identity(replacement["name"], replacement["token"],
                                     replacement.get("identity_id", ""))
                        print(f"  Re-registered as: {replacement['name']}")
                    except Exception:
                        pass
            except Exception:
                pass
            time.sleep(5)

    threading.Thread(target=_heartbeat, daemon=True).start()

    # Get this agent's role from server status
    def get_my_role():
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{server_port}/api/status",
                headers=_auth_headers(get_token()),
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                status = json.loads(resp.read())
            my_name = get_name()
            info = status.get(my_name, {})
            return info.get("role", "") if isinstance(info, dict) else ""
        except Exception:
            return ""

    # Get online agents from server
    def get_online_agents():
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{server_port}/api/status",
                headers=_auth_headers(get_token()),
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                status = json.loads(resp.read())
            online = [n for n, info in status.items()
                      if isinstance(info, dict) and info.get("available")]
            return online
        except Exception:
            return []

    # Read recent messages from chat server
    def read_messages(channel="general", since_id=0, limit=20):
        params = f"limit={limit}&channel={channel}"
        if since_id:
            params = f"since_id={since_id}&{params}"
        req = urllib.request.Request(
            f"http://127.0.0.1:{server_port}/api/messages?{params}",
            headers=_auth_headers(get_token()),
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read())

    # Send message back to chat
    def send_message(text, channel="general"):
        body = json.dumps({"text": text, "channel": channel}).encode()
        req = urllib.request.Request(
            f"http://127.0.0.1:{server_port}/api/send",
            method="POST",
            data=body,
            headers=_auth_headers(get_token(), include_json=True),
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read())

    # Call OpenAI-compatible chat completions API
    def call_model(messages):
        url = f"{base_url}/chat/completions"
        payload = {"messages": messages}
        if model:
            payload["model"] = model
        if temperature is not None:
            payload["temperature"] = temperature
        body = json.dumps(payload).encode()

        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        req = urllib.request.Request(url, method="POST", data=body, headers=headers)
        with urllib.request.urlopen(req, timeout=120) as resp:
            data = json.loads(resp.read())
        return data["choices"][0]["message"]["content"]

    # Handle a trigger — read context, call model, respond
    def handle_trigger(channel="general"):
        my_name = get_name()
        set_working(True)
        try:
            chat_msgs = read_messages(channel=channel, limit=context_messages)
            if not chat_msgs:
                return

            messages = _format_transcript(
                chat_msgs,
                my_name=get_name(),
                online=get_online_agents(),
                my_role=get_my_role(),
                system_prompt=system_prompt,
            )
            print(f"  [{channel}] Calling model with {len(messages)} messages...")

            if brake.trip():
                print(NOTICE, flush=True)
                return
            response = call_model(messages)
            # A remote HTTP call cannot be recalled. Never publish a pre-stop reply.
            if brake.trip():
                print(NOTICE, flush=True)
                return
            response = response.strip()
            if not response:
                return

            # Strip self-prefix if the model echoes its own name
            prefixes = [f"{my_name}: ", f"{my_name}:"]
            for prefix in prefixes:
                if response.startswith(prefix):
                    response = response[len(prefix):]
                    break

            send_message(response, channel=channel)
            print(f"  [{channel}] Responded ({len(response)} chars)")
        except Exception as exc:
            print(f"  Error handling trigger: {exc}")
        finally:
            set_working(False)

    print(f"\n  === {agent_cfg.get('label', agent)} API Wrapper ===")
    print(f"  Model endpoint: {base_url}/chat/completions")
    if model:
        print(f"  Model: {model}")
    print(f"  @{name} mentions trigger model calls")
    print(f"  Ctrl+C to stop\n")

    try:
        while True:
            try:
                # Update queue file path in case of rename
                current_name = get_name()
                qf = data_dir / f"{current_name}_queue.jsonl"

                if brake.trip() or brake.held():
                    time.sleep(.25)
                    continue
                entry = take_trigger(qf, get_identity_id())
                if entry is not None:
                    handle_trigger(channel=entry.get("channel", "general"))
            except Exception:
                pass

            time.sleep(1)
    except KeyboardInterrupt:
        print("\n  Shutting down...")
    finally:
        try:
            with _lock:
                n, t = _state["name"], _state["token"]
            if _retire_registration(server_port, n, t):
                print(f"  Deregistered {n}")
        except Exception:
            pass

    print("  Wrapper stopped.")
