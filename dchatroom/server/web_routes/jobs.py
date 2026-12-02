"""Jobs and Job proposal HTTP routes."""

from types import ModuleType

from fastapi import APIRouter


def build_router(handlers: ModuleType) -> APIRouter:
    router = APIRouter()
    router.add_api_route("/api/jobs", handlers.get_jobs, methods=["GET"])
    router.add_api_route("/api/messages/{msg_id}/demote", handlers.demote_proposal, methods=["POST"])
    router.add_api_route("/api/messages/{msg_id}/resolve_decision", handlers.resolve_decision, methods=["POST"])
    router.add_api_route("/api/jobs/proposal-requests", handlers.request_job_proposal, methods=["POST"])
    router.add_api_route("/api/jobs", handlers.create_job, methods=["POST"])
    router.add_api_route("/api/jobs/{job_id}", handlers.get_job, methods=["GET"])
    router.add_api_route("/api/jobs/{job_id}", handlers.update_job, methods=["PATCH"])
    router.add_api_route("/api/jobs/{job_id}/watchdog/actions", handlers.apply_job_watchdog_action, methods=["POST"])
    router.add_api_route("/api/jobs/{job_id}/reopen-requests", handlers.create_job_reopen_request, methods=["POST"])
    router.add_api_route(
        "/api/jobs/{job_id}/reopen-requests/{request_id}/decision",
        handlers.decide_job_reopen_request,
        methods=["POST"],
    )
    router.add_api_route("/api/jobs/reorder", handlers.reorder_jobs, methods=["POST"])
    router.add_api_route("/api/jobs/{job_id}/messages", handlers.get_job_messages, methods=["GET"])
    router.add_api_route("/api/jobs/{job_id}/messages", handlers.post_job_message, methods=["POST"])
    router.add_api_route("/api/jobs/{job_id}/messages/{msg_id}", handlers.delete_job_message, methods=["DELETE"])
    router.add_api_route(
        "/api/jobs/{job_id}/messages/{msg_index}/resolve",
        handlers.resolve_job_message,
        methods=["POST"],
    )
    router.add_api_route("/api/jobs/{job_id}", handlers.delete_job, methods=["DELETE"])
    return router
