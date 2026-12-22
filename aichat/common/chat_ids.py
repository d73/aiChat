import re


def sanitize_chat_id(value: str) -> str:
    """Derive a candidate chat ID from a display name."""
    return re.sub(r"[^a-z0-9-]", "", value.lower().replace(" ", "-")).strip("-")


def chat_id_format_error(name) -> str | None:
    """Validate a public chat ID without checking current registry occupancy."""
    if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?", name):
        return "Name must be 1–40 lowercase letters, digits or internal hyphens"
    if name in ("system", "user"):
        return "That name is reserved"
    return None
