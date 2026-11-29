"""Market passage channels, forecast-driven permits and idempotent gate control."""
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Query

from core.access import allow
from core.db import transaction
from core.errors import DomainError
from domain import passage_book, passage_control
from domain.contracts import ChannelCreate, ForecastRevision, IdempotencyKey

router = APIRouter(tags=["Market passage"])
Limit = Annotated[int, Query(ge=1, le=100)]
Offset = Annotated[int, Query(ge=0)]


@router.get("/channels")
def list_channels(offset: Offset = 0, limit: Limit = 30, _=Depends(allow())):
    with transaction() as conn:
        return {"items": passage_book.list_channels(conn, offset, limit)}


@router.post("/channels", status_code=201)
def create_channel(form: ChannelCreate, _=Depends(allow("admin", "operator"))):
    with transaction() as conn:
        return passage_book.add_channel(conn, form)


@router.get("/channels/{channel_id}")
def get_channel(channel_id: int, _=Depends(allow())):
    with transaction() as conn:
        channel = passage_book.channel(conn, channel_id)
        latest = passage_book.last_revision(conn, channel_id)
        permit = passage_book.active_permit(conn, channel_id)
        return {"channel": channel, "latest_revision": latest, "active_permit": permit}


@router.post("/channels/{channel_id}/forecasts", status_code=201)
def submit_forecast(
    channel_id: int, form: ForecastRevision, _=Depends(allow("admin", "operator"))
):
    with transaction() as conn:
        return passage_control.submit_forecast(conn, channel_id, form)


@router.post("/channels/{channel_id}/recalc")
def recalc(channel_id: int, _=Depends(allow("admin", "operator"))):
    with transaction() as conn:
        return passage_control.recalc(conn, channel_id)


@router.get("/channels/{channel_id}/forecasts/{revision_id}")
def get_revision(channel_id: int, revision_id: int, _=Depends(allow())):
    with transaction() as conn:
        selected = passage_book.revision(conn, revision_id)
        if selected["channel_id"] != channel_id:
            raise DomainError(404, "Forecast revision not found for this channel")
        permit = conn.execute(
            "SELECT * FROM passage_permits WHERE forecast_revision_id=%s", (revision_id,)
        ).fetchone()
        return {"revision": selected, "permit": permit,
                "slots": passage_book.slots(conn, revision_id)}


@router.get("/channels/{channel_id}/permits")
def list_permits(channel_id: int, _=Depends(allow())):
    with transaction() as conn:
        passage_book.channel(conn, channel_id)
        rows = conn.execute(
            "SELECT * FROM passage_permits WHERE channel_id=%s ORDER BY id DESC LIMIT 50",
            (channel_id,),
        ).fetchall()
        return {"items": rows}


@router.post("/channels/{channel_id}/gate")
def gate(
    channel_id: int,
    idempotency_key: Annotated[IdempotencyKey | None, Header(alias="Idempotency-Key")] = None,
    user=Depends(allow("admin", "operator")),
):
    if idempotency_key is None:
        raise DomainError(422, "Idempotency-Key header is required for gate requests")
    with transaction() as conn:
        return passage_control.open_gate(conn, channel_id, idempotency_key)


@router.get("/channels/{channel_id}/gate-events")
def gate_events(channel_id: int, limit: Limit = 30, _=Depends(allow())):
    with transaction() as conn:
        return {"items": passage_book.gate_log(conn, channel_id, limit)}
