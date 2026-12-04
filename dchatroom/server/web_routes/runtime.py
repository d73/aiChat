"""Runtime, readiness, settings, and build routes."""

import subprocess
import sys
from collections.abc import Callable, Sized
from dataclasses import dataclass
from pathlib import Path
import logging

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from dchatroom.common.web_ports import WebPortError
from dchatroom.server.port_settings import WebPortSettings
from dchatroom.server.agents import AgentTrigger
from dchatroom.server.readiness import WEB_READY_PATH, is_loopback_request
from dchatroom.server.registry import RuntimeRegistry
from dchatroom.server.router import Router

log = logging.getLogger(__name__)
_MAX_REPLY_CHECK_MINUTES = (2**53 - 1) // 60


def valid_reply_check_minutes(value: object) -> bool:
    return type(value) is int and 0 < value <= _MAX_REPLY_CHECK_MINUTES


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
    get_reply_check: Callable[[bool], dict] | None = None
    save_reply_check_minutes: Callable[[int], None] | None = None

    async def service_ready(self, request: Request):
        if not is_loopback_request(request):
            return JSONResponse({"error": "forbidden: loopback required"}, status_code=403)

        readiness = getattr(request.app.state, "mcp_readiness", None)
        pending = (
            "registration" if self.get_registry() is None or readiness is None
            else await readiness.pending_component()
        )
        wait_readiness = getattr(request.app.state, "job_waits_ready", None)
        if pending is None and wait_readiness is not None and not wait_readiness.is_set():
            pending = "job_waits"
        result = {"service": "dchatroom", "ready": pending is None}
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
        settings = self.get_room_settings()
        ports = self.get_web_ports()
        if ports is not None:
            settings = {**settings, "web_port": ports.payload(operator=self.is_operator(request))}
        if self.get_reply_check is not None:
            settings = {**settings, "decision_email_reply_check": self.get_reply_check(self.is_operator(request))}
        return settings

    async def edit_reply_check(self, request: Request):
        def reject(status, code, message):
            return JSONResponse({"code": code, "error": message}, status_code=status)

        if not self.is_operator(request):
            return reject(403, "operator_required", "Only the local room operator can change the reply-check interval.")
        try:
            body = await request.json()
        except ValueError:
            body = None
        if not isinstance(body, dict) or set(body) != {"minutes"} or not valid_reply_check_minutes(body["minutes"]):
            return reject(400, "invalid_minutes", "Enter a positive whole number of minutes within the supported range.")
        try:
            self.save_reply_check_minutes(body["minutes"])
        except OSError:
            log.warning("Could not save the decision email reply-check interval.")
            return reject(503, "state_unavailable", "The decision email reply-check interval could not be saved.")
        return {"decision_email_reply_check": self.get_reply_check(True)}

    async def edit_web_port(self, request: Request):
        def reject(status, code, message):
            return JSONResponse({"code": code, "error": message}, status_code=status)

        if not self.is_operator(request):
            return reject(403, "operator_required", "Only the local room operator can change the web port.")
        try:
            body = await request.json()
        except ValueError:
            body = None
        if not isinstance(body, dict) or set(body) != {"port"}:
            return reject(400, "invalid_port", "Send one port number or null to undo.")
        ports = self.get_web_ports()
        if ports is None:
            return reject(409, "launch_locked", "This launch does not support editing the web port.")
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
        return JSONResponse({"error": "no path"}, status_code=400)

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
    if handlers.get_reply_check is not None and handlers.save_reply_check_minutes is not None:
        router.add_api_route("/api/settings/decision-email-reply-check", handlers.edit_reply_check, methods=["POST"])
    router.add_api_route("/api/platform", get_platform, methods=["GET"])
    router.add_api_route("/api/open-path", open_path, methods=["POST"])
    router.add_api_route("/api/build", handlers.get_build, methods=["GET"])
    return router
