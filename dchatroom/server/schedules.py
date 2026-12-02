"""Schedule store — recurring prompts fired without human intervention."""

import json
import math
import re
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

from dchatroom.common.atomic_io import atomic_write_text


# Interval parsing: "every 30m", "every 1h", "every 2h", "daily at 09:00"
_INTERVAL_RE = re.compile(
    r"every\s+(\d+)\s*(m|min|h|hr|d|day)s?\b",
    re.IGNORECASE
)
_DAILY_RE = re.compile(
    r"daily\s+at\s+(\d{1,2}):(\d{2})\b",
    re.IGNORECASE
)

# Upper bound for an explicit send time (2100-01-01). Anything beyond this is
# a mistake or an attack: it never fires, so the row sticks in the list forever.
MAX_SEND_AT = 4102444800.0
_SECONDS_PER_DAY = 86400


def parse_schedule_spec(spec: str) -> tuple[int | None, str | None]:
    """Parse natural-language schedule spec.
    Returns (interval_seconds, None) for intervals, or (86400, "HH:MM") for daily.
    Returns (None, None) if unparseable.
    """
    spec = spec.strip()
    m = _INTERVAL_RE.search(spec)
    if m:
        val = int(m.group(1))
        unit = m.group(2).lower()
        if unit in ("m", "min"):
            secs = val * 60
        elif unit in ("h", "hr"):
            secs = val * 3600
        elif unit in ("d", "day"):
            secs = val * _SECONDS_PER_DAY
        else:
            return (None, None)
        if secs < 60:
            secs = 60  # minimum 1 minute
        return (secs, None)

    dm = _DAILY_RE.search(spec)
    if dm:
        hour, minute = map(int, dm.groups())
        if hour > 23 or minute > 59:
            raise ValueError("Daily time must be between 00:00 and 23:59")
        # Store as "HH:MM" for daily; we compute next_run from current time
        return (_SECONDS_PER_DAY, f"{hour:02d}:{minute:02d}")

    return (None, None)


def compute_next_run(
    interval_seconds: int,
    last_run: float | None,
    daily_at: str | None = None,
) -> float:
    """Advance from the current time or the actual dispatch time."""
    anchor = time.time() if last_run is None else last_run
    if not daily_at:
        return anchor + interval_seconds

    local_anchor = datetime.fromtimestamp(anchor)
    parts = daily_at.split(":")
    target = local_anchor.replace(hour=int(parts[0]), minute=int(parts[1]), second=0, microsecond=0)
    if last_run is None:
        # A first run must be in the future as an epoch, including on DST transitions.
        target_epoch = target.timestamp()
        if target_epoch > anchor:
            return target_epoch
    elif target > local_anchor:
        # Later runs advance by local calendar time, skipping missed occurrences.
        return target.timestamp()
    return (target + timedelta(days=1)).timestamp()


def _validated_send_at(value: float, now: float) -> float:
    try:
        send_at = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError("That time is not a real moment")
    if not math.isfinite(send_at) or send_at > MAX_SEND_AT:
        raise ValueError("That time is not a real moment")
    if send_at <= now:
        raise ValueError("That time has already passed - pick a later one")
    return send_at


def _is_dispatchable(schedule: dict) -> bool:
    return bool(schedule.get("active") and schedule.get("prompt") and any(schedule.get("targets") or ()))


def _is_due(schedule: dict, now: float) -> bool:
    return _is_dispatchable(schedule) and schedule.get("next_run", 0) <= now


