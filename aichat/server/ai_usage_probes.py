"""Run fixed, hidden quota probes without returning raw provider output."""

import asyncio
import json
import os
import re
import shutil
import sqlite3
import subprocess
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_TIMEOUT = 30
_MAX_OUTPUT = 256 * 1024
_CODEX_MAX = 2 * 1024 * 1024
_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_CLAUDE_WINDOW = re.compile(
    r"^\s*(Current session|Current week(?: \(all models\))?):\s*(\d+(?:\.\d+)?)% used(.*)$", re.I,
)
_CLAUDE_RESET = re.compile(
    r"([a-z]{3}) (\d{1,2})(?:, (\d{4}))?,\s*(\d{1,2})(?::(\d{2}))?\s*(am|pm)\s*\(([^)]+)\)", re.I,
)


def _remember_models(provider, values):
    """Local discovery feed for TermGrid. Never persist quota data or raw replies."""
    ids = list(dict.fromkeys(value.strip() for value in values
                             if isinstance(value, str) and value.isprintable()
                             and 0 < len(value.strip()) <= 128 and not value.strip().startswith("-")))
    if not ids:
        return
    base = Path(os.getenv("LOCALAPPDATA") or Path.home() / ".local" / "state")
    path = base / "aiChat" / "usage-models.sqlite3"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path, timeout=1)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS models (provider TEXT, model TEXT, UNIQUE(provider, model))")
            db.executemany("INSERT OR IGNORE INTO models VALUES (?, ?)", [(provider, v) for v in ids[:256]])
            db.execute("DELETE FROM models WHERE provider=? AND rowid NOT IN "
                       "(SELECT rowid FROM models WHERE provider=? ORDER BY rowid DESC LIMIT 256)",
                       (provider, provider))
    except (OSError, sqlite3.Error):
        pass  # Cache availability must not affect usage rings.


def _window(used, reset):
    return {"usedPercent": used, "resetsAt": reset}


def _claude_reset(value, now):
    match = _CLAUDE_RESET.fullmatch(value.strip())
    if not match:
        raise ValueError("Unreadable reset time")
    month, day, year, hour, minute, period, name = match.groups()
    zone = ZoneInfo(name)
    current_year: int = now.astimezone(zone).year
    months = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
    if not 1 <= int(hour) <= 12:
        raise ValueError("Unreadable reset time")
    candidates = []
    for y in [int(year)] if year else [current_year - 1, current_year, current_year + 1]:
        try:
            wall = datetime(y, months.index(month.lower()) + 1, int(day),
                            int(hour) % 12 + (12 if period.lower() == "pm" else 0), int(minute or 0))
        except ValueError:
            continue
        for fold in (0, 1):
            local = wall.replace(tzinfo=zone, fold=fold)
            stamp = int(local.timestamp())
            if datetime.fromtimestamp(stamp, zone).replace(tzinfo=None) == wall:
                candidates.append(stamp)
    return min(candidates, key=lambda stamp: abs(stamp - now.timestamp()))


def parse_claude(output, now=None):
    now = now if now is not None else datetime.now(timezone.utc)
    result = {}
    for line in _ANSI.sub("", output).splitlines():
        match = _CLAUDE_WINDOW.fullmatch(line)
        if match:
            label, used, reset = match.groups()
            key = "fiveHour" if label.lower() == "current session" else "weekly"
            match_reset = re.search(r"\bresets\s+(.+)", reset, re.I)
            try:
                when = _claude_reset(match_reset[1], now) if match_reset else None
            except (ValueError, ZoneInfoNotFoundError, OverflowError, OSError):
                when = None
            result.setdefault(key, _window(float(used), when))
    return result


def parse_codex(result):
    limits = (result.get("rateLimitsByLimitId") or {}).get("codex") or result["rateLimits"]
    windows = {}
    unknown_duration = False
    for item in (limits.get("primary"), limits.get("secondary")):
        if item is None:
            continue
        duration = item.get("windowDurationMins") if isinstance(item, dict) else None
        key = {300: "fiveHour", 10080: "weekly"}.get(duration) if type(duration) is int else None
        if key:
            windows.setdefault(key, _window(item.get("usedPercent"), item.get("resetsAt")))
        else:
            unknown_duration = True
    if unknown_duration:
        windows.setdefault("fiveHour", None)
    return windows


def parse_antigravity(output, *, model_ids=None):
    result = json.loads(_ANSI.sub("", output))
    if result.get("status", "SUCCESS") != "SUCCESS":
        raise ValueError("Usage unavailable")
    groups = result["command"]["data"]["groups"]
    gemini = next((group for group in groups if group.get("name") == "Gemini Models"), None)
    windows = {}
    if gemini and model_ids is not None:
        for entry in [gemini, *gemini["buckets"]]:
            for key in ("models", "model_ids", "modelIds"):
                values = entry.get(key)
                if isinstance(values, list):
                    model_ids.extend(v.get("id") if isinstance(v, dict) else v for v in values)
    for item in gemini["buckets"] if gemini else []:
        key = {"5h": "fiveHour", "weekly": "weekly"}.get(item.get("window"))
        if key and key not in windows:
            reset = item.get("reset_time")
            try:
                when = datetime.fromisoformat(reset) if isinstance(reset, str) else None
                stamp = int(when.timestamp()) if when and when.tzinfo else None
            except (ValueError, OverflowError, OSError):
                stamp = None
            remaining = item["remaining_fraction"]
            if type(remaining) not in (float, int) or not 0 <= remaining <= 1:
                raise ValueError("Quota fraction out of range")
            windows[key] = _window(round((1 - remaining) * 100, 10), stamp if stamp and stamp > 0 else None)
    return windows


