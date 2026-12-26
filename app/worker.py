import logging
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from uuid import UUID, uuid4

from redis.exceptions import RedisError
from rq import Worker
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.adapters.llm import WorkoutExtractionError, correct_workout, extract_workout
from app.adapters.telegram import (
    TelegramDeliveryError,
    answer_callback_query,
    remove_inline_keyboard,
    send_message,
)
from app.core.config import get_settings
from app.core.workout import ExerciseDraft, WorkoutExtraction, format_workout_preview
from app.db.models import (
    AgentJob,
    ChannelUserLink,
    InboundEvent,
    OutboxMessage,
    UserProfile,
    WorkoutDraft,
    WorkoutSession,
    WorkoutSet,
)
from app.db.session import get_session_factory
from app.queue import get_redis_connection

logger = logging.getLogger(__name__)

OUTBOX_MAX_ATTEMPTS = 8
OUTBOX_RETRY_DELAYS = (30, 120, 600, 1800, 7200, 21600, 43200)
OUTBOX_SENDING_TIMEOUT = timedelta(minutes=5)
WORKOUT_DRAFT_TTL = timedelta(minutes=30)
RECENT_WORKOUT_LIMIT = 5
WORKOUT_HISTORY_MESSAGE_LIMIT = 3500
SUMMARY_MESSAGE_LIMIT = 3500


def _telegram_message(payload: dict[str, object]) -> dict[str, object] | None:
    message = payload.get("message")
    return message if isinstance(message, dict) else None


def _telegram_callback(payload: dict[str, object]) -> dict[str, object] | None:
    callback = payload.get("callback_query")
    return callback if isinstance(callback, dict) else None


def _telegram_message_reply(text: str | None) -> str:
    command = (
        text.split(maxsplit=1)[0].split("@", maxsplit=1)[0].casefold()
        if text
        else ""
    )
    if command == "/start":
        return (
            "Welcome to RNR! I can log completed strength workouts. Send one in "
            "your own words; I will show you the details and ask before saving. "
            "You can send a correction while a preview is pending. "
            "Use /workouts for recent sessions or /summary for your weekly activity. "
            "Nutrition and fasting logs are not available yet."
        )
    return (
        "Send a completed strength workout in your own words. I will show a "
        "preview with Confirm and Cancel buttons; nothing is saved before you confirm. "
        "If the preview has a mistake, send a correction and I will show an updated preview. "
        "Use /workouts for recent sessions or /summary for your weekly activity."
    )


def _message_text(payload: dict[str, object]) -> str | None:
    message = _telegram_message(payload)
    text = message.get("text") if message else None
    return text if isinstance(text, str) else None


def _message_is_private(payload: dict[str, object]) -> bool:
    message = _telegram_message(payload)
    chat = message.get("chat") if message else None
    return isinstance(chat, dict) and chat.get("type") == "private"


def _is_command(text: str) -> bool:
    return text.lstrip().startswith("/")


def _is_expired(expires_at: datetime) -> bool:
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    return expires_at <= datetime.now(UTC)


def _telegram_identity(payload: dict[str, object]) -> tuple[str, str | None] | None:
    for update_key in ("message", "edited_message", "channel_post", "callback_query"):
        update = payload.get(update_key)
        if not isinstance(update, dict):
            continue
        sender = update.get("from")
        if not isinstance(sender, dict) or sender.get("id") is None:
            continue
        chat = update.get("chat")
        if not isinstance(chat, dict):
            message = update.get("message")
            if not isinstance(message, dict):
                message = payload.get("message")
            chat = message.get("chat") if isinstance(message, dict) else None
        chat_id = chat.get("id") if isinstance(chat, dict) else None
        return str(sender["id"]), str(chat_id) if chat_id is not None else None
    return None


