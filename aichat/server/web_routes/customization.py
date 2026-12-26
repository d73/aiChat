"""Mounted explicitly by the isolated test room only."""
from fastapi import APIRouter, Depends, Request

from aichat.server.http_errors import error_response, json_object, operator_required


def operator_for(request: Request):
    context = getattr(request.app.state, 'context', None)
    return context._browser_operator(request) if context else None


def build_router():
    router = APIRouter()

    @router.post("/api/jobs/customization")
    async def customize(request: Request, operator=Depends(operator_for)):
        state = request.app.state
        policy = getattr(state, "job_customization", None)
        if policy is None or not state.jobs_enabled:
            return error_response("Customization unavailable", 403)
        body = await json_object(request)
        if body is None:
            return error_response("Expected an object", 400)

        try:
            return policy.command(body, operator=operator)
        except PermissionError:
            return operator_required()
        except ValueError as exc:
            return error_response(str(exc), 400)
        except RuntimeError:
            return error_response("Refresh the preview", 409)

    return router
