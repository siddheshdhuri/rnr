from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles
from redis.exceptions import RedisError
from rq.registry import FailedJobRegistry
from sqlalchemy import func, select, text
from sqlalchemy.exc import SQLAlchemyError

from app.api.miniapp import router as miniapp_router
from app.api.webhooks import router as webhooks_router
from app.core.config import get_settings
from app.db.models import AgentJob, InboundEvent, OutboxMessage
from app.db.session import get_engine, get_session_factory
from app.queue import get_redis_connection, get_queue

WEBAPP_DIST = Path(__file__).resolve().parent.parent / "webapp" / "dist"

app = FastAPI(title="RNR")
app.include_router(webhooks_router)
app.include_router(miniapp_router)
if WEBAPP_DIST.is_dir():
    app.mount("/app", StaticFiles(directory=WEBAPP_DIST, html=True), name="miniapp")


@app.get("/health/live")
async def live() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/health/ready")
def ready() -> dict[str, str]:
    settings = get_settings()
    if not settings.database_url or not settings.redis_url:
        raise HTTPException(status_code=503, detail="Service dependencies are not configured")

    try:
        with get_engine().connect() as connection:
            connection.execute(text("SELECT 1"))
        get_redis_connection().ping()
    except (SQLAlchemyError, RedisError) as exc:
        raise HTTPException(status_code=503, detail="Service dependencies are unavailable") from exc

    return {"status": "ok", "database": "ok", "redis": "ok"}


@app.get("/health/metrics")
def metrics() -> dict[str, int]:
    queue = get_queue()
    with get_session_factory()() as session:
        duplicate_deliveries = session.scalar(
            select(func.coalesce(func.sum(InboundEvent.delivery_attempts - 1), 0))
        )
        failed_outbox_messages = session.scalar(
            select(func.count()).select_from(OutboxMessage).where(OutboxMessage.status == "failed")
        )
        completed_jobs = session.scalar(
            select(func.count()).select_from(AgentJob).where(
                AgentJob.status.in_(("identity_resolved", "ignored"))
            )
        )
    return {
        "queue_depth": queue.count,
        "worker_success_count": int(get_redis_connection().get("rnr:worker:success") or 0),
        "worker_failure_count": FailedJobRegistry(queue=queue).count,
        "inbound_deduplication_count": duplicate_deliveries or 0,
        "outbox_failure_count": failed_outbox_messages or 0,
        "worker_completed_count": completed_jobs or 0,
    }