def process_inbound_event(job_id: str) -> None:
    session_factory = get_session_factory()
    with session_factory() as session:
        job = session.get(AgentJob, UUID(job_id))
        if job is None:
            raise ValueError("Inbound event job does not exist")
        if job.status in ("identity_resolved", "ignored"):
            return
        event = session.get(InboundEvent, job.inbound_event_id)
        if event is None:
            raise ValueError("Inbound event does not exist")
        payload = event.payload

    extraction: WorkoutExtraction | None = None
    extraction_failed = False
    correction_draft_id: UUID | None = None
    correction_exercises: list[ExerciseDraft] | None = None
    text = _message_text(payload)
    if (
        _telegram_callback(payload) is None
        and _message_is_private(payload)
        and text
        and not _is_command(text)
    ):
        with session_factory() as session:
            correction_target = _pending_workout_correction(session, payload)
        if correction_target is not None:
            correction_draft_id, correction_exercises = correction_target
        try:
            if correction_exercises is not None:
                extraction = correct_workout(text, correction_exercises)
            else:
                extraction = extract_workout(text)
        except WorkoutExtractionError:
            extraction_failed = True

    with session_factory() as session:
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

                if _telegram_callback(event.payload) is not None:
                    _handle_workout_callback(session, user_id, event.payload)
                else:
                    message = _telegram_message(event.payload)
                    chat = message.get("chat") if message else None
                    chat_id = chat.get("id") if isinstance(chat, dict) else None
                    if isinstance(chat_id, bool) or not isinstance(chat_id, (int, str)):
                        chat_id = None
                    chat_id = str(chat_id) if chat_id is not None else None

                    if chat_id is not None:
                        if text and _is_command(text):
                            command = (
                                text.split(maxsplit=1)[0]
                                .split("@", maxsplit=1)[0]
                                .casefold()
                            )
                            if command == "/workouts" and not _message_is_private(
                                event.payload
                            ):
                                _add_text_outbox(
                                    session,
                                    user_id,
                                    chat_id,
                                    "For privacy, view recent workouts in a private chat with RNR.",
                                )
                            elif command == "/summary" and not _message_is_private(
                                event.payload
                            ):
                                _add_text_outbox(
                                    session,
                                    user_id,
                                    chat_id,
                                    "For privacy, view your workout summary in a private chat with RNR.",
                                )
                            elif command == "/workouts":
                                _add_text_outbox(
                                    session,
                                    user_id,
                                    chat_id,
                                    _recent_workouts_reply(session, user_id),
                                )
                            elif command == "/summary":
                                _add_text_outbox(
                                    session,
                                    user_id,
                                    chat_id,
                                    _workout_summary_reply(session, user_id),
                                )
                            else:
                                reply = (
                                    _telegram_message_reply(text)
                                    if command == "/start"
                                    else _telegram_message_reply(None)
                                )
                                _add_text_outbox(session, user_id, chat_id, reply)
                        elif isinstance(chat, dict) and chat.get("type") != "private":
                            _add_text_outbox(
                                session,
                                user_id,
                                chat_id,
                                "For privacy, send workout details in a private chat with RNR.",
                            )
                        elif extraction_failed:
                            if correction_draft_id is not None:
                                _handle_workout_correction(
                                    session, user_id, chat_id, correction_draft_id, None
                                )
                            else:
                                _add_text_outbox(
                                    session,
                                    user_id,
                                    chat_id,
                                    "I couldn't safely process that workout right now. Please try again.",
                                )
                        elif extraction is None:
                            _add_text_outbox(
                                session,
                                user_id,
                                chat_id,
                                "Send a completed strength workout in your own words. "
                                "I will show a preview before saving.",
                            )
                        elif correction_draft_id is not None:
                            _handle_workout_correction(
                                session,
                                user_id,
                                chat_id,
                                correction_draft_id,
                                extraction,
                            )
                        else:
                            _handle_workout_message(session, user_id, chat_id, extraction)
                job.status = "identity_resolved"

    _deliver_pending_outbox_messages()

    try:
        get_redis_connection().incr("rnr:worker:success")
    except RedisError:
        logger.warning("Could not increment worker success counter")


def _add_text_outbox(
    session: Session,
    user_id: UUID,
    chat_id: str,
    text: str,
    reply_markup: dict[str, object] | None = None,
) -> None:
    payload: dict[str, object] = {"action": "send_message", "chat_id": chat_id, "text": text}
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    session.add(OutboxMessage(user_id=user_id, provider="telegram", payload=payload))


