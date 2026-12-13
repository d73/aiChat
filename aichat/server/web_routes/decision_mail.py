"""Read-only browser projection of decision mail delivery."""

from fastapi import APIRouter, Request

router = APIRouter()


@router.get("/api/decision-mail")
async def get_decision_mail(request: Request):
    store = getattr(request.app.state, "decision_mail_store", None)
    return store.delivery_state() if store is not None else {}


def delivery_events(store):
    if store is not None:
        for msg_id, state in store.delivery_state().items():
            yield {"type": "decision_mail", "data": {"msg_id": int(msg_id), **state}}
