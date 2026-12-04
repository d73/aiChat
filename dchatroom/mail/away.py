"""Room Away timestamps and their expiry rules."""

import math

AWAY_SECONDS = 8 * 60 * 60


def off() -> dict:
    return {"on": False, "since": None, "expires_at": None}


def current(value, now: float) -> dict:
    if not isinstance(value, dict) or value.get("on") is not True:
        return off()
    since = value.get("since")
    if type(since) not in (int, float) or not math.isfinite(since) or not since <= now < since + AWAY_SECONDS:
        return off()
    return {"on": True, "since": since, "expires_at": since + AWAY_SECONDS}


def updated(value, change, now: float) -> dict:
    state = current(value, now)
    if not isinstance(change, dict) or type(change.get("on")) is not bool:
        return state
    if not change["on"]:
        return off()
    if state["on"]:
        return state
    return {"on": True, "since": now, "expires_at": now + AWAY_SECONDS}


def returned(value, message, username: str, now: float) -> bool:
    state = current(value, now)
    return bool(
        state["on"] and message.get("type", "chat") == "chat"
        and message.get("sender_kind") == "human"
        and message.get("sender", "").casefold() == username.casefold()
        and message.get("timestamp", 0) >= state["since"]
    )


def clear(settings: dict, save) -> bool:
    previous = settings.get("away")
    if not isinstance(previous, dict) or previous.get("on") is not True:
        return False
    settings["away"] = off()
    try:
        save()
    except OSError:
        settings["away"] = previous
        raise
    return True
