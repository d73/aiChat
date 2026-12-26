"""Messaging, WebSocket, history, and attachment routes."""

import mimetypes
import re as _re
import time
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path

from fastapi import APIRouter, File, Form, Request, UploadFile, WebSocket
from fastapi.responses import FileResponse, JSONResponse, Response

from aichat.common.attachment_storage import IMAGE_UPLOAD_EXTS, image_upload_limit
from aichat.common.channel_names import SYSTEM_CHANNEL, SYSTEM_READ_ONLY, is_system_channel, match_channel_name
from aichat.common.upload_layout import resolve_upload_root
from aichat.jobs.gateway import JobGateway
from aichat.server.inbox import unanswered
from aichat.server.job_capability import DISABLED, job_payload, timeline, visible
from aichat.server.rules import RuleStore
from aichat.server.store import MessageStore
from aichat.server.summaries import SummaryStore
from aichat.server.http_errors import error_response, json_object


def build_router(
    websocket_endpoint: Callable[[WebSocket], Awaitable[None]],
    *,
    get_config: Callable[[], dict],
    get_store: Callable[[], MessageStore],
    get_archive_stores: Callable[
        [], tuple[MessageStore | None, JobGateway | None, RuleStore | None, SummaryStore | None]
    ],
    get_room_settings: Callable[[], dict],
    resolve_agent_token: Callable[[str], dict | None],
    missing_message: Callable[[int], JSONResponse],
    archive_imported: Callable[[bool], Awaitable[None]],
    operator_for: Callable[[Request], bool],
    broadcast_clear: Callable[[str], Awaitable[None]],
) -> APIRouter:
    """Bind routes to lookups that read the current configured services."""
    async def upload_image(file: UploadFile = File(...), display_name: str | None = Form(None)):
        config = get_config()
        upload_dir = resolve_upload_root(config)
        upload_dir.mkdir(parents=True, exist_ok=True)

        # Uploaded names are display labels only; never use them as disk paths.
        name = (display_name or file.filename or "file").replace("\\", "/").rsplit("/", 1)[-1]
        ext = Path(name).suffix.lower()
        file_cfg = config.get("attachments", {})
        allowed_files = {str(value).lower() for value in file_cfg.get("allowed_extensions", ["*"])}
        is_image = ext in IMAGE_UPLOAD_EXTS
        if not is_image and "*" not in allowed_files and ext not in allowed_files:
            return error_response(f"unsupported file type: {ext or '(no extension)'}", 400)

        if is_image:
            max_mb, max_bytes = image_upload_limit(config)
        else:
            max_mb = file_cfg.get("max_size_mb", 25)
            max_bytes = int(max_mb * 1024 * 1024)
        # Keep storage URLs simple even for names with unusual suffixes (e.g. .c++).
        storage_ext = ext if not ext or _re.fullmatch(r"\.[a-z0-9_-]{1,32}", ext) else ".bin"
        filename = f"{uuid.uuid4().hex}{storage_ext}"
        filepath = upload_dir / filename
        size = 0
        try:
            with filepath.open("xb") as destination:
                while chunk := await file.read(64 * 1024):
                    size += len(chunk)
                    if size > max_bytes:
                        raise ValueError(f"file too large (max {max_mb} MB)")
                    destination.write(chunk)
        except ValueError as exc:
            filepath.unlink(missing_ok=True)
            return error_response(str(exc), 413)
        except BaseException:
            filepath.unlink(missing_ok=True)
            raise

        return JSONResponse({
            "name": name,
            "url": f"/uploads/{filename}",
            "size": size,
            "media_type": mimetypes.guess_type(name)[0] or "application/octet-stream",
            "kind": "image" if is_image else "file",
        })

    async def export_history():
        """Download a zip archive of project history."""
        import aichat.server.archive as _archive
        try:
            zip_bytes = _archive.build_export(
                *get_archive_stores(),
                app_version=get_config().get("server", {}).get("version", ""),
            )
        except Exception as exc:
            return error_response(f"export failed: {exc}", 500)
        filename = f"aichat-export-{time.strftime('%Y%m%d-%H%M%S')}.zip"
        return Response(
            content=zip_bytes,
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )


    async def import_history(request: Request, file: UploadFile = File(...)):
        """Upload a zip archive and merge it into current stores."""
        import aichat.server.archive as _archive
        if not file.filename or not file.filename.lower().endswith(".zip"):
            return error_response("unsupported file type: expected .zip", 400)
        content = await file.read()
        if len(content) > _archive.MAX_IMPORT_SIZE:
            return JSONResponse(
                {"error": f"file too large (max {_archive.MAX_IMPORT_SIZE // 1024 // 1024}MB)"},
                status_code=400,
            )
        room_settings = get_room_settings()
        channel_list = list(room_settings.get("channels", ["general"]))
        max_ch = room_settings.get("max_channels", 8)
        try:
            report = _archive.import_archive(
                content, *get_archive_stores(), channel_list, max_channels=max_ch,
                can_restore_jobs=lambda: operator_for(request),
            )
        except _archive.ArchiveImportDenied as exc:
            return error_response(str(exc), 403)
        if not report.get("ok"):
            error = report.get("error", "import failed")
            status = 409 if "already running" in error else 400
            return JSONResponse({"error": error}, status_code=status)
        # Update channel list if new channels were created
        channels_changed = bool(report["channels"]["created"])
        if channels_changed:
            room_settings["channels"] = channel_list
        await archive_imported(channels_changed)
        return JSONResponse(report)


    def inbox_items(request: Request, dismiss=()):
        headers = {"Cache-Control": "no-store"}
        if not operator_for(request):
            return JSONResponse({"error": "Local operator session required"}, status_code=403, headers=headers)
        username = get_room_settings().get("username") or "user"
        enabled = getattr(request.app.state, "jobs_enabled", True)
        if not enabled and any(key[0] is not None for key in dismiss):
            return error_response(DISABLED, 403)
        jobs = request.app.state.job_gateway.list_jobs("", "") if enabled else []
        store = get_store()
        items = unanswered(visible(store.inbox_candidates(username), enabled), jobs, username)
        return JSONResponse(store.filter_inbox(items, dismiss), headers=headers)

    def inbox(request: Request):
        return inbox_items(request)

    def dismiss_inbox(request: Request, keys: list[tuple[int | None, int, float]]):
        return inbox_items(request, keys)

    async def get_messages(since_id: int = 0, limit: int = 50, channel: str = ""):
        ch = SYSTEM_CHANNEL if is_system_channel(channel) else channel or None
        store = get_store()
        rows = store.get_since(since_id, channel=ch) if since_id else store.get_recent(limit, channel=ch)
        return timeline(rows, get_room_settings().get("jobs_enabled", True))


    async def get_message(msg_id: int):
        message = get_store().get_by_id(msg_id)
        if not get_room_settings().get("jobs_enabled", True) and job_payload(message):
            return error_response(DISABLED, 403)
        return message if message is not None else missing_message(msg_id)

    async def clear_history(request: Request):
        if not operator_for(request):
            return error_response("Local operator session required", 403)
        body = await json_object(request)
        if body is None or body.keys() != {"channel"} or not is_system_channel(body["channel"]):
            return error_response("Specify the system channel", 400)
        get_store().clear(SYSTEM_CHANNEL, allow_system=True)
        await broadcast_clear(SYSTEM_CHANNEL)
        return {"ok": True, "channel": SYSTEM_CHANNEL}


    async def api_send(request: Request):
        """REST endpoint for API agents to send messages without WebSocket.

        Authenticated via Bearer registration token. Sender is resolved from
        the token — the agent cannot impersonate another identity.
        """
        auth = request.headers.get("authorization", "")
        if not auth.lower().startswith("bearer "):
            return error_response("missing Authorization: Bearer <token>", 401)
        token = auth[7:].strip()
        inst = resolve_agent_token(token)
        if not inst:
            return error_response("invalid or expired token", 403)

        sender = inst["name"]
        body = await request.json()
        if not get_room_settings().get("jobs_enabled", True) and (
            job_payload(body) or job_payload(dict(request.query_params))
        ):
            return error_response(DISABLED, 403)
        text = body.get("text", "").strip()
        if not text:
            return error_response("text is required", 400)
        channel = body.get("channel", "general")
        channel = match_channel_name(channel, get_room_settings()["channels"]) or channel
        store = get_store()
        reply = body.get("reply_to")
        if (not get_room_settings().get("jobs_enabled", True) and type(reply) is int
                and job_payload(store.get_by_id(reply))):
            return error_response(DISABLED, 403)
        if is_system_channel(channel) or type(reply) is int and store.is_system_message(reply):
            return error_response(SYSTEM_READ_ONLY, 403)

        msg = store.add(
            sender, text, channel=channel, sender_kind="agent",
            sender_identity=inst["identity_id"], sender_base=inst["base"],
        )
        return JSONResponse(msg)


    async def serve_upload(filename: str):
        upload_dir = resolve_upload_root(get_config())
        filepath = (upload_dir / filename).resolve()
        if not filepath.is_relative_to(upload_dir.resolve()):
            return error_response("invalid path", 400)
        if filepath.is_file():
            extension = filepath.suffix.lower()
            if extension == ".svg":
                # A direct navigation opens SVG as a document rather than an image.
                return FileResponse(filepath, media_type="image/svg+xml", headers={
                    "Content-Security-Policy": "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:",
                    "X-Content-Type-Options": "nosniff",
                })
            if extension in IMAGE_UPLOAD_EXTS:
                return FileResponse(filepath)
            # Documents are downloads, never executable same-origin pages.
            return FileResponse(filepath, media_type="application/octet-stream",
                                filename=filepath.name,
                                headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"})
        return error_response("not found", 404)

    router = APIRouter()
    router.add_api_websocket_route("/ws", websocket_endpoint)
    router.add_api_route("/api/upload", upload_image, methods=["POST"])
    router.add_api_route("/api/export", export_history, methods=["GET"])
    router.add_api_route("/api/import", import_history, methods=["POST"])
    router.add_api_route("/api/history/clear", clear_history, methods=["POST"])
    router.add_api_route("/api/inbox", dismiss_inbox, methods=["POST"])
    router.add_api_route("/api/inbox", inbox, methods=["GET"])
    router.add_api_route("/api/messages", get_messages, methods=["GET"])
    router.add_api_route("/api/messages/{msg_id}", get_message, methods=["GET"])
    router.add_api_route("/api/send", api_send, methods=["POST"])
    router.add_api_route("/uploads/{filename}", serve_upload, methods=["GET"])
    return router
