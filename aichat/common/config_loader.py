"""Shared config loader — merges base config and checkout-local overrides.

Used by run.py, wrapper.py, and wrapper_api.py so the server and all
wrappers see the same agent definitions.

Per-invocation overrides: the following environment variables, if set,
override values from config.toml. This lets dotfiles/launcher layers run
isolated instances per project without editing the repo's config file.

  AICHAT_DATA_DIR        → server.data_dir
  AICHAT_PORT            → server.port           (int)
  AICHAT_MCP_HTTP_PORT   → mcp.http_port         (int)
  AICHAT_UPLOAD_DIR      → images.upload_dir

Relative paths in env var overrides resolve against the current working
directory (where the user invoked the command from), not aiChat's
install directory.
"""

import logging
import os
import stat
import sys
import tomllib
from pathlib import Path

from aichat.paths import INSTALL_ROOT
from aichat.common.role_labels import validate_role_groups
from aichat.common.web_ports import WebPortStore

ROOT = INSTALL_ROOT
LAYOUT_MARKER = Path("config/.layout-authority")
LAYOUT_VERSION = "config-v1\n"
LAYOUT_ROLLBACK = "rollback-v1\n"
DEFAULT_CONFIG = Path("config.toml")
LOCAL_CONFIG = Path("config.local.toml")
GMAIL_CREDENTIALS = Path("secrets/gmail.env")
PROVIDER_CREDENTIALS = Path("secrets/providers.env")
CONFIG_FILES = (DEFAULT_CONFIG, LOCAL_CONFIG, GMAIL_CREDENTIALS, PROVIDER_CREDENTIALS)
_LOG = logging.getLogger(__name__)


