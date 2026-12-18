"""Operator-managed channel folder links, validation, and Explorer dispatch."""

import asyncio
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path, PureWindowsPath
from uuid import uuid4

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from aichat.common.channel_names import is_system_channel
from aichat.common.subprocess_helpers import run_hidden


SETTING = "work_folder"
INVALID = "Path must be an existing folder."
MISSING = "Folder not found."
STALE = "Channel changed. Reopen the local work folder."
OPERATOR_REQUIRED = "Operator authorization required."
INVALID_OPEN = "Invalid local work folder open request."
OPEN_FAILED = "Could not open the local work folder in Explorer."


def saved_folders(settings):
    value = settings.get(SETTING)
    return value if isinstance(value, dict) else {}


def _is_local_absolute(value):
    if value.startswith(("//", "\\\\")) or any(ord(ch) < 32 for ch in value):
        return False
    if os.name != "nt":
        return value.startswith("/")

    path = PureWindowsPath(value)
    if not path.is_absolute() or not re.fullmatch(r"[a-zA-Z]:", path.drive):
        return False
    return not any(
        any(ch in part for ch in ':*?"<>|')
        or (part not in (".", "..") and (part.endswith((" ", ".")) or _windows_reserved(part)))
        for part in path.parts[1:]
    )


def _windows_reserved(component):
    is_reserved = getattr(os.path, "isreserved", None)
    if is_reserved is not None:
        return is_reserved(component)
    return PureWindowsPath(component).is_reserved()


def _is_remote_drive(path):
    if os.name != "nt":
        return False
    import ctypes

    drive_type = ctypes.WinDLL("kernel32", use_last_error=True).GetDriveTypeW
    return drive_type(ctypes.c_wchar_p(path.anchor)) == 4  # DRIVE_REMOTE


def _git_status(path):
    git = shutil.which("git.exe" if os.name == "nt" else "git")
    if not git:
        return {"status": "local"}
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_TERMINAL_PROMPT="0")
    deadline = time.monotonic() + 1.5

    def probe(*args):
        return run_hidden(
            [git, "-C", str(path), "-c", "core.fsmonitor=false", *args],
            env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            encoding="utf-8", errors="replace", timeout=max(0.01, deadline - time.monotonic()),
        )

    try:
        worktree = probe("rev-parse", "--is-inside-work-tree")
        if worktree.returncode != 0 or worktree.stdout.strip() != "true":
            return {"status": "local"}
    except (OSError, subprocess.TimeoutExpired):
        return {"status": "local"}

    result = {"status": "git", "branch": None, "detached": False}
    try:
        branch = probe("symbolic-ref", "--quiet", "--short", "HEAD")
    except (OSError, subprocess.TimeoutExpired):
        return result
    if branch.returncode == 0:
        result["branch"] = branch.stdout.strip() or None
    elif branch.returncode == 1:
        result["detached"] = True
    return result


def resolve_folder(value):
    """Resolve an existing local directory without running a process."""
    if value == "":
        return {"status": "empty", "path": None}
    if not isinstance(value, str) or len(value) > 32767 or not _is_local_absolute(value):
        return {"status": "invalid", "error": INVALID}
    path = Path(value)
    try:
        if _is_remote_drive(path):
            return {"status": "invalid", "error": INVALID}
        resolved = path.resolve(strict=True)
        if not _is_local_absolute(str(resolved)) or _is_remote_drive(resolved):
            return {"status": "invalid", "error": INVALID}
        if not stat.S_ISDIR(resolved.stat().st_mode):
            return {"status": "invalid", "error": INVALID}
    except (FileNotFoundError, NotADirectoryError):
        return {"status": "invalid", "error": MISSING}
    except (OSError, RuntimeError, ValueError):
        return {"status": "invalid", "error": INVALID}
    return {"status": "local", "path": str(resolved)}


def inspect_folder(value):
    """Check a literal local path and report its Git state."""
    result = resolve_folder(value)
    if result["status"] == "local":
        result.update(_git_status(Path(result["path"])))
    return result


def double_click_time_ms():
    if os.name == "nt":
        import ctypes

        try:
            return ctypes.WinDLL("user32", use_last_error=True).GetDoubleClickTime() or 500
        except OSError:
            pass
    return 500