def _recent_workouts_reply(session: Session, user_id: UUID) -> str:
    workouts = list(
        session.scalars(
            select(WorkoutSession)
            .where(WorkoutSession.user_id == user_id)
            .order_by(WorkoutSession.created_at.desc())
            .limit(RECENT_WORKOUT_LIMIT)
        )
    )
    if not workouts:
        return "No workouts saved yet. Log a workout and confirm it to see it here."

    workout_ids = [workout.id for workout in workouts]
    sets_by_workout: dict[UUID, dict[str, list[WorkoutSet]]] = defaultdict(
        lambda: defaultdict(list)
    )
    sets = session.scalars(
        select(WorkoutSet)
        .where(WorkoutSet.session_id.in_(workout_ids))
        .order_by(WorkoutSet.session_id, WorkoutSet.exercise, WorkoutSet.set_number)
    )
    for workout_set in sets:
        sets_by_workout[workout_set.session_id][workout_set.exercise].append(
            workout_set
        )

    blocks: list[str] = []
    for workout in workouts:
        logged_at = workout.started_at or workout.created_at
        lines = [logged_at.strftime("%Y-%m-%d")]
        exercises = sets_by_workout[workout.id]
        if not exercises:
            lines.append("No set details saved.")
        for exercise, exercise_sets in exercises.items():
            set_details = []
            for workout_set in exercise_sets:
                if workout_set.weight is None:
                    weight = "bodyweight / unspecified"
                else:
                    unit = workout_set.weight_unit or "unit not recorded"
                    weight = f"{workout_set.weight:g} {unit}"
                reps = (
                    f"{workout_set.reps} reps"
                    if workout_set.reps is not None
                    else "reps not recorded"
                )
                set_details.append(f"{reps} @ {weight}")
            lines.append(
                    f"{exercise}: {len(exercise_sets)} sets - " + "; ".join(set_details)
            )
        blocks.append("\n".join(lines))

    reply = "Recent workouts:\n\n"
    displayed = 0
    for block in blocks:
        separator = "\n\n" if displayed else ""
        if len(reply) + len(separator) + len(block) > WORKOUT_HISTORY_MESSAGE_LIMIT:
            break
        reply += separator + block
        displayed += 1
    omitted = len(blocks) - displayed
    if omitted:
        reply += f"\n\n{omitted} older workout(s) omitted to fit this message."
    return reply


def _workout_summary_reply(session: Session, user_id: UUID) -> str:
    today = datetime.now(UTC).date()
    previous_start = datetime(
        today.year, today.month, today.day, tzinfo=UTC
    ) - timedelta(days=13)
    current_start = previous_start + timedelta(days=7)
    period_end = datetime(today.year, today.month, today.day, tzinfo=UTC) + timedelta(days=1)
    workout_date = func.coalesce(WorkoutSession.started_at, WorkoutSession.created_at)
    workouts = list(
        session.scalars(
            select(WorkoutSession)
            .where(
                WorkoutSession.user_id == user_id,
                workout_date >= previous_start,
                workout_date < period_end,
            )
        )
    )

    sessions_by_day: dict[date, int] = defaultdict(int)
    sets_by_session: dict[UUID, int] = defaultdict(int)
    workout_ids = [workout.id for workout in workouts]
    if workout_ids:
        for workout_id in session.scalars(
            select(WorkoutSet.session_id).where(WorkoutSet.session_id.in_(workout_ids))
        ):
            sets_by_session[workout_id] += 1

    current_workouts = 0
    previous_workouts = 0
    current_sets = 0
    previous_sets = 0
    for workout in workouts:
        logged_at = workout.started_at or workout.created_at
        if logged_at.tzinfo is None:
            logged_at = logged_at.replace(tzinfo=UTC)
        logged_day = logged_at.date()
        sessions_by_day[logged_day] += 1
        set_count = sets_by_session[workout.id]
        if logged_day >= current_start.date():
            current_workouts += 1
            current_sets += set_count
        else:
            previous_workouts += 1
            previous_sets += set_count

    lines = [
        "Workout summary (last 7 days, UTC)",
        f"Workouts: {current_workouts} ({_period_change(current_workouts, previous_workouts)} vs prior 7 days)",
        f"Sets: {current_sets} ({_period_change(current_sets, previous_sets)} vs prior 7 days)",
        "",
        "Workouts per day:",
    ]
    for day_offset in range(7):
        day = current_start.date() + timedelta(days=day_offset)
        count = sessions_by_day[day]
        bar = "█" * min(count, 12)
        lines.append(f"{day:%a %b %d} | {bar or '-'} {count}")

    reply = "\n".join(lines)
    if len(reply) > SUMMARY_MESSAGE_LIMIT:
        raise ValueError("Workout summary exceeded Telegram message limit")
    return reply


def _period_change(current: int, previous: int) -> str:
    difference = current - previous
    if difference > 0:
        return f"+{difference}"
    if difference == 0:
        return "no change"
    return str(difference)


