"""Runtime, readiness, settings, and build routes."""

from types import ModuleType

from fastapi import APIRouter

from dchatroom.server.readiness import WEB_READY_PATH


def build_router(handlers: ModuleType) -> APIRouter:
    router = APIRouter()
    router.add_api_route(WEB_READY_PATH, handlers.service_ready, methods=["GET"])
    router.add_api_route("/api/status", handlers.get_status, methods=["GET"])
    router.add_api_route("/api/browser-clients", handlers.get_browser_clients, methods=["GET"])
    router.add_api_route("/api/settings", handlers.get_settings, methods=["GET"])
    router.add_api_route("/api/platform", handlers.get_platform, methods=["GET"])
    router.add_api_route("/api/open-path", handlers.open_path, methods=["POST"])
    router.add_api_route("/api/build", handlers.get_build, methods=["GET"])
    router.add_api_route("/api/version_check", handlers.version_check, methods=["GET"])
    return router