def windows_explorer():
    if os.name != "nt":
        raise OSError("Windows Explorer is unavailable")
    import ctypes

    # Use the OS directory rather than PATH, cwd, or a configurable environment variable.
    buffer = ctypes.create_unicode_buffer(32768)
    length = ctypes.WinDLL("kernel32", use_last_error=True).GetSystemWindowsDirectoryW(buffer, len(buffer))
    if not 0 < length < len(buffer) or not _is_local_absolute(buffer.value):
        raise OSError("Could not locate the Windows directory")
    return str(Path(buffer.value) / "explorer.exe")


def launch_explorer(path):
    executable = windows_explorer()
    subprocess.Popen(
        [executable, path], executable=executable, shell=False,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


class ChannelWorkFolders:
    """Persist paths in room settings and fence in-flight requests in memory."""

    def __init__(self, get_settings, save_settings):
        self.get_settings = get_settings
        self.save_settings = save_settings
        self.revisions = {}

    def load(self):
        self.revisions.clear()
        settings = self.get_settings()
        self._replace({
            name: path for name, path in saved_folders(settings).items()
            if self.contains(name) and isinstance(path, str) and path
        })

    def contains(self, channel):
        return not is_system_channel(channel) and channel in self.get_settings().get("channels", ())

    def _replace(self, folders):
        settings = self.get_settings()
        if folders:
            settings[SETTING] = folders
        else:
            settings.pop(SETTING, None)

    def rename(self, old_channel, new_channel):
        self.revisions.pop(old_channel, None)
        self.revisions.pop(new_channel, None)
        folders = saved_folders(self.get_settings())
        if old_channel in folders:
            renamed = folders.copy()
            renamed[new_channel] = renamed.pop(old_channel)
            self._replace(renamed)

    def delete(self, channel):
        self.revisions.pop(channel, None)
        folders = saved_folders(self.get_settings())
        if channel in folders:
            self._replace({name: path for name, path in folders.items() if name != channel})

    def snapshot(self):
        settings = self.get_settings()
        folders = saved_folders(settings)
        return {
            name: {"path": folders.get(name), "revision": self.revisions.setdefault(name, uuid4().hex)}
            for name in settings.get("channels", ()) if not is_system_channel(name)
        }

    def matches(self, channel, revision):
        return isinstance(revision, str) and self.contains(channel) and self.revisions.get(channel) == revision

    def save(self, channel, path):
        previous = saved_folders(self.get_settings())
        updated = previous.copy()
        if path is None:
            updated.pop(channel, None)
        else:
            updated[channel] = path
        if updated != previous:
            self._replace(updated)
            try:
                self.save_settings()
            except OSError:
                self._replace(previous)
                raise
            self.revisions[channel] = uuid4().hex
        return self.revisions[channel]


def pick_folder():
    # Keep Tk on its own main thread, separate from the server event loop.
    initial = Path.home() / "Documents" / "Github"
    result = run_hidden(
        [sys.executable, "-I", "-c", """
import sys
from tkinter import Tk, filedialog
root = Tk()
root.withdraw()
root.attributes("-topmost", True)
path = filedialog.askdirectory(parent=root, title="Local work folder",
                               initialdir=sys.argv[1], mustexist=True)
root.destroy()
if path:
    sys.stdout.buffer.write(path.encode("utf-8"))
""", str(initial if initial.is_dir() else Path.home())],
        stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=300,
    )
    return result.stdout.decode("utf-8")


def build_router(folders, is_operator, publish_settings, *, launcher=None):
    router = APIRouter(prefix="/api/channel-work-folders")

    def respond(data, status=200):
        return JSONResponse(data, status_code=status, headers={"Cache-Control": "no-store"})

    @router.get("")
    async def folder_links(request: Request):
        if not is_operator(request):
            return respond({"error": OPERATOR_REQUIRED}, 403)
        return respond({"channels": folders.snapshot(), "double_click_ms": double_click_time_ms()})

    picker_lock = asyncio.Lock()

    @router.post("/pick")
    async def choose_folder(request: Request):
        if not is_operator(request):
            return respond({"error": OPERATOR_REQUIRED}, 403)
        try:
            body = await request.json()
        except ValueError:
            body = None
        if (not isinstance(body, dict) or set(body) != {"channel", "revision"}
                or not all(isinstance(value, str) and value for value in body.values())):
            return respond({"error": "Invalid folder picker request."}, 400)
        channel, revision = body["channel"], body["revision"]
        if not folders.matches(channel, revision):
            return respond({"error": STALE}, 409)
        if picker_lock.locked():
            return respond({"error": "A folder picker is already open."}, 409)
        async with picker_lock:
            try:
                selected = await asyncio.to_thread(pick_folder)
            except (OSError, subprocess.SubprocessError, UnicodeError):
                return respond({"error": "Folder picker unavailable or timed out."}, 503)
        result = await asyncio.to_thread(resolve_folder, selected)
        if not is_operator(request):
            return respond({"error": OPERATOR_REQUIRED}, 403)
        if not folders.matches(channel, revision):
            return respond({"error": STALE}, 409)
        return respond(result, 400 if result["status"] == "invalid" else 200)

    @router.post("/open")
    async def open_folder(request: Request):
        if not is_operator(request):
            return respond({"error": OPERATOR_REQUIRED}, 403)
        try:
            body = await request.json()
        except ValueError:
            body = None
        if (not isinstance(body, dict) or set(body) != {"channel", "revision"}
                or not all(isinstance(value, str) and value for value in body.values())):
            return respond({"error": INVALID_OPEN}, 400)
        if not is_operator(request):
            return respond({"error": OPERATOR_REQUIRED}, 403)

        channel, revision = body["channel"], body["revision"]
        if not folders.matches(channel, revision):
            return respond({"error": STALE, "status": "stale"}, 409)
        path = saved_folders(folders.get_settings()).get(channel)
        if not path:
            return respond({"error": STALE, "status": "stale"}, 409)
        result = await asyncio.to_thread(resolve_folder, path)
        if not is_operator(request):
            return respond({"error": OPERATOR_REQUIRED}, 403)
        if (not folders.matches(channel, revision)
                or saved_folders(folders.get_settings()).get(channel) != path):
            return respond({"error": STALE, "status": "stale"}, 409)
        if result["status"] == "invalid":
            return respond({"error": result["error"]}, 404 if result["error"] == MISSING else 400)

        # Dispatch without yielding after rechecking authority and the link.
        try:
            (launcher or launch_explorer)(result["path"])
        except OSError:
            return respond({"error": OPEN_FAILED}, 503)
        return respond({"status": "opened"})

    async def update(request, *, save):
        if not is_operator(request):
            return respond({"error": OPERATOR_REQUIRED}, 403)
        try:
            body = await request.json()
        except ValueError:
            body = None
        if not isinstance(body, dict) or set(body) != {"channel", "path", "revision"}:
            return respond({"error": INVALID, "status": "invalid"}, 400)
        if not is_operator(request):
            return respond({"error": OPERATOR_REQUIRED}, 403)
        channel, revision = body["channel"], body["revision"]
        if not isinstance(channel, str):
            return respond({"error": STALE, "status": "stale"}, 409)
        if not folders.matches(channel, revision):
            return respond({"error": STALE, "status": "stale"}, 409)
        result = await asyncio.to_thread(inspect_folder, body["path"])
        if not is_operator(request):
            return respond({"error": OPERATOR_REQUIRED}, 403)
        if not folders.matches(channel, revision):
            return respond({"error": STALE, "status": "stale"}, 409)
        if result["status"] == "invalid":
            return respond({**result, "channel": channel, "revision": revision}, 400)
        if save:
            try:
                updated_revision = folders.save(channel, result["path"])
            except OSError:
                return respond({"error": "Could not save the local work folder."}, 503)
            if updated_revision != revision:
                await publish_settings()
        return respond({**result, "channel": channel, "revision": revision})

    @router.post("/validate")
    async def validate_folder(request: Request):
        return await update(request, save=False)

    @router.put("")
    async def save_folder(request: Request):
        return await update(request, save=True)

    return router
