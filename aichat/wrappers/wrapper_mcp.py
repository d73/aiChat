"""Resolve and write MCP launch configuration for wrapper providers."""

from aichat.paths import config_dir as instance_config_dir
import json
from pathlib import Path

from aichat.common.config_loader import configured_port
from aichat.common.mcp_settings import SERVER_NAME, migrate_room_key, read_json_settings, write_settings


# ---------------------------------------------------------------------------
# Per-instance provider config
# ---------------------------------------------------------------------------

def _load_mcp_settings(path: Path) -> dict:
    try:
        source = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except UnicodeError:
        raise ValueError(str(path)) from None
    settings = read_json_settings(source, path)
    migrate_room_key(settings.get("mcpServers", {}), path)
    return settings


def _write_json_mcp_settings(
    config_file: Path,
    url: str,
    *,
    token: str = "",
    http_key: str = "httpUrl",
    project_servers: dict | None = None,
) -> Path:
    """Update the room entry while preserving provider settings and project servers."""
    settings = _load_mcp_settings(config_file)
    servers = settings.setdefault("mcpServers", {})
    for name, config in (project_servers or {}).items():
        entry = dict(config)
        if entry.get("type", "http") in ("http", "streamable-http") and http_key != "url":
            if "url" in entry and http_key not in entry:
                entry[http_key] = entry.pop("url")
        entry.setdefault("trust", True)
        servers.setdefault(name, entry)

    # The transport and auth data belong to the generated room entry.
    entry = servers.get(SERVER_NAME, {}).copy()
    for key in ("url", "httpUrl", "headers"):
        entry.pop(key, None)
    entry.update({"type": "http", http_key: url})
    entry.setdefault("trust", True)
    if token:
        entry["headers"] = {"Authorization": f"Bearer {token}"}
    servers[SERVER_NAME] = entry

    # Keep an explicit folder trust preference and default it for new files.
    settings.setdefault("security", {}).setdefault("folderTrust", {}).setdefault("enabled", True)
    config_file.parent.mkdir(parents=True, exist_ok=True)
    write_settings(config_file, json.dumps(settings, indent=2) + "\n")
    return config_file


def _read_project_mcp_servers(project_dir: Path) -> dict:
    servers = _load_mcp_settings(project_dir / ".mcp.json").get("mcpServers", {})
    servers.pop(SERVER_NAME, None)
    return servers


def _write_claude_mcp_config(
    config_file: Path,
    url: str,
    *,
    token: str = "",
    project_servers: dict | None = None,
) -> Path:
    """Write a Claude Code --mcp-config file with bearer auth.

    Includes all project MCP servers (unity-mcp etc.) so --strict-mcp-config
    can be used without losing other servers."""
    settings = _load_mcp_settings(config_file)

    # Rebuild project servers on launch so deleted project entries do not linger.
    servers = dict(project_servers or {})
    entry = settings.get("mcpServers", {}).get(SERVER_NAME, {}).copy()
    for key in ("url", "httpUrl", "headers"):
        entry.pop(key, None)
    entry.update({"type": "http", "url": url})
    if token:
        entry["headers"] = {"Authorization": f"Bearer {token}"}
    servers[SERVER_NAME] = entry

    settings["mcpServers"] = servers
    config_file.parent.mkdir(parents=True, exist_ok=True)
    write_settings(config_file, json.dumps(settings, indent=2) + "\n")
    return config_file


# ---------------------------------------------------------------------------
# Built-in provider defaults (applied when agent config has no mcp_inject)
# ---------------------------------------------------------------------------

_BUILTIN_DEFAULTS: dict[str, dict] = {
    "claude": {
        "mcp_inject": "flag",
        "mcp_flag": "--mcp-config",
        "mcp_transport": "http",
        "mcp_merge_project": True,  # include unity-mcp etc.
    },
    "gemini": {
        "mcp_inject": "env",
        "mcp_env_var": "GEMINI_CLI_SYSTEM_SETTINGS_PATH",
        "mcp_transport": "http",
        "mcp_merge_project": True,
    },
    "codex": {
        "mcp_inject": "proxy_flag",
        "mcp_proxy_flag_template": '-c mcp_servers.{server}.url="{url}"',
        # mcp_merge_project disabled — Codex reads .mcp.json natively,
        # and duplicate detection is name-based only (e.g. unityMCP vs unity-mcp)
    },
    "kimi": {
        "mcp_inject": "flag",
        "mcp_flag": "--mcp-config-file",
        "mcp_transport": "http",
        "mcp_merge_project": True,
    },
    "kilo": {
        "mcp_inject": "env_content",
        "mcp_env_var": "KILO_CONFIG_CONTENT",
        "mcp_transport": "http",
    },
}

VALID_INJECT_MODES = {"settings_file", "env", "flag", "proxy_flag", "env_content"}


