"""Recoverable JSON configuration shared by room settings and agent hats."""

import json
import logging
from pathlib import Path
import shutil
import time

log = logging.getLogger("aichat.server.app")  # Preserve the room recovery log category.


def read_object(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        value = json.loads(path.read_text("utf-8"))
        if not isinstance(value, dict):
            raise ValueError("expected a JSON object")
        return value
    except Exception as exc:
        _quarantine_corrupt(path, exc)
        return {}


def _quarantine_corrupt(p: Path, reason) -> None:
    """Keep an unreadable state file for recovery instead of silently dropping it.

    The next save would otherwise overwrite it with defaults and lose the
    original contents for good.
    """
    try:
        dest = p.with_name(f"{p.name}.corrupt-{time.strftime('%Y%m%d-%H%M%S')}")
        shutil.copy2(p, dest)
        log.warning("Could not read %s (%s); kept a copy at %s and using defaults", p, reason, dest)
    except Exception as exc:  # never let backup trouble block startup
        log.warning("Could not read %s (%s); backup failed too: %s", p, reason, exc)
