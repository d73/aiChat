"""Authorized checks and operator-only readings for the header rings."""

import json

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.requests import ClientDisconnect

_BASE = "/api/ai-usage"
_HEADERS = {"Cache-Control": "no-store"}


async def _empty_options(request):
    if request.query_params:
        return False
    payload = bytearray()
    try:
        async for chunk in request.stream():
            if len(payload) + len(chunk) > 256:
                return False
            payload.extend(chunk)
        return not payload or json.loads(payload) == {}
    except (ValueError, ClientDisconnect, RecursionError):
        return False


def build_router(coordinator, is_operator, resolve_agent):
    router = APIRouter()

    @router.get(_BASE)
    async def get_usage(request: Request):
        if not is_operator(request):
            return JSONResponse({"error": "Operator authorization required"}, status_code=403, headers=_HEADERS)
        return JSONResponse(await coordinator.snapshot(), headers=_HEADERS)

    @router.post(_BASE + "/refresh")
    async def check_usage(request: Request):
        operator = is_operator(request)
        if not operator and not resolve_agent(request):
            return JSONResponse({"error": "Authorization required"}, status_code=403, headers=_HEADERS)
        if not await _empty_options(request):
            return JSONResponse({"error": "Usage checks accept no options"}, status_code=400, headers=_HEADERS)
        manual = bool(operator) and request.headers.get("x-usage-refresh") == "manual"
        return JSONResponse({"status": await coordinator.check(manual=manual)}, headers=_HEADERS)

    return router
