"""Role labels accepted by wrapper registration."""

import hashlib
import json
import logging
import re
import unicodedata

role_audit_log = logging.getLogger("aichat.role_audit")

_RESERVED_ALIASES = {"all", "both"}
_configured_titles: tuple[str, ...] | None = None

# Match the role picker's ROLE_PRESETS in static/chat.js.
PRESET_ROLES = frozenset({
    "planner", "designer", "architect", "builder", "reviewer",
    "researcher", "red team", "wry", "unhinged", "hype",
})


def validate_role_label(value: object) -> str:
    if isinstance(value, str):
        role = value.strip()
        if role and len(role) <= 20 and value.splitlines() == [value]:
            return role
    raise ValueError("role must be a single line of 1 to 20 characters")


def mention_role(role: str) -> tuple[str, str]:
    """Return the typed alias and display label for a role."""
    label = role.strip()
    alias = re.sub(r"[^\w-]+", "-", label.lower()).strip("-") or label.lower()
    return alias, label


def normalize_role(role: str) -> str:
    return unicodedata.normalize("NFKC", role).strip().casefold()


def validate_role_groups(settings: object) -> dict[str, str]:
    if not isinstance(settings, dict) or any(not isinstance(key, str) or not key.strip() for key in settings):
        raise ValueError("[role_groups] must be a table of named title lists")
    groups = {}
    aliases = {}
    for group, labels in settings.items():
        if not isinstance(labels, list):
            raise ValueError(f"role_groups.{group} must be a list of role labels")
        for value in labels:
            try:
                label = validate_role_label(value)
            except ValueError as exc:
                raise ValueError(f"role_groups.{group}: {exc}") from exc
            key = normalize_role(label)
            alias = mention_role(key)[0]
            if not key or alias in _RESERVED_ALIASES:
                raise ValueError(f"role_groups.{group}: reserved role {label!r}")
            if key in groups or (alias in aliases and aliases[alias] != group):
                raise ValueError(f"role_groups.{group}: conflicting role {label!r}")
            groups[key] = group
            aliases[alias] = group
    return groups


def configure_role_groups(settings: object) -> None:
    global _configured_titles
    groups = {} if settings is None else validate_role_groups(settings)
    titles = None if not isinstance(settings, dict) else tuple(sorted(
        (validate_role_label(value) for labels in settings.values() for value in labels),
        key=normalize_role,
    ))
    _configured_titles = titles
    policy = json.dumps(groups, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(policy.encode("utf-8")).hexdigest()
    role_audit_log.info("Effective role groups: %s (sha256=%s)", policy, digest)


def configured_role_titles() -> tuple[str, ...] | None:
    return _configured_titles


def configured_title_for_role(role: str) -> str | None:
    key = normalize_role(role)
    return next((title for title in _configured_titles or () if normalize_role(title) == key), None)


def role_memberships(role: str | None) -> tuple[tuple[str, str], ...]:
    if not role or not role.strip():
        return ()
    return (mention_role(role),)


def profile_mention(group):
    if not group:
        return None
    alias = re.sub(r"[^\w-]+", "-", group.lower()).strip("-")
    return (alias, group) if alias and alias not in {"all", "both"} else None


def rule_audience(role: str, group: str | None = None) -> tuple[str, ...]:
    label = normalize_role(role)
    labels = [label] if label else []
    if group:
        labels.append(normalize_role(group))
    return tuple(dict.fromkeys(labels))
