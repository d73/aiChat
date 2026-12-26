"""Runtime, readiness, settings, and build routes."""

import os
import subprocess
import sys
from collections.abc import Callable, Sized
from dataclasses import dataclass
from pathlib import Path
import logging

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from aichat.common.web_ports import WebPortError
from aichat.server.port_settings import WebPortSettings
from aichat.server.agents import AgentTrigger
from aichat.server.readiness import WEB_READY_PATH, is_loopback_request
from aichat.server.registry import RuntimeRegistry
from aichat.server.router import Router
from aichat.server.http_errors import error_response, json_object

log = logging.getLogger(__name__)


@dataclass
class RuntimeHandlers:
    """Runtime endpoints that read current services and settings."""

    get_registry: Callable[[], RuntimeRegistry | None]
    get_agents: Callable[[], AgentTrigger]
    get_router: Callable[[], Router]
    get_room_settings: Callable[[], dict]
    get_ws_clients: Callable[[], Sized]
    get_build_version: Callable[[], str]
    get_web_ports: Callable[[], WebPortSettings | None] = lambda: None
    is_operator: Callable[[Request], bool] = lambda _: False
    publish_settings: Callable | None = None

    async def service_ready(self, request: Request):
        if not is_loopback_request(request):
            return error_response("forbidden: loopback required", 403)

        readiness = getattr(request.app.state, "mcp_readiness", None)
        pending = (
            "registration" if self.get_registry() is None or readiness is None
            else await readiness.pending_component()
        )
        wait_readiness = getattr(request.app.state, "job_waits_ready", None)
        if pending is None and wait_readiness is not None and not wait_readiness.is_set():
            pending = "job_waits"
        result = {"service": "aichat", "ready": pending is None}
        if profile := os.environ.get("DTU_CHAT_ID"):
            result.update(profile=profile, pid=os.getpid(), mcp_port=int(os.environ["AICHAT_MCP_HTTP_PORT"]))
        if pending is not None:
            result["pending"] = pending
        else:
            maintenance_failed = getattr(request.app.state, "maintenance_failed", None)
            if maintenance_failed is not None and maintenance_failed.is_set():
                result["degraded"] = ["data_maintenance"]
        return JSONResponse(
            result, status_code=200 if pending is None else 503, headers={"Cache-Control": "no-store"},
        )

    async def get_status(self):
        status = self.get_agents().get_status()
        router = self.get_router()
        channels = self.get_room_settings().get("channels", ["general"])
        status["paused"] = any(router.is_paused(ch) for ch in channels)
        return status

    async def get_browser_clients(self):
        """Number of open chat pages (WebSocket clients); lets launchers avoid opening a duplicate tab."""
        return {"count": len(self.get_ws_clients())}

    async def get_settings(self, request: Request):
        settings = dict(self.get_room_settings())
        settings["quota_handoff_editable"] = settings.get("jobs_enabled", True) and self.is_operator(request)
        ports = self.get_web_ports()
        if ports is not None:
            settings = {**settings, "web_port": ports.payload(operator=self.is_operator(request))}
        controls = getattr(request.app.state, "server_controls", None)
        if controls and is_loopback_request(request) and self.is_operator(request):
            settings["server_controls"] = controls.actions
        return settings

    async def control_server(self, request: Request):
        if not is_loopback_request(request) or not self.is_operator(request):
            return error_response("Local operator access required.", 403)
        try:
            body = await request.json()
        except ValueError:
            body = None
        if body not in ({"action": "restart"}, {"action": "shutdown"}):
            return error_response("Invalid server action.", 400)
        controls = getattr(request.app.state, "server_controls", None)
        if not controls or body["action"] not in controls.actions:
            return error_response("Server action unavailable or already in progress.", 409)
        try:
            await controls.request(body["action"])
        except OSError:
            log.exception("Could not prepare aiChat restart")
            return error_response("Could not prepare restart. aiChat is still running.", 503)
        return JSONResponse({"accepted": True}, status_code=202)

    async def edit_web_port(self, request: Request):
        def reject(status, code, message):
            return JSONResponse({"code": code, "error": message}, status_code=status)

        if not self.is_operator(request):
            return reject(403, "operator_required", "Only the local room operator can change the web port.")
        body = await json_object(request)
        if body is None or set(body) != {"port"}:
            return reject(400, "invalid_port", "Send one port number or null to undo.")
        ports = self.get_web_ports()
        if ports is None:
            return reject(409, "launch_locked", "This launch does not support editing the web port.")
        controls = getattr(request.app.state, "server_controls", None)
        if controls and not controls.actions:
            return reject(409, "server_busy", "Server control in progress.")
        try:
            result = ports.stage(body["port"])
        except WebPortError as error:
            return reject(error.status, error.code, str(error))
        except (OSError, ValueError):
            log.warning("Could not validate or save the local web port preference.")
            return reject(503, "state_unavailable", "The local web port settings could not be read or saved.")
        if self.publish_settings is not None:
            await self.publish_settings()
        return {"web_port": result}

    async def get_build(self):
        return {"build": self.get_build_version()}


async def get_platform():
    """Return the server's platform so the web UI can match path formats."""
    return JSONResponse({"platform": sys.platform})


def _file_manager_command(path: Path, *, is_file: bool) -> list[str]:
    if sys.platform == "win32":
        options = ["/select,"] if is_file else []
        return ["explorer", *options, str(path)]
    if sys.platform == "darwin":
        options = ["-R"] if is_file else []
        return ["open", *options, str(path)]
    return ["xdg-open", str(path.parent if is_file else path)]


async def open_path(body: dict):
    """Open a file or directory in the native file manager.

    Cross-platform: Explorer on Windows, Finder on macOS, xdg-open on Linux.

    Security note: This endpoint is intended for local-only use (127.0.0.1).
    Do not expose this server on a public network without additional access controls.
    """
    path = body.get("path", "")
    if not path:
        return error_response("no path", 400)

    p = Path(path).expanduser().resolve()
    try:
        is_file = p.is_file()
        if not is_file and not p.is_dir():
            return JSONResponse({"error": "Path not found", "path": str(p)}, status_code=404)
        subprocess.Popen(_file_manager_command(p, is_file=is_file))
    except Exception as e:
        return JSONResponse({"error": str(e), "path": str(p)}, status_code=500)

    return JSONResponse({"ok": True})


def build_router(handlers: RuntimeHandlers) -> APIRouter:
    router = APIRouter()
    router.add_api_route(WEB_READY_PATH, handlers.service_ready, methods=["GET"])
    router.add_api_route("/api/status", handlers.get_status, methods=["GET"])
    router.add_api_route("/api/browser-clients", handlers.get_browser_clients, methods=["GET"])
    router.add_api_route("/api/settings", handlers.get_settings, methods=["GET"])
    router.add_api_route("/api/settings/web-port", handlers.edit_web_port, methods=["PATCH"])
    router.add_api_route("/api/settings/server", handlers.control_server, methods=["POST"])
    router.add_api_route("/api/platform", get_platform, methods=["GET"])
    router.add_api_route("/api/open-path", open_path, methods=["POST"])
    router.add_api_route("/api/build", handlers.get_build, methods=["GET"])
    return router
