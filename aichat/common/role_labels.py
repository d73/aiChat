"""Role labels accepted by wrapper registration."""

import hashlib
import json
import logging
import re
import unicodedata

role_audit_log = logging.getLogger("aichat.role_audit")

_GROUP_LABELS = {"leaders": "Leaders", "workers": "Workers"}
_BUILTIN_GROUPS = {"leader": "leaders", "leaders": "leaders", "worker": "workers", "workers": "workers"}
_RESERVED_ALIASES = {"leaders", "workers", "all", "both"}
_role_groups: dict[str, str] = {}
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
    if alias in {"leader", "leaders"}:
        return "leaders", "Leaders"
    if alias in {"worker", "workers"}:
        return "workers", "Workers"
    return alias, label


def normalize_role(role: str) -> str:
    return unicodedata.normalize("NFKC", role).strip().casefold()


def validate_role_groups(settings: object) -> dict[str, str]:
    if not isinstance(settings, dict) or settings.keys() - _GROUP_LABELS.keys():
        raise ValueError("[role_groups] must be a table with leaders and/or workers lists")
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
    global _role_groups, _configured_titles
    groups = {} if settings is None else validate_role_groups(settings)
    titles = None if not isinstance(settings, dict) else tuple(sorted(
        (validate_role_label(value) for labels in settings.values() for value in labels),
        key=normalize_role,
    ))
    _role_groups = groups
    _configured_titles = titles
    policy = json.dumps(_role_groups | _BUILTIN_GROUPS, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(policy.encode("utf-8")).hexdigest()
    role_audit_log.info("Effective role groups: %s (sha256=%s)", policy, digest)


def configured_role_titles() -> tuple[str, ...] | None:
    return _configured_titles


def configured_title_for_role(role: str) -> str | None:
    key = normalize_role(role)
    return next((title for title in _configured_titles or () if normalize_role(title) == key), None)


def check_role_assignment(role: str) -> None:
    """Allow clearing any role and reject new unlisted assignments when configured."""
    if _configured_titles is None or role == "":
        return
    label = validate_role_label(role)
    if normalize_role(label) not in _role_groups:
        raise ValueError(f"Role {label!r} is not in [role_groups].")


def _group_for_label(label: str) -> str | None:
    return _BUILTIN_GROUPS.get(label) or _role_groups.get(label)


def role_memberships(role: str | None) -> tuple[tuple[str, str], ...]:
    if not role or not role.strip():
        return ()
    exact = mention_role(role)
    group = _group_for_label(normalize_role(role))
    memberships = () if exact[0] in _GROUP_LABELS and exact[0] != group else (exact,)
    if group and group != exact[0]:
        return (*memberships, (group, _GROUP_LABELS[group]))
    return memberships


def is_leader_role(role: object) -> bool:
    return isinstance(role, str) and _group_for_label(normalize_role(role)) == "leaders"


def matches_leader_grant(role: str, granted_role: str | None) -> bool:
    if not is_leader_role(role):
        return False
    label = normalize_role(role)
    if granted_role is None:
        return _BUILTIN_GROUPS.get(label) == "leaders"
    return label == granted_role


def rule_audience(role: str) -> tuple[str, ...]:
    label = normalize_role(role)
    if not label:
        return ()
    group = _group_for_label(label)
    if group and label in _BUILTIN_GROUPS:
        return (group,)
    return (label, group) if group else (label,)
