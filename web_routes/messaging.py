"""Messaging, WebSocket, history, and attachment routes."""

from types import ModuleType

from fastapi import APIRouter


def build_router(handlers: ModuleType) -> APIRouter:
    router = APIRouter()
    router.add_api_websocket_route("/ws", handlers.websocket_endpoint)
    router.add_api_route("/api/upload", handlers.upload_image, methods=["POST"])
    router.add_api_route("/api/export", handlers.export_history, methods=["GET"])
    router.add_api_route("/api/import", handlers.import_history, methods=["POST"])
    router.add_api_route("/api/messages", handlers.get_messages, methods=["GET"])
    router.add_api_route("/api/messages/{msg_id}", handlers.get_message, methods=["GET"])
    router.add_api_route("/api/send", handlers.api_send, methods=["POST"])
    router.add_api_route("/uploads/{filename}", handlers.serve_upload, methods=["GET"])
    return router