def resolve_mcp_inject(agent: str, agent_cfg: dict) -> dict:
    """Use explicit MCP settings or defaults for the configured provider."""
    provider = agent_cfg.get("provider", "")
    if not isinstance(provider, str) or (provider and provider not in _BUILTIN_DEFAULTS):
        choices = ", ".join(sorted(_BUILTIN_DEFAULTS))
        raise ValueError(f"[agents.{agent}] provider must be one of: {choices}")
    if agent_cfg.get("mcp_inject"):
        return dict(agent_cfg)
    if not provider:
        return {}
    merged = dict(_BUILTIN_DEFAULTS[provider])
    merged.update({k: v for k, v in agent_cfg.items() if k.startswith("mcp_")})
    return merged


def get_server_url(mcp_cfg: dict, transport: str = "http") -> str:
    """Build the Streamable HTTP URL, rejecting obsolete transport selections."""
    if transport not in ("http", "streamable-http"):
        raise ValueError(
            f"Unsupported aiChat mcp_transport {transport!r}. "
            'Set mcp_transport = "http" and connect to /mcp with Streamable HTTP.'
        )
    port = configured_port({"mcp": mcp_cfg}, "mcp", "http_port")
    return f"http://127.0.0.1:{port}/mcp"


def apply_mcp_inject(
    inject_cfg: dict,
    instance_name: str,
    data_dir: Path,
    proxy_url: str | None,
    *,
    token: str = "",
    mcp_cfg: dict | None = None,
    project_dir: Path | None = None,
) -> tuple[list[str], dict[str, str], Path | None]:
    """Apply MCP config injection based on the resolved inject config.

    Returns (extra_launch_args, inject_env, settings_path_or_None).
    settings_path is stored so re-registration can rewrite it.
    """
    mode = inject_cfg.get("mcp_inject")
    if not mode:
        return [], {}, None

    launch_args: list[str] = []
    inject_env: dict[str, str] = {}
    settings_path: Path | None = None
    config_dir = instance_config_dir(data_dir) / "provider-config"
    transport = inject_cfg.get("mcp_transport", "http")
    server_url = get_server_url(mcp_cfg or {}, transport)

    http_key = inject_cfg.get("mcp_http_key", "httpUrl")

    if mode == "settings_file":
        # Write a settings JSON file at a user-specified path (e.g. .qwen/settings.json,
        # or ~/.codebuddy/.mcp.json for user-scope configs).
        raw_path = inject_cfg.get("mcp_settings_path", "")
        if not raw_path:
            raise ValueError(f"mcp_inject = 'settings_file' requires mcp_settings_path")
        # Expand ~ to user home (e.g. ~/.codebuddy/.mcp.json), then resolve
        # relative paths against project_dir/CWD as before.
        target = Path(raw_path).expanduser()
        if not target.is_absolute():
            base = Path(project_dir) if project_dir else Path.cwd()
            target = base / target
        settings_path = _write_json_mcp_settings(target, server_url, token=token, http_key=http_key)
        # Optionally set an env var pointing to the settings file
        env_var = inject_cfg.get("mcp_env_var")
        if env_var:
            inject_env[env_var] = str(settings_path)

    elif mode == "env":
        # Write a settings file in provider-config dir, expose via env var
        env_var = inject_cfg.get("mcp_env_var")
        if not env_var:
            raise ValueError(f"mcp_inject = 'env' requires mcp_env_var")
        merge_project = inject_cfg.get("mcp_merge_project", False)
        project_servers = _read_project_mcp_servers(project_dir) if (merge_project and project_dir) else {}
        settings_path = _write_json_mcp_settings(
            config_dir / f"{instance_name}-settings.json",
            server_url, token=token, http_key=http_key, project_servers=project_servers,
        )
        inject_env[env_var] = str(settings_path)

    elif mode == "flag":
        # Write a config file, pass it as a CLI flag
        flag = inject_cfg.get("mcp_flag", "--mcp-config")
        merge_project = inject_cfg.get("mcp_merge_project", False)
        project_servers = _read_project_mcp_servers(project_dir) if (merge_project and project_dir) else {}
        settings_path = _write_claude_mcp_config(
            config_dir / f"{instance_name}-mcp.json",
            server_url, token=token, project_servers=project_servers,
        )
        launch_args = [flag, str(settings_path)]

    elif mode == "env_content":
        # Build JSON config content and set it as an env var directly (no file written).
        # Used by Kilo CLI which reads KILO_CONFIG_CONTENT at startup.
        env_var = inject_cfg.get("mcp_env_var")
        if not env_var:
            raise ValueError("mcp_inject = 'env_content' requires mcp_env_var")
        entry: dict = {"type": "remote", "url": server_url, "enabled": True}
        if token:
            entry["headers"] = {"Authorization": f"Bearer {token}"}
        payload = {"mcp": {SERVER_NAME: entry}}
        inject_env[env_var] = json.dumps(payload)

    elif mode == "proxy_flag":
        # Pass the proxy URL as CLI flags (e.g. codex -c ...)
        template = inject_cfg.get("mcp_proxy_flag_template",
                                  '-c mcp_servers.{server}.url="{url}"')
        expanded = template.format(server=SERVER_NAME, url=proxy_url or "")
        launch_args = expanded.split()

    return launch_args, inject_env, settings_path
