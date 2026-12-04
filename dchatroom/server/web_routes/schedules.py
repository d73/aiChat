"""Schedule HTTP handlers."""

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from dchatroom.common.channel_names import SYSTEM_READ_ONLY, is_system_channel

from dchatroom.server.schedules import parse_schedule_spec


async def get_schedules(request: Request):
    return request.app.state.schedule_store.list_all()


async def create_schedule(request: Request):
    body = await request.json()
    prompt = body.get("prompt", "")
    targets = body.get("targets", [])
    channel = body.get("channel", "general")
    if is_system_channel(channel):
        return JSONResponse({"error": SYSTEM_READ_ONLY}, status_code=403)
    spec = body.get("spec", "")
    one_shot = bool(body.get("one_shot", False))
    send_at_date = body.get("send_at_date", "")  # "YYYY-MM-DD" for one-shot
    created_by = body.get("created_by", "user")
    if not prompt or not targets or not spec:
        return JSONResponse({"error": "prompt, targets, and spec are required"}, status_code=400)
    # A relative send ("in 2h 30m") is resolved by the client, which posts the
    # resulting moment directly; there is no recurrence to parse out of it.
    # A send_at names a single moment, so it only means anything for a one-shot.
    # A recurring request ignores it, exactly as it did before the field
    # existed; that keeps an unparseable spec falling through to the 400 below
    # instead of being stored as an unasked-for daily repeat.
    explicit_send_at = None
    if one_shot and body.get("send_at") is not None:
        try:
            explicit_send_at = float(body["send_at"])
        except (TypeError, ValueError, OverflowError):
            return JSONResponse(
                {"error": "send_at must be an epoch timestamp"}, status_code=400
            )
    try:
        interval_sec, daily_at = parse_schedule_spec(spec)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    if interval_sec is None and explicit_send_at is None:
        return JSONResponse({"error": f"Invalid schedule spec: {spec}"}, status_code=400)
    # For one-shot, compute exact send_at timestamp from date + daily_at time
    send_at = explicit_send_at
    if send_at is None and one_shot and daily_at and send_at_date:
        import datetime as _dt
        try:
            dt = _dt.datetime.strptime(f"{send_at_date} {daily_at}", "%Y-%m-%d %H:%M")
            send_at = dt.timestamp()
        except ValueError:
            pass
    try:
        s = request.app.state.schedule_store.create(
            prompt=prompt, targets=targets, channel=channel,
            interval_seconds=interval_sec, daily_at=daily_at,
            one_shot=one_shot, send_at=send_at,
            created_by=created_by,
        )
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse(s)


async def delete_schedule(schedule_id: str, request: Request):
    removed = request.app.state.schedule_store.delete(schedule_id)
    if not removed:
        return JSONResponse({"error": "not found"}, status_code=404)
    return JSONResponse({"ok": True})


async def toggle_schedule(schedule_id: str, request: Request):
    result = request.app.state.schedule_store.toggle(schedule_id)
    if not result:
        return JSONResponse({"error": "not found"}, status_code=404)
    return JSONResponse(result)


router = APIRouter()
router.add_api_route("/api/schedules", get_schedules, methods=["GET"])
router.add_api_route("/api/schedules", create_schedule, methods=["POST"])
router.add_api_route("/api/schedules/{schedule_id}", delete_schedule, methods=["DELETE"])
router.add_api_route("/api/schedules/{schedule_id}/toggle", toggle_schedule, methods=["PATCH"])
