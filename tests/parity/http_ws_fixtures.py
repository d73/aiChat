"""Run the real web application in a hidden child with isolated stores."""

import asyncio
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import httpx
from websockets.sync.client import ClientConnection, connect

ROOT = Path(__file__).resolve().parents[2]
SESSION_TOKEN = "test-session-token"


@contextmanager
def web_server(folder: Path) -> Iterator[httpx.Client]:
    port_path = folder / "web-port"
    port_path.unlink(missing_ok=True)
    log_path = folder / "web.log"
    with (
        log_path.open("wb") as log,
        subprocess.Popen(
            [sys.executable, "-B", str(Path(__file__).resolve()), str(folder)],
            cwd=folder,
            stdin=subprocess.PIPE,
            stdout=log,
            stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ) as child,
    ):
        try:
            port = _await_port(child, port_path)
            with httpx.Client(
                base_url=f"http://127.0.0.1:{port}",
                headers={"X-Session-Token": SESSION_TOKEN},
                timeout=5,
                trust_env=False,
            ) as http:
                _await_http(child, http, log_path)
                yield http
        finally:
            child.stdin.close()
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=5)
                raise AssertionError("Parity web server did not stop cleanly") from None
            if child.returncode:
                raise AssertionError(log_path.read_text(encoding="utf-8", errors="replace"))


def _await_port(child: subprocess.Popen, port_path: Path) -> int:
    deadline = time.monotonic() + 15
    while child.poll() is None and time.monotonic() < deadline:
        if port_path.exists():
            return int(port_path.read_text(encoding="ascii"))
        time.sleep(0.025)
    raise AssertionError("Parity web server did not publish a port")


def _await_http(child: subprocess.Popen, http: httpx.Client, log_path: Path) -> None:
    deadline = time.monotonic() + 10
    while child.poll() is None and time.monotonic() < deadline:
        try:
            if http.get("/api/status", timeout=0.25).status_code == 200:
                return
        except (httpx.ConnectError, httpx.TimeoutException):
            pass
        time.sleep(0.025)
    raise AssertionError(
        f"Parity server did not become ready\n{log_path.read_text(encoding='utf-8', errors='replace')}"
    )


@contextmanager
def web_socket(http: httpx.Client) -> Iterator[ClientConnection]:
    port = http.base_url.port
    with (
        socket.create_connection(("127.0.0.1", port), timeout=5) as tcp,
        connect(f"ws://127.0.0.1:{port}/ws?token={SESSION_TOKEN}", sock=tcp, open_timeout=5, close_timeout=5) as ws,
    ):
        yield ws


def _serve(folder: Path) -> None:
    import uvicorn

    sys.path.insert(0, str(ROOT))
    import dchatroom.server.app as room
    from dchatroom.server import mcp_bridge

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        _configure_room(room, mcp_bridge, folder, port)
        server = uvicorn.Server(uvicorn.Config(room.app, access_log=False, log_level="warning"))

        async def serve() -> None:
            room.set_event_loop(asyncio.get_running_loop())
            await server.serve(sockets=[listener])

        def stop_on_eof() -> None:
            sys.stdin.read()
            server.should_exit = True

        threading.Thread(target=stop_on_eof, daemon=True).start()
        ready = folder / "web-port.tmp"
        ready.write_text(str(port), encoding="ascii")
        ready.replace(folder / "web-port")
        asyncio.run(serve())


def _configure_room(room, mcp_bridge, folder: Path, port: int) -> None:
    data = folder / "data"
    config = {
        "server": {"port": port, "data_dir": str(data), "auto_shutdown": False},
        "images": {"upload_dir": str(folder / "uploads")},
        "agents": {"codex": {"label": "Codex", "color": "#10a37f"}},
    }
    # Startup rotation also checks a legacy log beside app.py. Keep that lookup isolated.
    room.TEAM_OUTPUT = str(folder / "legacy-team.log")
    room.configure(config, session_token=SESSION_TOKEN)
    mcp_bridge.initialize_registration_storage(data, room.registry, room.agents)


if __name__ == "__main__":
    _serve(Path(sys.argv[1]))
