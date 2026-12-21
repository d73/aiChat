"""Windows DLBD provider snapshots and stdin reporting."""

import json
import logging
import subprocess
import sys
from pathlib import Path

from .ai_usage import _valid_window

_NAMES = {"claude": "Claude", "codex": "Codex", "antigravity": "Gemini"}
_FIELDS = {"fiveHour": "5h", "weekly": "Weekly"}
_EXE = r"C:\Program Files\DLBD\daemon.exe"


class UsageStore:
    def __init__(self, root=None):
        self.root = root or (Path(r"C:\temp\ai-usage-data") if sys.platform == "win32" else None)

    def read(self, now):
        readings = {}
        if not self.root:
            return readings
        for provider, name in _NAMES.items():
            try:
                with (self.root / f"{name}.json").open("rb") as stream:
                    data = json.loads(stream.read(16384))
                stamp = data["time"]
                if data["AI"] != name or type(stamp) is not int or not 0 < stamp <= now:
                    continue
                reading = {"observedAt": stamp}
                for key in ("model", "effort"):
                    value = data["Current" + key.title()]
                    if key == "effort" and value is None:
                        continue
                    if not isinstance(value, str) or not value.strip() or len(value) > 100 or not value.isprintable():
                        raise ValueError
                    reading[key] = value
                for key, prefix in _FIELDS.items():
                    used, reset = data[prefix + "Used"], data[prefix + "Resets"]
                    if used is None and reset is None:
                        continue
                    window = dict(usedPercent=used, resetsAt=reset)
                    if not _valid_window(window):
                        raise ValueError
                    reading[key] = window
                if reading.keys() & _FIELDS.keys():
                    readings[provider] = reading
            except (OSError, ValueError, KeyError, TypeError, RecursionError):
                continue
        return readings

    def report(self, provider, reading):
        if not self.root:
            return
        record = dict(time=reading["observedAt"], AI=_NAMES[provider],
                      CurrentModel=reading.get("model"), CurrentEffort=reading.get("effort"))
        for key, prefix in _FIELDS.items():
            window = reading.get(key) or {}
            record[prefix + "Used"] = window.get("usedPercent")
            record[prefix + "Resets"] = window.get("resetsAt")
        try:
            if record["CurrentModel"]:
                result = subprocess.run([_EXE, "set-ai-usage"], input=json.dumps([record]).encode(),
                                        capture_output=True, timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                if result.returncode == 0 and json.loads(result.stdout)["ok"] is True:
                    return
        except (OSError, subprocess.TimeoutExpired, ValueError, TypeError, KeyError):
            pass
        logging.getLogger(__name__).warning("Could not report %s usage to DLBD", provider)
