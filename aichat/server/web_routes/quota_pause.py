"""Loopback reports for managed sessions and isolated file-based producers."""

import json
import logging
import re

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.requests import ClientDisconnect

from aichat.server.quota_reports import QUOTA_REPORT_PATH
from aichat.server.readiness import is_loopback_request


_TOKEN = re.compile(r"Bearer ([0-9a-f]{64})", re.IGNORECASE | re.ASCII)
_MAX_REPORT_BYTES = 4096
log = logging.getLogger(__name__)


async def _read_report(request):
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        return None
    data = bytearray()
    try:
        async for chunk in request.stream():
            if len(data) + len(chunk) > _MAX_REPORT_BYTES:
                return None
            data.extend(chunk)
        return json.loads(data)
    except (ValueError, ClientDisconnect, RecursionError):
        return None


def build_router(get_producers, on_change, is_operator):
    router = APIRouter()

    @router.post("/api/quota-pause/v1/producers")
    async def provision_producer(request: Request):
        if not is_loopback_request(request) or not is_operator(request):
            return JSONResponse({"result": "denied"}, status_code=403)
        return JSONResponse(
            {"result": "isolation_not_established", "error": "Quota producer isolation not established."},
            status_code=409,
        )

    @router.post(QUOTA_REPORT_PATH, include_in_schema=False)
    async def receive_report(request: Request):
        headers = request.headers.getlist("authorization")
        bearer = _TOKEN.fullmatch(headers[0]) if len(headers) == 1 else None
        if not is_loopback_request(request) or not bearer or any(
            key in request.headers for key in ("origin", "forwarded", "x-forwarded-for")
        ):
            return JSONResponse({"result": "denied"}, status_code=403)
        producers = get_producers()
        token = bearer.group(1)
        if producers is None or not producers.recognizes(token):
            return JSONResponse({"result": "denied"}, status_code=403)
        try:
            result, sequence = producers.apply(token, await _read_report(request))
        except OSError:
            log.warning("Could not persist quota report")
            return JSONResponse({"result": "unavailable"}, status_code=503)
        if result == "accepted":
            await on_change()
        if result in ("accepted", "duplicate"):
            return {"result": result, "seq": sequence}
        return JSONResponse({"result": result}, status_code={"denied": 403, "invalid": 400, "stale": 409}[result])

    return router
