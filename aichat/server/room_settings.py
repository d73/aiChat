"""Validation shared by persisted room settings and incoming operator edits."""

import re as _re

from aichat.common.channel_names import ordered_room_channels
from aichat.common.chat_ids import chat_id_format_error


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
    "settings-toggle", "jobs-toggle", "inbox-toggle", "rules-toggle", "schedules-toggle",
    "pins-toggle", "away-toggle", "help-btn",
)

_HIDEABLE_CONTROLS = frozenset((
    *DEFAULT_TOOLBAR_ORDER, "session-launch-btn", "mic", "schedule-btn",
    "composer-hints", "add-channel", "clear-chat-btn",
)) - {"settings-toggle"}

# "ui_prefs" follows the same rule as "agent_colors" below.
# "agent_colors" ({name: "#rrggbb"}) is deliberately absent until a client first
# sets it. Absent = never initialized (a client may seed it from its legacy
# localStorage); present, even as {}, = authoritative (an explicit Reset).
_AWAY_MUTE_PREF = "mute_sounds_while_away"

# Channel validation
_HEX_COLOR_RE = _re.compile(r'#[0-9a-fA-F]{6}')

ROOM_SUBTITLE_MAX = 40


def clean_agent_pill_order(raw: object) -> list[str] | None:
    if not isinstance(raw, list) or len(raw) > _MAX_AGENT_PILL_ORDER:
        return None
    if any(not isinstance(identity, str) or not _AGENT_IDENTITY_RE.fullmatch(identity) for identity in raw):
        return None
    return list(dict.fromkeys(raw))


def clean_pill_order_names(order: list[str], raw: object) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    return {identity: raw[identity] for identity in order
            if identity in raw and chat_id_format_error(raw[identity]) is None}


def clean_ui_prefs(raw: dict) -> dict:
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


def clean_agent_colors(raw) -> dict:
    """Validate a {name: "#rrggbb"} map (live updates and file loads share this)."""
    if not isinstance(raw, dict):
        return {}
    return {
        str(k)[:64]: v for k, v in raw.items()
        if isinstance(v, str) and _HEX_COLOR_RE.fullmatch(v)
    }


def normalize_chat_font(value):
    if not isinstance(value, str):
        return None
    # Older clients could save either of these IDs for the default sans stack.
    if value in ("sans", "serif"):
        return DEFAULT_CHAT_FONT
    return value if value in CHAT_FONTS else None


def valid_chat_font_size(value):
    return type(value) is int and 10 <= value <= 32


def normalize_room_subtitle(value):
    """Clean a room subtitle, or return None if it is not usable.

    Collapses any internal whitespace so a pasted newline cannot break the
    header across two lines, and caps the length so a long name cannot crowd
    out the rest of the header.
    """
    if not isinstance(value, str):
        return None
    return " ".join(value.split())[:ROOM_SUBTITLE_MAX]


def normalize_toolbar_order(value: object) -> list[str] | None:
    if not isinstance(value, list) or len(value) not in range(len(DEFAULT_TOOLBAR_ORDER) - 2, len(DEFAULT_TOOLBAR_ORDER) + 1):
        return None
    if not all(isinstance(button, str) for button in value):
        return None
    buttons = set(value)
    if len(buttons) != len(value):
        return None
    expected = set(DEFAULT_TOOLBAR_ORDER)
    if buttons - expected or (expected - buttons) - {"away-toggle", "inbox-toggle"}:
        return None
    order = value.copy()
    if "inbox-toggle" not in buttons:
        order.insert(order.index("jobs-toggle") + 1, "inbox-toggle")
    if "away-toggle" not in buttons:
        order.append("away-toggle")
    return order


def normalize_hidden_controls(value: object) -> list[str] | None:
    if not isinstance(value, list):
        return None
    return list(dict.fromkeys(item for item in value if isinstance(item, str) and item in _HIDEABLE_CONTROLS))


def clean_inactive_hours(value) -> int | None:
    """0 turns the Inactive group off; otherwise 1 hour to one year. None = invalid."""
    try:
        hours = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return max(0, min(hours, 24 * 365))


def valid_sidebar_width(value: object) -> bool:
    return type(value) is int and 140 <= value <= 400


def _validated_limits(values: dict) -> dict:
    """Return valid overrides only, so invalid edits leave current settings intact."""
    result = {}
    for key, minimum, maximum in (("max_agent_hops", 1, 50), ("rules_refresh_interval", 0, 100)):
        if key in values:
            try:
                result[key] = max(minimum, min(int(values[key]), maximum))
            except (ValueError, TypeError, OverflowError):
                pass
    if "history_limit" in values:
        history = str(values["history_limit"]).strip().lower()
        if history == "all":
            result["history_limit"] = "all"
        else:
            try:
                result["history_limit"] = max(1, min(int(history), 10000))
            except ValueError:
                pass
    return result


