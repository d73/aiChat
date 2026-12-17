"""aiChat — FastAPI web UI + agent auto-trigger."""

import asyncio
from datetime import datetime, timezone
from email.errors import HeaderParseError
from email.headerregistry import Address
import json
import re as _re
from aichat.common.upload_layout import resolve_upload_root
from aichat.common.atomic_io import atomic_write_text
import threading
import uuid
import logging
import time
import shutil
from pathlib import Path

from aichat.paths import INSTALL_ROOT

from fastapi import FastAPI, WebSocket
from fastapi.requests import Request
from fastapi.responses import JSONResponse

from aichat.common.attachment_storage import DEFAULT_IMAGE_LIMIT_MB, IMAGE_UPLOAD_EXTS
from aichat.jobs.job_lifecycle import ACTIVE
from aichat.server.message_dispatch import MessageDispatcher
from aichat.server.store import MessageStore
from aichat.server.rules import RuleStore
from aichat.server.summaries import SummaryStore
from aichat.jobs.jobs import JobStore
from aichat.jobs.job_service import JobService, select_quota_handoff_worker
from aichat.jobs.job_watchdog import JobWatchdog, interval_seconds
from aichat.mail import away
from aichat.mail.coordinator import DecisionMailCoordinator, DecisionMailRunner, repair_verified_questions
from aichat.mail.relay import DecisionMailRelayCoordinator
from aichat.mail.replies import ReplyHandler, bind_decision_resolver
from aichat.mail.store import DecisionMailStore
from aichat.mail.templates import DECISION_TEMPLATE_FILENAME, check_decision_template
from aichat.server.schedules import ScheduleStore
from aichat.server.router import Router
from aichat.server.agents import AgentTrigger
from aichat.server.registry import RuntimeRegistry, chat_id_format_error, sanitize_chat_id
from aichat.common.role_labels import PRESET_ROLES, configure_role_groups, configured_role_titles
from aichat.sessions.session_drafts import store_session_draft
from aichat.sessions.session_store import SessionStore
from aichat.sessions.session_engine import SessionEngine
from aichat.server.plugin_host import ASSET_PREFIX
from aichat.server.quota_reports import QuotaProducers
from aichat.server.ai_usage import UsageCoordinator
from aichat.server.ai_usage_probes import PROBES as USAGE_PROBES
from aichat.server.operator_auth import verify_operator
from aichat.server import channel_work_folders
from aichat.server.security import SecurityMiddleware, is_local_client, origin_allowed
from aichat.server.readiness import WEB_READY_PATH
from aichat.common.rotation import (
    CHECK_INTERVAL, SERVER_LOGS, RotationJournalError, RotationLimits,
    maintain, missing_record, rotation_pending,
)
from aichat.server import idle_shutdown
from aichat.common.subprocess_helpers import git_probe as _git_probe
from aichat.common.channel_names import (
    BUILT_IN_CHANNELS, SYSTEM_CHANNEL, SYSTEM_READ_ONLY, is_system_channel, match_channel_name,
    normalize_channel_name, ordered_room_channels,
)
from aichat.common.config_loader import configured_port, web_ui_url
from aichat.server.server_runtime import start_background_runners
from aichat.server.system_event_producers import BootEvents, record_system_event
from aichat.server.system_events import build_system_event
from aichat.common.loop_guard_state import GuardScope
from aichat.server.wake_delivery import WakeDelivery
from aichat.server.web_socket import WebSocketTransport
from aichat.server.web_routes import ai_usage, decision_mail, quota_pause
from aichat.server.web_routes import identity, jobs as job_routes, messaging, rules as rule_routes, runtime, schedules as schedule_routes, sessions

_SERVER_BOOT_ID = uuid.uuid4().hex
log = logging.getLogger(__name__)

from aichat.server.context import AppContext

DEFAULT_CHAT_FONT = "open-sans"

CHAT_FONTS = frozenset({DEFAULT_CHAT_FONT, "roboto", "helvetica", "montserrat", "avenir", "mono"})

DEFAULT_CHAT_FONT_SIZE = 13

DEFAULT_THEME_MODE = "dark"

DEFAULT_THEME_PALETTE = "indigo"

THEME_MODES = (DEFAULT_THEME_MODE, "light", "auto")

THEME_PALETTES = (DEFAULT_THEME_PALETTE, "green", "blue", "amber")

_AGENT_IDENTITY_RE = _re.compile(r"[0-9a-f]{32}")

_MAX_AGENT_PILL_ORDER = 4096

DEFAULT_TOOLBAR_ORDER = (
    "settings-toggle", "jobs-toggle", "rules-toggle", "schedules-toggle",
    "pins-toggle", "away-toggle", "help-btn",
)

_HIDEABLE_CONTROLS = frozenset((
    *DEFAULT_TOOLBAR_ORDER, "session-launch-btn", "mic", "schedule-btn",
    "composer-hints", "add-channel", "clear-chat-btn",
))

# "ui_prefs" follows the same rule as "agent_colors" below.
# "agent_colors" ({name: "#rrggbb"}) is deliberately absent until a client first
# sets it. Absent = never initialized (a client may seed it from its legacy
# localStorage); present, even as {}, = authoritative (an explicit Reset).
_AWAY_MUTE_PREF = "mute_sounds_while_away"

# Channel validation
_HEX_COLOR_RE = _re.compile(r'#[0-9a-fA-F]{6}')

ROOM_SUBTITLE_MAX = 40

# --- REST endpoints ---
ALLOWED_UPLOAD_EXTS = IMAGE_UPLOAD_EXTS  # backwards-compatible image policy

MAX_UPLOAD_BYTES = DEFAULT_IMAGE_LIMIT_MB * 1024 * 1024

# --- Local build information ---
def _compute_build_version() -> str:
    """Build string shown in Help: local date-time of the running code's last commit.

    Falls back to this server's start time (also local) when git isn't available.
    """
    from datetime import datetime
    try:
        out = _git_probe("log", "-1", "--format=%ct")
        if out.isdigit():
            return datetime.fromtimestamp(int(out)).strftime("%Y-%m-%d %H:%M")
    except Exception:
        pass
    return datetime.now().strftime("%Y-%m-%d %H:%M")

BUILD_VERSION = _compute_build_version()


