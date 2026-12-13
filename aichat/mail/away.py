"""Persistent Away status and an in-memory operator inactivity clock."""

import math
from threading import Lock
import time
import uuid


MAX_IDLE_MINUTES = 2 ** 53 - 1  # Number.MAX_SAFE_INTEGER in the browser.


def idle_minutes(value: object) -> int | None:
    if type(value) is int and 0 <= value <= MAX_IDLE_MINUTES:
        return value
    return None


def off() -> dict:
    return {"on": False, "since": None, "expires_at": None}


def current(value, now: float) -> dict:
    if not isinstance(value, dict) or value.get("on") is not True:
        return off()
    since = value.get("since")
    if type(since) is not int and (type(since) is not float or not math.isfinite(since)):
        since = now
    return {"on": True, "since": since, "expires_at": None}


def updated(value, change, now: float) -> dict:
    state = current(value, now)
    if not isinstance(change, dict) or type(change.get("on")) is not bool:
        return state
    if not change["on"]:
        return off()
    if state["on"]:
        return state
    return current({"on": True, "since": now}, now)


class AwayState:
    """Serialize changes on the web loop and save before publishing a revision."""

    def __init__(self, settings, save, *, clock=time.monotonic, wall_clock=time.time):
        self._settings = settings
        self._save = save
        self._clock = clock
        self._wall_clock = wall_clock
        self._last_activity = clock()
        self.revision = uuid.uuid4().hex
        self._lock = Lock()

    def payload(self) -> dict:
        return {**self._settings.get("away", off()), "revision": self.revision}

    def is_on(self) -> bool:
        with self._lock:
            return self._settings.get("away", {}).get("on") is True

    def awaiting_idle(self) -> bool:
        return bool(self._settings.get("idle_away_minutes") and not self.is_on())

    def update_settings(self, *, toggle=None, minutes=None) -> None:
        previous_minutes = self._settings.get("idle_away_minutes", 0)
        validated = idle_minutes(minutes)
        next_minutes = previous_minutes if validated is None else validated
        state = updated(self._settings.get("away"), toggle, self._wall_clock())
        self._commit(state, next_minutes)
        if next_minutes != previous_minutes or (isinstance(toggle, dict) and toggle.get("on") is False):
            self._last_activity = self._clock()

    def activity(self, revision: str) -> bool:
        if revision != self.revision:
            return False
        self._last_activity = self._clock()
        return self.is_on() and self._commit(off(), self._settings.get("idle_away_minutes", 0))

    def tick(self) -> bool:
        if not self.awaiting_idle():
            return False
        minutes = self._settings["idle_away_minutes"]
        if self._clock() - self._last_activity < minutes * 60:
            return False
        return self._commit(updated(None, {"on": True}, self._wall_clock()), minutes)

    def _commit(self, state: dict, minutes: int) -> bool:
        with self._lock:
            previous = self._settings.get("away", off())
            previous_minutes = self._settings.get("idle_away_minutes", 0)
            self._settings.update(away=state, idle_away_minutes=minutes)
            try:
                self._save()
            except OSError:
                self._settings.update(away=previous, idle_away_minutes=previous_minutes)
                raise
            changed = state["on"] != previous["on"]
            if changed:
                self.revision = uuid.uuid4().hex
            return changed
