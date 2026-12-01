"""Session, rule, and schedule routes."""

from types import ModuleType

from fastapi import APIRouter


def build_router(handlers: ModuleType) -> APIRouter:
    router = APIRouter()
    router.add_api_route("/api/schedules", handlers.get_schedules, methods=["GET"])
    router.add_api_route("/api/schedules", handlers.create_schedule, methods=["POST"])
    router.add_api_route("/api/schedules/{schedule_id}", handlers.delete_schedule, methods=["DELETE"])
    router.add_api_route("/api/schedules/{schedule_id}/toggle", handlers.toggle_schedule, methods=["PATCH"])
    router.add_api_route("/api/messages/{msg_id}/resolve_rule_proposal", handlers.resolve_rule_proposal, methods=["POST"])
    router.add_api_route("/api/messages/{msg_id}/demote_rule_proposal", handlers.demote_rule_proposal, methods=["POST"])
    router.add_api_route("/api/rules", handlers.get_rules, methods=["GET"])
    router.add_api_route("/api/rules/active", handlers.get_active_rules, methods=["GET"])
    router.add_api_route("/api/rules/remind", handlers.remind_agents, methods=["POST"])
    router.add_api_route("/api/rules/agent_sync/{agent_name}", handlers.report_rule_sync, methods=["POST"])
    router.add_api_route("/api/rules/freshness", handlers.get_rules_freshness, methods=["GET"])
    router.add_api_route("/api/sessions/templates", handlers.get_session_templates, methods=["GET"])
    router.add_api_route("/api/sessions/active", handlers.get_active_session, methods=["GET"])
    router.add_api_route("/api/sessions/active-all", handlers.get_all_active_sessions, methods=["GET"])
    router.add_api_route("/api/sessions/start", handlers.start_session, methods=["POST"])
    router.add_api_route("/api/sessions/{session_id}/end", handlers.end_session, methods=["POST"])
    router.add_api_route("/api/sessions/request-draft", handlers.request_session_draft, methods=["POST"])
    router.add_api_route("/api/sessions/save-draft", handlers.save_draft, methods=["POST"])
    router.add_api_route("/api/sessions/templates/{template_id}", handlers.delete_session_template, methods=["DELETE"])
    return router