class Application(AppContext):
    """Own the service graph and bind routes to this instance."""

    def __init__(self):
        super().__init__()
        self.app.state.context = self
        self.app.exception_handler(OSError)(self.handle_file_error)
        # Room settings (persisted to data/settings.json)
        self.room_settings: dict = {
            "title": "aiChat",
            # Shown beside the title, so several servers can be told apart without
            # renaming the product itself. "" hides it.
            "subtitle": "",
            "username": "user",
            "font": DEFAULT_CHAT_FONT,
            "font_size": DEFAULT_CHAT_FONT_SIZE,
            "theme_mode": DEFAULT_THEME_MODE,
            "theme_palette": DEFAULT_THEME_PALETTE,
            "agent_pill_order": [],
            "channels": list(BUILT_IN_CHANNELS),
            # Manually archived channels (hidden in a collapsed "Archived" group) and the
            # idle threshold, in hours, after which a channel moves to "Inactive" (0 = off).
            "archived_channels": [],
            "inactive_hours": 24,
            "history_limit": 50,
            "idle_away_minutes": 0,
            "contrast": "normal",
            "toolbar_order": list(DEFAULT_TOOLBAR_ORDER),
            "hidden_controls": [],
            "custom_roles": [],
        }
        self._channel_work_folders = channel_work_folders.ChannelWorkFolders(lambda: self.room_settings, lambda: self._save_settings())
        self._away_state = away.AwayState(self.room_settings, lambda: self._save_settings())
        self.app.on_event("startup")(self._start_decision_mail)
        self.app.on_event("shutdown")(self._stop_decision_mail)
        from aichat.server.web_routes import mention_receipts
        self.app.include_router(mention_receipts.build_router(self))
        self.app.get("/api/settings/decision-email-template/verify")(self.verify_decision_email_template)
        # --- broadcasting ---
        self._websockets = WebSocketTransport(get_clients=lambda: self.ws_clients)
        self._broadcast = self._websockets.broadcast
        self._send_ws_frame = self._websockets.send_frame
        self.broadcast_typing = self._websockets.broadcast_typing
        self.message_dispatcher = MessageDispatcher(
            quota_pause=self._quota_pause_for,
            get_loop=lambda: self._event_loop,
            get_store=lambda: self.store,
            get_router=lambda: self.router,
            get_registry=lambda: self.registry,
            get_agents=lambda: self.agents,
            get_agent_config=lambda: self.config.get("agents", {}),
            list_active_jobs=lambda: self.app.state.job_service.list_jobs("", ACTIVE),
            allowed_wake_target=lambda channel: self.session_engine.get_allowed_wake_target(channel) if self.session_engine else None,
            broadcast=lambda msg: self.broadcast(msg),
            broadcast_clear=lambda channel: self.broadcast_clear(channel=channel),
            broadcast_status=lambda: self.broadcast_status(),
            record_activity=self._record_chat_activity,
            store_session_draft=lambda text, channel, sender, draft_source: store_session_draft(
                self.require_store(), text, channel, sender, draft_source,
            ),
            logger=log,
        )
        self._on_store_message = self.message_dispatcher.on_store_message
        self._handle_new_message = self.message_dispatcher.dispatch
        self.job_write_handlers = job_routes.JobWriteHandlers(
            get_store=self.require_store,
            get_jobs=lambda: self.jobs,
            get_registry=lambda: self.registry,
            get_agents=self.require_agents,
            get_watchdog=self.require_job_watchdog,
            get_username=lambda: self.room_settings.get("username", "user"),
            operator_for=lambda request: verify_operator(
                request, self.config, self.session_token, room_username=self.room_settings.get("username", "user"),
            ),
            missing_job=self._missing_job,
            missing_message=self._missing_message,
            on_operator_activity=self._record_operator_http_message,
            broadcast=lambda payload: self._broadcast(payload),
        )
        self.app.include_router(job_routes.build_router(self.job_write_handlers, missing_job=self._missing_job))
        self.messaging_router = messaging.build_router(
            self.websocket_endpoint,
            get_config=lambda: self.config,
            get_store=self.require_store,
            get_archive_stores=lambda: (self.store, self.jobs, self.rules, self.summaries),
            get_room_settings=lambda: self.room_settings,
            resolve_agent_token=lambda token: self.registry.resolve_token(token) if self.registry else None,
            archive_job_authorizer=self._archive_job_authorizer,
            missing_message=self._missing_message,
            archive_imported=self._on_archive_imported,
            operator_for=self._away_operator,
            broadcast_clear=self.broadcast_clear,
        )
        self.app.include_router(self.messaging_router)
        self.app.include_router(channel_work_folders.build_router(self._channel_work_folders, self._away_operator, self.broadcast_settings))
        self.identity_handlers = identity.IdentityHandlers(
            get_registry=lambda: self.registry,
            get_store=self.require_store,
            get_agents=lambda: self.agents,
            get_session_engine=lambda: self.session_engine,
            get_event_loop=lambda: self._event_loop,
            get_username=lambda: self.room_settings.get("username", "user"),
            extract_agent_token=lambda request: self._extract_agent_token(request),
            resolve_authenticated_agent=lambda request: self._resolve_authenticated_agent(request),
            assign_startup_role=lambda name, role, identity_id: self._assign_startup_role(name, role, identity_id),
            clear_agent_hat=lambda name: self.clear_agent_hat(name),
            migrate_agent_last_channel=lambda old, new: self._migrate_agent_last_channel(old, new),
            broadcast=lambda payload: self._broadcast(payload),
            broadcast_status=lambda: self.broadcast_status(),
            broadcast_settings=lambda: self.broadcast_settings(),
            hex_color_pattern=_HEX_COLOR_RE,
            logger=log,
            operator_for=self._browser_operator,
            get_producers=lambda: getattr(self.app.state, "quota_producers", None),
        )
        # Keep direct Python entry points for existing callers.
        self.get_launcher_registrations = self.identity_handlers.get_launcher_registrations
        self.delete_hat = self.identity_handlers.delete_hat
        self.get_roles = self.identity_handlers.get_roles
        self.set_agent_role = self.identity_handlers.set_agent_role
        self.register_agent = self.identity_handlers.register_agent
        self.deregister_agent = self.identity_handlers.deregister_agent
        self.rename_agent_label = self.identity_handlers.rename_agent_label
        self.heartbeat = self.identity_handlers.heartbeat
        self.identity_router = identity.build_router(self.identity_handlers)
        self.app.include_router(self.identity_router)
        self.app.include_router(schedule_routes.router)
        self.session_handlers = sessions.SessionHandlers(
            get_store=self.require_store,
            get_session_store=lambda: self.session_store,
            get_session_engine=lambda: self.session_engine,
            get_registry=lambda: self.registry,
        )
        self.app.include_router(sessions.build_router(
            self.session_handlers,
            missing_message=self._missing_message,
            broadcast=self._broadcast,
            refresh_interval=lambda: self.room_settings.get("rules_refresh_interval", 10),
            operator_for=self._browser_operator,
        ))
        self.runtime_handlers = runtime.RuntimeHandlers(
            get_registry=lambda: self.registry,
            get_agents=self.require_agents,
            get_router=self.require_router,
            get_room_settings=self._room_settings_with_away,
            get_ws_clients=lambda: self.ws_clients,
            get_build_version=lambda: BUILD_VERSION,
            get_web_ports=lambda: getattr(self.app.state, "web_ports", None),
            is_operator=self._away_operator,
            publish_settings=self.broadcast_settings,
        )
        # Keep direct Python entry points used by existing callers.
        self.service_ready = self.runtime_handlers.service_ready
        self.get_browser_clients = self.runtime_handlers.get_browser_clients
        self.get_build = self.runtime_handlers.get_build
        self.open_path = runtime.open_path
        self.app.include_router(runtime.build_router(self.runtime_handlers))
        self.app.include_router(decision_mail.router)
        self.app.patch("/api/settings/quota-handoff")(self.edit_quota_handoff_grace)
        self.app.include_router(quota_pause.build_router(
            lambda: getattr(self.app.state, "quota_producers", None), self._quota_report_changed, self._away_operator,
        ))
        self._ai_usage = UsageCoordinator(USAGE_PROBES)
        self.app.on_event("shutdown")(self._ai_usage.close)
        self.app.include_router(ai_usage.build_router(
            self._ai_usage, self._away_operator, self._resolve_authenticated_agent,
        ))

    async def handle_file_error(self, request: Request, exc: OSError):
        path = str(Path(exc.filename).resolve()) if exc.filename else None
        log.exception("File operation failed: %s", exc)
        return JSONResponse({"error": str(exc), "path": path}, status_code=500)

    def _clean_agent_pill_order(self, raw: object) -> list[str] | None:
        if not isinstance(raw, list) or len(raw) > _MAX_AGENT_PILL_ORDER:
            return None
        if any(not isinstance(identity, str) or not _AGENT_IDENTITY_RE.fullmatch(identity) for identity in raw):
            return None
        return list(dict.fromkeys(raw))

    def _clean_pill_order_names(self, order: list[str], raw: object) -> dict[str, str]:
        if not isinstance(raw, dict):
            return {}
        return {identity: raw[identity] for identity in order
                if identity in raw and chat_id_format_error(raw[identity]) is None}

    def _known_pill_order_names(self) -> dict[str, str]:
        if self.registry is None:
            return {}
        result = {}
        for name in self.registry.get_known_names():
            instance = self.registry.get_instance(name, include_reclaimable=True)
            if instance is not None and chat_id_format_error(name) is None:
                result[instance["identity_id"]] = name
        return result

    def _recover_pill_order_names(self, order: list[str], saved: dict[str, str]) -> dict[str, str]:
        known = self._known_pill_order_names()
        newest_by_name: dict[str, tuple[tuple[bool, int, bool], str]] = {}
        for identity in order:
            hint = saved.get(identity)
            record = {}
            if self.store is not None:
                uid, _, _ = build_system_event(f"agent:{identity}:registered", category="agents", action="registered")
                record = self.store.get_by_uid(uid) or {}
            name = known.get(identity) or hint or record.get("system_event", {}).get("agent")
            if chat_id_format_error(name) is not None:
                continue
            sequence = record.get("id", -1)
            # An older build can keep the hints while saving new IDs, so compare
            # both generations. If the hinted registration has no journal record,
            # keep its position unless the browser has an exact saved current ID.
            rank = (hint is not None and sequence < 0, sequence, hint is not None)
            previous = newest_by_name.get(name)
            if previous is None or rank >= previous[0]:
                newest_by_name[name] = (rank, identity)
        return {identity: name for name, (_, identity) in newest_by_name.items()}

    def _clean_ui_prefs(self, raw: dict) -> dict:
        """Whitelist + validate synced per-user UI options (absent key = unset)."""
        out: dict = {}
        sounds = raw.get("sounds")
        if isinstance(sounds, dict):
            out["sounds"] = {
                str(k)[:64]: v for k, v in sounds.items()
                if isinstance(v, str) and _re.fullmatch(r"[a-z0-9-]{0,40}", v)
            }
        if isinstance(raw.get("user_color"), str) and _HEX_COLOR_RE.fullmatch(raw["user_color"]):
            out["user_color"] = raw["user_color"]
        if raw.get("attention_style") in ("highlight", "full-highlight", "flash"):
            out["attention_style"] = raw["attention_style"]
        att = raw.get("attention_sound")
        if isinstance(att, str) and _re.fullmatch(r"[a-z0-9-]{1,40}", att):  # sound name, "none", or legacy on/off
            out["attention_sound"] = att
        if raw.get("sidebar_mode") in ("top", "sidebar"):
            out["sidebar_mode"] = raw["sidebar_mode"]
        if raw.get("channel_attention") in ("off", "highlight", "flash"):
            out["channel_attention"] = raw["channel_attention"]
        color = raw.get("attention_color")
        if isinstance(color, str) and _HEX_COLOR_RE.fullmatch(color):
            out["attention_color"] = color
        shortcuts = raw.get("composer_shortcuts")
        if isinstance(shortcuts, str) and len(shortcuts) <= 48:
            pair = shortcuts.split("|")
            if len(pair) == 2 and pair[0] != pair[1] and all(
                _re.fullmatch(r"(?:Ctrl\+)?(?:Shift\+)?(?:Alt\+)?Enter", key) for key in pair
            ):
                out["composer_shortcuts"] = shortcuts
        filters = raw.get("job_filters")
        allowed = ("open", "done", "archived", "attention")
        if (isinstance(filters, list) and len(filters) <= len(allowed)
                and all(value in allowed for value in filters)):
            out["job_filters"] = [key for key in allowed if key in filters]
        if raw.get("mention_alerts") in ("off", "highlight"):
            out["mention_alerts"] = raw["mention_alerts"]
        if type(raw.get(_AWAY_MUTE_PREF)) is bool:
            out[_AWAY_MUTE_PREF] = raw[_AWAY_MUTE_PREF]
        return out

    def _save_away_mute(self, enabled: bool) -> None:
        previous = self.room_settings.get("ui_prefs")
        self.room_settings["ui_prefs"] = {**(previous or {}), _AWAY_MUTE_PREF: enabled}
        try:
            self._save_settings()
        except OSError:
            if previous is None:
                self.room_settings.pop("ui_prefs", None)
            else:
                self.room_settings["ui_prefs"] = previous
            raise

    def _hats_path(self) -> Path:
        data_dir = self.config.get("server", {}).get("data_dir", "./data")
        return Path(data_dir) / "hats.json"

    def _clean_agent_colors(self, raw) -> dict:
        """Validate a {name: "#rrggbb"} map (live updates and file loads share this)."""
        if not isinstance(raw, dict):
            return {}
        return {
            str(k)[:64]: v for k, v in raw.items()
            if isinstance(v, str) and _HEX_COLOR_RE.fullmatch(v)
        }

    def _save_agent_color_changes(self, changes: dict, seed) -> dict:
        """Persist one client's edits without replacing other clients' overrides."""
        previous = self.room_settings.get("agent_colors")
        previous_revision = self.room_settings.get("agent_colors_revision")
        colors = dict(previous) if previous is not None else self._clean_agent_colors(seed)
        colors.update(self._clean_agent_colors(changes))
        for name, color in changes.items():
            if color is None and len(name) <= 64:
                colors.pop(name, None)
        self.room_settings["agent_colors"] = colors
        self.room_settings["agent_colors_revision"] = (previous_revision or 0) + 1
        try:
            self._save_settings()
        except OSError:
            if previous is None:
                self.room_settings.pop("agent_colors", None)
            else:
                self.room_settings["agent_colors"] = previous
            if previous_revision is None:
                self.room_settings.pop("agent_colors_revision", None)
            else:
                self.room_settings["agent_colors_revision"] = previous_revision
            raise
        return colors

    def _quarantine_corrupt(self, p: Path, reason) -> None:
        """Keep an unreadable state file for recovery instead of silently dropping it.

        The next save would otherwise overwrite it with defaults and lose the
        original contents for good.
        """
        try:
            dest = p.with_name(f"{p.name}.corrupt-{time.strftime('%Y%m%d-%H%M%S')}")
            shutil.copy2(p, dest)
            log.warning("Could not read %s (%s); kept a copy at %s and using defaults", p, reason, dest)
        except Exception as exc:  # never let backup trouble block startup
            log.warning("Could not read %s (%s); backup failed too: %s", p, reason, exc)

    def _load_hats(self):
        p = self._hats_path()
        if p.exists():
            try:
                loaded = json.loads(p.read_text("utf-8"))
                if not isinstance(loaded, dict):
                    raise ValueError("expected a JSON object")
                self.agent_hats = loaded
            except Exception as exc:
                self._quarantine_corrupt(p, exc)
                self.agent_hats = {}

    def _save_hats(self):
        p = self._hats_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(p, json.dumps(self.agent_hats))

    def _sanitize_svg(self, svg: str) -> str:
        """Strip dangerous content from SVG string."""
        svg = _re.sub(r'<script[^>]*>.*?</script>', '', svg, flags=_re.DOTALL | _re.IGNORECASE)
        svg = _re.sub(r'\bon\w+\s*=', '', svg, flags=_re.IGNORECASE)
        svg = _re.sub(r'javascript\s*:', '', svg, flags=_re.IGNORECASE)
        return svg

    def set_agent_hat(self, agent: str, svg: str) -> str | None:
        """Validate, sanitize, and store a hat SVG. Returns error string or None."""
        svg = svg.strip()
        if not svg.lower().startswith("<svg"):
            return "Hat must be an SVG element (starts with <svg)."
        if len(svg) > 5120:
            return "Hat SVG too large (max 5KB)."
        svg = self._sanitize_svg(svg)
        self.agent_hats[agent.lower()] = svg
        self._save_hats()
        if self._event_loop:
            asyncio.run_coroutine_threadsafe(self.broadcast_hats(), self._event_loop)
        return None

    def clear_agent_hat(self, agent: str):
        """Remove an agent's hat."""
        key = agent.lower()
        if key in self.agent_hats:
            del self.agent_hats[key]
            self._save_hats()
            if self._event_loop:
                asyncio.run_coroutine_threadsafe(self.broadcast_hats(), self._event_loop)

    def _settings_path(self) -> Path:
        data_dir = self.config.get("server", {}).get("data_dir", "./data")
        return Path(data_dir) / "settings.json"

    def _normalize_chat_font(self, value):
        if not isinstance(value, str):
            return None
        # Older clients could save either of these IDs for the default sans stack.
        if value in ("sans", "serif"):
            return DEFAULT_CHAT_FONT
        return value if value in CHAT_FONTS else None

    def _valid_chat_font_size(self, value):
        return type(value) is int and 10 <= value <= 32

    def normalize_room_subtitle(self, value):
        """Clean a room subtitle, or return None if it is not usable.

        Collapses any internal whitespace so a pasted newline cannot break the
        header across two lines, and caps the length so a long name cannot crowd
        out the rest of the header.
        """
        if not isinstance(value, str):
            return None
        return " ".join(value.split())[:ROOM_SUBTITLE_MAX]

    def apply_room_subtitle(self, new: dict):
        """Apply a subtitle from a settings payload, if present and usable."""
        if "subtitle" not in new:
            return
        cleaned = self.normalize_room_subtitle(new["subtitle"])
        if cleaned is not None:
            self.room_settings["subtitle"] = cleaned

    def _normalize_toolbar_order(self, value: object) -> list[str] | None:
        if not isinstance(value, list) or len(value) not in (len(DEFAULT_TOOLBAR_ORDER) - 1, len(DEFAULT_TOOLBAR_ORDER)):
            return None
        if not all(isinstance(button, str) for button in value):
            return None
        buttons = set(value)
        if len(buttons) != len(value):
            return None
        expected = set(DEFAULT_TOOLBAR_ORDER)
        if buttons == expected:
            return value
        if buttons == expected - {"away-toggle"}:
            return [*value, "away-toggle"]
        return None

    def _normalize_hidden_controls(self, value: object) -> list[str] | None:
        if not isinstance(value, list):
            return None
        return list(dict.fromkeys(item for item in value if isinstance(item, str) and item in _HIDEABLE_CONTROLS))

    def _load_settings(self):
        self.room_settings.pop(channel_work_folders.SETTING, None)
        self.room_settings.pop("toolbar_order", None)
        self.room_settings.pop("agent_pill_order_names", None)
        self.room_settings["away"] = away.off()
        self.room_settings["idle_away_minutes"] = 0
        self.room_settings["quota_handoff_grace_minutes"] = 10
        self.room_settings["hidden_controls"] = []
        p = self._settings_path()
        if p.exists():
            try:
                saved = json.loads(p.read_text("utf-8"))
                if not isinstance(saved, dict):
                    raise ValueError("expected a JSON object")
                self.room_settings.update(saved)
            except Exception as exc:
                self._quarantine_corrupt(p, exc)
        # One-time move off the old default ("all"): loading every message per channel on
        # connect grows without bound. Users can still pick All in Settings afterwards.
        if not self.room_settings.get("history_default_v2"):
            if self.room_settings.get("history_limit") == "all":
                self.room_settings["history_limit"] = 50
            self.room_settings["history_default_v2"] = True
        # The file is hand-editable, so run synced options through the same
        # validators as live updates; drop them (back to "uninitialized") if invalid.
        if "ui_prefs" in self.room_settings:
            if isinstance(self.room_settings["ui_prefs"], dict):
                self.room_settings["ui_prefs"] = self._clean_ui_prefs(self.room_settings["ui_prefs"])
            else:
                del self.room_settings["ui_prefs"]
        if "agent_colors" in self.room_settings:
            if isinstance(self.room_settings["agent_colors"], dict):
                self.room_settings["agent_colors"] = self._clean_agent_colors(self.room_settings["agent_colors"])
            else:
                del self.room_settings["agent_colors"]
        revision = self.room_settings.get("agent_colors_revision")
        if type(revision) is not int or revision < 0:
            self.room_settings.pop("agent_colors_revision", None)
        # settings.json is hand-editable, so the file bypasses every check the
        # live update path applies. Re-normalise on load rather than trust it.
        self.room_settings["subtitle"] = self.normalize_room_subtitle(self.room_settings.get("subtitle")) or ""
        self.room_settings["font"] = self._normalize_chat_font(self.room_settings.get("font")) or DEFAULT_CHAT_FONT
        if not self._valid_chat_font_size(self.room_settings.get("font_size")):
            self.room_settings["font_size"] = DEFAULT_CHAT_FONT_SIZE
        if self.room_settings.get("theme_mode") not in THEME_MODES:
            self.room_settings["theme_mode"] = DEFAULT_THEME_MODE
        if self.room_settings.get("theme_palette") not in THEME_PALETTES:
            self.room_settings["theme_palette"] = DEFAULT_THEME_PALETTE
        saved_pill_order = self.room_settings.get("agent_pill_order")
        if isinstance(saved_pill_order, list) and len(saved_pill_order) <= _MAX_AGENT_PILL_ORDER:
            # Retired virtual pills used namespaced keys. Preserve the registered agent order.
            saved_pill_order = [identity for identity in saved_pill_order
                                if not (isinstance(identity, str) and ":" in identity)]
        pill_order = self._clean_agent_pill_order(saved_pill_order) or []
        self.room_settings["agent_pill_order"] = pill_order
        names = self._clean_pill_order_names(pill_order, self.room_settings.pop("agent_pill_order_names", None))
        if names:
            self.room_settings["agent_pill_order_names"] = names
        self._loaded_pill_order_names = self._recover_pill_order_names(pill_order, names)
        self.room_settings["toolbar_order"] = (
            self._normalize_toolbar_order(self.room_settings.get("toolbar_order")) or list(DEFAULT_TOOLBAR_ORDER)
        )
        self.room_settings["hidden_controls"] = self._normalize_hidden_controls(self.room_settings.get("hidden_controls")) or []
        self.room_settings["channels"] = ordered_room_channels(self.room_settings.get("channels"))
        self._channel_work_folders.load()
        self._normalise_channel_prefs()
        grace = self.room_settings.get("quota_handoff_grace_minutes")
        if type(grace) is not int or not 0 <= grace <= 1440:
            self.room_settings["quota_handoff_grace_minutes"] = 10
        self.room_settings["away"] = away.current(self.room_settings.get("away"), time.time())
        self.room_settings["idle_away_minutes"] = away.idle_minutes(self.room_settings.get("idle_away_minutes")) or 0

    def _clean_inactive_hours(self, value) -> int | None:
        """0 turns the Inactive group off; otherwise 1 hour to one year. None = invalid."""
        try:
            hours = int(value)
        except (TypeError, ValueError):
            return None
        return max(0, min(hours, 24 * 365))

    def _normalise_channel_prefs(self):
        """Keep archive/inactive settings valid: only real, non-general channels can be archived."""
        channels = self.room_settings.get("channels", [])
        archived = self.room_settings.get("archived_channels")
        if not isinstance(archived, list):
            archived = []
        self.room_settings["archived_channels"] = [
            c for i, c in enumerate(archived)
            if isinstance(c, str) and c not in BUILT_IN_CHANNELS and c in channels and c not in archived[:i]
        ]
        hours = self._clean_inactive_hours(self.room_settings.get("inactive_hours", 24))
        self.room_settings["inactive_hours"] = 24 if hours is None else hours

    def _record_channel_transition(self, channel: str, action: str, actor: str, *, source: str | None = None):
        if source is None:
            # Manual actions have no message ID. Use the identity of the committed
            # settings file so republishing the same transition reuses its key.
            try:
                saved = self._settings_path().stat()
            except OSError:
                log.warning("Could not identify the committed channel settings for the system journal")
                return
            source = f"settings:{saved.st_ino}:{saved.st_mtime_ns}"
        self._system_event(f"channel:{channel}:{source}:{action}", category="channels",
                      action=action, actor=actor, channel=channel)

    def _unarchive_for_activity(self, channel: str, msg_type: str, sender: str = "", *, source=None) -> bool:
        """A message from a person or agent in an archived channel brings it back. Automated notices
        (join/leave/system types, or anything sent by "system") don't count, so an agent disconnecting
        doesn't pull an archived channel out of the Archived group."""
        if is_system_channel(channel) or msg_type in ("system", "leave", "join") or sender == "system":
            return False
        archived = self.room_settings.get("archived_channels", [])
        if channel not in archived:
            return False
        self.room_settings["archived_channels"] = [c for c in archived if c != channel]
        self._save_settings()
        self._record_channel_transition(channel, "restored", "activity", source=source)
        return True

    def _room_settings_with_away(self) -> dict:
        settings = {**self.room_settings, "away": self._away_state.payload()}
        settings.pop(channel_work_folders.SETTING, None)
        return settings

    def _settings_payload(self) -> dict:
        """Settings as sent to clients: persisted values plus live per-channel activity."""
        ports = getattr(self.app.state, "web_ports", None)
        return {
            **self._room_settings_with_away(),
            "channel_activity": self._channel_activity(),
            "agent_pill_order_names": self._pill_order_names(self.room_settings.get("agent_pill_order", [])),
            "configured_role_titles": configured_role_titles(),
            **({"web_port": ports.payload()} if ports is not None else {}),
        }

    def _pill_order_names(self, order: list[str], current: dict[str, str] | None = None) -> dict[str, str]:
        # On an explicit reorder, save the current ID and name where available.
        names = {}
        used_names = set()
        for source in (current, self._loaded_pill_order_names):
            for identity, name in reversed(self._clean_pill_order_names(order, source).items()):
                if identity not in names and name not in used_names:
                    names[identity] = name
                    used_names.add(name)
        return names

    def _set_pill_order(self, order: list[str]) -> None:
        names = self._pill_order_names(order, self._known_pill_order_names())
        self.room_settings["agent_pill_order"] = order
        self.room_settings["agent_pill_order_names"] = names
        self._loaded_pill_order_names = names

    def _channel_activity(self) -> dict[str, float]:
        """Newest activity per channel: main-chat messages and real job-thread replies."""
        latest = self.require_store().channel_activity()
        if self.jobs is not None:
            for channel, ts in self.jobs.channel_activity().items():
                if ts > latest.get(channel, 0):
                    latest[channel] = ts
        return latest

    def _save_settings(self):
        p = self._settings_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(p, json.dumps(self.room_settings, indent=2))

    def _rename_channel_references(self, old_name: str, new_name: str):
        # Keep the old name available for retry until both dependent stores are saved.
        self.require_schedules().rename_channel(old_name, new_name)
        self.require_jobs().rename_channel(old_name, new_name)
        for job in self.require_jobs().list_all(channel=new_name):
            self._on_job_change("update", job)
        for schedule in self.require_schedules().list_all():
            if schedule.get("channel") == new_name:
                self._on_schedule_change("update", schedule)

    def _extract_agent_token(self, request: Request | WebSocket) -> str:
        auth = request.headers.get("authorization", "")
        if auth and auth.lower().startswith("bearer "):
            return auth[7:].strip()
        return request.headers.get("x-agent-token", "").strip()

    def _resolve_authenticated_agent(self, request: Request | WebSocket) -> dict | None:
        if not self.registry:
            return None
        token = self._extract_agent_token(request)
        if not token:
            return None
        return self.registry.resolve_token(token)

    def _install_security_middleware(self, token: str, cfg: dict):
        self.session_token = token
        self.app.add_middleware(
            SecurityMiddleware,
            port=configured_port(cfg),
            session_token=token,
            resolve_agent=lambda bearer: self.registry and self.registry.resolve_token(bearer),
            archive_job_authorizer=self._archive_job_authorizer,
            ready_path=WEB_READY_PATH,
            plugin_asset_prefix=ASSET_PREFIX,
        )

    def configure(self,
        cfg: dict, session_token: str = "", *, decision_mail_transport=None,
        handle_decision_mail_reply=None, matches_decision_mail_reply=None, startup_rules_file: Path | None = None,
        quota_storage_isolated=None,
    ):
        upload_root = resolve_upload_root(cfg)
        configure_role_groups(cfg.get("role_groups"))
        watchdog_interval = interval_seconds(cfg)
        self.config = cfg
        approvals = cfg.get("job_approvals", {})
        obsolete = [key for key in ("claude_identity_id", "agy_identity_id") if key in approvals]
        if obsolete:
            log.warning("Ignoring obsolete [job_approvals] keys: %s", ", ".join(obsolete))

        # --- Security: store the session token and install middleware ---
        self._install_security_middleware(session_token, cfg)

        data_dir = cfg.get("server", {}).get("data_dir", "./data")
        Path(data_dir).mkdir(parents=True, exist_ok=True)
        log_path = Path(data_dir) / "dchatroom_log.jsonl"
        self.store = message_store = MessageStore(str(log_path))

        def record_event(key, **fields):
            return record_system_event(message_store, key, **fields)

        system_boot = BootEvents(data_dir, _SERVER_BOOT_ID, record_event)
        self.app.state.system_boot = system_boot
        self.store.upload_dir = upload_root

        # Rules store — migrates from legacy decisions.json automatically
        rules_path = Path(data_dir) / "rules.json"
        legacy_decisions = Path(data_dir) / "decisions.json"
        if not rules_path.exists() and legacy_decisions.exists():
            legacy_decisions.rename(rules_path)
        self.rules = RuleStore(str(rules_path))
        self.rules.on_change(self._on_rule_change)
        self.app.state.rule_store = self.rules
        self.app.state.resolve_rule_agent = self._resolve_authenticated_agent
        self.app.state.rule_message_store = self.store

        self.summaries = SummaryStore(str(Path(data_dir) / "summaries.json"))

        # Migrate legacy activities.json → jobs.json
        jobs_path = Path(data_dir) / "jobs.json"
        legacy_activities = Path(data_dir) / "activities.json"
        if not jobs_path.exists() and legacy_activities.exists():
            legacy_activities.rename(jobs_path)

        self.jobs = JobStore(str(jobs_path), history_next_id=self.store.next_job_id_from_history, message_store=self.store,
                        boot_id=_SERVER_BOOT_ID, wait_identity=self._registered_wait_assignee, record_event=record_event,
                        notify_decision_closed=self._notify_closed_decision,
                        known_handoff_identity=lambda identity: bool(self.registry and self.registry.is_known_identity(identity)))
        self.jobs.on_change(self._on_job_change)
        limits = RotationLimits.from_config(cfg)
        job_store = self.jobs
        data_path = Path(data_dir).resolve()
        self.app.state.decision_template_path = data_path / DECISION_TEMPLATE_FILENAME

        def rotate_data():
            job_store.reconcile_decision_cards()
            maintain(data_path, message_store, job_store, limits)

        rotate_data()
        rotation_sources = (log_path, jobs_path, *(data_path / name for name in SERVER_LOGS))

        def rotation_journal_pending():
            return any(rotation_pending(source) for source in rotation_sources)

        maintenance_failed = threading.Event()
        if rotation_journal_pending():
            maintenance_failed.set()
        self.app.state.maintenance_failed = maintenance_failed

        self.schedules = ScheduleStore(str(Path(data_dir) / "schedules.json"))
        self.schedules.on_change(self._on_schedule_change)
        self.app.state.schedule_store = self.schedules

        max_hops = cfg.get("routing", {}).get("max_agent_hops", 4)

        # Registry: single source of truth for all live agent state
        self.registry = RuntimeRegistry(data_dir=data_dir, record_lifecycle=system_boot.agent)
        self.registry.seed(cfg.get("agents", {}))
        system_boot.set_prior_agents(self.registry.get_identity_ids())
        self.registry.on_change(self._on_registry_change)
        room_registry = self.registry

        def current_producer_registration(name, identity, epoch):
            instance = room_registry.get_instance(name, include_reclaimable=True)
            return bool(instance and instance["identity_id"] == identity and instance["epoch"] == epoch)

        producers = QuotaProducers(
            data_dir, current_registration=current_producer_registration,
            isolated=quota_storage_isolated or (lambda _state, _directory, _retirements: False),
            clock=time.time,
            initialize_registry=self.registry.initialize_quota_fences,
        )
        self.app.state.quota_producers = producers
        self.registry.on_retirement(lambda identities, _names: producers.retire(identities))

        # Router starts with base agent names (backward compat for direct MCP users),
        # registry.on_change updates it dynamically when instances register/deregister
        from aichat.server.mcp_bridge import capture_status_presence, get_all_roles, is_needs_input, is_online

        def quota_fallback(job):
            assignment = job.get("assignment") or {}
            assigner = assignment.get("assigned_by_identity_id")
            pause = producers.pause(assigner)
            if pause is None:
                return None
            role = room_registry.quota_leader_role(assigner)
            claude_name = approvals.get("claude_name", "claude")
            agy_name = approvals.get("agy_name", "agy")
            chain = {
                "orchestrator": (("codex", "architect"), (agy_name, "ux lead")),
                "architect": ((claude_name, "orchestrator"),),
            }.get(role or "")
            if chain is None:
                return None
            for name, fallback_role in chain:
                candidate = room_registry.get_instance(name)
                if not candidate:
                    continue
                identity = candidate["identity_id"]
                if (identity != assigner and is_online(name) and not is_needs_input(name)
                        and producers.pause(identity) is None
                        and room_registry.has_active_leader_authority(name, identity, role=fallback_role)):
                    return {"episode": pause["episode"], "identity_id": identity, "name": name}
            return {"episode": pause["episode"], "identity_id": None, "name": None}

        def quota_policy_exclusions(job, blocked):
            policy = job["handoff_policy"]
            return blocked | set(policy["excluded"]) | {policy[key] for key in ("lead", "security", "qa")}

        def select_handoff(job, blocked):
            return select_quota_handoff_worker(
                room_registry.get_all(), required_subtype=job["handoff_policy"]["worker_subtype"],
                subtype_for=room_registry.verified_worker_subtype, excluded=quota_policy_exclusions(job, blocked),
                is_paused=producers.pause, capture_presence=capture_status_presence,
            )

        def valid_handoff_reservation(job, offer, blocked):
            identity = offer["assignee_identity_id"]
            subtype = room_registry.verified_worker_subtype(offer["assignee_name"], identity, include_reclaimable=True)
            return identity not in quota_policy_exclusions(job, blocked) and subtype == job["handoff_policy"]["worker_subtype"]

        def accept_handoff(job, offer, blocked):
            identity = offer["assignee_identity_id"]
            name = offer["assignee_name"]
            return (
                valid_handoff_reservation(job, offer, blocked)
                and room_registry.is_active_identity(identity)
                and producers.pause(identity) is None and is_online(name) and not is_needs_input(name)
            )

        job_store.configure_quota_handoffs(
            producers, grace=lambda: self.room_settings.get("quota_handoff_grace_minutes", 10),
            select=select_handoff, accept_recipient=accept_handoff, clock=time.time,
            reservation_valid=valid_handoff_reservation, fallback=quota_fallback,
        )

        agent_names = list(cfg.get("agents", {}).keys())
        self.router = Router(
            agent_names=agent_names,
            default_mention=cfg.get("routing", {}).get("default", "none"),
            max_hops=max_hops,
            online_checker=lambda: set(self.registry.get_active_names()) if self.registry else set(),
            roles_checker=get_all_roles,
        )
        self.agents = AgentTrigger(self.registry, data_dir=data_dir, quota_pause=producers.pause)
        self.agents.mentions.history.changed = self._notify_receipts
        self.app.state.job_service = JobService(self.jobs, self.router, self.registry, self.agents)

        # Sessions
        self.session_store = SessionStore(
            str(Path(data_dir) / "session_runs.json"),
            templates_dir=str(INSTALL_ROOT / "session_templates"),
        )
        self.session_engine = SessionEngine(self.session_store, self.store, self.agents, self.registry)
        self.session_store.on_change(self._on_session_change)

        # Bridge: when ANY message is added to store (including via MCP),
        # broadcast to all WebSocket clients
        self.store.on_message(self._on_store_message)
        self.store.on_log_status(self._on_log_status)

        self._load_settings()
        self._away_state = away.AwayState(self.room_settings, lambda: self._save_settings())
        self._load_hats()
        self._configure_decision_mail(
            data_path, decision_mail_transport, handle_decision_mail_reply, matches_decision_mail_reply,
        )
        from aichat.server.mcp_bridge import presence_state
        self.job_watchdog = JobWatchdog(self.jobs, self.store, self.registry, self.agents, self._watchdog_operator,
                                   watchdog_interval, presence_state)

        # Apply saved loop guard setting
        if "max_agent_hops" in self.room_settings:
            self.router.max_hops = self.room_settings["max_agent_hops"]

        if startup_rules_file is not None:
            from aichat.server.startup_rules_import import apply_rules_file

            apply_rules_file(startup_rules_file, self.rules, message_store)

        # Delivery recovery is independent of which wakes routing opts into the
        # guard. The existing channel names are the current room scope identifiers.
        def scope_deleted(scope_id):
            try:
                channels = json.loads((data_path / "settings.json").read_text(encoding="utf-8")).get("channels")
            except (OSError, ValueError, AttributeError):
                return False
            return (isinstance(channels, list) and "general" in channels
                    and all(isinstance(channel, str) for channel in channels) and scope_id not in channels)

        def source_lease(source):
            if source.job_id is not None:
                return job_store.lease_wake_source(
                    source.job_id, source.scope.id, source.generation, source.message_id, source.uid,
                )
            scope_id = source.scope.id

            return message_store.lease_wake_source(
                source.message_id, source.uid, lambda channel: channel == scope_id, lambda: scope_deleted(scope_id),
            )

        def scope_lease(scope):
            if scope.kind == "job":
                return job_store.lease_wake_scope(scope.id)
            return message_store.lease_wake_scope(scope.id, lambda: scope_deleted(scope.id))

        def known_scopes():
            for kind, identifiers in (("channel", self.room_settings["channels"]), ("job", job_store.wake_scope_ids())):
                for identifier in identifiers:
                    try:
                        yield GuardScope(kind, identifier)
                    except ValueError:
                        log.warning("Skipping an invalid %s scope during wake delivery recovery", kind)

        delivery = WakeDelivery(data_path / "wake_delivery", source_lease, self.agents,
                                scope_lease=scope_lease, known_scopes=known_scopes)
        self.app.state.wake_delivery = delivery
        delivery.maintain()

        def maintain_background_data():
            rotate_data()
            delivery.maintain()
            try:
                self.require_job_watchdog().prune_receipts()
            except OSError:
                log.exception("Could not clean up acknowledged Job watchdog wakes")
            # Rotation can retain a journal and continue maintaining other sources.
            if rotation_journal_pending():
                raise RotationJournalError("Pending rotation journal")

        idle = idle_shutdown.from_config(cfg)
        start_background_runners(
            check_room=self._make_background_check(data_path, idle, self.job_watchdog, system_boot=system_boot),
            dispatch_schedules=self._dispatch_due_schedules,
            maintain_data=maintain_background_data,
            maintenance_interval=CHECK_INTERVAL,
            maintenance_failed=maintenance_failed,
            logger=log,
        )

    def _system_event(self, key, **fields):
        return record_system_event(self.store, key, **fields)

    def _watchdog_operator(self):
        username = self.room_settings.get("username", "user")
        username = username.strip() if isinstance(username, str) else ""
        # Browser mention notifications match the room username. Operator authentication
        # below still uses the configured approval identity and session credentials.
        return username or "user"

    def _decision_mail_asker(self, card):
        identity = card.get("sender_identity") if card.get("sender_kind") == "agent" else None
        if identity and self.registry:
            author = self.registry.get_active_instance_by_identity(identity)
            return author["name"] if author else None
        return card.get("sender")

    def _configure_decision_mail(self, data_path, transport, handle_reply, matches_reply):
        from aichat.server import mcp_bridge

        mcp_bridge.set_app_context(self)
        mcp_bridge.set_decision_change_notifier(self._notify_decision_message)
        self.app.state.decision_mail_store = None
        self.app.state.decision_mail_runner = None
        set_relay = getattr(mcp_bridge, "set_decision_mail_relay", None)
        if set_relay is not None:
            set_relay()
        settings = self.config.get("decision_email", {})
        mail_path = data_path / "decision_mail.json"
        if not isinstance(settings, dict) or settings.get("enabled") is not True:
            if mail_path.is_file():
                try:
                    repair_verified_questions(DecisionMailStore(mail_path), self.store)
                except (OSError, ValueError, TypeError, KeyError, AttributeError):
                    log.warning("Could not repair decision mail markers from local history")
            return
        reply_check_options = {}
        for key in ("reply_check_seconds", "reply_check_max_age_seconds"):
            if key in settings:
                value = settings[key]
                if type(value) is not int or value <= 0:
                    log.warning(f"Decision email disabled. {key} must be a positive integer")
                    return
                reply_check_options[key] = value
        recipient = settings.get("recipient")
        if not isinstance(recipient, str) or not _re.fullmatch(r"[^\s@<>,;]+@[^\s@<>,;]+", recipient):
            log.warning("Decision email disabled. One configured recipient is required")
            return

        reply_from = settings.get("reply_from", recipient)
        if "reply_from" in settings:
            try:
                if not isinstance(reply_from, str) or Address(addr_spec=reply_from).addr_spec != reply_from:
                    raise ValueError
            except (ValueError, HeaderParseError):
                log.warning("Decision email disabled. reply_from must be one bare email address")
                return

        options = {
            "recipient": recipient, "get_username": self._watchdog_operator,
            "get_room_title": lambda: self.room_settings.get("title", "aiChat"),
            "is_away": self._away_state.is_on,
            "notify": self._notify_decision_mail, "desktop_origin": web_ui_url("127.0.0.1", configured_port(self.config)),
            "notify_message": self._notify_decision_message,
            "record_event": self._system_event,
        }
        mail_store = DecisionMailStore(mail_path)
        try:
            repair_verified_questions(mail_store, self.store)
        except OSError:
            log.warning("Decision mail marker repair will retry on the next pass")
        if transport is not None:
            coordinator = DecisionMailCoordinator(
                mail_store, self.store, self.jobs, transport, handle_reply=handle_reply, matches_reply=matches_reply, **options,
            )
        else:
            if set_relay is None:
                log.warning("Decision email disabled. The leader relay bridge is unavailable")
                return
            from aichat.mail.leader_relay import LeaderRelay, valid_leader_name

            leader_names = settings.get("gmail_leaders", [])
            if not isinstance(leader_names, list) or not leader_names or not all(map(valid_leader_name, leader_names)):
                log.warning("Decision email disabled. Exact Gmail leader chat names are required")
                return
            cleanup_names = settings.get("gmail_cleanup_leaders", [])
            if not isinstance(cleanup_names, list) or not all(
                valid_leader_name(name) and name in leader_names for name in cleanup_names
            ):
                log.warning("Decision email disabled. gmail_cleanup_leaders must be a list of names in gmail_leaders")
                return
            attachment_names = settings.get("gmail_attachment_leaders", [])
            if not isinstance(attachment_names, list) or not all(
                valid_leader_name(name) and name in leader_names for name in attachment_names
            ):
                log.warning("Decision email disabled. gmail_attachment_leaders must be a list of names in gmail_leaders")
                return
            try:
                relay = LeaderRelay(
                    self.registry, self.agents, leader_names, get_role=mcp_bridge.get_role, is_online=mcp_bridge.is_online,
                    html_only_leaders=settings.get("gmail_html_only_leaders", ()), cleanup_leaders=cleanup_names,
                    attachment_leaders=attachment_names,
                )
            except ValueError:
                log.warning("Decision email disabled. gmail_html_only_leaders must be a list of names in gmail_leaders")
                return
            handler = ReplyHandler(
                transport=None, messages=self.store, address=reply_from, username=self._watchdog_operator,
                resolve_choice=bind_decision_resolver(
                    self.job_write_handlers.resolve_decision_choice, lambda: self._event_loop, self.store,
                ),
                scope_current=lambda entry: coordinator.scope_is_current(entry),
                resolve_asker=self._decision_mail_asker,
                jobs=self.jobs,
            )
            coordinator = DecisionMailRelayCoordinator(
                mail_store, self.store, self.jobs, select_leader=relay.select_leader,
                wake_leader=relay.wake_leader, apply_reply=handler.apply_reply, reply_from=reply_from,
                select_cleanup_leader=relay.select_cleanup_leader, allows_cleanup=relay.allows_cleanup,
                select_attachment_leader=relay.select_attachment_leader, allows_attachments=relay.allows_attachments,
                **reply_check_options, **options,
            )
            set_relay(coordinator, relay)
        self.app.state.decision_mail_store = mail_store
        self.app.state.decision_mail_runner = DecisionMailRunner(coordinator)

    def _notify_receipts(self):
        if self._event_loop is not None and self._event_loop.is_running():
            event = json.dumps({"type": "mention_receipts"})
            asyncio.run_coroutine_threadsafe(self._broadcast(event), self._event_loop)

    def _notify_decision_mail(self, state):
        if self._event_loop is not None and self._event_loop.is_running():
            event = json.dumps({"type": "decision_mail", "data": state})
            asyncio.run_coroutine_threadsafe(self._broadcast(event), self._event_loop)

    def _notify_decision_message(self, message):
        self._publish_decision_update(message, lambda current: (
            current.get("decision_emailed") is True or bool(current.get("decision_chat_resolution"))
        ))

    def _notify_closed_decision(self, message):
        self._publish_decision_update(message, lambda current: bool((current.get("metadata") or {}).get("closed_by_job")))

    def _publish_decision_update(self, message, matches):
        loop = self._event_loop
        if loop is None or not loop.is_running():
            return

        async def publish():
            # Re-read on the event loop so a concurrent resolution or deletion
            # cannot be overwritten by the worker's earlier message snapshot.
            current = self.require_store().get_by_id(message["id"])
            if (current and current.get("uid") == message["uid"]
                    and matches(current)):
                await self._broadcast(json.dumps({"type": "message_update", "message": current}))

        asyncio.run_coroutine_threadsafe(publish(), loop)

    async def _start_decision_mail(self):
        path = getattr(self.app.state, "decision_template_path", None)
        if path is not None:
            await asyncio.to_thread(check_decision_template, path)
        runner = getattr(self.app.state, "decision_mail_runner", None)
        if runner is not None:
            loop = asyncio.get_running_loop()
            if self._event_loop is not loop:
                self.set_event_loop(loop)
            runner.start()

    async def _stop_decision_mail(self):
        from aichat.server import mcp_bridge

        runner = getattr(self.app.state, "decision_mail_runner", None)
        if runner is not None:
            await asyncio.to_thread(runner.stop)
        set_relay = getattr(mcp_bridge, "set_decision_mail_relay", None)
        if set_relay is not None:
            set_relay()

    def _browser_operator(self, request: Request | WebSocket, *, browser_token: str | None = None) -> str | None:
        origin = request.headers.get("origin")
        if origin and not origin_allowed(origin, configured_port(self.config)):
            return None
        return verify_operator(
            request, self.config, self.session_token,
            room_username=self._watchdog_operator(), is_host_interface=is_local_client,
            browser_token=browser_token,
        )

    def _away_operator(self, request: Request | WebSocket, *, browser_token: str | None = None) -> bool:
        return self._browser_operator(request, browser_token=browser_token) is not None

    async def verify_decision_email_template(self, request: Request):
        headers = {"Cache-Control": "no-store"}
        if not self._away_operator(request):
            return JSONResponse({"error": "Operator authorization required"}, status_code=403, headers=headers)
        path = getattr(request.app.state, "decision_template_path", None)
        if path is None:
            return JSONResponse({"error": "Server data directory unavailable"}, status_code=503, headers=headers)
        result = await asyncio.to_thread(check_decision_template, path)
        saved_at = datetime.fromtimestamp(result.saved_at, timezone.utc) if result.saved_at is not None else None
        return JSONResponse({
            "state": result.state,
            "path": str(path),
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "saved_at": saved_at.isoformat() if saved_at else None,
            "diagnostics": [{"line": result.line, "message": result.message}] if result.message else [],
        }, headers=headers)

    async def _record_operator_activity(self, revision: str) -> None:
        try:
            changed = self._away_state.activity(revision)
        except OSError:
            log.exception("Could not save cleared Away state")
            return
        if changed:
            self._system_event(f"away:{self._away_state.revision}:activity", category="away", action="cleared_activity",
                          actor="activity")
            await self.broadcast_settings()

    async def _record_operator_http_message(self, request: Request) -> None:
        if self._away_operator(request):
            await self._record_operator_activity(self._away_state.revision)

    async def _check_idle_away(self) -> None:
        try:
            changed = self._away_state.tick()
        except OSError:
            log.exception("Could not save automatic Away state")
            return
        if changed:
            self._system_event(f"away:{self._away_state.revision}:idle", category="away", action="set_idle", actor="idle")
            await self.broadcast_settings()

    def _registered_wait_assignee(self, name):
        instance = self.registry.get_instance(name, include_reclaimable=True) if self.registry else None
        return instance["identity_id"] if instance else None

    def _dispatch_wait_wakes(self):
        for wake in self.require_jobs().pending_wait_wakes():
            identity = wake["identity"]
            if identity is None:
                instance = self._registered_wait_assignee(wake["assignee"])
                if instance is not None:
                    identity = self.require_jobs().bind_wait_wake(wake["job_id"], wake["uid"], instance)
            if identity is None:
                continue
            if self.require_agents().queue_job_wait_wake(identity, channel=wake["channel"], job_id=wake["job_id"],
                                         text=wake["text"], wake_uid=wake["uid"]):
                self.require_jobs().finish_wait_wake(wake["job_id"], wake["uid"])

    def _make_background_check(self, data_dir: Path, idle: idle_shutdown.IdleShutdown | None, watchdog, *, system_boot=None):
        """Build one room maintenance pass with per-runner presence state."""
        from aichat.server import mcp_bridge

        _known_online: set[str] = set()  # agents we've seen join — track for leave messages
        _posted_leave: set[str] = set()  # agents we've already posted a leave for — debounce

        _known_active = set()
        _known_needs: set[str] = set()

        def check_room() -> bool:
            if system_boot is not None:
                system_boot.flush_reconnects()
            if self._away_state.awaiting_idle() and self._event_loop is not None and self._event_loop.is_running():
                asyncio.run_coroutine_threadsafe(self._check_idle_away(), self._event_loop)
            # Recovery flags
            try:
                for flag in data_dir.glob("*_recovered"):
                    agent_name = flag.read_text("utf-8").strip()
                    flag.unlink()
                    self.require_store().add(
                        "system",
                        f"Agent routing for {agent_name} interrupted — auto-recovered. "
                        "If agents aren't responding, try sending your message again."
                    )
            except Exception:
                pass

            # Pending instances (slot 2+) wait for human naming or agent claim.
            # No auto-confirm — identity must be explicitly resolved.

            # Presence expiry — post leave messages (but do NOT deregister).
            # Deregistration only happens via /api/deregister (wrapper shutdown)
            # OR the 60s crash timeout below.
            # Short timeout (10s) prevents slot theft when MCP tool calls are intermittent.
            try:
                now = time.monotonic()
                with mcp_bridge._presence_lock:
                    currently_online = {
                        name for name, ts in mcp_bridge._presence.items()
                        if now - ts < mcp_bridge.PRESENCE_TIMEOUT
                    }
                    currently_active = set()
                    for name, active in mcp_bridge._activity.items():
                        if active:
                            if now - mcp_bridge._activity_ts.get(name, 0) < mcp_bridge.ACTIVITY_TIMEOUT:
                                currently_active.add(name)
                            else:
                                mcp_bridge._activity[name] = False  # auto-expire

                _posted_leave.update(self._expire_crashed_agents(now))
                # A heartbeat may have refreshed both registration and presence
                # while the earlier snapshot was being checked for timeouts.
                with mcp_bridge._presence_lock:
                    currently_online = {
                        name for name, ts in mcp_bridge._presence.items()
                        if now - ts < mcp_bridge.PRESENCE_TIMEOUT
                    }
                registered = set(self.require_registry().get_all_names())

                # Detect registered instances going offline (leave message only)
                timed_out = registered - currently_online
                for name in timed_out:
                    inst = self.require_registry().get_instance(name)
                    if not inst:
                        continue
                    # Skip names that were just renamed (not actually offline)
                    with mcp_bridge._presence_lock:
                        was_renamed = name in mcp_bridge._renamed_from
                        if was_renamed:
                            mcp_bridge._renamed_from.discard(name)
                    if was_renamed:
                        continue
                    # Post leave message ONCE per offline transition (debounced)
                    if name not in _posted_leave:
                        _posted_leave.add(name)
                        self.require_store().add(name, f"{name} disconnected", msg_type="leave", channel=self._agent_last_channel.get(name, self._last_active_channel))

                # Clear leave debounce for agents that came back online
                _posted_leave.difference_update(currently_online)

                # Detect other agents (non-registered) going offline
                went_offline = (_known_online - currently_online) - timed_out
                for name in went_offline:
                    # Skip leave messages for names that were just renamed
                    with mcp_bridge._presence_lock:
                        was_renamed = name in mcp_bridge._renamed_from
                        if was_renamed:
                            mcp_bridge._renamed_from.discard(name)
                    if was_renamed:
                        continue
                    if not self.require_registry().is_registered(name) and name not in _posted_leave:
                        _posted_leave.add(name)
                        self.require_store().add(name, f"{name} disconnected", msg_type="leave", channel=self._agent_last_channel.get(name, self._last_active_channel))

                if _known_online != currently_online and self._event_loop:
                    asyncio.run_coroutine_threadsafe(self.broadcast_status(), self._event_loop)

                # Clear stale activity for agents that went offline
                with mcp_bridge._presence_lock:
                    stale_active = [n for n in mcp_bridge._activity
                                    if mcp_bridge._activity.get(n) and n not in currently_online]
                    for n in stale_active:
                        mcp_bridge._activity[n] = False
                    if stale_active:
                        currently_active -= set(stale_active)

                currently_needs = {n for n in currently_online if mcp_bridge.is_needs_input(n)}
                mcp_bridge.expire_status_activity()
                if currently_needs != _known_needs:
                    _known_needs.clear()
                    _known_needs.update(currently_needs)
                    if self._event_loop:
                        asyncio.run_coroutine_threadsafe(self.broadcast_status(), self._event_loop)

                # Broadcast status on any change (online set or activity set)
                if currently_active != _known_active or _known_online != currently_online:
                    _known_active.clear()
                    _known_active.update(currently_active)
                    if self._event_loop:
                        asyncio.run_coroutine_threadsafe(self.broadcast_status(), self._event_loop)
                _known_online.clear()
                _known_online.update(currently_online)

                # Idle auto-shutdown: no browser tabs and no agents connected.
                if idle and self._shutdown_hook:
                    agents_connected = len(set(self.require_registry().get_all_names()) | currently_online)
                    scheduled_work = (
                        (self.schedules is not None and self.schedules.has_active())
                        or self.app.state.decision_mail_runner is not None
                        or self._away_state.awaiting_idle()
                    )
                    if idle.check(len(self.ws_clients), agents_connected, now, scheduled_work=scheduled_work):
                        log.info("Idle auto-shutdown: no browser or agents connected for %ss",
                                 int(idle.grace_seconds))
                        self._shutdown_hook()
                        return False
            except Exception:
                pass

            try:
                self.require_registry().reconcile_quota_fences()
                self.app.state.quota_producers.retry_cleanup()
                self.require_jobs().reconcile_quota_pauses(time.time())
            except OSError:
                log.exception("Could not reconcile quota pauses")
            self.require_agents().dispatch_job_invitations(self.require_jobs())
            wait_readiness = getattr(self.app.state, "job_waits_ready", None)
            if wait_readiness is not None and wait_readiness.is_set():
                try:
                    self._dispatch_wait_wakes()
                except OSError:
                    log.exception("Could not dispatch a pending Job wait wake")
            try:
                watchdog.tick(_posted_leave)
            except Exception:
                log.exception("Active Job watchdog check failed")

            return True

        return check_room

    def _expire_crashed_agents(self, now: float) -> set[str]:
        """Remove crashed registrations only if their identity and lease are still stale."""
        from aichat.server import mcp_bridge

        expired = set()
        cutoff = now - self.require_registry().HEARTBEAT_TIMEOUT
        for name, instance in self.require_registry().get_all().items():
            with mcp_bridge._presence_lock:
                last_presence = mcp_bridge._presence.get(name, 0)
            if not 0 < last_presence < cutoff:
                continue
            if not self.require_registry().deregister(name, reclaimable=True, identity_id=instance["identity_id"],
                                       last_seen_before=cutoff):
                continue
            if not mcp_bridge.purge_identity(name, require_unregistered=True):
                continue
            if self.require_registry().is_registered(name):
                continue
            self.require_registry().clean_renames_for(name)
            log.info("Crash timeout: deregistered %s (no heartbeat for %ss)",
                     name, self.require_registry().HEARTBEAT_TIMEOUT)
            self.require_store().add(name, f"{name} disconnected (timeout)", msg_type="leave",
                      channel=self._agent_last_channel.get(name, self._last_active_channel))
            expired.add(name)
        return expired

    def _migrate_agent_last_channel(self, old_name: str, new_name: str):
        """Re-key _agent_last_channel across an agent rename.

        Without this, a disconnect for the post-rename name misses the map and
        falls back to the global last-active channel — putting the leave message
        back in the wrong channel. Call this beside every migrate_identity /
        rename_sender path (slot-1 rename, renamed-back, websocket rename_agent,
        /api/label)."""
        if old_name == new_name:
            return
        ch = self._agent_last_channel.pop(old_name, None)
        if ch is not None:
            self._agent_last_channel[new_name] = ch

    def set_event_loop(self, loop):
        self._event_loop = loop

    def set_shutdown_hook(self, fn):
        self._shutdown_hook = fn

    def _on_log_status(self):
        if self._event_loop is not None:
            asyncio.run_coroutine_threadsafe(self._broadcast_log_status(), self._event_loop)

    async def _broadcast_log_status(self):
        await self._broadcast(json.dumps({"type": "log_status", "data": self.require_store().log_status()}))

    def _dispatch_due_schedules(self) -> None:
        if self.schedules is None:
            return
        for candidate in self.schedules.run_due():
            schedule_id = candidate["id"]
            try:
                with self.schedules.dispatch_due(schedule_id) as schedule:
                    if schedule is None:
                        continue
                    sender = schedule.get("created_by", "user")
                    mentions = " ".join(f"@{target}" for target in schedule["targets"] if target)
                    channel = schedule.get("channel", "general")
                    posted = self._post_scheduled_message(schedule, sender, f"{mentions} {schedule['prompt']}", channel)
                key = f"schedule:{schedule_id}:{schedule.get('created_at')}:{schedule['next_run']}"
                persistence_failed = isinstance(posted, dict) and "persistence_error" in posted
                if not persistence_failed:
                    self._system_event(f"{key}:dispatched", category="schedules", action="dispatched",
                                  actor="scheduler", channel=channel)
                if schedule.get("one_shot"):
                    settled = self.schedules.delete(schedule_id)
                else:
                    settled = self.schedules.mark_run(schedule_id)
                if persistence_failed and settled is not None:
                    self._system_event(f"{key}:failed", category="schedules", action="failed",
                                  actor="scheduler", channel=channel)
            except Exception:
                log.exception("Could not dispatch schedule %s", schedule_id)

    def _post_scheduled_message(self, schedule: dict, sender: str, text: str, channel: str) -> dict:
        if is_system_channel(channel):
            raise ValueError(SYSTEM_READ_ONLY)
        if schedule.get("one_shot"):
            delivery_uid = str(uuid.uuid5(
                uuid.NAMESPACE_URL,
                f"dchatroom:one-shot:{schedule['id']}:{schedule.get('created_at')}",
            ))
            return self.require_store().add(sender, text, channel=channel, sender_kind="human", uid=delivery_uid, once=True)
        return self.require_store().add(sender, text, channel=channel, sender_kind="human")

    def _on_rule_change(self, action: str, rule: dict):
        """Called from any thread when a rule changes."""
        if self._event_loop is None:
            return
        try:
            loop = asyncio.get_running_loop()
            if loop is self._event_loop:
                asyncio.ensure_future(self.broadcast_rule(action, rule))
                return
        except RuntimeError:
            pass
        asyncio.run_coroutine_threadsafe(self.broadcast_rule(action, rule), self._event_loop)

    def _on_job_change(self, action: str, data: dict):
        """Called from any thread when a job changes."""
        if action == "decision":
            return
        if self._event_loop is None:
            return
        try:
            loop = asyncio.get_running_loop()
            if loop is self._event_loop:
                asyncio.ensure_future(self.broadcast_job(action, data))
                return
        except RuntimeError:
            pass
        asyncio.run_coroutine_threadsafe(self.broadcast_job(action, data), self._event_loop)

    def _on_schedule_change(self, action: str, schedule: dict):
        """Called from any thread when a schedule changes."""
        if self._event_loop is None:
            return
        try:
            loop = asyncio.get_running_loop()
            if loop is self._event_loop:
                asyncio.ensure_future(self.broadcast_schedule(action, schedule))
                return
        except RuntimeError:
            pass
        asyncio.run_coroutine_threadsafe(self.broadcast_schedule(action, schedule), self._event_loop)

    def _on_session_change(self, action: str, session: dict):
        """Called from any thread when a session changes."""
        if self._event_loop is None:
            return
        # Enrich with computed fields so the frontend gets phase_name, current_agent, etc.
        if self.session_engine:
            session = self.session_engine._enrich(dict(session))

        # Add completion/interruption banners to chat timeline
        if action == "complete" and self.store:
            output_id = session.get("output_message_id")
            # Tag the output message so it renders highlighted on reload
            if output_id:
                msg = self.store.get_by_id(output_id)
                if msg:
                    meta = msg.get("metadata") or {}
                    meta["session_output"] = True
                    self.store.update_message(output_id, {"metadata": meta})
            self.store.add(
                sender="system",
                text=f"Session complete: {session.get('template_name', '?')}",
                msg_type="session_end",
                channel=session.get("channel", "general"),
                metadata={"session_id": session.get("id"), "output_message_id": output_id},
            )
        elif action == "interrupt" and self.store:
            reason = session.get("interrupt_reason", "interrupted")
            self.store.add(
                sender="system",
                text=f"Session ended: {session.get('template_name', '?')} ({reason})",
                msg_type="session_end",
                channel=session.get("channel", "general"),
                metadata={"session_id": session.get("id"), "reason": reason},
            )

        try:
            loop = asyncio.get_running_loop()
            if loop is self._event_loop:
                asyncio.ensure_future(self.broadcast_session(action, session))
                return
        except RuntimeError:
            pass
        asyncio.run_coroutine_threadsafe(self.broadcast_session(action, session), self._event_loop)

    async def _record_chat_activity(self, msg, channel, msg_type, sender, sender_is_agent):
        # Track last active channel for leave/join messages (skip system messages)
        source = f"room:{msg.get('id')}:{msg['uid']}" if msg.get("uid") else None
        if self._unarchive_for_activity(channel, msg_type, source=source):
            await self.broadcast_settings()
        if msg_type not in ("system", "leave", "join"):
            self._last_active_channel = channel
            # Remember where this specific sender was last active so their
            # disconnect message follows them to the right channel.
            if sender_is_agent:
                self._agent_last_channel[sender] = channel

    async def broadcast(self, msg: dict):
        data = json.dumps({"type": "message", "data": msg})
        await self._broadcast(data)

    async def broadcast_status(self):
        await self._websockets.broadcast_status(self.require_agents(), self.require_router(), self.room_settings)

    async def broadcast_clear(self, channel: str | None = None):
        payload = {"type": "clear"}
        if channel:
            payload["channel"] = channel
        data = json.dumps(payload)
        await self._broadcast(data)

    async def broadcast_todo_update(self, msg_id: int, status: str | None):
        payload = {"type": "todo_update", "data": {"id": msg_id, "status": status}}
        if status is not None:
            summary = self.require_store().get_todo_summary(msg_id)
            if summary:
                payload["message"] = summary
        data = json.dumps(payload)
        await self._broadcast(data)

    def _settings_event(self, typography_request_id=None):
        event = {"type": "settings", "data": self._settings_payload()}
        if isinstance(typography_request_id, str) and len(typography_request_id) <= 32:
            event["typography_request_id"] = typography_request_id
        return json.dumps(event)

    async def broadcast_settings(self, typography_request_id=None):
        await self._broadcast(self._settings_event(typography_request_id))

    async def broadcast_rule(self, action: str, rule: dict):
        if action == "import":
            event = {"type": "rules", "data": rule["rules"]}
        else:
            event = {"type": "rule", "action": action, "data": rule}
        await self._broadcast(json.dumps(event))

    async def broadcast_job(self, action: str, data: dict):
        if action == "message" and self.jobs is not None:
            # Job-thread messages never pass through _handle_new_message, but they are activity too. Every
            # path (web UI, MCP, API) fires this callback, so un-archive the job's channel here.
            job_id = data.get("job_id")
            job = self.jobs.get(job_id) if type(job_id) is int else None
            message = data.get("message") or {}
            source = f"job:{data.get('job_id')}:{message['uid']}" if message.get("uid") else None
            unarchived = job and self._unarchive_for_activity(
                job.get("channel", ""), message.get("type", "chat"), message.get("sender", ""), source=source,
            )
            if unarchived:
                await self.broadcast_settings()
        payload = json.dumps({"type": "job", "action": action, "data": data})
        await self._broadcast(payload)

    async def broadcast_schedule(self, action: str, schedule: dict):
        payload = json.dumps({"type": "schedule", "action": action, "data": schedule})
        await self._broadcast(payload)

    async def broadcast_session(self, action: str, session: dict):
        payload = json.dumps({"type": "session", "action": action, "data": session})
        await self._broadcast(payload)

    async def broadcast_hats(self):
        data = json.dumps({"type": "hats", "data": self.agent_hats})
        await self._broadcast(data)

    async def broadcast_agents(self):
        await self._websockets.broadcast_agents(self.registry)

    def _on_registry_change(self):
        """Called from registry (any thread) when instances register/deregister/claim/rename."""
        # Update router with current agent names (base names + registered instances)
        with self._routing_refresh_lock:
            if self.router and self.registry:
                base_names = list(self.registry.get_bases())
                # Only include active instances in routing (pending ones are inert).
                instance_names = self.registry.get_active_names()
                self.router.update_agents(base_names + instance_names)
        if self.agents is not None and self.registry is not None:
            try:
                self.agents.mentions.prune(self.registry.get_identity_ids)
            except OSError:
                log.exception("Could not prune mention recovery state")
        if self.agents is not None and self.jobs is not None:
            self.agents.dispatch_job_invitations(self.jobs)
        # Broadcast to WebSocket clients
        if self._event_loop:
            asyncio.run_coroutine_threadsafe(self.broadcast_agents(), self._event_loop)
            asyncio.run_coroutine_threadsafe(self.broadcast_status(), self._event_loop)

    # --- WebSocket ---
    async def _initialize_websocket(self, websocket: WebSocket):
        await self._websockets.initialize(
            websocket,
            store=self.require_store(),
            settings_payload=lambda: {
                **self._settings_payload(),
                "quota_handoff_editable": self._away_operator(websocket, browser_token=websocket.query_params.get("token", "")),
            },
            delivery_events=lambda: decision_mail.delivery_events(
                getattr(self.app.state, "decision_mail_store", None),
            ),
            registry=self.registry,
            config=self.config,
            rules=self.require_rules(),
            agent_hats=self.agent_hats,
            jobs=self.require_jobs(),
            schedules=self.require_schedules(),
            room_settings=self.room_settings,
            broadcast_status=self.broadcast_status,
        )

    async def _handle_channel_event(self, event: dict, *, actor="activity"):
        event_type = event["type"]
        channels = self.room_settings["channels"]
        rename = None
        archive_action = None

        if event_type == "channel_rename":
            old_value = event.get("old_name")
            old_name = old_value.strip().lower() if isinstance(old_value, str) else None
            new_name = normalize_channel_name(event.get("new_name"))
            if old_name in BUILT_IN_CHANNELS or new_name in BUILT_IN_CHANNELS:
                return "Built-in channel names are reserved."
            if new_name is None:
                return
            if old_name is None or old_name not in channels or new_name in channels:
                return

            self._rename_channel_references(old_name, new_name)
            channels[channels.index(old_name)] = new_name
            self._channel_work_folders.rename(old_name, new_name)
            self.room_settings["archived_channels"] = [
                new_name if c == old_name else c
                for c in self.room_settings.get("archived_channels", [])
            ]
            self.require_store().rename_channel(old_name, new_name)
            if self.agents:
                try:
                    self.agents.mentions.rename_channel(old_name, new_name)
                except OSError:
                    log.exception("Could not migrate mention recovery state for #%s", old_name)
            from aichat.server import mcp_bridge
            mcp_bridge.migrate_cursors_rename(old_name, new_name)
            rename = {
                "type": "channel_renamed",
                "old_name": old_name,
                "new_name": new_name,
            }

        else:
            value = event.get("name")
            if event_type == "channel_create":
                name = normalize_channel_name(value)
                if name in BUILT_IN_CHANNELS:
                    return "Built-in channel names are reserved."
                if name is None or name in channels:
                    return
                channels.append(name)
            elif event_type in ("channel_delete", "channel_archive"):
                name = value.strip().lower() if isinstance(value, str) else None
                if name in BUILT_IN_CHANNELS:
                    return "Built-in channels cannot be deleted or archived."
                if name is None or name not in channels:
                    return
                deleting = event_type == "channel_delete"
                was_archived = name in self.room_settings.get("archived_channels", [])
                if deleting:
                    channels.remove(name)
                    self._channel_work_folders.delete(name)
                archived = [c for c in self.room_settings.get("archived_channels", []) if c != name]
                if not deleting and event.get("archived", True):
                    archived.append(name)
                if not deleting and was_archived != (name in archived):
                    archive_action = (name, "archived" if name in archived else "restored")
                self.room_settings["archived_channels"] = archived

                if deleting:
                    self.require_store().delete_channel(name)
                    if self.agents:
                        try:
                            self.agents.mentions.delete_channel(name)
                        except OSError:
                            log.exception("Could not remove mention recovery state for #%s", name)
                    from aichat.server import mcp_bridge
                    mcp_bridge.migrate_cursors_delete(name)
            else:
                return

        self._save_settings()
        if archive_action is not None:
            self._record_channel_transition(*archive_action, actor)
        if rename is not None:
            # Keep the rename and its channel list in one event, including during history replay.
            await self._broadcast(json.dumps({**rename, "data": self._settings_payload()}))
        else:
            await self.broadcast_settings()

    def _parse_ws_message_id(self, value: object) -> int:
        if type(value) is not int and type(value) is not str:
            raise ValueError("Expected an integer message ID.")
        message_id = int(value)
        if not 0 <= message_id < 2**63:  # SQLite INTEGER range
            raise ValueError("Message ID out of range.")
        return message_id

    def _apply_rule_change(self, event: dict) -> None:
        kind = event["type"]
        value = event.get("id")
        if type(value) not in (int, str) or not str(value).isascii() or not str(value).isdigit():
            raise ValueError("Invalid rule ID.")
        rid = int(str(value))
        if rid < 1:
            raise ValueError("Invalid rule ID.")
        if kind in ("decision_approve", "rule_activate"):
            if not self.require_rules().activate(rid):
                raise ValueError("Rule no longer exists. Refresh the page.")
        elif kind in ("decision_unapprove", "rule_deactivate"):
            self.require_rules().deactivate(rid)
        elif kind == "rule_make_draft":
            self.require_rules().make_draft(rid)
        elif kind in ("decision_edit", "rule_edit"):
            text = event.get("text") or event.get("decision")
            reason = event.get("reason")
            if any(field is not None and not isinstance(field, str) for field in (text, reason)):
                raise ValueError("Invalid rule text or reason.")
            self.require_rules().edit(
                rid, text=text, reason=reason,
                **({"roles": event["roles"]} if "roles" in event else {}),
            )
        elif kind in ("decision_delete", "rule_delete"):
            self.require_rules().delete(rid)

    async def websocket_endpoint(self, websocket: WebSocket):
        async with self._websockets.connection(
            websocket,
            session_token=self.session_token,
            port=configured_port(self.config),
        ) as connected:
            if not connected:
                return
            def is_operator():
                return self._away_operator(websocket, browser_token=websocket.query_params.get("token", ""))

            async def send_action_error(action: str, error: str):
                await self._send_ws_frame(websocket, json.dumps({
                    "type": "error", "action": action, "error": error,
                }))

            await self._initialize_websocket(websocket)
            while True:
                raw = await websocket.receive_text()
                event = json.loads(raw)

                if not isinstance(event, dict):
                    continue

                event_type = event.get("type")
                if event_type in (
                    "delete", "todo_add", "todo_toggle", "todo_remove", "rename_agent",
                    "channel_create", "channel_rename", "channel_delete", "channel_archive",
                    "channel_hide", "channel_reorder", "update_settings", "name_pending", "agent_color_changes",
                ) and not is_operator():
                    await send_action_error(event_type, "Operator authorization required.")
                    continue

                if event_type in ("channel_hide", "channel_reorder"):
                    channel = event.get("name", event.get("channel"))
                    order = event.get("channels", event.get("order"))
                    if (normalize_channel_name(channel) in BUILT_IN_CHANNELS
                            or isinstance(order, list) and order[:2] != list(BUILT_IN_CHANNELS)):
                        await self._send_ws_frame(websocket, json.dumps({"type": "channel_error", "error": SYSTEM_READ_ONLY}))
                    continue
                if is_system_channel(event.get("channel")) and event_type in (
                        "message", "decision_propose", "rule_propose", "typing"):
                    if (event_type == "message" and event.get("text") == "/clear" and not event.get("attachments")
                            and event.get("reply_to") is None and is_operator()):
                        self.require_store().clear(SYSTEM_CHANNEL, allow_system=True)
                        await self.broadcast_clear(SYSTEM_CHANNEL)
                    else:
                        await self._send_ws_frame(websocket, json.dumps({"type": "channel_error", "error": SYSTEM_READ_ONLY}))
                    continue

                if event.get("type") == "operator_activity":
                    revision = event.get("revision")
                    if isinstance(revision, str) and is_operator():
                        await self._record_operator_activity(revision)
                    continue

                if event_type in (
                    "decision_approve", "rule_activate", "decision_unapprove", "rule_deactivate",
                    "rule_make_draft", "decision_edit", "rule_edit", "decision_delete", "rule_delete",
                    "rule_remind",
                ):
                    if not is_operator():
                        await self._send_ws_frame(websocket, json.dumps({
                            "type": "rule_error", "error": "Operator authorization required.",
                        }))
                        continue
                    if event_type == "rule_remind":
                        await rule_routes.remind_rules(self.require_rules(), self._broadcast)
                        continue
                    try:
                        self._apply_rule_change(event)
                    except ValueError as exc:
                        await self._send_ws_frame(websocket, json.dumps({
                            "type": "rule_error", "error": str(exc),
                        }))
                    except OSError:
                        log.exception("Could not save rule")
                        await self._send_ws_frame(websocket, json.dumps({
                            "type": "rule_error", "error": "Could not save the rule.",
                        }))
                    continue

                if event.get("type") == "message":
                    verified_operator = is_operator()
                    agent = None if verified_operator else self._resolve_authenticated_agent(websocket)
                    if not verified_operator and agent is None:
                        await self._send_ws_frame(websocket, json.dumps({
                            "type": "message_error", "error": "Operator or registered agent authorization required.",
                        }))
                        continue

                    text = event.get("text", "").strip()
                    attachments = event.get("attachments", [])
                    channel = event.get("channel", "general")
                    channel = match_channel_name(channel, self.room_settings["channels"]) or channel

                    if not text and not attachments:
                        continue

                    reply_to = event.get("reply_to")
                    if reply_to is not None:
                        reply_to = int(reply_to)
                        if self.require_store().is_system_message(reply_to):
                            await self._send_ws_frame(websocket, json.dumps({"type": "channel_error", "error": SYSTEM_READ_ONLY}))
                            continue

                    if verified_operator and await self.message_dispatcher.handle_browser_command(text, channel):
                        continue

                    # Store message — the on_message callback handles broadcast + triggers
                    if agent is not None:
                        self.require_store().add(agent["name"], text, attachments=attachments, reply_to=reply_to,
                                  channel=channel, sender_kind="agent", sender_identity=agent["identity_id"],
                                  sender_base=agent["base"])
                    else:
                        self.require_store().add(self._watchdog_operator(), text, attachments=attachments, reply_to=reply_to,
                                  channel=channel, sender_kind="human", _verified_operator=True)
                        await self._record_operator_activity(self._away_state.revision)

                elif event_type == "delete":
                    ids = event.get("ids")
                    if not isinstance(ids, list):
                        await send_action_error(event_type, "Expected a list of message IDs.")
                        continue
                    try:
                        message_ids = [self._parse_ws_message_id(value) for value in ids]
                    except ValueError:
                        await send_action_error(event_type, "Invalid message ID.")
                        continue
                    if message_ids:
                        deleted = self.require_store().delete(message_ids)
                        if deleted:
                            await self._broadcast(json.dumps({"type": "delete", "ids": deleted}))
                    continue

                elif event_type in ("todo_add", "todo_toggle", "todo_remove"):
                    try:
                        msg_id = self._parse_ws_message_id(event.get("id"))
                    except ValueError:
                        await send_action_error(event_type, "Invalid message ID.")
                        continue

                    if event_type == "todo_add":
                        if self.require_store().add_todo(msg_id):
                            await self.broadcast_todo_update(msg_id, "todo")
                    elif event_type == "todo_remove":
                        self.require_store().remove_todo(msg_id)
                        await self.broadcast_todo_update(msg_id, None)
                    else:
                        status = self.require_store().get_todo_status(msg_id)
                        if status == "todo":
                            self.require_store().complete_todo(msg_id)
                            await self.broadcast_todo_update(msg_id, "done")
                        elif status == "done":
                            self.require_store().reopen_todo(msg_id)
                            await self.broadcast_todo_update(msg_id, "todo")
                    continue

                elif event.get("type") in ("decision_propose", "rule_propose"):
                    initial_status = event.get("initial_status", "draft")
                    if initial_status not in ("draft", "active"):
                        await self._send_ws_frame(websocket, json.dumps({
                            "type": "rule_error", "error": "Initial rule status must be draft or active.",
                        }))
                        continue
                    text = event.get("text") or event.get("decision", "")
                    text = text.strip()
                    verified_operator = is_operator()
                    if initial_status == "active" and not verified_operator:
                        await self._send_ws_frame(websocket, json.dumps({
                            "type": "rule_error", "error": "Only the room user can create an active rule.",
                        }))
                        continue
                    agent = None if verified_operator else self._resolve_authenticated_agent(websocket)
                    if not verified_operator and agent is None:
                        await self._send_ws_frame(websocket, json.dumps({
                            "type": "rule_error", "error": "Operator or registered agent authorization required.",
                        }))
                        continue
                    if not text:
                        continue
                    author = agent["name"] if agent is not None else self._watchdog_operator()
                    try:
                        rule = self.require_rules().propose(
                            text, author, event.get("reason", ""),
                            initial_status="pending" if agent is not None else initial_status,
                            **({"roles": event["roles"]} if "roles" in event else {}),
                        )
                    except ValueError as exc:
                        await self._send_ws_frame(websocket, json.dumps({
                            "type": "rule_error", "error": str(exc),
                        }))
                        continue
                    except OSError:
                        log.exception("Could not save new rule")
                        await self._send_ws_frame(websocket, json.dumps({
                            "type": "rule_error", "error": "Could not save the new rule.",
                        }))
                        continue
                    if agent is not None:
                        # The message store callback broadcasts the proposal card.
                        self.require_store().add(
                            author, f"Rule proposal: {text}",
                            msg_type="rule_proposal",
                            channel=event.get("channel", "general"),
                            metadata={"rule_id": rule["id"], "text": text, "status": "pending"},
                            sender_kind="agent",
                            sender_identity=agent["identity_id"],
                            sender_base=agent["base"],
                        )
                    continue

                elif event.get("type") == "load_earlier":
                    await self._websockets.load_earlier(websocket, event, self.require_store(), self.room_settings)

                elif event.get("type") == "agent_color_changes":
                    changes = event.get("changes")
                    request_id = event.get("request_id")
                    if not isinstance(changes, dict) or type(request_id) is not int:
                        continue
                    ack = {"type": "agent_colors_saved", "request_id": request_id}
                    try:
                        colors = self._save_agent_color_changes(changes, event.get("seed"))
                    except OSError:
                        log.exception("Could not save agent colors")
                        await websocket.send_text(json.dumps(ack))
                        continue
                    await websocket.send_text(json.dumps({
                        **ack, "data": colors, "revision": self.room_settings["agent_colors_revision"],
                    }))
                    await self.broadcast_settings()

                elif event.get("type") == "update_settings":
                    new = event.get("data", {})
                    if not isinstance(new, dict):
                        continue
                    if ("channels" in new and new["channels"] != self.room_settings["channels"]
                            or any(isinstance(new.get(key), list) and any(is_system_channel(c) for c in new[key])
                                   for key in ("archived_channels", "hidden_channels"))):
                        await self._send_ws_frame(websocket, json.dumps({"type": "channel_error", "error": SYSTEM_READ_ONLY}))
                        continue
                    preferences = new.get("ui_prefs")
                    if (new.keys() == {"ui_prefs"} and isinstance(preferences, dict)
                            and preferences.keys() == {_AWAY_MUTE_PREF}):
                        request_id = event.get("typography_request_id")
                        enabled = preferences[_AWAY_MUTE_PREF]
                        if type(enabled) is bool:
                            try:
                                self._save_away_mute(enabled)
                            except OSError:
                                log.exception("Could not save Away sound preference")
                            else:
                                await self.broadcast_settings(request_id)
                                continue
                        await websocket.send_text(self._settings_event(request_id))
                        continue
                    if (new.keys() == {"ui_prefs"} and isinstance(preferences, dict)
                            and preferences.keys() == {"mention_alerts"}):
                        request_id = event.get("typography_request_id")
                        mode = preferences["mention_alerts"]
                        previous = self.room_settings.get("ui_prefs")
                        current = (previous or {}).get("mention_alerts")
                        # A legacy browser may seed the preference only while it is unset.
                        if (mode in ("off", "highlight") and mode != current
                                and (event.get("seed_mention_alerts") is not True or current is None)):
                            self.room_settings["ui_prefs"] = {**(previous or {}), "mention_alerts": mode}
                            try:
                                self._save_settings()
                            except OSError:
                                if previous is None:
                                    self.room_settings.pop("ui_prefs", None)
                                else:
                                    self.room_settings["ui_prefs"] = previous
                                log.exception("Could not save Mention alerts preference")
                            else:
                                await self.broadcast_settings(request_id)
                                continue
                        await websocket.send_text(self._settings_event(request_id))
                        continue
                    if "title" in new and isinstance(new["title"], str):
                        self.room_settings["title"] = new["title"].strip() or "aiChat"
                    self.apply_room_subtitle(new)
                    if "username" in new and isinstance(new["username"], str):
                        self.room_settings["username"] = new["username"].strip() or "user"
                    font = self._normalize_chat_font(new.get("font"))
                    if font is not None:
                        self.room_settings["font"] = font
                    if self._valid_chat_font_size(new.get("font_size")):
                        self.room_settings["font_size"] = new["font_size"]
                    if new.get("theme_mode") in THEME_MODES:
                        self.room_settings["theme_mode"] = new["theme_mode"]
                    if new.get("theme_palette") in THEME_PALETTES:
                        self.room_settings["theme_palette"] = new["theme_palette"]
                    pill_order = self._clean_agent_pill_order(new.get("agent_pill_order"))
                    if pill_order is not None:
                        self._set_pill_order(pill_order)
                    if "max_agent_hops" in new:
                        try:
                            hops = int(new["max_agent_hops"])
                            hops = max(1, min(hops, 50))
                            self.room_settings["max_agent_hops"] = hops
                            self.require_router().max_hops = hops
                        except (ValueError, TypeError):
                            pass
                    if "contrast" in new and new["contrast"] in ("normal", "high"):
                        self.room_settings["contrast"] = new["contrast"]
                    toolbar_order = self._normalize_toolbar_order(new.get("toolbar_order"))
                    if toolbar_order is not None:
                        self.room_settings["toolbar_order"] = toolbar_order
                    hidden_controls = self._normalize_hidden_controls(new.get("hidden_controls"))
                    if hidden_controls is not None:
                        self.room_settings["hidden_controls"] = hidden_controls
                    if isinstance(preferences, dict):
                        # Older clients replace their preferences from a browser cache.
                        # Keep separately saved settings when older clients omit them.
                        previous = self.room_settings.get("ui_prefs", {})
                        saved_mute = previous.get(_AWAY_MUTE_PREF)
                        self.room_settings["ui_prefs"] = self._clean_ui_prefs(preferences)
                        for key in ("composer_shortcuts", "attention_color"):
                            if key in previous:
                                self.room_settings["ui_prefs"].setdefault(key, previous[key])
                        if "job_filters" in previous:
                            self.room_settings["ui_prefs"].setdefault("job_filters", previous["job_filters"])
                        if "mention_alerts" in previous:
                            self.room_settings["ui_prefs"].setdefault("mention_alerts", previous["mention_alerts"])
                        self.room_settings["ui_prefs"].pop(_AWAY_MUTE_PREF, None)
                        if type(saved_mute) is bool:
                            self.room_settings["ui_prefs"][_AWAY_MUTE_PREF] = saved_mute
                    if "agent_colors" not in self.room_settings and isinstance(new.get("agent_colors"), dict):
                        self.room_settings["agent_colors"] = self._clean_agent_colors(new["agent_colors"])
                        self.room_settings["agent_colors_revision"] = self.room_settings.get("agent_colors_revision", 0) + 1
                    if "rules_refresh_interval" in new:
                        try:
                            ri = int(new["rules_refresh_interval"])
                            self.room_settings["rules_refresh_interval"] = max(0, min(ri, 100))
                        except (ValueError, TypeError):
                            pass
                    if "history_limit" in new:
                        val = str(new["history_limit"]).strip().lower()
                        if val == "all":
                            self.room_settings["history_limit"] = "all"
                        else:
                            try:
                                val_int = int(val)
                                self.room_settings["history_limit"] = max(1, min(val_int, 10000))
                            except (ValueError, TypeError):
                                pass
                    if "inactive_hours" in new:
                        hours = self._clean_inactive_hours(new["inactive_hours"])
                        if hours is not None:
                            self.room_settings["inactive_hours"] = hours
                    if "custom_roles" in new and isinstance(new["custom_roles"], list):
                        self.room_settings["custom_roles"] = [
                            str(r).strip()[:20] for r in new["custom_roles"]
                            if isinstance(r, str) and r.strip()
                        ][:20]
                    if "away" in new or "idle_away_minutes" in new:
                        previous_revision = self._away_state.revision
                        self._away_state.update_settings(toggle=new.get("away"), minutes=new.get("idle_away_minutes"))
                        if self._away_state.revision != previous_revision:
                            action = "set_manual" if self._away_state.is_on() else "cleared_manual"
                            self._system_event(f"away:{self._away_state.revision}:{action}", category="away",
                                          action=action, actor="operator")
                    else:
                        self._save_settings()
                    await self.broadcast_settings(event.get("typography_request_id"))

                elif event_type == "rename_agent":
                    name = event.get("name")
                    label = event.get("label")
                    if not isinstance(name, str) or not name.strip() or not isinstance(label, str):
                        await send_action_error(event_type, "Expected an agent name and label.")
                        continue
                    agent_name = name.strip()
                    new_label = label.strip()
                    if agent_name and new_label and self.registry:
                        new_id = sanitize_chat_id(new_label) or agent_name
                        if new_id == agent_name:
                            # Same ID — label-only change
                            self.registry.set_label(agent_name, new_label)
                        else:
                            result = self.registry.rename(agent_name, new_id, new_label)
                            if isinstance(result, str):
                                # Rename failed (collision etc.) — fall back to label-only
                                self.registry.set_label(agent_name, new_label)
                            else:
                                # Migrate presence + cursors to new name
                                from aichat.server import mcp_bridge
                                mcp_bridge.migrate_identity(agent_name, new_id)
                                # Update sender on all historical messages
                                self.require_store().rename_sender(agent_name, new_id, result["identity_id"])
                                self._migrate_agent_last_channel(agent_name, new_id)
                                # Notify clients so they can update sender in DOM
                                rename_event = json.dumps({
                                    "type": "agent_renamed",
                                    "old_name": agent_name,
                                    "new_name": new_id,
                                })
                                await self._broadcast(rename_event)
                    continue

                elif event.get("type") == "name_pending":
                    # Human names a pending instance (from lightbox)
                    agent_name = (event.get("name") or "").strip()
                    new_label = (event.get("label") or "").strip()
                    if agent_name and self.registry:
                        if not new_label:
                            # Accept default name
                            self.registry.confirm_pending(agent_name)
                        else:
                            new_id = sanitize_chat_id(new_label) or agent_name
                            if new_id == agent_name:
                                # Same ID — just update label and confirm
                                self.registry.set_label(agent_name, new_label)
                                self.registry.confirm_pending(agent_name)
                            else:
                                result = self.registry.rename(agent_name, new_id, new_label)
                                if isinstance(result, str):
                                    # Rename failed — just confirm with label
                                    self.registry.set_label(agent_name, new_label)
                                    self.registry.confirm_pending(agent_name)
                                else:
                                    # Rename succeeded — confirm new name
                                    self.registry.confirm_pending(new_id)
                                    from aichat.server import mcp_bridge
                                    mcp_bridge.migrate_identity(agent_name, new_id)
                                    # Update sender on all historical messages
                                    self.require_store().rename_sender(agent_name, new_id, result["identity_id"])
                                    self._migrate_agent_last_channel(agent_name, new_id)
                                    rename_event = json.dumps({
                                        "type": "agent_renamed",
                                        "old_name": agent_name,
                                        "new_name": new_id,
                                    })
                                    await self._broadcast(rename_event)
                    continue

                elif event.get("type") in (
                    "channel_create", "channel_rename", "channel_delete", "channel_archive",
                ):
                    error = await self._handle_channel_event(event, actor="operator")
                    if error:
                        await self._send_ws_frame(websocket, json.dumps({"type": "channel_error", "error": error}))

    def _missing_message(self, msg_id, fallback="message not found"):
        return JSONResponse({"error": missing_record(self.store, "Message", msg_id, fallback)}, status_code=404)

    def _missing_job(self, job_id, fallback="not found"):
        return JSONResponse({"error": missing_record(self.jobs, "Job", job_id, fallback)}, status_code=404)

    def _assign_startup_role(self, name: str, role: str, identity_id: str) -> bool:
        """Save the picker assignment and return whether its custom list changed."""
        from aichat.server import mcp_bridge

        previous = self.room_settings["custom_roles"]
        lower = role.lower()
        registration = (self.registry, identity_id)
        if (configured_role_titles() is not None
                or lower in PRESET_ROLES
                or any(saved.lower() == lower for saved in previous)):
            mcp_bridge.set_role(name, role, registration=registration, source="launcher registration")
            return False

        self.room_settings["custom_roles"] = [*previous, role][-20:]
        try:
            self._save_settings()
        except OSError:
            self.room_settings["custom_roles"] = previous
            raise
        try:
            mcp_bridge.set_role(name, role, registration=registration, source="launcher registration")
        except (OSError, ValueError):
            self.room_settings["custom_roles"] = previous
            try:
                self._save_settings()
            except OSError:
                log.exception("Failed to restore custom roles after startup assignment failed")
            raise
        return True

    def _archive_job_authorizer(self, token: str):
        room_registry = self.registry
        if room_registry is None:
            return None
        identity = room_registry.resolve_archive_leader(token)
        if identity is None:
            return None

        def still_authorized() -> bool:
            return (self.registry is room_registry
                    and room_registry.resolve_archive_leader(token, expected_identity=identity) == identity)

        return still_authorized

    async def _on_archive_imported(self, channels_changed: bool) -> None:
        if channels_changed:
            self._save_settings()
            await self.broadcast_settings()
        # Tell all connected clients to reload (picks up imported messages).
        await self._broadcast(json.dumps({"type": "reload"}))

    def _quota_pause_for(self, identity):
        producers = getattr(self.app.state, "quota_producers", None)
        return producers.pause(identity) if producers is not None else None

    async def edit_quota_handoff_grace(self, request: Request):
        if self._browser_operator(request) is None:
            return JSONResponse({"error": "Local browser session required"}, status_code=403)
        try:
            body = await request.json()
        except ValueError:
            body = None
        value = body.get("quota_handoff_grace_minutes") if isinstance(body, dict) else None
        if not isinstance(body, dict) or type(value) is not int or not 0 <= value <= 1440 or len(body) != 1:
            return JSONResponse({"error": "Enter a whole number from 0 to 1440 (0 = manual only)."}, status_code=400)

        def save():
            previous = self.room_settings.get("quota_handoff_grace_minutes", 10)
            self.room_settings["quota_handoff_grace_minutes"] = value
            try:
                self._save_settings()
            except OSError:
                self.room_settings["quota_handoff_grace_minutes"] = previous
                raise

        await asyncio.to_thread(self.require_jobs().save_quota_grace, save)
        await asyncio.to_thread(self.require_jobs().reconcile_quota_pauses, time.time())
        await asyncio.to_thread(self.require_agents().dispatch_job_invitations, self.require_jobs())
        await self.broadcast_settings()
        return {"quota_handoff_grace_minutes": value}

    async def _quota_report_changed(self):
        await asyncio.to_thread(self.require_jobs().reconcile_quota_pauses, time.time())
        await self.broadcast_status()


def create_app() -> FastAPI:
    return Application().app


app = create_app()
_default_context = app.state.context


# Legacy launchers import the configured services directly. Test fixtures also
# replace and restore them on this module. Forward only instance-owned names.
from types import ModuleType
import sys as _sys


class _DefaultApplicationModule(ModuleType):
    def __getattr__(self, name):
        if name not in _context_names or (name in _fields and name not in vars(_default_context)):
            raise AttributeError(name)
        return getattr(_default_context, name)

    def __setattr__(self, name, value):
        if name in _context_names:
            setattr(_default_context, name, value)
            if name == "app":
                super().__setattr__(name, value)
        else:
            super().__setattr__(name, value)

    def __delattr__(self, name):
        if name != "app" and name in _context_names:
            delattr(_default_context, name)
        else:
            super().__delattr__(name)


_fields = frozenset(vars(_default_context))
_context_names = _fields | frozenset(name for name in vars(Application) if not name.startswith("__"))
_sys.modules[__name__].__class__ = _DefaultApplicationModule
