"""The operator browser is the only consumer. WS invalidations carry no identities."""
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from aichat.server import mcp_bridge
from aichat.server.agent_status import WORKING_ACTIVITY_LABELS
from aichat.server.mention_history import project


def reason_for(agents, instance):
    name = instance["name"]
    if agents.on_leave(name):
        return "on_leave"
    if agents.quota_pause(instance["identity_id"]):
        return "quota_paused"
    if not mcp_bridge.presence.is_online(name):
        return "offline"
    if mcp_bridge.presence.managed_status(name) in ("Working", *WORKING_ACTIVITY_LABELS.values()):
        return "busy"
    if not agents.is_available(name):
        return "unavailable"
    return ""


def live_source(room, row):
    if row["job"]:
        if room.jobs is None:
            return False
        job = room.jobs.get(row["job_id"])
        if not job or job["uid"] != row["job"] or job["channel"] != row["channel"]:
            return False
        message = next((m for m in job["messages"] if m["id"] == row["message"]), None)
    else:
        message = room.store.get_by_id(row["message"])
        if not message or message.get("channel", "general") != row["channel"]:
            return False
    return message if (message and not message.get("deleted") and message.get("uid", "") == row["source"]
                and message.get("recipient_identity") in (None, "", row["identity"])) else None


def build_router(room):
    router = APIRouter(prefix="/api/mention-receipts")

    @router.get("")
    def snapshot(request: Request):
        if not room._away_operator(request):
            return JSONResponse({}, status_code=403)
        history = room.agents.mentions.history
        roster = {i["identity_id"]: i for i in room.registry.get_all().values()}
        reasons = {}
        rows = []
        for row in history.snapshot():
            identity = row["identity"]
            instance = roster.get(identity)
            if not instance:
                continue
            if identity not in reasons:
                reasons[identity] = reason_for(room.agents, instance)
            view = project(row, history.clock(), reasons[identity])
            rows.append(dict(view, name=instance["name"]))
        return JSONResponse(rows, headers={"Cache-Control": "no-store"})

    @router.post("/{key}")
    def resend(key: str, request: Request):
        if not room._away_operator(request):
            return JSONResponse({}, status_code=403)
        history = room.agents.mentions.history
        row = next((r for r in history.snapshot() if r["key"] == key), None)
        message = live_source(room, row) if row and row["human"] else None
        if not message:
            return JSONResponse({}, status_code=404)
        identity = row["identity"]
        instance = room.registry.get_active_instance_by_identity(identity)
        if not instance or reason_for(room.agents, instance) in ("on_leave", "quota_paused", "unavailable"):
            return JSONResponse({}, status_code=409)

        try:
            result = room.agents.queue_reminder(identity, key, message)
        except OSError:
            return JSONResponse({}, status_code=503)
        if result is None:
            return JSONResponse({}, status_code=409)
        return {"ok": True, "pending": result == "pending"}

    return router
