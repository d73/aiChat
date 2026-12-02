"""Identity, wrapper registration, presence, and agent controls."""

from types import ModuleType

from fastapi import APIRouter


def build_router(handlers: ModuleType) -> APIRouter:
    router = APIRouter()
    router.add_api_route("/api/launcher/registrations", handlers.get_launcher_registrations, methods=["GET"])
    router.add_api_route("/api/hat/{agent_name}", handlers.delete_hat, methods=["DELETE"])
    router.add_api_route("/api/trigger-agent", handlers.trigger_agent_silent, methods=["POST"])
    router.add_api_route("/api/roles", handlers.get_roles, methods=["GET"])
    router.add_api_route("/api/roles/{agent_name}", handlers.set_agent_role, methods=["POST"])
    router.add_api_route("/api/register", handlers.register_agent, methods=["POST"])
    router.add_api_route("/api/deregister/{name}", handlers.deregister_agent, methods=["POST"])
    router.add_api_route("/api/label/{name}", handlers.rename_agent_label, methods=["POST"])
    router.add_api_route("/api/heartbeat/{agent_name}", handlers.heartbeat, methods=["POST"])
    return router
