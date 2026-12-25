import logging
from uuid import UUID

from redis.exceptions import RedisError
from rq import Worker
from sqlalchemy import select, update

from app.core.config import get_settings
from app.db.models import AgentJob, ChannelUserLink, InboundEvent, UserProfile
from app.db.session import get_session_factory
from app.queue import get_redis_connection

logger = logging.getLogger(__name__)


def _telegram_identity(payload: dict[str, object]) -> tuple[str, str | None] | None:
    for update_key in ("message", "edited_message", "channel_post", "callback_query"):
        update = payload.get(update_key)
        if not isinstance(update, dict):
            continue
        sender = update.get("from")
        if not isinstance(sender, dict) or sender.get("id") is None:
            continue
        chat = update.get("chat")
        if not isinstance(chat, dict) and isinstance(update.get("message"), dict):
            chat = update["message"].get("chat")
        chat_id = chat.get("id") if isinstance(chat, dict) else None
        return str(sender["id"]), str(chat_id) if chat_id is not None else None
    return None


def process_inbound_event(job_id: str) -> None:
    with get_session_factory()() as session:
        with session.begin():
            job = session.get(AgentJob, UUID(job_id))
            if job is None:
                raise ValueError("Inbound event job does not exist")
            if job.status in ("identity_resolved", "ignored"):
                return
            claimed = session.execute(
                update(AgentJob)
                .where(
                    AgentJob.id == job.id,
                    AgentJob.status.in_(("pending", "queued", "failed")),
                )
                .values(status="processing", attempt_count=AgentJob.attempt_count + 1)
            )
            if claimed.rowcount != 1:
                return

            event = session.get(InboundEvent, job.inbound_event_id)
            if event is None:
                raise ValueError("Inbound event does not exist")
            identity = _telegram_identity(event.payload)
            if identity is None:
                job.status = "ignored"
            else:
                provider_user_id, provider_chat_id = identity
                links = session.scalars(
                    select(ChannelUserLink).where(
                        ChannelUserLink.provider == "telegram",
                        ChannelUserLink.provider_user_id == provider_user_id,
                    )
                ).all()
                if links:
                    user_id = links[0].user_id
                else:
                    profile = UserProfile()
                    session.add(profile)
                    session.flush()
                    user_id = profile.id

                link = session.scalar(
                    select(ChannelUserLink).where(
                        ChannelUserLink.provider == "telegram",
                        ChannelUserLink.provider_user_id == provider_user_id,
                        ChannelUserLink.provider_chat_id == provider_chat_id,
                    )
                )
                if link is None:
                    session.add(
                        ChannelUserLink(
                            user_id=user_id,
                            provider="telegram",
                            provider_user_id=provider_user_id,
                            provider_chat_id=provider_chat_id,
                        )
                    )
                job.status = "identity_resolved"

    try:
        get_redis_connection().incr("rnr:worker:success")
    except RedisError:
        logger.warning("Could not increment worker success counter")


def run_worker() -> None:
    settings = get_settings()
    if not settings.redis_url:
        raise RuntimeError("REDIS_URL is required")
    # Keep RQ's blocking dequeue below the observed five-minute idle cutoff.
    Worker(["rnr"], connection=get_redis_connection(), worker_ttl=240).work()


if __name__ == "__main__":
    run_worker()