def _pending_workout_correction(
    session: Session, payload: dict[str, object]
) -> tuple[UUID, list[ExerciseDraft]] | None:
    identity = _telegram_identity(payload)
    if identity is None:
        return None
    provider_user_id, provider_chat_id = identity
    if provider_chat_id is None:
        return None
    link = session.scalar(
        select(ChannelUserLink).where(
            ChannelUserLink.provider == "telegram",
            ChannelUserLink.provider_user_id == provider_user_id,
            ChannelUserLink.provider_chat_id == provider_chat_id,
        )
    )
    if link is None:
        return None
    draft = session.scalar(
        select(WorkoutDraft).where(WorkoutDraft.user_id == link.user_id)
    )
    if draft is None or _is_expired(draft.expires_at):
        return None
    extraction = WorkoutExtraction.model_validate(
        {"status": "workout", "exercises": draft.exercises}
    )
    return draft.id, extraction.exercises


def _workout_reply_markup(draft_id: UUID) -> dict[str, object]:
    return {
        "inline_keyboard": [
            [
                {
                    "text": "Confirm & save",
                    "callback_data": f"workout:confirm:{draft_id}",
                },
                {
                    "text": "Cancel",
                    "callback_data": f"workout:cancel:{draft_id}",
                },
            ]
        ]
    }


def _handle_workout_message(
    session: Session,
    user_id: UUID,
    chat_id: str,
    extraction: WorkoutExtraction,
) -> None:
    if extraction.status == "not_workout":
        _add_text_outbox(
            session,
            user_id,
            chat_id,
            "I can currently log completed strength workouts. Include exercise names, "
            "sets, reps, and weights when you can.",
        )
        return
    if extraction.status == "needs_clarification":
        _add_text_outbox(
            session,
            user_id,
            chat_id,
            "I couldn't confidently identify the exercises, sets, and reps. Nothing was saved. "
            "Could you clarify those details? Weights are optional.",
        )
        return

    now = datetime.now(UTC)
    draft = session.scalar(
        select(WorkoutDraft).where(WorkoutDraft.user_id == user_id).with_for_update()
    )
    if draft is not None and _is_expired(draft.expires_at):
        session.delete(draft)
        session.flush()
        draft = None
    if draft is not None:
        _add_text_outbox(
            session,
            user_id,
            chat_id,
            "You already have a workout waiting for confirmation. Use its buttons first.",
        )
        return

    draft = WorkoutDraft(
        user_id=user_id,
        exercises=[exercise.model_dump(mode="json") for exercise in extraction.exercises],
        expires_at=now + WORKOUT_DRAFT_TTL,
    )
    session.add(draft)
    session.flush()
    _add_text_outbox(
        session,
        user_id,
        chat_id,
        format_workout_preview(extraction.exercises),
        _workout_reply_markup(draft.id),
    )


def _handle_workout_correction(
    session: Session,
    user_id: UUID,
    chat_id: str,
    draft_id: UUID,
    extraction: WorkoutExtraction | None,
) -> None:
    draft = session.scalar(
        select(WorkoutDraft)
        .where(WorkoutDraft.id == draft_id, WorkoutDraft.user_id == user_id)
        .with_for_update()
    )
    if draft is None:
        reply = "That preview is no longer active. Send the workout again to start a new draft."
    elif _is_expired(draft.expires_at):
        session.delete(draft)
        reply = "That workout preview expired. Nothing was changed or saved."
    elif extraction is None:
        reply = "I couldn't process that correction right now. Your preview is unchanged; please try again."
    elif extraction.status == "not_workout":
        reply = "I couldn't identify a workout correction. Your preview is unchanged; send a correction or use its buttons."
    elif extraction.status == "needs_clarification":
        reply = (
            "I couldn't confidently apply that correction. Your preview is unchanged. "
            "Please clarify the change."
        )
    else:
        original_created_at = draft.created_at
        original_expires_at = draft.expires_at
        session.delete(draft)
        session.flush()
        updated_draft = WorkoutDraft(
            id=uuid4(),
            user_id=user_id,
            exercises=[
                exercise.model_dump(mode="json") for exercise in extraction.exercises
            ],
            created_at=original_created_at,
            expires_at=original_expires_at,
        )
        session.add(updated_draft)
        session.flush()
        _add_text_outbox(
            session,
            user_id,
            chat_id,
            format_workout_preview(extraction.exercises, updated=True),
            _workout_reply_markup(updated_draft.id),
        )
        return
    _add_text_outbox(session, user_id, chat_id, reply)


