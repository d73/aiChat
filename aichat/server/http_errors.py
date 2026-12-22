"""JSON error responses shared by the HTTP routes and middleware."""

from fastapi.responses import JSONResponse


def error_response(message, status_code: int) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status_code)


def operator_required() -> JSONResponse:
    """The request did not come from the authenticated local browser."""
    return error_response("Local browser session required", 403)


async def json_object(request) -> dict | None:
    """Return the request's JSON object body, or None when it is malformed or not an object."""
    try:
        body = await request.json()
    except ValueError:
        return None
    return body if isinstance(body, dict) else None