class ScheduleStore:
    def __init__(self, path: str):
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._schedules: list[dict] = []
        self._lock = threading.Lock()
        self._callbacks: list = []
        self._load()

    def _load(self):
        if not self._path.exists():
            return
        try:
            raw = json.loads(self._path.read_text("utf-8"))
            if not isinstance(raw, list):
                raise ValueError("expected a JSON list")
            self._schedules = raw
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            raise ValueError(f"Cannot load schedules from {self._path.resolve()}: {exc}. The file was not changed.") from exc

    def _save(self):
        atomic_write_text(
            self._path,
            json.dumps(self._schedules, indent=2, ensure_ascii=False) + "\n",
            "utf-8",
        )

    def on_change(self, callback):
        """Register callback(action, schedule) on any change."""
        self._callbacks.append(callback)

    def _fire(self, action: str, schedule: dict):
        for cb in self._callbacks:
            try:
                cb(action, schedule)
            except Exception:
                pass

    def list_all(self, active_only: bool = False) -> list[dict]:
        with self._lock:
            result = list(self._schedules)
        if active_only:
            result = [s for s in result if s.get("active", True)]
        return result

    def has_active(self) -> bool:
        with self._lock:
            return any(_is_dispatchable(s) for s in self._schedules)

    def _find_locked(self, schedule_id: str) -> dict | None:
        return next((schedule for schedule in self._schedules if schedule.get("id") == schedule_id), None)

    def get(self, schedule_id: str) -> dict | None:
        with self._lock:
            schedule = self._find_locked(schedule_id)
            return dict(schedule) if schedule is not None else None

    def rename_channel(self, old_name: str, new_name: str):
        with self._lock:
            changed = [schedule for schedule in self._schedules if schedule.get("channel") == old_name]
            if not changed:
                return
            for schedule in changed:
                schedule["channel"] = new_name
            try:
                self._save()
            except OSError:
                for schedule in changed:
                    schedule["channel"] = old_name
                raise

    def create(
        self,
        prompt: str,
        targets: list[str],
        channel: str = "general",
        interval_seconds: int | None = None,
        daily_at: str | None = None,
        one_shot: bool = False,
        send_at: float | None = None,
        created_by: str = "user",
    ) -> dict:
        """Create a schedule. Either interval_seconds or daily_at must be set.
        If one_shot=True, the schedule auto-deletes after firing once.
        If send_at is provided (epoch), use it as next_run directly.
        """
        if not isinstance(prompt, str) or not isinstance(targets, list) or not all(
            isinstance(target, str) for target in targets
        ):
            raise ValueError("A schedule requires a prompt and at least one named target")
        prompt = prompt.strip()[:500]
        targets = [target.strip().lstrip("@") for target in targets]
        targets = [target for target in targets if target]
        if not prompt or not targets:
            raise ValueError("A schedule requires a prompt and at least one named target")

        schedule_id = str(uuid.uuid4())[:8]
        now = time.time()
        interval = _SECONDS_PER_DAY if daily_at else (interval_seconds or _SECONDS_PER_DAY)
        if send_at is not None:
            next_run = _validated_send_at(send_at, now)
            if one_shot:
                # An explicit one-shot time does not carry a daily recurrence.
                daily_at = None
        else:
            next_run = compute_next_run(interval, None, daily_at=daily_at)
        with self._lock:
            s = {
                "id": schedule_id,
                "prompt": prompt,
                "targets": targets,
                "channel": channel or "general",
                "interval_seconds": interval,
                "daily_at": daily_at,
                "next_run": next_run,
                "created_at": now,
                "last_run": None,
                "active": True,
                "one_shot": one_shot,
                "created_by": created_by,
            }
            self._schedules.append(s)
            self._save()
        self._fire("create", s)
        return dict(s)

    def run_due(self) -> list[dict]:
        """Return list of schedules that are due (next_run <= now). Does not update."""
        now = time.time()
        with self._lock:
            return [dict(schedule) for schedule in self._schedules if _is_due(schedule, now)]

    @contextmanager
    def dispatch_due(self, schedule_id: str):
        """Keep deletion and pause ordered with dispatch of a still-due schedule."""
        with self._lock:
            now = time.time()
            item = next((s for s in self._schedules if s["id"] == schedule_id), None)
            if item and _is_due(item, now):
                yield dict(item)
            else:
                yield None

    def mark_run(self, schedule_id: str) -> dict | None:
        """Mark schedule as run, advance next_run. Returns updated schedule."""
        with self._lock:
            schedule = self._find_locked(schedule_id)
            if schedule is None:
                return None
            now = time.time()
            schedule["last_run"] = now
            schedule["next_run"] = compute_next_run(
                schedule.get("interval_seconds", 3600),
                now,
                daily_at=schedule.get("daily_at"),
            )
            self._save()
            result = dict(schedule)
        self._fire("update", result)
        return result

    def delete(self, schedule_id: str) -> dict | None:
        with self._lock:
            for i, s in enumerate(self._schedules):
                if s.get("id") == schedule_id:
                    removed = self._schedules.pop(i)
                    try:
                        self._save()
                    except OSError:
                        self._schedules.insert(i, removed)
                        raise
                    result = dict(removed)
                    break
            else:
                return None
        self._fire("delete", result)
        return result

    def toggle(self, schedule_id: str) -> dict | None:
        with self._lock:
            schedule = self._find_locked(schedule_id)
            if schedule is None:
                return None
            schedule["active"] = not schedule.get("active", True)
            self._save()
            result = dict(schedule)
        self._fire("update", result)
        return result
