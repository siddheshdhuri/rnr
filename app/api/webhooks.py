import hmac
import logging
from typing import Any

from fastapi import APIRouter, Body, Header, HTTPException
from redis.exceptions import RedisError
from rq import Retry
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from app.core.config import get_settings
from app.db.repositories import mark_job_queued, store_inbound_event
from app.db.session import get_session_factory
from app.queue import get_queue
from app.worker import process_inbound_event

router = APIRouter()
logger = logging.getLogger(__name__)


def _update_id(update: dict[str, Any]) -> str:
    value = update.get("update_id")
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise HTTPException(status_code=400, detail="Invalid Telegram update")
    return str(value)


def _accept_update(update_id: str, payload: dict[str, Any]) -> None:
    with get_session_factory()() as session:
        with session.begin():
            _, job_id, status = store_inbound_event(session, update_id, payload)

    if status != "pending":
        return

    get_queue().enqueue(
        process_inbound_event,
        str(job_id),
        job_id=str(job_id),
        retry=Retry(max=3, interval=[10, 60, 300]),
    )
    with get_session_factory()() as session:
        with session.begin():
            mark_job_queued(session, job_id)


@router.post("/webhooks/telegram")
async def telegram_webhook(
    update: dict[str, Any] = Body(...),
    x_telegram_bot_api_secret_token: str | None = Header(default=None),
) -> dict[str, bool]:
    secret = get_settings().telegram_webhook_secret
    if secret is None:
        raise HTTPException(status_code=503, detail="Webhook is not configured")
    expected = secret.get_secret_value()
    if (
        x_telegram_bot_api_secret_token is None
        or not hmac.compare_digest(
            x_telegram_bot_api_secret_token.encode("utf-8"), expected.encode("utf-8")
        )
    ):
        raise HTTPException(status_code=401, detail="Unauthorized")

    update_id = _update_id(update)
    try:
        await run_in_threadpool(_accept_update, update_id, update)
    except (SQLAlchemyError, RedisError, RuntimeError) as exc:
        logger.warning("Telegram webhook intake unavailable: %s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Webhook temporarily unavailable") from exc
    return {"ok": True}
