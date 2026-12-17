"""Migration rules shared by generated and existing MCP settings."""

import json
import os
from pathlib import Path
import stat
import tempfile

SERVER_NAME = "aichat"


def migrate_room_key(servers, path: Path, previous_name: str) -> bool:
    """Rename the room's entry once all entries in this file agree."""
    if not previous_name or previous_name == SERVER_NAME:
        raise ValueError("Choose a distinct previous MCP name")
    if previous_name not in servers:
        return False
    legacy = servers[previous_name]
    if SERVER_NAME in servers and servers[SERVER_NAME] != legacy:
        raise ValueError(str(path))
    if SERVER_NAME not in servers:
        servers[SERVER_NAME] = legacy
    del servers[previous_name]
    return True


def _unique_properties(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def read_json_settings(source: str, path: Path) -> dict:
    try:
        settings = json.loads(source.removeprefix("\ufeff"), object_pairs_hook=_unique_properties)
        if not isinstance(settings, dict) or not isinstance(settings.get("mcpServers", {}), dict):
            raise ValueError
    except (TypeError, ValueError):
        raise ValueError(str(path)) from None
    return settings



def write_settings(path: Path, source: str) -> None:
    """Commit complete settings bytes while retaining existing access permissions."""
    path = path.resolve()
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False
        ) as stream:
            temporary = Path(stream.name)
            stream.write(source.encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        if path.exists():
            if os.name == "nt":
                _replace_windows(path, temporary)
                return
            temporary.chmod(stat.S_IMODE(path.stat().st_mode))
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _replace_windows(path: Path, temporary: Path) -> None:
    if os.name != "nt":
        raise OSError("Windows file security is unavailable on this platform")
    # ReplaceFileW preserves the destination DACL. Keep ignore-ACL flags off.
    import ctypes
    from ctypes import wintypes

    replace = ctypes.WinDLL("kernel32", use_last_error=True).ReplaceFileW
    replace.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR,
                        wintypes.DWORD, wintypes.LPVOID, wintypes.LPVOID]
    replace.restype = wintypes.BOOL
    if not replace(str(path), str(temporary), None, 0, None, None):
        code = ctypes.get_last_error()
        raise OSError(0, ctypes.FormatError(code).strip(), str(path), code)