def _handle_workout_callback(
    session: Session,
    user_id: UUID,
    payload: dict[str, object],
) -> None:
    callback = _telegram_callback(payload)
    if callback is None:
        return
    callback_query_id = callback.get("id")
    data = callback.get("data")
    if not isinstance(callback_query_id, str):
        return

    callback_message = callback.get("message")
    chat = callback_message.get("chat") if isinstance(callback_message, dict) else None
    chat_id = chat.get("id") if isinstance(chat, dict) else None
    message_id = callback_message.get("message_id") if isinstance(callback_message, dict) else None
    if isinstance(chat_id, bool) or not isinstance(chat_id, (int, str)):
        chat_id = None
    if isinstance(message_id, bool) or not isinstance(message_id, int):
        message_id = None

    parts = data.split(":") if isinstance(data, str) else []
    action = parts[1] if len(parts) == 3 and parts[0] == "workout" else None
    try:
        draft_id = UUID(parts[2]) if len(parts) == 3 else None
    except ValueError:
        draft_id = None

    feedback = "This workout action is invalid."
    if action in ("confirm", "cancel") and draft_id is not None:
        draft = session.scalar(
            select(WorkoutDraft)
            .where(WorkoutDraft.id == draft_id, WorkoutDraft.user_id == user_id)
            .with_for_update()
        )
        if draft is None:
            feedback = "This workout preview has expired or was already handled."
        elif _is_expired(draft.expires_at):
            session.delete(draft)
            feedback = "This workout preview expired. Nothing was saved."
        elif action == "cancel":
            session.delete(draft)
            feedback = "Canceled. Nothing was saved."
        else:
            workout = WorkoutSession(user_id=user_id, started_at=draft.created_at)
            session.add(workout)
            session.flush()
            for exercise in draft.exercises:
                for index, workout_set in enumerate(exercise["sets"], start=1):
                    session.add(
                        WorkoutSet(
                            session_id=workout.id,
                            exercise=exercise["name"],
                            set_number=index,
                            reps=workout_set["reps"],
                            weight=workout_set["weight"],
                            weight_unit=workout_set["weight_unit"],
                        )
                    )
            session.delete(draft)
            feedback = "Workout saved."

    session.add(
        OutboxMessage(
            user_id=user_id,
            provider="telegram",
            payload={
                "action": "answer_callback_query",
                "callback_query_id": callback_query_id,
                "text": feedback,
            },
        )
    )
    if chat_id is not None and message_id is not None:
        session.add(
            OutboxMessage(
                user_id=user_id,
                provider="telegram",
                payload={
                    "action": "remove_inline_keyboard",
                    "chat_id": str(chat_id),
                    "message_id": message_id,
                },
            )
        )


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
            action = payload.get("action", "send_message")
            provider_message_id = None
            if action == "send_message":
                chat_id = payload.get("chat_id")
                text = payload.get("text")
                reply_markup = payload.get("reply_markup")
                if (
                    not isinstance(chat_id, str)
                    or not isinstance(text, str)
                    or (reply_markup is not None and not isinstance(reply_markup, dict))
                ):
                    raise TelegramDeliveryError("Invalid Telegram message payload")
                provider_message_id = send_message(chat_id, text, reply_markup)
            elif action == "answer_callback_query":
                callback_query_id = payload.get("callback_query_id")
                text = payload.get("text")
                if not isinstance(callback_query_id, str) or not isinstance(text, str):
                    raise TelegramDeliveryError("Invalid Telegram callback payload")
                answer_callback_query(callback_query_id, text)
            elif action == "remove_inline_keyboard":
                chat_id = payload.get("chat_id")
                message_id_to_edit = payload.get("message_id")
                if (
                    not isinstance(chat_id, str)
                    or isinstance(message_id_to_edit, bool)
                    or not isinstance(message_id_to_edit, int)
                ):
                    raise TelegramDeliveryError("Invalid Telegram keyboard payload")
                remove_inline_keyboard(chat_id, message_id_to_edit)
            else:
                raise TelegramDeliveryError("Unsupported Telegram outbox action")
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
    if settings.llm_api_key is None or not settings.llm_agent_endpoint:
        raise RuntimeError("LLM_API_KEY and LLM_AGENT_ENDPOINT are required")
    # Keep RQ's blocking dequeue below the observed five-minute idle cutoff.
    OutboxWorker(
        ["rnr"],
        connection=get_redis_connection(),
        worker_ttl=240,
        maintenance_interval=60,
    ).work()


if __name__ == "__main__":
    run_worker()