"""The verified Windows launcher's loopback-only startup surface."""

import json
import os
import secrets
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PAGE = "/startup"
STATUS = "/startup/status"
CLIENT = "/startup/client"
TAB_HEADER = "X-DChatroom-Startup-Tab"
RESERVE_HEADER = "X-DChatroom-Startup-Reserve"
ROOM_RECONNECT_GRACE = 3.0
PAGE_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
        "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'"
    ),
}
ROOM_CLIENT_SCRIPT = """
<script>
(() => {
  const tab = sessionStorage.getItem('dchatroom-launcher-tab');
  if (!tab) return;
  const address = new URL('/startup/client', location.href);
  address.protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
  let socket;
  function connect() {
    socket = new WebSocket(address);
    socket.addEventListener('open', () => socket.send(tab));
    socket.addEventListener('close', event => {
      if (event.code === 1008) sessionStorage.removeItem('dchatroom-launcher-tab');
      else if (event.code !== 1000) setTimeout(connect, 1000);
    });
  }
  addEventListener('pagehide', () => socket?.close(1000));
  addEventListener('pageshow', event => { if (event.persisted) connect(); });
  connect();
})();
</script>
"""


class StartupPage:
    def __init__(self, port, template):
        self.port = port
        self.origin = f"http://127.0.0.1:{port}"
        self.host = f"127.0.0.1:{port}"
        self.generation = secrets.token_hex(24)
        self.template = template
        self.failure = None
        self.ready = lambda: False
        self._http = self._thread = None
        self._awaiting_client = 0.0
        self._reserved_until = 0.0
        self._reconnect_until = 0.0
        self._tab_key = None
        self._clients = 0
        self._lock = threading.Lock()
        self._failure_seen = threading.Event()

    def _valid(self, client, host, origin):
        return client == "127.0.0.1" and host == self.host and origin in (None, self.origin)

    def _response(self, path, tab, reserve=False):
        if path == PAGE:
            html = self.template.read_text("utf-8").replace("__STARTUP_GENERATION__", self.generation)
            return 200, "text/html; charset=utf-8", html.encode("utf-8")
        if path == STATUS:
            now = time.monotonic()
            reservation = None
            with self._lock:
                accepted_tab = self._accepts_tab(tab, now)
                if accepted_tab and self._clients == 0:
                    # Keep the reservation across the same tab's navigation to the room.
                    self._awaiting_client = now + 8
                reconnecting = not self._clients and now < self._reconnect_until
                active = bool(self._clients or now < self._awaiting_client or reconnecting)
                if reserve and not active and now >= self._reserved_until:
                    reservation = self._tab_key = secrets.token_hex(24)
                    self._reserved_until = now + 5
            status = {
                "service": "dchatroom", "pid": os.getpid(), "generation": self.generation,
                "tab": active, "reconnecting": reconnecting,
                "state": "failed" if self.failure else "ready" if self.ready() else "starting",
            }
            if reservation is not None:
                status["reservation"] = reservation
            if self.failure is not None:
                status["reason"] = self.failure
                if accepted_tab:
                    self._failure_seen.set()
            return 200, "application/json", json.dumps(status).encode("utf-8")
        return 404, "text/plain", b"Not found"

    def _accepts_tab(self, key, now):
        return bool(
            key and key.isascii() and self._tab_key and secrets.compare_digest(key, self._tab_key) and
            (self._clients or now < max(self._awaiting_client, self._reserved_until, self._reconnect_until))
        )

    @staticmethod
    def _is_reservation(headers):
        return headers.get(RESERVE_HEADER) == "1" and not headers.get("Origin") and not headers.get("Sec-Fetch-Site")

    def bind(self):
        startup = self

        class Handler(BaseHTTPRequestHandler):
            timeout = 2

            def do_GET(self):
                if not startup._valid(self.client_address[0], self.headers.get("Host"), self.headers.get("Origin")):
                    self._send(403, "text/plain", b"Forbidden")
                    return
                self._send(*startup._response(
                    self.path, self.headers.get(TAB_HEADER), startup._is_reservation(self.headers),
                ))

            def _send(self, status, content_type, body):
                self.send_response(status)
                for name, value in PAGE_HEADERS.items():
                    self.send_header(name, value)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", self.port), Handler, bind_and_activate=False)
        try:
            server.allow_reuse_address = False
            exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
            if exclusive is not None:
                server.socket.setsockopt(socket.SOL_SOCKET, exclusive, 1)
            server.server_bind()
            server.server_activate()
        except OSError:
            server.server_close()
            raise
        self._http = server
        self._thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.025}, daemon=True)
        self._thread.start()

    def detach(self):
        """Stop the startup accept loop and hand its still-bound socket to the room."""
        if self._http is None or self._thread is None:
            raise RuntimeError("Startup listener is not bound")
        self._http.shutdown()
        self._thread.join()
        self._thread = None
        return self._http.socket

    def fail(self):
        self.failure = "startup"
        if self._thread is not None:
            self._failure_seen.wait(5)

    def close(self):
        if self._thread is not None:
            self.detach()
        if self._http is not None:
            self._http.server_close()

    def wrap(self, app, *, hold):
        import asyncio
        from starlette.requests import Request
        from starlette.responses import Response
        from starlette.websockets import WebSocket

        async def startup_app(scope, receive, send):
            kind, path = scope["type"], scope.get("path")
            if kind == "websocket" and (path == CLIENT or hold and not self.ready()):
                websocket = WebSocket(scope, receive, send)
                if (path != CLIENT or not self.ready() or not websocket.client
                        or websocket.headers.get("origin") != self.origin
                        or not self._valid(
                            websocket.client.host, websocket.headers.get("host"), websocket.headers.get("origin"),
                        )):
                    await websocket.close(code=1008)
                    return
                await websocket.accept()
                try:
                    async with asyncio.timeout(2):
                        hello = await websocket.receive()
                except TimeoutError:
                    await websocket.close(code=1008)
                    return
                if hello["type"] != "websocket.receive":
                    return
                with self._lock:
                    accepted = self._accepts_tab(hello.get("text"), time.monotonic())
                    if accepted:
                        self._clients += 1
                        self._awaiting_client = self._reserved_until = self._reconnect_until = 0.0
                if not accepted:
                    await websocket.close(code=1008)
                    return
                try:
                    while (await websocket.receive())["type"] != "websocket.disconnect":
                        pass
                finally:
                    with self._lock:
                        self._clients -= 1
                        if self._clients == 0:
                            # pagehide also fires on reload. Let the same tab reclaim
                            # its lease briefly before treating the tab as closed.
                            self._reconnect_until = time.monotonic() + ROOM_RECONNECT_GRACE
                return
            if kind == "http" and (path in (PAGE, STATUS) or hold and not self.ready()):
                request = Request(scope, receive)
                if not request.client or not self._valid(
                    request.client.host, request.headers.get("host"), request.headers.get("origin"),
                ):
                    response = Response("Forbidden", 403)
                elif request.method != "GET" or request.url.query:
                    response = Response("Not found", 404)
                else:
                    status, content_type, body = self._response(
                        path, request.headers.get(TAB_HEADER), self._is_reservation(request.headers),
                    )
                    response = Response(body, status, PAGE_HEADERS | {"Content-Type": content_type})
                await response(scope, receive, send)
                return
            await app(scope, receive, send)

        return startup_app
