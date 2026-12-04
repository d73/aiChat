"""Canonical names shared by channel creation, rename and archive import."""

import re
from collections.abc import Collection


# Names are interpolated into terminal wake prompts. Keep the ASCII allowlist.
_CHANNEL_NAME = re.compile(r"[A-Za-z0-9._-]{1,100}")


def normalize_channel_name(value: object) -> str | None:
    """Return a lowercase channel ID, or None for invalid input."""
    if not isinstance(value, str):
        return None
    name = value.strip(" ")
    if not _CHANNEL_NAME.fullmatch(name):
        return None
    name = name.lower()
    if name in (".", "..") or name.endswith((".git", ".wiki")):
        return None
    return name


def match_channel_name(value: object, channels: Collection[str]) -> str | None:
    """Resolve an existing channel while accepting legacy names verbatim."""
    if isinstance(value, str) and value in channels:
        return value
    name = normalize_channel_name(value)
    return name if name in channels else None
