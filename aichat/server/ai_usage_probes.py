"""Run fixed, hidden quota probes without returning raw provider output."""

import asyncio
import json
import os
import re
import shutil
import subprocess
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

_TIMEOUT = 20
_MAX_OUTPUT = 256 * 1024
_CODEX_MAX = 2 * 1024 * 1024
_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_CLAUDE_WINDOW = re.compile(
    r"^\s*(Current session|Current week(?: \(all models\))?):\s*(\d+(?:\.\d+)?)% used"
    r"(?:\s*[·•](?:(?!\s*resets\b)\s*[^\s·•][^·•]*[·•])*\s*resets\s+(.+))?\s*$", re.I,
)
_CLAUDE_RESET = re.compile(
    r"([a-z]{3}) (\d{1,2})(?:, (\d{4}))?,\s*(\d{1,2})(?::(\d{2}))?\s*(am|pm)\s*\(([^)]+)\)", re.I,
)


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
            result[key] = _window(float(used), _claude_reset(reset, now) if reset else None)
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
            windows[key] = _window(item.get("usedPercent"), item.get("resetsAt"))
        else:
            unknown_duration = True
    if unknown_duration:
        windows.setdefault("fiveHour", None)
    return windows


def parse_antigravity(output):
    result = json.loads(output)
    if result["status"] != "SUCCESS":
        raise ValueError("Usage unavailable")
    groups = result["command"]["data"]["groups"]
    gemini = next((group for group in groups if group.get("name") == "Gemini Models"), None)
    windows = {}
    for item in gemini["buckets"] if gemini else []:
        key = {"5h": "fiveHour", "weekly": "weekly"}.get(item.get("window"))
        if key:
            reset = item.get("reset_time")
            when = datetime.fromisoformat(reset) if reset is not None else None
            if when is not None and when.tzinfo is None:
                raise ValueError("Reset time zone unavailable")
            remaining = item["remaining_fraction"]
            if type(remaining) not in (float, int) or not 0 <= remaining <= 1:
                raise ValueError("Quota fraction out of range")
            windows[key] = _window(round((1 - remaining) * 100, 10), int(when.timestamp()) if when else None)
    return windows


async def _run(name, args, read, *, interactive=False):
    executable = shutil.which(name + ".exe" if os.name == "nt" else name)
    if not executable:
        raise FileNotFoundError(name)
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    process = await asyncio.create_subprocess_exec(
        executable, *args, stdin=subprocess.PIPE if interactive else subprocess.DEVNULL,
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
    return parse_codex(await reply(2))


async def claude():
    return parse_claude(await _run("claude", ("--print", "/usage"), _command_output))


async def codex():
    return await _run("codex", ("app-server",), _codex_read, interactive=True)


async def antigravity():
    return parse_antigravity(await _run("agy", ("--print", "/usage", "--output-format", "json"), _command_output))


PROBES = {"claude": claude, "codex": codex, "antigravity": antigravity}
