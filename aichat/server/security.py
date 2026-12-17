"""Local web access policy for HTTP and browser WebSockets."""

from collections.abc import Callable
import hmac
from inspect import isawaitable
from ipaddress import IPv4Address, IPv6Address, ip_address
import logging
from pathlib import Path
import re
import socket
import time

from starlette.datastructures import Headers
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp

from aichat.common.attachment_storage import IMAGE_UPLOAD_EXTS
from aichat.server.quota_reports import QUOTA_REPORT_PATH


log = logging.getLogger(__name__)
_local_ips_cache: tuple[float, frozenset[str]] = (0.0, frozenset())
_HOST = re.compile(r"(\[[0-9a-f:.]+\]|[a-z0-9.-]+)(?::([0-9]{1,5}))?", re.ASCII | re.IGNORECASE)


def client_address(value: str | None) -> IPv4Address | IPv6Address | None:
    try:
        address = ip_address((value or "").split("%", 1)[0])
    except ValueError:
        return None
    if isinstance(address, IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


def _local_ips() -> frozenset[str]:
    global _local_ips_cache
    now = time.monotonic()
    if now - _local_ips_cache[0] < 30 and _local_ips_cache[1]:
        return _local_ips_cache[1]
    ips = {"127.0.0.1", "::1"}
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None):
            host = info[4][0]
            if not isinstance(host, str):
                continue
            address = client_address(host)
            if address is not None:
                ips.add(str(address))
    except OSError:
        pass
    try:  # Discover the outbound interface without sending any UDP payload.
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("192.0.2.1", 9))
            ips.add(probe.getsockname()[0])
    except OSError:
        pass
    _local_ips_cache = (now, frozenset(ips))
    return _local_ips_cache[1]


def is_loopback_client(client_ip: str) -> bool:
    address = client_address(client_ip)
    return address is not None and address.is_loopback


def is_local_client(client_ip: str) -> bool:
    if client_ip == "localhost":
        return True
    address = client_address(client_ip)
    return address is not None and (address.is_loopback or str(address) in _local_ips())


def host_allowed(host_header: str | None, port: int) -> bool:
    """Accept only this PC's local names or numeric addresses on the web port."""
    match = _HOST.fullmatch(host_header or "")
    if match is None:
        return False
    hostname, explicit_port = match.groups()
    if (int(explicit_port) if explicit_port is not None else 80) != port:
        return False
    if hostname.startswith("["):
        hostname = hostname[1:-1]
        if ":" not in hostname:
            return False
    return is_local_client(hostname.lower())


def request_host_allowed(headers: Headers, port: int) -> bool:
    hosts = headers.getlist("host")
    return len(hosts) == 1 and host_allowed(hosts[0], port)


def origin_allowed(origin: str, port: int) -> bool:
    """Accept a serialized HTTP origin on the configured local authority."""
    return origin[:7].lower() == "http://" and host_allowed(origin[7:], port)


def token_matches(supplied: str | None, expected: str) -> bool:
    return bool(expected) and supplied is not None and hmac.compare_digest(
        supplied.encode("utf-8"), expected.encode("utf-8"),
    )


class SecurityMiddleware(BaseHTTPMiddleware):
    def __init__(
        self, app: ASGIApp, *, port: int, session_token: str,
        resolve_agent: Callable[[str], object], ready_path: str, plugin_asset_prefix: str,
        archive_job_authorizer: Callable[[str], Callable[[], bool] | None] | None = None,
    ) -> None:
        super().__init__(app)
        self.port = port
        self.session_token = session_token
        self.resolve_agent = resolve_agent
        self.archive_job_authorizer = archive_job_authorizer
        self.ready_path = ready_path
        self.plugin_asset_prefix = plugin_asset_prefix

    async def dispatch(self, request: Request, call_next):
        # Readiness is loopback-only. Reject other peers before host validation
        # can trigger synchronous hostname resolution on a cold interface cache.
        if request.method == "GET" and request.scope["path"] == self.ready_path:
            if not request.client or not is_loopback_client(request.client.host):
                return JSONResponse({"error": "forbidden: loopback required"}, status_code=403)
        if not request_host_allowed(request.headers, self.port):
            return JSONResponse({"error": "forbidden: host not allowed"}, status_code=403)

        path = request.url.path
        # Public image previews and static assets do not require the browser token.
        public_image = path.startswith("/uploads/") and Path(path).suffix.lower() in IMAGE_UPLOAD_EXTS
        public_roles = request.method == "GET" and path == "/api/roles"
        if path == "/" or path.startswith("/static/") or public_roles or public_image:
            return await call_next(request)

        if not is_local_client(request.client.host if request.client else ""):
            return JSONResponse(
                {"error": "forbidden: this server only accepts requests from the PC it runs on"},
                status_code=403,
            )

        origin = request.headers.get("origin")
        if path.startswith(("/api/register", "/api/deregister/", "/api/heartbeat/")):
            if path == "/api/register" and origin and not origin_allowed(origin, self.port):
                return JSONResponse({"error": "forbidden: origin not allowed"}, status_code=403)
            return await call_next(request)

        if origin and not origin_allowed(origin, self.port):
            return JSONResponse({"error": "forbidden: origin not allowed"}, status_code=403)
        if request.method == "GET" and path == self.ready_path:
            return await call_next(request)
        if request.method == "POST" and path == QUOTA_REPORT_PATH:
            # The quota endpoint verifies its own loopback-only producer bearer.
            return await call_next(request)

        plugins = getattr(request.app.state, "plugins", None)
        if plugins is not None:
            if request.method in {"GET", "HEAD"} and path.startswith(self.plugin_asset_prefix):
                return await call_next(request)
            validator = plugins.service_validator(request, request.app.router.routes)
            if validator is not None:
                try:
                    authorized = validator(request)
                    if isawaitable(authorized):
                        authorized = await authorized
                except Exception:
                    log.warning("Plugin service credential validator failed")
                    authorized = False
                if authorized is not True:
                    return JSONResponse({"error": "plugin service credential required"}, status_code=403)
                return await call_next(request)

        auth_header = request.headers.get("authorization", "")
        agent_path = path in ("/api/messages", "/api/send") or path.startswith("/api/rules/")
        agent_path = agent_path or (request.method == "POST" and path == "/api/ai-usage/refresh")
        if agent_path and auth_header.lower().startswith("bearer ") and self.resolve_agent(auth_header[7:].strip()):
            return await call_next(request)

        supplied_token = request.headers.get("x-session-token") or request.query_params.get("token")
        if not token_matches(supplied_token, self.session_token):
            if (
                request.method == "POST"
                and path == "/api/import"
                and auth_header.lower().startswith("bearer ")
                and self.archive_job_authorizer is not None
            ):
                # Verify before FastAPI parses the upload. The archive service
                # rechecks this same credential and identity at write admission.
                authorize_jobs = self.archive_job_authorizer(auth_header[7:].strip())
                if authorize_jobs is not None:
                    request.state.archive_job_authorizer = authorize_jobs
                    return await call_next(request)
            return JSONResponse({"error": "forbidden: invalid or missing session token"}, status_code=403)
        return await call_next(request)
