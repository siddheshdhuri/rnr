import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID

from redis.exceptions import RedisError
from rq import Worker
from sqlalchemy import and_, or_, select, update
from sqlalchemy.exc import SQLAlchemyError

from app.adapters.telegram import TelegramDeliveryError, send_message
from app.core.config import get_settings
from app.db.models import AgentJob, ChannelUserLink, InboundEvent, OutboxMessage, UserProfile
from app.db.session import get_session_factory
from app.queue import get_redis_connection

logger = logging.getLogger(__name__)

OUTBOX_MAX_ATTEMPTS = 8
OUTBOX_RETRY_DELAYS = (30, 120, 600, 1800, 7200, 21600, 43200)
OUTBOX_SENDING_TIMEOUT = timedelta(minutes=5)


def _telegram_message_reply(payload: dict[str, object]) -> tuple[str, str] | None:
    message = payload.get("message")
    if not isinstance(message, dict):
        return None
    chat = message.get("chat")
    if not isinstance(chat, dict):
        return None
    chat_id = chat.get("id")
    if isinstance(chat_id, bool) or not isinstance(chat_id, (int, str)):
        return None

    text = message.get("text")
    command = (
        text.split(maxsplit=1)[0].split("@", maxsplit=1)[0].casefold()
        if isinstance(text, str) and text
        else ""
    )
    if command == "/start":
        reply = (
            "Welcome to RNR! Workout, nutrition, and fasting tracking are not "
            "available yet. Send /help to see what I can do today."
        )
    elif command == "/help":
        reply = (
            "RNR is online and can receive your messages. Workout, nutrition, "
            "and fasting logging are coming soon; I won't save a health log yet."
        )
    else:
        reply = (
            "I received your message. I can't log workouts, meals, or fasting "
            "yet. Send /help to see current capabilities."
        )
    return str(chat_id), reply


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
    reply_to_send: tuple[str, str] | None = None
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
                reply_to_send = _telegram_message_reply(event.payload)
                if reply_to_send is not None:
                    chat_id, text = reply_to_send
                    session.add(
                        OutboxMessage(
                            user_id=user_id,
                            provider="telegram",
                            payload={"chat_id": chat_id, "text": text},
                        )
                    )
                job.status = "identity_resolved"

    if reply_to_send is not None:
        _deliver_pending_outbox_messages()

    try:
        get_redis_connection().incr("rnr:worker:success")
    except RedisError:
        logger.warning("Could not increment worker success counter")


def _deliver_pending_outbox_messages(limit: int = 20) -> None:
    now = datetime.now(UTC)
    stale_before = now - OUTBOX_SENDING_TIMEOUT
    session_factory = get_session_factory()

    with session_factory() as session:
        with session.begin():
            messages = session.scalars(
                select(OutboxMessage)
                .where(
                    or_(
                        and_(
                            OutboxMessage.status == "pending",
                            or_(
                                OutboxMessage.next_attempt_at.is_(None),
                                OutboxMessage.next_attempt_at <= now,
                            ),
                        ),
                        and_(
                            OutboxMessage.status == "sending",
                            OutboxMessage.updated_at <= stale_before,
                        ),
                    )
                )
                .order_by(OutboxMessage.created_at)
                .limit(limit)
                .with_for_update(skip_locked=True)
            ).all()
            batch: list[tuple[UUID, str, dict[str, object], int]] = []
            for message in messages:
                message.status = "sending"
                message.attempt_count += 1
                batch.append(
                    (
                        message.id,
                        message.provider,
                        dict(message.payload),
                        message.attempt_count,
                    )
                )

    for message_id, provider, payload, attempt_count in batch:
        try:
            if provider != "telegram":
                raise TelegramDeliveryError("Unsupported outbound provider")
            chat_id = payload.get("chat_id")
            text = payload.get("text")
            if not isinstance(chat_id, str) or not isinstance(text, str):
                raise TelegramDeliveryError("Invalid Telegram message payload")
            provider_message_id = send_message(chat_id, text)
        except TelegramDeliveryError as exc:
            with session_factory() as session:
                with session.begin():
                    message = session.get(OutboxMessage, message_id)
                    if message is None or message.status != "sending":
                        continue
                    message.last_error = str(exc)
                    if attempt_count >= OUTBOX_MAX_ATTEMPTS:
                        message.status = "failed"
                        message.next_attempt_at = None
                    else:
                        delay_index = min(attempt_count - 1, len(OUTBOX_RETRY_DELAYS) - 1)
                        message.status = "pending"
                        message.next_attempt_at = now + timedelta(
                            seconds=OUTBOX_RETRY_DELAYS[delay_index]
                        )
            logger.warning("Telegram outbox delivery failed (id=%s): %s", message_id, exc)
        else:
            with session_factory() as session:
                with session.begin():
                    message = session.get(OutboxMessage, message_id)
                    if message is None or message.status != "sending":
                        continue
                    message.status = "sent"
                    message.provider_message_id = provider_message_id
                    message.last_error = None
                    message.next_attempt_at = None


class OutboxWorker(Worker):
    def run_maintenance_tasks(self) -> None:
        super().run_maintenance_tasks()
        try:
            _deliver_pending_outbox_messages()
        except SQLAlchemyError as exc:
            logger.error("Telegram outbox sweep failed (%s)", type(exc).__name__)


def run_worker() -> None:
    settings = get_settings()
    if not settings.redis_url:
        raise RuntimeError("REDIS_URL is required")
    if settings.telegram_bot_token is None:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is required")
    # Keep RQ's blocking dequeue below the observed five-minute idle cutoff.
    OutboxWorker(
        ["rnr"],
        connection=get_redis_connection(),
        worker_ttl=240,
        maintenance_interval=60,
    ).work()


if __name__ == "__main__":
    run_worker()