"""Jobs and Job proposal HTTP routes."""

from collections.abc import Callable
from types import ModuleType

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse


def build_router(handlers: ModuleType, *, missing_job: Callable[[int, str], JSONResponse]) -> APIRouter:
    router = APIRouter()

    async def get_jobs(request: Request, channel: str = "", status: str = ""):
        """List jobs, optionally filtered."""
        return request.app.state.job_service.list_jobs(channel, status)

    async def get_job(job_id: int, request: Request):
        job = request.app.state.job_service.get_job(job_id)
        if job is None:
            return missing_job(job_id, "Job not found")
        return job

    async def get_job_messages(job_id: int, request: Request):
        """Get all messages in a job."""
        messages = request.app.state.job_service.get_messages(job_id)
        if messages is None:
            return missing_job(job_id, "not found")
        return messages

    router.add_api_route("/api/jobs", get_jobs, methods=["GET"])
    router.add_api_route("/api/messages/{msg_id}/demote", handlers.demote_proposal, methods=["POST"])
    router.add_api_route("/api/messages/{msg_id}/resolve_decision", handlers.resolve_decision, methods=["POST"])
    router.add_api_route("/api/jobs/proposal-requests", handlers.request_job_proposal, methods=["POST"])
    router.add_api_route("/api/jobs", handlers.create_job, methods=["POST"])
    router.add_api_route("/api/jobs/{job_id}", get_job, methods=["GET"])
    router.add_api_route("/api/jobs/{job_id}", handlers.update_job, methods=["PATCH"])
    router.add_api_route("/api/jobs/{job_id}/watchdog/actions", handlers.apply_job_watchdog_action, methods=["POST"])
    router.add_api_route("/api/jobs/{job_id}/reopen-requests", handlers.create_job_reopen_request, methods=["POST"])
    router.add_api_route(
        "/api/jobs/{job_id}/reopen-requests/{request_id}/decision",
        handlers.decide_job_reopen_request,
        methods=["POST"],
    )
    router.add_api_route("/api/jobs/reorder", handlers.reorder_jobs, methods=["POST"])
    router.add_api_route("/api/jobs/{job_id}/messages", get_job_messages, methods=["GET"])
    router.add_api_route("/api/jobs/{job_id}/messages", handlers.post_job_message, methods=["POST"])
    router.add_api_route("/api/jobs/{job_id}/messages/{msg_id}", handlers.delete_job_message, methods=["DELETE"])
    router.add_api_route(
        "/api/jobs/{job_id}/messages/{msg_index}/resolve",
        handlers.resolve_job_message,
        methods=["POST"],
    )
    router.add_api_route("/api/jobs/{job_id}", handlers.delete_job, methods=["DELETE"])
    return router