async def _run(name, args, read, *, interactive=False):
    executable = shutil.which(name + ".exe" if os.name == "nt" else name)
    if not executable:
        raise FileNotFoundError(name)
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    process = await asyncio.create_subprocess_exec(
        executable, *args, cwd=Path.home(), stdin=subprocess.PIPE if interactive else subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=flags, limit=_MAX_OUTPUT + 1,
    )
    try:
        return await asyncio.wait_for(read(process), timeout=_TIMEOUT)
    finally:
        if process.stdin is not None:
            process.stdin.close()
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        # A descendant may still hold the inherited pipe after the probe exits.
        try:
            async with asyncio.timeout(2):
                while process.stdout is not None and await process.stdout.read(65536):
                    pass
                await process.wait()
        except TimeoutError:
            pass


async def _command_output(process):
    data = bytearray()
    while chunk := await process.stdout.read(65536):
        if len(data) + len(chunk) > _MAX_OUTPUT:
            raise ValueError("Quota output too large")
        data.extend(chunk)
    if await process.wait() != 0:
        raise ValueError("Quota probe failed")
    return data.decode("utf-8")


async def _codex_read(process):
    total = 0

    async def send(method, request_id=None, params=None):
        payload = {"jsonrpc": "2.0", "method": method}
        if request_id is not None:
            payload["id"] = request_id
        if params is not None:
            payload["params"] = params
        process.stdin.write((json.dumps(payload) + "\n").encode("utf-8"))
        await process.stdin.drain()

    async def reply(request_id):
        nonlocal total
        while line := await process.stdout.readline():
            total += len(line)
            if total > _CODEX_MAX:
                raise ValueError("Quota output too large")
            try:
                value = json.loads(line)
            except ValueError:
                continue
            if isinstance(value, dict) and value.get("id") == request_id:
                return value["result"]
        raise EOFError("Quota response missing")

    await send("initialize", 1, {"clientInfo": {"name": "aiChat", "version": "1.0.0"}})
    if not isinstance(await reply(1), dict):
        raise ValueError("Quota initialization failed")
    await send("initialized")
    await send("account/rateLimits/read", 2)
    windows = parse_codex(await reply(2))

    async def model_info():
        await send("config/read", 3, {"includeLayers": False})
        config = (await reply(3))["config"]
        model = config.get("model")
        await send("model/list", 4, {"includeHidden": True})
        models = (await reply(4))["data"]
        visible = [item.get("model") or item.get("id") for item in models
                   if isinstance(item, dict) and not item.get("hidden")]
        await asyncio.to_thread(_remember_models, "codex", visible)
        row = next((item for item in models if (
            item.get("isDefault") if model is None else model in (item.get("model"), item.get("id"))
        )), {})
        return row.get("displayName") or model, config.get("model_reasoning_effort") or row.get("defaultReasoningEffort")

    return await _decorate(windows, model_info)


def _settings(relative):
    try:
        with (Path.home() / relative).open("rb") as file:
            value = json.loads(file.read(_MAX_OUTPUT))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, RecursionError):
        return {}


async def _decorate(windows, lookup, fallback=(None, None)):
    # Optional labels must never invalidate a successful quota check.
    try:
        model, effort = await asyncio.wait_for(lookup(), timeout=8)
    except Exception:
        model, effort = fallback
    if isinstance(model, str) and 0 < len(model) <= 100 and model.isprintable():
        windows["model"] = model
    if isinstance(effort, str) and re.fullmatch(r"[A-Za-z-]{1,20}", effort):
        windows["effort"] = effort.lower()
    return windows


async def claude():
    windows = parse_claude(await _run("claude", ("--print", "/usage"), _command_output))
    settings = _settings(".claude/settings.json")
    model = settings.get("model")
    options = settings.get("modelSettings")
    selected = options.get(model) if isinstance(model, str) and isinstance(options, dict) else None
    effort = selected.get("effortLevel") if isinstance(selected, dict) else None

    async def model_info():
        output = await _run("claude", ("--print", "/model", "--output-format", "json"), _command_output)
        label = json.loads(_ANSI.sub("", output))["result"]
        match = re.search(r"Current model:\s*\x60([^\x60]+)\x60(?:\s*\(effort:\s*([\w-]+)\))?", label, re.I)
        return (match[1], match[2] or effort) if match else (model, effort)

    reading = await _decorate(windows, model_info, (model, effort))
    choices = list(options) if isinstance(options, dict) else []
    await asyncio.to_thread(_remember_models, "claude", [reading.get("model"), model, *choices])
    return reading


async def codex():
    return await _run("codex", ("app-server",), _codex_read, interactive=True)


async def antigravity():
    output = await _run("agy", ("--print", "/usage", "--output-format", "json"), _command_output)
    ids = []
    windows = parse_antigravity(output, model_ids=ids)
    model = _settings(".gemini/antigravity-cli/settings.json").get("model")
    ids.append(model)
    await asyncio.to_thread(_remember_models, "agy", ids)
    suffix = re.search(r"(?: \(|-)(none|minimal|low|medium|high|xhigh|max|ultra)\)?$", model, re.I) if isinstance(model, str) else None
    effort = suffix[1] if suffix else None
    if isinstance(model, str) and suffix:
        model = model[:suffix.start()]

    async def model_info():
        text = await _run("agy", ("--print", "/effort"), _command_output)
        match = re.search(r"^\s*reasoning effort\s+(\w+)", _ANSI.sub("", text), re.I | re.M)
        return model, match[1] if match else effort

    return await _decorate(windows, model_info, (model, effort))


PROBES = {"claude": claude, "codex": codex, "antigravity": antigravity}