def config_layout_state(root: Path) -> str:
    """Read the authority marker, including the recoverable rollback state."""
    marker = root / LAYOUT_MARKER
    try:
        info = marker.lstat()
    except FileNotFoundError:
        return "legacy"
    if (not stat.S_ISREG(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError(f"Invalid config authority marker: {marker}")
    value = marker.read_bytes()
    if value == LAYOUT_VERSION.encode("ascii"):
        return "current"
    if value == LAYOUT_ROLLBACK.encode("ascii"):
        return "rollback"
    raise ValueError(f"Invalid config authority marker: {marker}")


def uses_new_config_layout(root: Path) -> bool:
    state = config_layout_state(root)
    if state == "rollback":
        raise ValueError(f"Config rollback is in progress: {root / LAYOUT_MARKER}. "
                         "Run tools/migrate_config_layout.py --rollback to finish before restarting.")
    return state == "current"

def _readable_file(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(path.stat().st_mode):
        raise OSError(f"Expected a readable file: {path}")
    with path.open("rb"):
        return True


def config_file(root: Path, relative: Path) -> Path:
    """Resolve an installation-relative config file without falling back on errors."""
    current = root / "config" / relative
    if uses_new_config_layout(root):
        return current
    legacy = root / relative
    if _readable_file(current):
        if _readable_file(legacy) and current.read_bytes() != legacy.read_bytes():
            raise ValueError(f"Conflicting config files: {current} and {legacy}. "
                             "Choose the authoritative copy before restarting.")
        return current
    if _readable_file(legacy):
        _LOG.warning("Using legacy config path %s; new path is %s", legacy, current)
        return legacy
    return current



# Mapping: env var name → (config section, key, is_int)
_ENV_OVERRIDES = [
    ("AICHAT_DATA_DIR",      "server", "data_dir",   False),
    ("AICHAT_PORT",          "server", "port",       True),
    ("AICHAT_MCP_HTTP_PORT", "mcp",    "http_port",  True),
    ("AICHAT_UPLOAD_DIR",    "images", "upload_dir", False),
]

# Mapping: CLI flag → env var (for apply_cli_overrides)
CLI_OVERRIDE_FLAGS = [
    ("--data-dir",      "AICHAT_DATA_DIR"),
    ("--port",          "AICHAT_PORT"),
    ("--mcp-http-port", "AICHAT_MCP_HTTP_PORT"),
    ("--upload-dir",    "AICHAT_UPLOAD_DIR"),
]


def apply_cli_overrides(argv: list[str] | None = None) -> None:
    """Scan argv for --data-dir/--port/etc and set matching env vars in-place.

    Called by run.py, wrapper.py, and wrapper_api.py BEFORE load_config() so
    all entry points respect the same overrides when launched with the same
    flags. No effect if a flag isn't present. Supports both `--flag value`
    and `--flag=value` forms.

    Arguments after a literal `--` are treated as pass-through (e.g. for the
    agent CLI in wrapper.py) and are NOT scanned — `python scripts/wrapper.py claude
    -- --port 9999` sets `--port 9999` on the agent, not on aiChat.
    """
    if argv is None:
        argv = sys.argv

    # Truncate at pass-through separator so agent CLI args don't leak in.
    try:
        end = argv.index("--")
        scan = argv[:end]
    except ValueError:
        scan = argv

    for flag, env in CLI_OVERRIDE_FLAGS:
        # Iterate in order; first match wins (ignore later duplicates).
        for i, arg in enumerate(scan):
            if arg == flag and i + 1 < len(scan):
                os.environ[env] = scan[i + 1]
                break
            if arg.startswith(flag + "="):
                os.environ[env] = arg.split("=", 1)[1]
                break


def app_env(name: str, env=None) -> str | None:
    """Read a canonical app setting with a fallback for pre-rename launchers."""
    if env is None:
        env = os.environ
    if name in env:
        return env[name]
    return env.get("DCHATROOM_" + name.removeprefix("AICHAT_"))


def _apply_env_overrides(config: dict) -> None:
    """Apply AICHAT_* env vars to the config dict in-place."""
    for env_var, section, key, is_int in _ENV_OVERRIDES:
        raw = app_env(env_var)
        if raw is None or raw == "":
            continue
        if is_int:
            try:
                value = int(raw)
            except ValueError:
                print(f"  Warning: {env_var} must contain a valid integer, ignoring")
                continue
        else:
            # Path values: resolve relative paths against current working dir,
            # not against aiChat's install directory.
            p = Path(raw)
            if not p.is_absolute():
                p = (Path.cwd() / p).resolve()
            value = str(p)
        config.setdefault(section, {})[key] = value


def _read_toml(path: Path) -> dict:
    with path.open("rb") as source:
        return tomllib.load(source)


def configured_port(config: dict, section: str = "server", key: str = "port") -> int:
    """Resolve a listener port, using the checkout config for partial inputs."""
    settings = config.get(section, {})
    if key in settings:
        return settings[key]
    config_path = config_file(ROOT, DEFAULT_CONFIG)
    defaults = _read_toml(config_path)
    _apply_env_overrides(defaults)
    try:
        return defaults[section][key]
    except KeyError as error:
        raise ValueError(f"{config_path} must define {section}.{key}") from error


def web_ui_url(host: str, port: int) -> str:
    """Use the same browser origin for local IPv4 launch paths."""
    if host in ("localhost", "0.0.0.0"):
        host = "127.0.0.1"
    elif ":" in host:
        host = f"[{host}]"
    return f"http://{host}:{port}"


def load_config(root: Path | None = None) -> dict:
    """Load config.toml and merge config.local.toml if it exists.

    config.local.toml is gitignored and intended for user-specific agents
    (e.g. local LLM endpoints) that shouldn't be committed.
    Local [agents] entries are added alongside the built-ins. The [plugins]
    table is local-only, with relative paths based on the installation directory.
    Supported local [decision_email] settings override their base values.

    The managed restart controller can commit a web-only local override.
    AICHAT_* environment variables still take precedence over file settings.
    The legacy DCHATROOM_* spelling is read only when AICHAT_* is absent.
    """
    root = root or ROOT
    config_path = config_file(root, DEFAULT_CONFIG)
    for credential in (GMAIL_CREDENTIALS, PROVIDER_CREDENTIALS):
        _readable_file(config_file(root, credential))

    config = _read_toml(config_path)
    config.pop("plugins", None)
    local_only_tables = ("operator", "job_approvals", "role_groups")
    for name in local_only_tables:
        config.pop(name, None)

    local_path = config_file(root, LOCAL_CONFIG)
    if _readable_file(local_path):
        local = _read_toml(local_path)
        if "role_groups" in local:
            validate_role_groups(local["role_groups"])

        for local_only in local_only_tables:
            values = local.get(local_only)
            if isinstance(values, dict):
                config[local_only] = values

        local_rotation = local.get("rotation", {})
        if isinstance(local_rotation, dict) and "job_zip_retention_days" in local_rotation:
            config.setdefault("rotation", {})["job_zip_retention_days"] = local_rotation["job_zip_retention_days"]

        local_watchdog = local.get("job_watchdog", {})
        if isinstance(local_watchdog, dict) and "interval_minutes" in local_watchdog:
            config.setdefault("job_watchdog", {})["interval_minutes"] = local_watchdog["interval_minutes"]

        local_decision_email = local.get("decision_email")
        base_decision_email = config.get("decision_email", {})
        if isinstance(local_decision_email, dict) and isinstance(base_decision_email, dict):
            overrides = {
                key: local_decision_email[key]
                for key in (
                    "enabled", "recipient", "reply_from", "gmail_leaders",
                    "gmail_html_only_leaders", "gmail_cleanup_leaders", "gmail_attachment_leaders",
                    "reply_check_seconds",
                    "reply_check_max_age_seconds",
                )
                if key in local_decision_email
            }
            if overrides:
                config["decision_email"] = {**base_decision_email, **overrides}

        plugins = local.get("plugins", {})
        if not isinstance(plugins, dict):
            print("  Warning: Ignoring [plugins]: it must be a table")
        elif plugins:
            config["plugins"] = plugins
            for entry in plugins.values():
                if isinstance(entry, dict) and isinstance(entry.get("path"), str) and entry["path"]:
                    entry["path"] = str(root / entry["path"])

        # Merge [agents] section — local agents are added ONLY if they don't already exist.
        # This protects the "holy trinity" (claude, codex, gemini) from being overridden.
        local_agents = local.get("agents", {})
        config_agents = config.setdefault("agents", {})
        for name, agent_cfg in local_agents.items():
            if name not in config_agents:
                config_agents[name] = agent_cfg
            else:
                print(f"  Warning: Ignoring local agent '{name}' (already defined in config.toml)")

    local_port = WebPortStore(root).read().get("active_port")
    if local_port is not None:
        config.setdefault("server", {})["port"] = local_port
    _apply_env_overrides(config)

    return config
