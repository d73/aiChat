"""Serve the fixed Inspector shell and dispatch local operator requests."""
import sys
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse
from starlette.concurrency import run_in_threadpool

from aichat.paths import INSTALL_ROOT

ROOT = INSTALL_ROOT.parent
ASSETS = {
    "/inspector/": "index.html",
    "/inspector/inspector.css": "inspector.css",
    "/inspector/inspector.js": "inspector.js",
}


def dispatch(*args, **kwargs):
    # Standalone aiChat launches with only aiChat on the module path.
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from object_kernel.live import dispatch as invoke
    return invoke(*args, **kwargs)


def build_router(server):
    router = APIRouter()

    async def asset(request: Request):
        path = ROOT / "object_kernel" / "static" / ASSETS[request.scope["path"]]
        return FileResponse(path, headers={
            "Content-Security-Policy": "frame-ancestors 'self' http://127.0.0.1:* http://localhost:*",
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-store",
        })

    for route in ASSETS:
        router.add_api_route(route, asset, methods=["GET"])

    @router.post("/api/inspector/{operation}")
    async def inspect(operation: str, request: Request):
        actor = server._browser_operator(request)
        if not actor or request.headers.get("origin") != str(request.base_url).rstrip("/"):
            return JSONResponse({"error": "Operator and same origin required"}, 403)
        if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
            return JSONResponse({"error": "Expected application/json"}, 415)
        try:
            data = await request.json()
        except ValueError:
            return JSONResponse({"error": "Invalid JSON"}, 400)
        if not isinstance(data, dict):
            return JSONResponse({"error": "Expected an object"}, 400)
        configured = server.config.get("server", {}).get("data_dir")
        if not configured:
            return JSONResponse({"error": "Missing profile directory"}, 400)
        data_dir = Path(configured).resolve()
        home = data_dir.parent
        if data_dir.name.casefold() != "data" or home.name.casefold() != "aichat":
            return JSONResponse({"error": "Inspector requires a DTU profile with aiChat/data"}, 400)
        try:
            return await run_in_threadpool(
                dispatch, home.parent, ROOT / "TermGrid/config/teams.jsonc",
                operation, data, host="aichat", jobs=server.require_jobs(), actor=actor,
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, 400)

    return router
