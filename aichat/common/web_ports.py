"""Checkout-local web port configuration and restart transaction."""

import argparse
import errno
from hashlib import sha256
import json
import os
import re
import socket
import uuid
from contextlib import contextmanager
from pathlib import Path

from aichat.common.atomic_io import atomic_write_text
from aichat.paths import INSTALL_ROOT, logs_dir


RESULT_CODES = frozenset({"port_in_use", "startup_failed"})


class WebPortError(Exception):
    def __init__(self, code: str, message: str, status: int = 409):
        super().__init__(message)
        self.code = code
        self.status = status


def _port(value, minimum=1):
    return type(value) is int and minimum <= value <= 65535


def _positive_id(value):
    return type(value) is int and value > 0


def _scope(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def launch_scope(data_dir: Path, host: str) -> str:
    """Identify the launch context without storing its local path in the transaction."""
    return sha256(f"{os.path.normcase(str(data_dir))}\0{host}".encode()).hexdigest()


def _invalid_state():
    return WebPortError("state_unavailable", "The local web port settings could not be read or saved.", 503)


class WebPortStore:
    def __init__(self, root: Path):
        root = Path(os.environ.get("DTU_CHAT_HOME", root))
        self.path = root / "config/web-port.json"
        self.lock_path = root / "logs/web-port.lock"

    def read(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            raise _invalid_state() from exc
        if not isinstance(data, dict) or set(data) - {
            "active_port", "pending_web_port", "pending_from_port", "attempt", "error",
        }:
            raise _invalid_state()
        if "active_port" in data and not _port(data["active_port"], 1024):
            raise _invalid_state()
        if "pending_web_port" in data or "pending_from_port" in data:
            requested, current = data.get("pending_web_port"), data.get("pending_from_port")
            if not _port(requested, 1024) or not _port(current) or requested == current:
                raise _invalid_state()
        if "attempt" in data:
            attempt = data["attempt"]
            required = {"old_port", "new_port", "old_pid", "mcp_port", "scope", "id"}
            if (not isinstance(attempt, dict)
                    or not required <= attempt.keys()
                    or attempt.keys() - required - {"candidate_pid", "recovering"}
                    or not _port(attempt["old_port"])
                    or not _port(attempt["new_port"], 1024)
                    or not _port(attempt["mcp_port"])
                    or not _positive_id(attempt["old_pid"])
                    or not _scope(attempt["scope"])
                    or not isinstance(attempt["id"], str)
                    or re.fullmatch(r"[0-9a-f]{32}", attempt["id"]) is None
                    or ("candidate_pid" in attempt and not _positive_id(attempt["candidate_pid"]))
                    or ("recovering" in attempt and attempt["recovering"] is not True)
                    or attempt["old_port"] != data.get("pending_from_port")
                    or attempt["new_port"] != data.get("pending_web_port")
                    or attempt["new_port"] == attempt["mcp_port"]):
                raise _invalid_state()
        if "error" in data:
            error = data["error"]
            if (not isinstance(error, dict) or set(error) != {"code", "attempted_port"}
                    or not isinstance(error["code"], str) or error["code"] not in RESULT_CODES
                    or not _port(error["attempted_port"], 1024)):
                raise _invalid_state()
        return data

    @contextmanager
    def _locked(self):
        try:
            self.lock_path.parent.mkdir(parents=True, exist_ok=True)
            with self.lock_path.open("a+b") as file:
                file.seek(0)
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(file.fileno(), msvcrt.LK_LOCK, 1)
                else:
                    import fcntl

                    fcntl.flock(file, fcntl.LOCK_EX)
                yield
        except OSError as exc:
            raise _invalid_state() from exc

    def _write(self, data):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(self.path, json.dumps(data, indent=2) + "\n")

    def stage(self, value, *, active_port, mcp_port, listen_host, effective_port):
        if value is not None and (type(value) is not int or (value != active_port and not _port(value, 1024))):
            raise WebPortError("invalid_port", "Enter a whole number from 1024 to 65535.", 400)
        with self._locked():
            data = self.read()
            if "attempt" in data:
                raise WebPortError("restart_in_progress", "Finish the local restart before changing the web port.")
            if effective_port() != active_port:
                raise WebPortError("launch_changed", "The launch configuration changed. Restart locally before editing the port.")
            if value not in (None, active_port):
                if value == mcp_port:
                    raise WebPortError("mcp_port_conflict", "The web port must differ from the MCP port.")
                _check_available(listen_host, value)
                data.update(pending_web_port=value, pending_from_port=active_port)
            else:
                data.pop("pending_web_port", None)
                data.pop("pending_from_port", None)
            data.pop("error", None)
            self._write(data)
            return data

    def begin(self, old_port, old_pid, mcp_port, scope):
        with self._locked():
            data = self.read()
            new_port = data.get("pending_web_port")
            if "attempt" in data or new_port is None:
                raise WebPortError("restart_state_changed", "The queued port change has already changed.")
            if (data["pending_from_port"] != old_port or not _positive_id(old_pid)
                    or not _port(mcp_port) or new_port == mcp_port or not _scope(scope)):
                raise WebPortError("launch_changed", "The queued port change no longer matches the running server.")
            attempt = dict(old_port=old_port, new_port=new_port, old_pid=old_pid, mcp_port=mcp_port,
                           scope=scope, id=uuid.uuid4().hex)
            data["attempt"] = attempt
            self._write(data)
            return attempt

    def claim_candidate(self, attempt_id, port, pid):
        with self._locked():
            data = self.read()
            attempt = data.get("attempt", {})
            if (attempt.get("id") != attempt_id or attempt.get("new_port") != port
                    or attempt.get("recovering") or "candidate_pid" in attempt or not _positive_id(pid)):
                raise WebPortError("restart_state_changed", "The controller is no longer accepting this port candidate.")
            attempt["candidate_pid"] = pid
            self._write(data)

    def recover(self, attempt_id):
        with self._locked():
            data = self.read()
            attempt = data.get("attempt", {})
            if attempt.get("id") != attempt_id:
                raise WebPortError("restart_state_changed", "The recorded port attempt no longer matches.")
            if not attempt.get("recovering"):
                attempt["recovering"] = True
                self._write(data)
            return attempt

    def finish(self, new_port, result):
        with self._locked():
            data = self.read()
            attempt = data.get("attempt")
            if attempt is None or attempt["new_port"] != new_port:
                raise WebPortError("restart_state_changed", "The recorded port attempt no longer matches.")
            if result == "ready":
                if attempt.get("recovering") or "candidate_pid" not in attempt:
                    raise WebPortError("restart_state_changed", "The port attempt is no longer eligible to commit.")
                data["active_port"] = new_port
                data.pop("error", None)
            elif result in RESULT_CODES:
                data["error"] = {"code": result, "attempted_port": new_port}
            else:
                raise ValueError("Unknown restart result.")
            for key in ("attempt", "pending_web_port", "pending_from_port"):
                del data[key]
            self._write(data)


def _check_available(host, port):
    # A race is still possible. The controller checks ownership and readiness on restart.
    target = "127.0.0.1" if host == "localhost" else host
    family = socket.AF_INET6 if ":" in target else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as probe:
        if os.name == "nt":
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            probe.bind((target, port))
        except OSError as exc:
            if exc.errno in (errno.EADDRINUSE, errno.EACCES) or getattr(exc, "winerror", None) in (10013, 10048):
                raise WebPortError("port_in_use", "That web port is already in use or reserved.") from exc
            raise


def runtime_path(data_dir: Path) -> Path:
    return logs_dir(data_dir) / "web-port-runtime.json"


def record_runtime(data_dir: Path, *, port: int, mcp_port: int, host: str) -> None:
    atomic_write_text(runtime_path(data_dir), json.dumps({
        "pid": os.getpid(), "port": port, "mcp_port": mcp_port, "host": host,
    }) + "\n")


def read_runtime(data_dir: Path) -> dict | None:
    try:
        data = json.loads(runtime_path(data_dir).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise _invalid_state() from exc
    if (not isinstance(data, dict) or set(data) != {"pid", "port", "mcp_port", "host"}
            or not _positive_id(data["pid"]) or not _port(data["port"]) or not _port(data["mcp_port"])
            or not isinstance(data["host"], str)):
        raise _invalid_state()
    return data


def _cli():
    parser = argparse.ArgumentParser(description="Internal local web-port restart state control.")
    operations = parser.add_subparsers(dest="action", required=True)
    begin = operations.add_parser("begin")
    for name in ("old_port", "old_pid", "mcp_port"):
        begin.add_argument(name, type=int)
    begin.add_argument("scope")
    recover = operations.add_parser("recover")
    recover.add_argument("attempt_id")
    finish = operations.add_parser("finish")
    finish.add_argument("new_port", type=int)
    finish.add_argument("result", choices=("ready", *sorted(RESULT_CODES)))
    args = parser.parse_args()
    store = WebPortStore(INSTALL_ROOT)
    try:
        if args.action == "begin":
            print(json.dumps(store.begin(args.old_port, args.old_pid, args.mcp_port, args.scope)))
        elif args.action == "recover":
            print(json.dumps(store.recover(args.attempt_id)))
        else:
            store.finish(args.new_port, args.result)
    except WebPortError as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    _cli()
