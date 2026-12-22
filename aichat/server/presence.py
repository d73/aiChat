"""Heartbeat, activity and disconnect evidence for a single MCP room."""

from dataclasses import dataclass
import threading
import time

from aichat.server.agent_status import MANAGED_STATUS_LABELS

NEEDS_INPUT_TIMEOUT = 10  # auto-clear if the wrapper stops reporting
ACTIVITY_TIMEOUT = 8  # auto-expire activity after 8s without a fresh active=True
PRESENCE_TIMEOUT = 10  # ~2 missed heartbeats (5s interval) = offline


@dataclass(frozen=True)
class StatusPresence:
    online: bool
    active: bool | None = None
    needs_input: bool = False
    idle_seconds: float | None = None


class PresenceTracker:
    def __init__(self):
        self._last_seen: dict[str, float] = {}
        self._activity: dict[str, bool] = {}   # True = screen changed on last poll
        self._activity_known: dict[str, bool] = {}  # absent means legacy wrapper behavior
        self._activity_ts: dict[str, float] = {}  # timestamp of last active=True heartbeat
        self._reported_activity: dict[str, bool] = {}  # confirmed wrapper reports, unaffected by expiry
        self._idle_since: dict[str, float] = {}
        self._managed_status: dict[str, tuple[str, float]] = {}
        self._needs_input_ts: dict[str, float] = {}  # name -> last needs_input=True heartbeat
        self._lock = threading.Lock()   # guards presence, activity, and input state
        self._renamed_from: set[str] = set()    # old names from renames — suppress leave messages

    def rename(self, old_name: str, new_name: str):
        with self._lock:
            for state in self._presence_maps_locked():
                if old_name in state:
                    state[new_name] = state.pop(old_name)
            self._renamed_from.add(old_name)

    def purge(self, name: str, *, still_registered=None) -> bool:
        with self._lock:
            if still_registered and still_registered(name):
                return False
            for state in self._presence_maps_locked():
                state.pop(name, None)
            return True

    def report_managed_status(self, name, label):
        if label not in MANAGED_STATUS_LABELS:
            return False
        with self._lock:
            previous = self._managed_status.get(name)
            self._managed_status[name] = (label, time.monotonic())
            return not previous or previous[0] != label

    def managed_status(self, name):
        with self._lock:
            record = self._managed_status.get(name)
            if not record:
                return None
            return record[0] if time.monotonic() - record[1] <= 15 else "Status unavailable"

    def _presence_maps_locked(self) -> tuple:
        """Return the current connection-state maps under the caller's presence lock."""
        return (self._last_seen, self._activity, self._activity_known, self._activity_ts, self._needs_input_ts,
                self._reported_activity, self._idle_since, self._managed_status)

    def touch_presence(self, name: str):
        """Update presence timestamp — called on any MCP tool use."""
        with self._lock:
            now = time.monotonic()
            observed = self._last_seen.get(name)
            if observed is not None and not self._presence_is_fresh(observed, now):
                self._clear_status_activity(name)
            self._last_seen[name] = now

    def start_registration_presence(self, name: str, *, activity_known: bool):
        with self._lock:
            for state in self._presence_maps_locked():
                state.pop(name, None)
            self._last_seen[name] = time.monotonic()
            if not activity_known:
                self._activity_known[name] = False

    def _clear_status_activity(self, name: str):
        """Forget confirmed status evidence after disconnect. Caller holds the lock."""
        self._managed_status.pop(name, None)
        self._reported_activity.pop(name, None)
        self._idle_since.pop(name, None)

    def expire_status_activity(self):
        with self._lock:
            now = time.monotonic()
            for name in tuple(self._reported_activity):
                observed = self._last_seen.get(name)
                if observed is None or not self._presence_is_fresh(observed, now):
                    self._clear_status_activity(name)

    def capture_status_presence(self, names) -> dict[str, StatusPresence]:
        """Read every target against the same monotonic time under the presence lock."""
        snapshots = {}
        with self._lock:
            now = time.monotonic()
            for name in names:
                observed = self._last_seen.get(name)
                online = observed is not None and self._presence_is_fresh(observed, now)
                if not online:
                    snapshots[name] = StatusPresence(online=False)
                    continue
                active = self._reported_activity.get(name)
                if active and now - self._activity_ts.get(name, 0) > ACTIVITY_TIMEOUT:
                    active = None
                needs_input_ts = self._needs_input_ts.get(name)
                idle_since = self._idle_since.get(name)
                snapshots[name] = StatusPresence(
                    online=True, active=active,
                    needs_input=needs_input_ts is not None and now - needs_input_ts <= NEEDS_INPUT_TIMEOUT,
                    idle_seconds=now - idle_since if idle_since is not None else None,
                )
        return snapshots

    def _presence_is_fresh(self, observed: float, now: float) -> bool:
        return now - observed < PRESENCE_TIMEOUT

    def poll_presence(self, now: float) -> tuple[set[str], set[str]]:
        """Sample both flags under one lock so a fresh heartbeat cannot be cleared later."""
        with self._lock:
            online = {name for name, ts in self._last_seen.items() if self._presence_is_fresh(ts, now)}
            active = set()
            for name, reported in self._activity.items():
                if reported:
                    if name in online and now - self._activity_ts.get(name, 0) < ACTIVITY_TIMEOUT:
                        active.add(name)
                    else:
                        self._activity[name] = False
            return online, active

    def last_presence(self, name: str) -> float:
        with self._lock:
            return self._last_seen.get(name, 0)

    def consume_rename(self, name: str) -> bool:
        with self._lock:
            if name not in self._renamed_from:
                return False
            self._renamed_from.remove(name)
            return True

    def get_online(self) -> list[str]:
        now = time.monotonic()
        with self._lock:
            return [name for name, timestamp in self._last_seen.items() if self._presence_is_fresh(timestamp, now)]

    def is_online(self, name: str) -> bool:
        return self.presence_state(name) is True

    def presence_state(self, name: str) -> bool | None:
        """Distinguish an expired presence observation from a missing one."""
        now = time.monotonic()
        with self._lock:
            observed = self._last_seen.get(name)
        return None if observed is None else self._presence_is_fresh(observed, now)

    def set_active(self, name: str, active: bool) -> bool:
        """Record a heartbeat and return whether the activity flag changed."""
        with self._lock:
            changed = self._activity.get(name, False) != active
            now = time.monotonic()
            self._activity[name] = active
            if active:
                self._activity_ts[name] = now
            if not self._activity_known.get(name, True):
                return changed
            if active:
                self._idle_since.pop(name, None)
            else:
                self._idle_since.setdefault(name, now)
            self._reported_activity[name] = active
            return changed

    def set_activity_known(self, name: str, known: bool):
        with self._lock:
            self._activity_known[name] = known
            if not known:
                self._clear_status_activity(name)

    def is_activity_known(self, name: str) -> bool:
        with self._lock:
            return self._activity_known.get(name, True)

    def set_needs_input(self, name: str, needs: bool):
        with self._lock:
            if needs:
                self._needs_input_ts[name] = time.monotonic()
            else:
                self._needs_input_ts.pop(name, None)

    def is_needs_input(self, name: str) -> bool:
        with self._lock:
            ts = self._needs_input_ts.get(name)
            return ts is not None and time.monotonic() - ts <= NEEDS_INPUT_TIMEOUT

    def is_active(self, name: str) -> bool:
        with self._lock:
            if not self._activity.get(name, False):
                return False
            # Auto-expire stale activity
            ts = self._activity_ts.get(name, 0)
            if time.monotonic() - ts > ACTIVITY_TIMEOUT:
                self._activity[name] = False
                return False
            return True
