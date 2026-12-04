"""Session, rule, and schedule routes."""

from collections.abc import Awaitable, Callable
from types import ModuleType

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from dchatroom.server.web_routes import rules


def build_router(
    handlers: ModuleType,
    *,
    missing_message: Callable[[int], JSONResponse],
    broadcast: Callable[[str], Awaitable[None]],
    refresh_interval: Callable[[], int],
) -> APIRouter:
    router = APIRouter()
    router.add_api_route("/api/schedules", handlers.get_schedules, methods=["GET"])
    router.add_api_route("/api/schedules", handlers.create_schedule, methods=["POST"])
    router.add_api_route("/api/schedules/{schedule_id}", handlers.delete_schedule, methods=["DELETE"])
    router.add_api_route("/api/schedules/{schedule_id}/toggle", handlers.toggle_schedule, methods=["PATCH"])
    rules.add_routes(
        router, missing_message=missing_message, broadcast=broadcast, refresh_interval=refresh_interval,
    )
    router.add_api_route("/api/sessions/templates", handlers.get_session_templates, methods=["GET"])
    router.add_api_route("/api/sessions/active", handlers.get_active_session, methods=["GET"])
    router.add_api_route("/api/sessions/active-all", handlers.get_all_active_sessions, methods=["GET"])
    router.add_api_route("/api/sessions/start", handlers.start_session, methods=["POST"])
    router.add_api_route("/api/sessions/{session_id}/end", handlers.end_session, methods=["POST"])
    router.add_api_route("/api/sessions/request-draft", handlers.request_session_draft, methods=["POST"])
    router.add_api_route("/api/sessions/save-draft", handlers.save_draft, methods=["POST"])
    router.add_api_route("/api/sessions/templates/{template_id}", handlers.delete_session_template, methods=["DELETE"])
    return router
