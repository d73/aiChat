"""Read provider quotas on demand and retain observations in this aiChat process."""

import asyncio
import logging
import time

PROVIDER_IDS = ("claude", "codex", "antigravity")
_WINDOWS = ("fiveHour", "weekly")
_FRESH_SECONDS = 300
_RETRY_SECONDS = 60
_MAX_UNIX_SECONDS = 253402300799
log = logging.getLogger(__name__)


def _expired(window, now):
    return window["resetsAt"] is not None and window["resetsAt"] <= now


def _unresolved(reading, now):
    windows = (reading[key] for key in _WINDOWS if key in reading)
    return any(window is None or "observedAt" in window or _expired(window, now) for window in windows)


def _due(reading, now):
    return (not reading or not 0 <= now - reading["observedAt"] < _FRESH_SECONDS
            or _unresolved(reading, now))


def _valid_window(value):
    if not isinstance(value, dict) or value.keys() != {"usedPercent", "resetsAt"}:
        return False
    used, reset = value["usedPercent"], value["resetsAt"]
    return (type(used) in (int, float) and 0 <= used <= 100
            and (reset is None or type(reset) is int and 0 <= reset <= _MAX_UNIX_SECONDS))


def _retain_windows(previous, updated):
    if previous is None:
        return updated
    now = updated["observedAt"]
    for key in _WINDOWS:
        if key not in updated or updated[key] is not None:
            continue
        window = previous.get(key)
        if window is None:
            continue
        observed = window.get("observedAt", previous["observedAt"])
        if observed <= now and not _expired(window, now):
            updated[key] = dict(window, observedAt=observed)
    return updated


class UsageCoordinator:
    def __init__(self, probes, clock=time.time, *, store=None):
        self._store = store
        self._probes = probes
        self._clock = clock
        self._pending = None
        self._closed = False
        self._known = {}
        self._attempted = None
        self._failed = set()
        self._retry_due = set()

    async def snapshot(self):
        now = int(self._clock())
        attempted = self._attempted if self._attempted is not None and self._attempted <= now else None
        view = {}
        for provider in PROVIDER_IDS:
            reading = self._known.get(provider)
            if reading and reading["observedAt"] > now:
                reading = None
            observed = reading["observedAt"] if reading else None
            failed = attempted is not None and provider in self._failed
            windows = {key: reading.get(key) if reading else None for key in _WINDOWS}
            windows = {key: dict(entry) if entry and not _expired(entry, now) else None for key, entry in windows.items()}
            if observed is not None and any(windows.values()):
                partial = attempted is not None and provider in self._retry_due
                state = "stale" if failed or partial or now - observed >= _FRESH_SECONDS else "fresh"
            else:
                state = "error" if failed else "unknown"
            view[provider] = dict(observedAt=observed, **windows, state=state)
            if reading:
                for key in ("model", "effort"):
                    if key in reading:
                        view[provider][key] = reading[key]
            if provider == "codex" and state == "fresh" and reading is not None and "fiveHour" not in reading and windows["weekly"]:
                view[provider]["noFiveHourLimit"] = True
        return {"attemptedAt": attempted, "providers": view}

    async def check(self, *, manual=False):
        if self._closed:
            return "unavailable"
        if self._pending is None or self._pending.done():
            self._pending = asyncio.create_task(self._check(manual))
        return await asyncio.shield(self._pending)

    async def _check(self, manual):
        now = int(self._clock())
        if self._store:
            cached = await asyncio.to_thread(self._store.read, now)
            for provider, reading in cached.items():
                previous = self._known.get(provider)
                if not previous or previous["observedAt"] > now or reading["observedAt"] > previous["observedAt"]:
                    self._known[provider] = reading
                    self._failed.discard(provider)
                    self._retry_due.discard(provider)
        due = {provider for provider in PROVIDER_IDS if _due(self._known.get(provider), now)} | self._failed
        if not due and not manual:
            return "up_to_date"
        if not manual and self._attempted is not None and 0 <= now - self._attempted < _RETRY_SECONDS and due <= self._retry_due:
            return "backoff"

        targets = [p for p in PROVIDER_IDS if manual or p in due]
        results = await asyncio.gather(*(self._query(provider) for provider in targets))
        if self._store:
            await asyncio.gather(*(asyncio.to_thread(self._store.report, provider, reading)
                                   for provider, reading in zip(targets, results) if reading))
        updates = {provider: _retain_windows(self._known.get(provider), reading)
                   for provider, reading in zip(targets, results) if reading is not None}
        self._known.update(updates)
        self._attempted = now
        self._failed = set(targets) - updates.keys()
        self._retry_due = self._failed | {
            provider for provider, reading in updates.items() if _unresolved(reading, reading["observedAt"])
        }
        if not updates and len(targets) == len(PROVIDER_IDS):
            return "unavailable"
        return "partial" if self._retry_due else "refreshed"

    async def _query(self, provider):
        try:
            windows = await self._probes[provider]()
            if isinstance(windows, dict) and windows.keys() <= {*_WINDOWS, "model", "effort"}:
                windows = windows.copy()
                labels = {}
                for key in ("model", "effort"):
                    value = windows.pop(key, None)
                    if isinstance(value, str) and 0 < len(value) <= 100 and value.isprintable():
                        labels[key] = value
                now = int(self._clock())
                valid = {key: window if _valid_window(window) and not _expired(window, now) else None
                         for key, window in windows.items()}
                if any(window is not None for window in valid.values()):
                    return dict(valid, observedAt=now, **labels)
        except Exception:
            # Probe errors may carry provider output or machine-specific paths.
            log.debug("Usage probe failed for %s", provider)
        return None

    async def close(self):
        self._closed = True
        if self._pending is not None and not self._pending.done():
            self._pending.cancel()
            await asyncio.gather(self._pending, return_exceptions=True)
