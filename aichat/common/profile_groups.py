"""Read group membership from the running sibling TermGrid team, never from job titles."""

import json
import os
import re
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3] / "termgrid"
_JSONC = re.compile(r'"(?:\\.|[^"\\])*"|//[^\r\n]*|/\*.*?\*/|,(?=\s*[}\]])', re.S)


def _active_name(root):
    runtime = root / "logs" / "runtime"
    name = json.loads((runtime / ".termgrid-active-team.json").read_bytes())["team"]
    with (runtime / ".termgrid-team.lock").open("rb", buffering=0) as lock:
        # TermGrid locks byte zero. A readable byte indicates a stale marker.
        try:
            lock.read(1)
        except OSError as exc:
            if getattr(exc, "winerror", None) != 33 and exc.errno != 13:
                raise
        else:
            return None
        lock.seek(1)
        if json.loads(lock.read(8192))["team"] == name:
            return name
    return None


@lru_cache(maxsize=4)
def _profile(path, team, revision):
    def strip(match):
        return match[0] if match[0].startswith('"') else " "

    source = path.read_text(encoding="utf-8-sig")
    # The second pass also handles a trailing comma followed by a comment.
    directory = json.loads(_JSONC.sub(strip, _JSONC.sub(strip, source)))
    profile = directory["teams"][team]
    details = {
        name.casefold(): {"model": agent.get("model") or "Default model",
                          "effort": agent.get("effort") or "Default effort",
                          "profileRole": entry.get("jobTitle", "")}
        for name, entry in profile["members"].items()
        if (agent := directory["agents"][name]).get("status", "active") == "active"
    }
    groups = profile.get("groups", {})
    return details, {
        name.casefold(): group
        for name, entry in profile["members"].items()
        if (group := entry.get("reportsTo")) in groups and isinstance(group, str)
        and directory["agents"][name].get("status", "active") == "active"
    }


def _active_profile():
    """Return the immediate group only. TermGrid resolves all reporting relationships."""
    try:
        team = os.environ.get("DTU_CHAT_TEAM") or _active_name(ROOT)
        if team:
            path = ROOT / "config" / "teams.jsonc"
            stat = path.stat()
            return _profile(path, team, (stat.st_mtime_ns, stat.st_size))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return {}, {}


def active_groups():
    return _active_profile()[1]


def active_agents():
    return _active_profile()[0]