def updated_settings(current: dict, new: dict) -> dict:
    """Return a patch of validated edits without mutating current."""
    result = _validated_limits(new)
    preferences = new.get("ui_prefs")
    width = new.get("channel_sidebar_width")
    if "channel_sidebar_width" not in current and "channel_sidebar_width" not in new:
        width = new.get("seed_channel_sidebar_width")
    if valid_sidebar_width(width):
        result["channel_sidebar_width"] = width
    if "title" in new and isinstance(new["title"], str):
        result["title"] = new["title"].strip() or "aiChat"
    subtitle = normalize_room_subtitle(new.get("subtitle"))
    if subtitle is not None:
        result["subtitle"] = subtitle
    if "username" in new and isinstance(new["username"], str):
        result["username"] = new["username"].strip() or "user"
    font = normalize_chat_font(new.get("font"))
    if font is not None:
        result["font"] = font
    if valid_chat_font_size(new.get("font_size")):
        result["font_size"] = new["font_size"]
    if new.get("theme_mode") in THEME_MODES:
        result["theme_mode"] = new["theme_mode"]
    if new.get("theme_palette") in THEME_PALETTES:
        result["theme_palette"] = new["theme_palette"]
    pill_order = clean_agent_pill_order(new.get("agent_pill_order"))
    if pill_order is not None:
        result["agent_pill_order"] = pill_order
    if "contrast" in new and new["contrast"] in ("normal", "high"):
        result["contrast"] = new["contrast"]
    toolbar_order = normalize_toolbar_order(new.get("toolbar_order"))
    if toolbar_order is not None:
        result["toolbar_order"] = toolbar_order
    hidden_controls = normalize_hidden_controls(new.get("hidden_controls"))
    if hidden_controls is not None:
        result["hidden_controls"] = hidden_controls
    if isinstance(preferences, dict):
        # Older clients replace their preferences from a browser cache.
        # Keep separately saved settings when older clients omit them.
        previous = current.get("ui_prefs", {})
        saved_mute = previous.get(_AWAY_MUTE_PREF)
        result["ui_prefs"] = clean_ui_prefs(preferences)
        for key in ("composer_shortcuts", "attention_color", "job_filters", "mention_alerts"):
            if key in previous:
                result["ui_prefs"].setdefault(key, previous[key])
        result["ui_prefs"].pop(_AWAY_MUTE_PREF, None)
        if type(saved_mute) is bool:
            result["ui_prefs"][_AWAY_MUTE_PREF] = saved_mute
    if "agent_colors" not in current and isinstance(new.get("agent_colors"), dict):
        result["agent_colors"] = clean_agent_colors(new["agent_colors"])
        result["agent_colors_revision"] = current.get("agent_colors_revision", 0) + 1
    if "inactive_hours" in new:
        hours = clean_inactive_hours(new["inactive_hours"])
        if hours is not None:
            result["inactive_hours"] = hours
    if "custom_roles" in new and isinstance(new["custom_roles"], list):
        result["custom_roles"] = [
            str(r).strip()[:20] for r in new["custom_roles"]
            if isinstance(r, str) and r.strip()
        ][:20]
    return result


def normalize_loaded(values: dict):
    """Normalize hand-edited settings in place and return saved agent ordering."""
    if not valid_sidebar_width(values.get("channel_sidebar_width")):
        values.pop("channel_sidebar_width", None)
    limits = _validated_limits(values)
    # Invalid saved overrides must fall back to the router and rules defaults.
    values.pop("max_agent_hops", None)
    values.pop("rules_refresh_interval", None)
    values["history_limit"] = 50
    values.update(limits)
    # One-time move off the old default ("all"): loading every message per channel on
    # connect grows without bound. Users can still pick All in Settings afterwards.
    if not values.get("history_default_v2"):
        if values.get("history_limit") == "all":
            values["history_limit"] = 50
        values["history_default_v2"] = True
    # The file is hand-editable, so run synced options through the same
    # validators as live updates; drop them (back to "uninitialized") if invalid.
    if "ui_prefs" in values:
        if isinstance(values["ui_prefs"], dict):
            values["ui_prefs"] = clean_ui_prefs(values["ui_prefs"])
        else:
            del values["ui_prefs"]
    if "agent_colors" in values:
        if isinstance(values["agent_colors"], dict):
            values["agent_colors"] = clean_agent_colors(values["agent_colors"])
        else:
            del values["agent_colors"]
    revision = values.get("agent_colors_revision")
    if type(revision) is not int or revision < 0:
        values.pop("agent_colors_revision", None)
    # settings.json is hand-editable, so the file bypasses every check the
    # live update path applies. Re-normalise on load rather than trust it.
    values["subtitle"] = normalize_room_subtitle(values.get("subtitle")) or ""
    values["font"] = normalize_chat_font(values.get("font")) or DEFAULT_CHAT_FONT
    if not valid_chat_font_size(values.get("font_size")):
        values["font_size"] = DEFAULT_CHAT_FONT_SIZE
    if values.get("theme_mode") not in THEME_MODES:
        values["theme_mode"] = DEFAULT_THEME_MODE
    if values.get("theme_palette") not in THEME_PALETTES:
        values["theme_palette"] = DEFAULT_THEME_PALETTE
    saved_pill_order = values.get("agent_pill_order")
    if isinstance(saved_pill_order, list) and len(saved_pill_order) <= _MAX_AGENT_PILL_ORDER:
        # Retired virtual pills used namespaced keys. Preserve the registered agent order.
        saved_pill_order = [identity for identity in saved_pill_order
                            if not (isinstance(identity, str) and ":" in identity)]
    pill_order = clean_agent_pill_order(saved_pill_order) or []
    values["agent_pill_order"] = pill_order
    names = clean_pill_order_names(pill_order, values.pop("agent_pill_order_names", None))
    if names:
        values["agent_pill_order_names"] = names

    values["toolbar_order"] = (
        normalize_toolbar_order(values.get("toolbar_order")) or list(DEFAULT_TOOLBAR_ORDER)
    )
    values["hidden_controls"] = normalize_hidden_controls(values.get("hidden_controls")) or []
    values["channels"] = ordered_room_channels(values.get("channels"))
    return pill_order, names
