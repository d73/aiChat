"""Per-instance MCP identity proxy.

Sits between an agent CLI and the real aiChat MCP server.
Intercepts tool calls and stamps the `sender`/`name` argument
from the agent's registered identity while forwarding the
server-issued bearer token, so agents never need to know
their own name or auth material.

Forwards Streamable HTTP requests (POST, GET, and DELETE) at /mcp.

Usage (from wrapper.py):
    proxy = McpIdentityProxy(
        upstream_base="http://127.0.0.1:8200",
        upstream_path="/mcp",
        agent_name="claude-prime",
        instance_token="abc123...",
    )
    proxy.start()          # non-blocking — runs in a daemon thread
    proxy_url = proxy.url  # e.g. "http://127.0.0.1:54321"
    ...
    proxy.stop()
"""

import json
import threading
import logging
import sys
from http.server import HTTPServer, BaseHTTPRequestHandler
from socketserver import ThreadingMixIn
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

log = logging.getLogger(__name__)

# MCP tools and which parameter carries the agent identity
_SENDER_PARAMS = {
    "chat_send": "sender",
    "chat_read": "sender",
    "chat_resync": "sender",
    "chat_join": "name",
    "chat_who": None,          # no sender param
    "chat_decision": "sender",
    "chat_channels": None,
    "chat_set_hat": "sender",
    "chat_claim": "sender",
}


class _ThreadingHTTPServer(ThreadingMixIn, HTTPServer):
    """HTTPServer that handles each request in a new thread.
    An event-stream GET can stay open while POSTs arrive concurrently."""
    daemon_threads = True

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if _is_benign_client_disconnect(exc):
            return
        super().handle_error(request, client_address)


def _is_benign_client_disconnect(exc: BaseException | None) -> bool:
    """Return True for normal client disconnects that should not spam stderr."""
    if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError)):
        return True
    if isinstance(exc, OSError):
        return getattr(exc, "winerror", None) in {64, 995, 10053, 10054}
    return False


class McpIdentityProxy:
    """Local HTTP proxy that stamps agent identity on MCP tool calls.

    Args:
        upstream_base: Base URL without path, e.g. "http://127.0.0.1:8200"
        upstream_path: MCP endpoint path, usually "/mcp"
        agent_name: Current canonical name for this instance
        instance_token: Server-issued token (forwarded as Authorization: Bearer)
    """

    def __init__(self, upstream_base: str, upstream_path: str,
                 agent_name: str, instance_token: str, port: int = 0):
        self._upstream_base = upstream_base.rstrip("/")
        self._upstream_path = upstream_path
        self._agent_name = agent_name
        self._token = instance_token
        self._port = port  # 0 = OS-assigned (legacy), >0 = fixed
        self._lock = threading.Lock()
        self._server: _ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        if self._server:
            return self._server.server_address[1]
        return 0

    @property
    def url(self) -> str:
        """Base URL of the proxy, without the MCP endpoint path."""
        return f"http://127.0.0.1:{self.port}"

    @property
    def agent_name(self) -> str:
        with self._lock:
            return self._agent_name

    @agent_name.setter
    def agent_name(self, name: str):
        with self._lock:
            self._agent_name = name

    @property
    def token(self) -> str:
        with self._lock:
            return self._token

    @token.setter
    def token(self, value: str):
        with self._lock:
            self._token = value

    def start(self):
        proxy = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass  # silence request logs

            def _upstream_url(self) -> str:
                return f"{proxy._upstream_base}{self.path}"

            def _send_response_headers(self, headers):
                for key in (
                    "Content-Type",
                    "Mcp-Session-Id",
                    "Cache-Control",
                    "X-Accel-Buffering",
                    "Connection",
                ):
                    val = headers.get(key)
                    if val:
                        self.send_header(key, val)

            def _upstream_request(self, method, forwarded_headers, data=None):
                """Build an authenticated upstream request carrying the selected client headers."""
                request = Request(self._upstream_url(), data=data, method=method)
                for header, value in forwarded_headers:
                    request.add_header(header, value)
                request.add_header("Authorization", f"Bearer {proxy.token}")
                request.add_header("X-Agent-Token", proxy.token)
                return request

            def _client_headers(self, *excluded):
                return [(header, value) for header, value in self.headers.items()
                        if header.lower() not in ("host", *excluded)]

            def _send_buffered(self, status, headers, body):
                self.send_response(status)
                self._send_response_headers(headers)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if body:
                    self.wfile.write(body)

            def _forward_buffered(self, request, timeout):
                try:
                    with urlopen(request, timeout=timeout) as response:
                        status, headers, body = response.status, response.headers, response.read()
                except HTTPError as error:
                    status, headers, body = error.code, error.headers, error.read()
                except (URLError, OSError) as error:
                    self.send_error(502, f"Upstream error: {error}")
                    return
                self._send_buffered(status, headers, body)

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                raw = self.rfile.read(length) if length else b""
                body = self._maybe_inject_sender(raw)
                request = self._upstream_request("POST", self._client_headers("content-length"), body)
                self._forward_buffered(request, timeout=30)

            def do_GET(self):
                """Forward the Streamable HTTP event stream without modifying events."""
                try:
                    response = urlopen(self._upstream_request("GET", self._client_headers()), timeout=300)
                except HTTPError as error:
                    self._send_buffered(error.code, error.headers, error.read())
                    return
                except BrokenPipeError:
                    return
                except (URLError, OSError) as error:
                    self.send_error(502, f"Upstream error: {error}")
                    return

                self.send_response(response.status)
                self._send_response_headers(response.headers)
                self.end_headers()

                try:
                    with response:
                        for line in response:
                            self.wfile.write(line)
                            self.wfile.flush()
                except BrokenPipeError:
                    pass

            def do_DELETE(self):
                session_headers = [(header, self.headers[header]) for header in ("Mcp-Session-Id", "Mcp-Protocol-Version")
                                   if self.headers.get(header)]
                self._forward_buffered(self._upstream_request("DELETE", session_headers), timeout=10)

            def _maybe_inject_sender(self, raw: bytes) -> bytes:
                """Parse JSON-RPC, inject sender for tools/call if missing."""
                if not raw:
                    return raw
                try:
                    data = json.loads(raw)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    return raw

                # Handle both single requests and batches
                messages = data if isinstance(data, list) else [data]
                modified = False

                for msg in messages:
                    if not isinstance(msg, dict):
                        continue
                    if msg.get("method") != "tools/call":
                        continue

                    params = msg.get("params", {})
                    tool_name = params.get("name", "")
                    args = params.get("arguments", {})

                    sender_key = _SENDER_PARAMS.get(tool_name)
                    if sender_key is None:
                        continue

                    current = args.get(sender_key, "")
                    if current != proxy.agent_name:
                        args[sender_key] = proxy.agent_name
                        params["arguments"] = args
                        modified = True

                if modified:
                    return json.dumps(data).encode("utf-8")
                return raw

        try:
            self._server = _ThreadingHTTPServer(("127.0.0.1", self._port), Handler)
        except OSError:
            if self._port > 0:
                # Fixed port in use — another wrapper instance owns the proxy
                log.info(f"Proxy port {self._port} in use, skipping (another instance owns it)")
                print(f"  MCP proxy: port {self._port} in use (shared with another instance)")
                self._server = None
                return False
            raise
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        log.info(f"MCP proxy for {self._agent_name} on port {self.port}")
        print(f"  MCP proxy: port {self.port}")
        return True

    def stop(self):
        if self._server:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
