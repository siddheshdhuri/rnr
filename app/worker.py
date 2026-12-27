import logging
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from uuid import UUID, uuid4

from pydantic import ValidationError
from redis.exceptions import RedisError
from rq import Worker
from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.adapters.llm import (
    NutritionExtractionError,
    WorkoutExtractionError,
    correct_nutrition,
    correct_workout,
    extract_nutrition,
    extract_workout,
    extract_workout_sets,
)
from app.adapters.telegram import (
    TelegramDeliveryError,
    answer_callback_query,
    remove_inline_keyboard,
    send_message,
)
from app.core.config import get_settings
from app.core.nutrition import NutritionExtraction, nutrition_preview
from app.core.workout import (
    ExerciseDraft,
    WorkoutExtraction,
    WorkoutSetBatch,
    classify_exercise,
    format_workout_preview,
)
from app.db.models import (
    ActiveWorkoutSession,
    AgentJob,
    ChannelUserLink,
    InboundEvent,
    NutritionDraft,
    NutritionLog,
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
ACTIVE_WORKOUT_TTL = timedelta(hours=8)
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
    command = _command_name(text) if text else ""
    if command == "/start":
        return (
            "Welcome to RNR! Log a full completed workout in one message, or use "
            "/startworkout to log sets during a gym session. Then use /endworkout "
            "to review and confirm the workout, or /cancelworkout to discard it. "
            "You can correct a pending preview before confirming. "
            "Use /workouts to view, edit, or delete recent sessions, or /summary "
            "for your weekly activity. "
            "Use /meal to log food and /nutrition to see today's estimated intake."
        )
    return (
        "Log a full strength workout in one message, or use /startworkout to log "
        "sets as you train. Use /endworkout to review and confirm, or /cancelworkout "
        "to discard the in-progress session. Full-workout previews have Confirm and "
        "Cancel buttons; nothing is saved before confirmation. "
        "Corrections to a pending preview replace it with an updated preview. "
        "Use /meal to log food and /nutrition to see today's estimated intake. "
        "Use /workouts to view, edit, or delete recent sessions, or /summary "
        "for your weekly activity."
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


def _command_name(text: str) -> str:
    return text.split(maxsplit=1)[0].split("@", maxsplit=1)[0].casefold()


def _command_arguments(text: str) -> str:
    parts = text.split(maxsplit=1)
    return parts[1].strip() if len(parts) == 2 else ""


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
    active_workout_target: tuple[
        UUID, list[ExerciseDraft], str | None, bool
    ] | None = None
    active_set_batch: WorkoutSetBatch | None = None
    active_set_extraction_failed = False
    text = _message_text(payload)
    command = _command_name(text) if text and _is_command(text) else None
    meal_description = _command_arguments(text) if text and command == "/meal" else ""
    nutrition_extraction: NutritionExtraction | None = None
    nutrition_extraction_failed = False
    nutrition_correction_id: UUID | None = None
    current_nutrition: NutritionExtraction | None = None
    if (
        _telegram_callback(payload) is None
        and _message_is_private(payload)
        and text
        and not _is_command(text)
    ):
        with session_factory() as session:
            active_workout_target = _pending_active_workout(session, payload)

    if (
        _telegram_callback(payload) is None
        and _message_is_private(payload)
        and text
        and command == "/meal"
        and meal_description
    ):
        with session_factory() as session:
            correction_target = _pending_nutrition_correction(session, payload)
        if correction_target is not None:
            nutrition_correction_id, current_nutrition = correction_target
        try:
            if current_nutrition is not None:
                nutrition_extraction = correct_nutrition(
                    meal_description, current_nutrition
                )
            else:
                nutrition_extraction = extract_nutrition(meal_description)
        except NutritionExtractionError:
            nutrition_extraction_failed = True
    elif (
        _telegram_callback(payload) is None
        and _message_is_private(payload)
        and text
        and not _is_command(text)
    ):
        if active_workout_target is not None:
            _, active_exercises, current_exercise, expired = active_workout_target
            if not expired:
                try:
                    active_set_batch = extract_workout_sets(
                        text,
                        [exercise.name for exercise in active_exercises],
                        current_exercise,
                    )
                except WorkoutExtractionError:
                    active_set_extraction_failed = True
        else:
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
                    callback = _telegram_callback(event.payload)
                    callback_data = callback.get("data") if callback else None
                    if isinstance(callback_data, str) and callback_data.startswith(
                        "nutrition:"
                    ):
                        _handle_nutrition_callback(session, user_id, event.payload)
                    else:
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
                                reply, reply_markup = _recent_workouts_reply(
                                    session, user_id
                                )
                                _add_text_outbox(
                                    session,
                                    user_id,
                                    chat_id,
                                    reply,
                                    reply_markup,
                                )
                            elif command == "/summary":
                                _add_text_outbox(
                                    session,
                                    user_id,
                                    chat_id,
                                    _workout_summary_reply(session, user_id),
                                )
                            elif command == "/startworkout" and not _message_is_private(
                                event.payload
                            ):
                                _add_text_outbox(
                                    session,
                                    user_id,
                                    chat_id,
                                    "For privacy, start a workout in a private chat with RNR.",
                                )
                            elif command == "/startworkout":
                                _start_active_workout(session, user_id, chat_id)
                            elif command == "/endworkout" and not _message_is_private(
                                event.payload
                            ):
                                _add_text_outbox(
                                    session,
                                    user_id,
                                    chat_id,
                                    "For privacy, end a workout in a private chat with RNR.",
                                )
                            elif command == "/endworkout":
                                _end_active_workout(session, user_id, chat_id)
                            elif command == "/cancelworkout" and not _message_is_private(
                                event.payload
                            ):
                                _add_text_outbox(
                                    session,
                                    user_id,
                                    chat_id,
                                    "For privacy, cancel a workout in a private chat with RNR.",
                                )
                            elif command == "/cancelworkout":
                                _cancel_active_workout(session, user_id, chat_id)
                            elif command == "/nutrition" and not _message_is_private(
                                event.payload
                            ):
                                _add_text_outbox(
                                    session,
                                    user_id,
                                    chat_id,
                                    "For privacy, view nutrition totals in a private chat with RNR.",
                                )
                            elif command == "/nutrition":
                                _add_text_outbox(
                                    session,
                                    user_id,
                                    chat_id,
                                    _nutrition_summary_reply(session, user_id),
                                )
                            elif command == "/meal" and not _message_is_private(
                                event.payload
                            ):
                                _add_text_outbox(
                                    session,
                                    user_id,
                                    chat_id,
                                    "For privacy, log meals in a private chat with RNR.",
                                )
                            elif command == "/meal":
                                if not meal_description:
                                    _add_text_outbox(
                                        session,
                                        user_id,
                                        chat_id,
                                        "Send a meal description after /meal, including "
                                        "the amount when you can. Example: /meal 2 eggs "
                                        "and 2 slices of toast.",
                                    )
                                elif nutrition_extraction_failed:
                                    if nutrition_correction_id is not None:
                                        _handle_nutrition_correction(
                                            session,
                                            user_id,
                                            chat_id,
                                            nutrition_correction_id,
                                            None,
                                        )
                                    else:
                                        _add_text_outbox(
                                            session,
                                            user_id,
                                            chat_id,
                                            "I couldn't estimate that meal right now. "
                                            "Please try again.",
                                        )
                                elif nutrition_extraction is not None:
                                    if nutrition_correction_id is not None:
                                        _handle_nutrition_correction(
                                            session,
                                            user_id,
                                            chat_id,
                                            nutrition_correction_id,
                                            nutrition_extraction,
                                        )
                                    else:
                                        _handle_nutrition_message(
                                            session,
                                            user_id,
                                            chat_id,
                                            nutrition_extraction,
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
                                "For privacy, send workout or meal details in a private chat with RNR.",
                            )
                        elif active_workout_target is not None:
                            active_id, active_exercises, current_exercise, expired = (
                                active_workout_target
                            )
                            _handle_active_workout_set(
                                session,
                                user_id,
                                chat_id,
                                active_id,
                                active_exercises,
                                current_exercise,
                                expired,
                                active_set_batch,
                                active_set_extraction_failed,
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


def _recent_workouts_reply(
    session: Session, user_id: UUID
) -> tuple[str, dict[str, object] | None]:
    workouts = list(
        session.scalars(
            select(WorkoutSession)
            .where(WorkoutSession.user_id == user_id)
            .order_by(WorkoutSession.created_at.desc())
            .limit(RECENT_WORKOUT_LIMIT)
        )
    )
    if not workouts:
        return "No workouts saved yet. Log a workout and confirm it to see it here.", None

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
    for workout_index, workout in enumerate(workouts, start=1):
        logged_at = workout.started_at or workout.created_at
        lines = [f"Workout {workout_index} - {logged_at:%Y-%m-%d}"]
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
    displayed_workouts: list[WorkoutSession] = []
    for block in blocks:
        separator = "\n\n" if displayed else ""
        if len(reply) + len(separator) + len(block) > WORKOUT_HISTORY_MESSAGE_LIMIT:
            break
        reply += separator + block
        displayed_workouts.append(workouts[displayed])
        displayed += 1
    omitted = len(blocks) - displayed
    if omitted:
        reply += f"\n\n{omitted} older workout(s) omitted to fit this message."
    reply_markup = (
        {
            "inline_keyboard": [
                [
                    {
                        "text": f"Edit #{index}",
                        "callback_data": f"workout:edit:{workout.id}",
                    },
                    {
                        "text": f"Delete #{index}",
                        "callback_data": f"workout:delete:{workout.id}",
                    },
                ]
                for index, workout in enumerate(displayed_workouts, start=1)
            ]
        }
        if displayed_workouts
        else None
    )
    return reply, reply_markup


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
    sets_by_session: dict[UUID, list[WorkoutSet]] = defaultdict(list)
    workout_ids = [workout.id for workout in workouts]
    if workout_ids:
        for workout_set in session.scalars(
            select(WorkoutSet)
            .where(WorkoutSet.session_id.in_(workout_ids))
            .order_by(WorkoutSet.session_id, WorkoutSet.exercise, WorkoutSet.set_number)
        ):
            sets_by_session[workout_set.session_id].append(workout_set)

    current_workouts = 0
    previous_workouts = 0
    current_sets = 0
    previous_sets = 0
    exercise_sets: dict[str, list[WorkoutSet]] = defaultdict(list)
    exercise_names: dict[str, str] = {}
    exercise_splits: dict[str, str] = {}
    split_totals: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0])
    for workout in workouts:
        logged_at = workout.started_at or workout.created_at
        if logged_at.tzinfo is None:
            logged_at = logged_at.replace(tzinfo=UTC)
        logged_day = logged_at.date()
        sessions_by_day[logged_day] += 1
        workout_sets = sets_by_session[workout.id]
        set_count = len(workout_sets)
        if logged_day >= current_start.date():
            current_workouts += 1
            current_sets += set_count
            for workout_set in workout_sets:
                exercise_key = workout_set.exercise.casefold().strip()
                exercise_names.setdefault(exercise_key, workout_set.exercise.strip())
                split = classify_exercise(workout_set.exercise)
                exercise_splits[exercise_key] = split
                exercise_sets[exercise_key].append(workout_set)
                split_totals[split][0] += 1
                if workout_set.reps is None:
                    split_totals[split][2] += 1
                else:
                    split_totals[split][1] += workout_set.reps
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

    lines.extend(["", "Split totals:"])
    for split in ("Upper body", "Lower body", "Unclassified"):
        set_count, rep_count, missing_rep_count = split_totals[split]
        lines.append(
            f"{split}: {_format_set_and_rep_count(set_count, rep_count, missing_rep_count)}"
        )

    exercise_lines = [
        _format_exercise_summary(
            exercise_names[key],
            exercise_sets[key],
            exercise_splits[key],
        )
        for key in sorted(exercise_sets)
    ]
    lines.extend(["", "Exercise breakdown:"])
    omitted_exercises = 0
    for exercise_line in exercise_lines:
        if len("\n".join([*lines, exercise_line])) + 90 > SUMMARY_MESSAGE_LIMIT:
            omitted_exercises += 1
        else:
            lines.append(exercise_line)
    if not exercise_lines:
        lines.append("No exercises recorded during this period.")
    if omitted_exercises:
        lines.append(
            f"{omitted_exercises} exercise(s) omitted to fit this Telegram message."
        )
    return "\n".join(lines)


def _nutrition_summary_reply(session: Session, user_id: UUID) -> str:
    today = datetime.now(UTC).date()
    day_start = datetime(today.year, today.month, today.day, tzinfo=UTC)
    day_end = day_start + timedelta(days=1)
    meals = list(
        session.scalars(
            select(NutritionLog)
            .where(
                NutritionLog.user_id == user_id,
                NutritionLog.consumed_at >= day_start,
                NutritionLog.consumed_at < day_end,
            )
            .order_by(NutritionLog.consumed_at, NutritionLog.created_at)
        )
    )
    if not meals:
        return (
            "No meals recorded today (UTC). Send /meal followed by the food and "
            "amount to log one."
        )

    totals = {
        "calories": _nutrition_total(
            [meal.calories for meal in meals], "kcal"
        ),
        "protein": _nutrition_total(
            [meal.protein_grams for meal in meals], "g"
        ),
        "carbohydrates": _nutrition_total(
            [meal.carbohydrates_grams for meal in meals], "g"
        ),
        "fat": _nutrition_total([meal.fat_grams for meal in meals], "g"),
        "fiber": _nutrition_total([meal.fiber_grams for meal in meals], "g"),
    }
    lines = [
        "Today's nutrition (UTC; estimated)",
        f"Meals: {len(meals)}",
        "Totals: "
        f"calories {totals['calories']}, "
        f"protein {totals['protein']}, "
        f"carbohydrates {totals['carbohydrates']}, "
        f"fat {totals['fat']}, "
        f"fiber {totals['fiber']}",
        "",
        "Meals:",
    ]
    shown = 0
    for meal in meals:
        logged_at = meal.consumed_at
        if logged_at is not None and logged_at.tzinfo is None:
            logged_at = logged_at.replace(tzinfo=UTC)
        elif logged_at is not None:
            logged_at = logged_at.astimezone(UTC)
        time_text = logged_at.strftime("%H:%M") if logged_at is not None else "time unknown"
        description = meal.description or "Meal details unavailable"
        line = (
            f"{time_text} - {description}: "
            f"{_nutrition_amount(meal.calories, 'kcal')}, "
            f"P {_nutrition_amount(meal.protein_grams, 'g')}, "
            f"C {_nutrition_amount(meal.carbohydrates_grams, 'g')}, "
            f"F {_nutrition_amount(meal.fat_grams, 'g')}, "
            f"fiber {_nutrition_amount(meal.fiber_grams, 'g')}"
        )
        candidate = "\n".join([*lines, line])
        if len(candidate) + 100 > SUMMARY_MESSAGE_LIMIT:
            break
        lines.append(line)
        shown += 1
    if shown < len(meals):
        lines.append(f"{len(meals) - shown} meal(s) omitted to fit this message.")
    return "\n".join(lines)


def _nutrition_amount(value: float | int | None, unit: str) -> str:
    return f"~{value:g} {unit}" if value is not None else "not recorded"


def _nutrition_total(values: list[float | int | None], unit: str) -> str:
    recorded = [value for value in values if value is not None]
    missing = len(values) - len(recorded)
    if not recorded:
        return "not recorded"
    total = sum(recorded)
    formatted_total = f"~{total:g} {unit}"
    if missing:
        return f"{formatted_total} ({missing} unrecorded)"
    return formatted_total


def _format_set_and_rep_count(
    set_count: int, rep_count: int, missing_rep_count: int
) -> str:
    set_label = "set" if set_count == 1 else "sets"
    rep_label = "rep" if rep_count == 1 else "reps"
    result = f"{set_count} {set_label}, {rep_count} {rep_label}"
    if missing_rep_count:
        result += f" ({missing_rep_count} sets without reps recorded)"
    return result


def _format_exercise_summary(
    name: str,
    workout_sets: list[WorkoutSet],
    split: str,
) -> str:
    rep_count = sum(workout_set.reps or 0 for workout_set in workout_sets)
    missing_rep_count = sum(workout_set.reps is None for workout_set in workout_sets)
    summary = _format_set_and_rep_count(
        len(workout_sets), rep_count, missing_rep_count
    )

    weights_by_unit: dict[str, list[float]] = defaultdict(list)
    unweighted_sets = 0
    for workout_set in workout_sets:
        if workout_set.weight is None:
            unweighted_sets += 1
        else:
            weights_by_unit[workout_set.weight_unit or "unit not recorded"].append(
                workout_set.weight
            )
    weight_details = []
    for unit, values in sorted(weights_by_unit.items()):
        lowest, highest = min(values), max(values)
        weight_range = f"{lowest:g}" if lowest == highest else f"{lowest:g}-{highest:g}"
        weight_details.append(f"{weight_range} {unit}")
    if unweighted_sets:
        weight_details.append(f"no weight recorded for {unweighted_sets} sets")
    if weight_details:
        summary += "; " + ", ".join(weight_details)
    return f"{split}: {name} - {summary}"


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


def _pending_active_workout(
    session: Session, payload: dict[str, object]
) -> tuple[UUID, list[ExerciseDraft], str | None, bool] | None:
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
    active = session.scalar(
        select(ActiveWorkoutSession).where(
            ActiveWorkoutSession.user_id == link.user_id
        )
    )
    if active is None:
        return None
    expired = _is_expired(active.expires_at)
    if expired or not active.exercises:
        return active.id, [], active.current_exercise, expired
    extraction = WorkoutExtraction.model_validate(
        {"status": "workout", "exercises": active.exercises}
    )
    return active.id, extraction.exercises, active.current_exercise, False


def _start_active_workout(
    session: Session,
    user_id: UUID,
    chat_id: str,
) -> None:
    session.scalar(
        select(UserProfile.id).where(UserProfile.id == user_id).with_for_update()
    )
    pending = session.scalar(
        select(WorkoutDraft)
        .where(WorkoutDraft.user_id == user_id)
        .with_for_update()
    )
    if pending is not None and _is_expired(pending.expires_at):
        session.delete(pending)
        session.flush()
        pending = None
    if pending is not None:
        _add_text_outbox(
            session,
            user_id,
            chat_id,
            "You have a workout waiting for confirmation. Confirm or cancel it before starting another.",
        )
        return

    active = session.scalar(
        select(ActiveWorkoutSession)
        .where(ActiveWorkoutSession.user_id == user_id)
        .with_for_update()
    )
    if active is not None and _is_expired(active.expires_at):
        session.delete(active)
        session.flush()
        active = None
    if active is not None:
        _add_text_outbox(
            session,
            user_id,
            chat_id,
            "A workout is already in progress. Log sets, use /endworkout to review and save, "
            "or /cancelworkout to discard it.",
        )
        return

    now = datetime.now(UTC)
    session.add(
        ActiveWorkoutSession(
            user_id=user_id,
            exercises=[],
            current_exercise=None,
            started_at=now,
            expires_at=now + ACTIVE_WORKOUT_TTL,
        )
    )
    _add_text_outbox(
        session,
        user_id,
        chat_id,
        "Workout started. Send each set as a message, for example "
        "'Deadlift 8 reps 80 kg'. Later sets can omit the exercise name "
        "(for example '6 reps 100 kg'). Use /endworkout to review and confirm "
        "the full workout, or /cancelworkout to discard it. Sessions expire after 8 hours.",
    )


def _cancel_active_workout(
    session: Session,
    user_id: UUID,
    chat_id: str,
) -> None:
    session.scalar(
        select(UserProfile.id).where(UserProfile.id == user_id).with_for_update()
    )
    active = session.scalar(
        select(ActiveWorkoutSession)
        .where(ActiveWorkoutSession.user_id == user_id)
        .with_for_update()
    )
    if active is None:
        reply = "There is no workout session in progress."
    elif _is_expired(active.expires_at):
        session.delete(active)
        reply = "That workout session expired. Nothing was saved."
    else:
        session.delete(active)
        reply = "Workout session canceled. Nothing was saved."
    _add_text_outbox(session, user_id, chat_id, reply)


def _end_active_workout(
    session: Session,
    user_id: UUID,
    chat_id: str,
) -> None:
    session.scalar(
        select(UserProfile.id).where(UserProfile.id == user_id).with_for_update()
    )
    active = session.scalar(
        select(ActiveWorkoutSession)
        .where(ActiveWorkoutSession.user_id == user_id)
        .with_for_update()
    )
    if active is None:
        _add_text_outbox(session, user_id, chat_id, "There is no workout session in progress.")
        return
    if _is_expired(active.expires_at):
        session.delete(active)
        _add_text_outbox(
            session, user_id, chat_id, "That workout session expired. Nothing was saved."
        )
        return
    if not active.exercises:
        session.delete(active)
        _add_text_outbox(
            session,
            user_id,
            chat_id,
            "No sets were recorded, so the empty workout session was discarded.",
        )
        return

    pending = session.scalar(
        select(WorkoutDraft)
        .where(WorkoutDraft.user_id == user_id)
        .with_for_update()
    )
    if pending is not None:
        _add_text_outbox(
            session,
            user_id,
            chat_id,
            "You already have a workout waiting for confirmation. Handle it before ending this session.",
        )
        return

    now = datetime.now(UTC)
    workout = WorkoutExtraction.model_validate(
        {"status": "workout", "exercises": active.exercises}
    )
    draft = WorkoutDraft(
        user_id=user_id,
        exercises=[exercise.model_dump(mode="json") for exercise in workout.exercises],
        started_at=active.started_at,
        ended_at=now,
        expires_at=now + WORKOUT_DRAFT_TTL,
    )
    session.add(draft)
    session.flush()
    session.delete(active)
    _add_text_outbox(
        session,
        user_id,
        chat_id,
        "Workout session complete. Review your sets:\n"
        + format_workout_preview(workout.exercises),
        _workout_reply_markup(draft.id),
    )


def _handle_active_workout_set(
    session: Session,
    user_id: UUID,
    chat_id: str,
    active_id: UUID,
    previous_exercises: list[ExerciseDraft],
    previous_current_exercise: str | None,
    was_expired: bool,
    batch: WorkoutSetBatch | None,
    extraction_failed: bool,
) -> None:
    session.scalar(
        select(UserProfile.id).where(UserProfile.id == user_id).with_for_update()
    )
    active = session.scalar(
        select(ActiveWorkoutSession)
        .where(
            ActiveWorkoutSession.id == active_id,
            ActiveWorkoutSession.user_id == user_id,
        )
        .with_for_update()
    )
    if active is None:
        reply = "There is no active workout session. Nothing was added."
    elif was_expired or _is_expired(active.expires_at):
        session.delete(active)
        reply = "Your workout session expired. Nothing from this message was added or saved."
    elif (
        active.current_exercise != previous_current_exercise
        or active.exercises
        != [exercise.model_dump(mode="json") for exercise in previous_exercises]
    ):
        reply = "Your workout changed while this set was being processed. Please send it again."
    elif extraction_failed or batch is None:
        reply = "I couldn't process that set right now. Nothing was added; please try again."
    elif batch.status == "not_workout":
        reply = (
            "I couldn't identify a completed set. Nothing was added. Send a set like "
            "'Deadlift 8 reps 80 kg' or '6 reps 100 kg'."
        )
    elif batch.status == "needs_clarification":
        reply = (
            "I couldn't confidently identify the exercise, reps, or weight. Nothing was added. "
            "Please clarify the set."
        )
    else:
        grouped: dict[str, ExerciseDraft] = {
            exercise.name.casefold(): exercise for exercise in previous_exercises
        }
        try:
            for entry in batch.entries:
                exercise_key = entry.exercise.casefold()
                existing = grouped.get(exercise_key)
                if existing is None:
                    grouped[exercise_key] = ExerciseDraft(
                        name=entry.exercise,
                        sets=[entry.set],
                    )
                else:
                    grouped[exercise_key] = ExerciseDraft(
                        name=existing.name,
                        sets=[*existing.sets, entry.set],
                    )
            updated = WorkoutExtraction.model_validate(
                {"status": "workout", "exercises": list(grouped.values())}
            )
        except ValidationError:
            reply = (
                "This workout reached its supported limit of 8 exercises or 30 sets. "
                "End the session to review and save it, or cancel it."
            )
        else:
            active.exercises = [
                exercise.model_dump(mode="json") for exercise in updated.exercises
            ]
            active.current_exercise = grouped[batch.entries[-1].exercise.casefold()].name
            active.expires_at = datetime.now(UTC) + ACTIVE_WORKOUT_TTL
            set_count = sum(len(exercise.sets) for exercise in updated.exercises)
            exercise_count = len(updated.exercises)
            set_label = "set" if len(batch.entries) == 1 else "sets"
            reply = (
                f"Recorded {len(batch.entries)} {set_label}. "
                f"Session total: {set_count} sets across {exercise_count} "
                f"{'exercise' if exercise_count == 1 else 'exercises'}. "
                "Send another set or use /endworkout to review."
            )
    _add_text_outbox(session, user_id, chat_id, reply)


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


def _nutrition_reply_markup(draft_id: UUID) -> dict[str, object]:
    return {
        "inline_keyboard": [
            [
                {
                    "text": "Confirm & save",
                    "callback_data": f"nutrition:confirm:{draft_id}",
                },
                {
                    "text": "Cancel",
                    "callback_data": f"nutrition:cancel:{draft_id}",
                },
            ]
        ]
    }


def _nutrition_extraction(draft: NutritionDraft) -> NutritionExtraction:
    return NutritionExtraction.model_validate(
        {
            "status": "meal",
            "description": draft.description,
            "calories": draft.calories,
            "protein_grams": draft.protein_grams,
            "carbohydrates_grams": draft.carbohydrates_grams,
            "fat_grams": draft.fat_grams,
            "fiber_grams": draft.fiber_grams,
        }
    )


def _pending_nutrition_correction(
    session: Session, payload: dict[str, object]
) -> tuple[UUID, NutritionExtraction] | None:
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
        select(NutritionDraft).where(NutritionDraft.user_id == link.user_id)
    )
    if draft is None or _is_expired(draft.expires_at):
        return None
    return draft.id, _nutrition_extraction(draft)


def _handle_nutrition_message(
    session: Session,
    user_id: UUID,
    chat_id: str,
    extraction: NutritionExtraction,
) -> None:
    if extraction.status == "not_meal":
        _add_text_outbox(
            session,
            user_id,
            chat_id,
            "I couldn't identify a meal. Nothing was saved. Send /meal with the foods "
            "and amounts, for example: /meal 2 eggs and 2 slices of toast.",
        )
        return
    if extraction.status == "needs_clarification":
        _add_text_outbox(
            session,
            user_id,
            chat_id,
            "I need clearer food or portion details to estimate this responsibly. "
            "Nothing was saved. Please send /meal with the foods and amounts.",
        )
        return

    session.scalar(select(UserProfile.id).where(UserProfile.id == user_id).with_for_update())
    draft = session.scalar(
        select(NutritionDraft)
        .where(NutritionDraft.user_id == user_id)
        .with_for_update()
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
            "You already have a meal estimate waiting for confirmation. Use its buttons "
            "or send /meal followed by a correction.",
        )
        return

    assert extraction.description is not None
    assert extraction.calories is not None
    assert extraction.protein_grams is not None
    assert extraction.carbohydrates_grams is not None
    assert extraction.fat_grams is not None
    assert extraction.fiber_grams is not None
    draft = NutritionDraft(
        user_id=user_id,
        description=extraction.description,
        calories=extraction.calories,
        protein_grams=extraction.protein_grams,
        carbohydrates_grams=extraction.carbohydrates_grams,
        fat_grams=extraction.fat_grams,
        fiber_grams=extraction.fiber_grams,
        expires_at=datetime.now(UTC) + WORKOUT_DRAFT_TTL,
    )
    session.add(draft)
    session.flush()
    _add_text_outbox(
        session,
        user_id,
        chat_id,
        nutrition_preview(extraction),
        _nutrition_reply_markup(draft.id),
    )


def _handle_nutrition_correction(
    session: Session,
    user_id: UUID,
    chat_id: str,
    draft_id: UUID,
    extraction: NutritionExtraction | None,
) -> None:
    draft = session.scalar(
        select(NutritionDraft)
        .where(NutritionDraft.id == draft_id, NutritionDraft.user_id == user_id)
        .with_for_update()
    )
    if draft is None:
        reply = "That meal estimate is no longer active. Send /meal again to start a new draft."
    elif _is_expired(draft.expires_at):
        session.delete(draft)
        reply = "That meal estimate expired. Nothing was changed or saved."
    elif extraction is None:
        reply = "I couldn't process that correction right now. Your estimate is unchanged; please try again."
    elif extraction.status == "not_meal":
        reply = "I couldn't identify a meal correction. Your estimate is unchanged; send a correction or use its buttons."
    elif extraction.status == "needs_clarification":
        reply = (
            "I couldn't confidently apply that correction. Your estimate is unchanged. "
            "Please clarify the food or portion."
        )
    else:
        assert extraction.description is not None
        assert extraction.calories is not None
        assert extraction.protein_grams is not None
        assert extraction.carbohydrates_grams is not None
        assert extraction.fat_grams is not None
        assert extraction.fiber_grams is not None
        updated_draft = NutritionDraft(
            id=uuid4(),
            user_id=user_id,
            description=extraction.description,
            calories=extraction.calories,
            protein_grams=extraction.protein_grams,
            carbohydrates_grams=extraction.carbohydrates_grams,
            fat_grams=extraction.fat_grams,
            fiber_grams=extraction.fiber_grams,
            created_at=draft.created_at,
            expires_at=draft.expires_at,
        )
        session.delete(draft)
        session.flush()
        session.add(updated_draft)
        session.flush()
        _add_text_outbox(
            session,
            user_id,
            chat_id,
            nutrition_preview(extraction, updated=True),
            _nutrition_reply_markup(updated_draft.id),
        )
        return
    _add_text_outbox(session, user_id, chat_id, reply)


def _handle_nutrition_callback(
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
    is_private_chat = isinstance(chat, dict) and chat.get("type") == "private"
    chat_id = chat.get("id") if isinstance(chat, dict) else None
    message_id = callback_message.get("message_id") if isinstance(callback_message, dict) else None
    if isinstance(chat_id, bool) or not isinstance(chat_id, (int, str)):
        chat_id = None
    chat_id = str(chat_id) if chat_id is not None else None
    if isinstance(message_id, bool) or not isinstance(message_id, int):
        message_id = None

    parts = data.split(":") if isinstance(data, str) else []
    action = parts[1] if len(parts) == 3 and parts[0] == "nutrition" else None
    try:
        target_id = UUID(parts[2]) if len(parts) == 3 else None
    except ValueError:
        target_id = None

    feedback = "This meal action is invalid."
    if not is_private_chat:
        feedback = "For privacy, meal actions are only available in your private chat with RNR."
    elif action in ("confirm", "cancel") and target_id is not None:
        draft = session.scalar(
            select(NutritionDraft)
            .where(NutritionDraft.id == target_id, NutritionDraft.user_id == user_id)
            .with_for_update()
        )
        if draft is None:
            feedback = "This meal estimate expired or was already handled."
        elif _is_expired(draft.expires_at):
            session.delete(draft)
            feedback = "This meal estimate expired. Nothing was saved."
        elif action == "cancel":
            session.delete(draft)
            feedback = "Meal canceled. Nothing was saved."
        else:
            session.add(
                NutritionLog(
                    user_id=user_id,
                    consumed_at=draft.created_at,
                    description=draft.description,
                    calories=draft.calories,
                    protein_grams=draft.protein_grams,
                    carbohydrates_grams=draft.carbohydrates_grams,
                    fat_grams=draft.fat_grams,
                    fiber_grams=draft.fiber_grams,
                )
            )
            session.delete(draft)
            feedback = "Meal saved with approximate nutrition estimates."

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
                    "chat_id": chat_id,
                    "message_id": message_id,
                },
            )
        )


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
            "sets, reps, and weights when you can. To log food, use /meal with the "
            "foods and amounts.",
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
        started_at = draft.started_at
        ended_at = draft.ended_at
        target_session_id = draft.target_session_id
        session.delete(draft)
        session.flush()
        updated_draft = WorkoutDraft(
            id=uuid4(),
            user_id=user_id,
            target_session_id=target_session_id,
            exercises=[
                exercise.model_dump(mode="json") for exercise in extraction.exercises
            ],
            created_at=original_created_at,
            expires_at=original_expires_at,
            started_at=started_at,
            ended_at=ended_at,
        )
        session.add(updated_draft)
        session.flush()
        _add_text_outbox(
            session,
            user_id,
            chat_id,
            format_workout_preview(
                extraction.exercises,
                updated=True,
                editing_existing=target_session_id is not None,
            ),
            _workout_reply_markup(updated_draft.id),
        )
        return
    _add_text_outbox(session, user_id, chat_id, reply)


def _start_workout_edit(
    session: Session,
    user_id: UUID,
    chat_id: str,
    workout_id: UUID,
) -> str:
    workout = session.scalar(
        select(WorkoutSession)
        .where(WorkoutSession.id == workout_id, WorkoutSession.user_id == user_id)
        .with_for_update()
    )
    if workout is None:
        return "That workout is no longer available."

    session.scalar(
        select(UserProfile.id)
        .where(UserProfile.id == user_id)
        .with_for_update()
    )
    active_session = session.scalar(
        select(ActiveWorkoutSession)
        .where(ActiveWorkoutSession.user_id == user_id)
        .with_for_update()
    )
    if active_session is not None and _is_expired(active_session.expires_at):
        session.delete(active_session)
        session.flush()
        active_session = None
    if active_session is not None:
        return "Finish or cancel your in-progress workout before editing a saved one."

    pending_draft = session.scalar(
        select(WorkoutDraft).where(WorkoutDraft.user_id == user_id).with_for_update()
    )
    if pending_draft is not None and _is_expired(pending_draft.expires_at):
        session.delete(pending_draft)
        session.flush()
        pending_draft = None
    if pending_draft is not None:
        return "Finish or cancel your pending workout before editing a saved one."

    workout_sets = list(
        session.scalars(
            select(WorkoutSet)
            .where(WorkoutSet.session_id == workout.id)
            .order_by(WorkoutSet.exercise, WorkoutSet.set_number)
        )
    )
    grouped_sets: dict[str, list[dict[str, object]]] = {}
    for workout_set in workout_sets:
        grouped_sets.setdefault(workout_set.exercise, []).append(
            {
                "reps": workout_set.reps,
                "weight": workout_set.weight,
                "weight_unit": workout_set.weight_unit,
            }
        )
    try:
        current_extraction = WorkoutExtraction.model_validate(
            {
                "status": "workout",
                "exercises": [
                    {"name": name, "sets": sets}
                    for name, sets in grouped_sets.items()
                ],
            }
        )
    except ValidationError:
        return "This workout has incomplete set details and can't be edited safely."

    now = datetime.now(UTC)
    draft = WorkoutDraft(
        user_id=user_id,
        target_session_id=workout.id,
        exercises=[
            exercise.model_dump(mode="json")
            for exercise in current_extraction.exercises
        ],
        expires_at=now + WORKOUT_DRAFT_TTL,
    )
    session.add(draft)
    session.flush()
    _add_text_outbox(
        session,
        user_id,
        chat_id,
        "Editing your saved workout. Send a correction in your own words, such as "
        "'Bench press was 42.5 kg, not 40 kg.' The saved workout won't change until "
        "you confirm the updated preview.",
        {
            "inline_keyboard": [
                [
                    {
                        "text": "Cancel edit",
                        "callback_data": f"workout:cancel:{draft.id}",
                    }
                ]
            ]
        },
    )
    return "Edit started. Send a correction or cancel from the message."


def _request_workout_delete(
    session: Session,
    user_id: UUID,
    chat_id: str,
    workout_id: UUID,
) -> str:
    workout = session.scalar(
        select(WorkoutSession).where(
            WorkoutSession.id == workout_id,
            WorkoutSession.user_id == user_id,
        )
    )
    if workout is None:
        return "That workout is no longer available."
    logged_at = workout.started_at or workout.created_at
    _add_text_outbox(
        session,
        user_id,
        chat_id,
        f"Delete the workout from {logged_at:%Y-%m-%d}? This cannot be undone.",
        {
            "inline_keyboard": [
                [
                    {
                        "text": "Delete permanently",
                        "callback_data": f"workout:delete_confirm:{workout.id}",
                    },
                    {
                        "text": "Keep workout",
                        "callback_data": f"workout:delete_cancel:{workout.id}",
                    },
                ]
            ]
        },
    )
    return "Please confirm deletion in the chat."


def _delete_workout(
    session: Session,
    user_id: UUID,
    workout_id: UUID,
) -> str:
    workout = session.scalar(
        select(WorkoutSession)
        .where(WorkoutSession.id == workout_id, WorkoutSession.user_id == user_id)
        .with_for_update()
    )
    if workout is None:
        return "That workout is no longer available."

    session.execute(
        delete(WorkoutDraft).where(
            WorkoutDraft.user_id == user_id,
            WorkoutDraft.target_session_id == workout.id,
        )
    )
    session.execute(delete(WorkoutSet).where(WorkoutSet.session_id == workout.id))
    session.delete(workout)
    return "Workout deleted."


def _replace_workout_sets(
    session: Session,
    workout: WorkoutSession,
    exercises: list[ExerciseDraft],
) -> None:
    session.execute(delete(WorkoutSet).where(WorkoutSet.session_id == workout.id))
    for exercise in exercises:
        for index, workout_set in enumerate(exercise.sets, start=1):
            session.add(
                WorkoutSet(
                    session_id=workout.id,
                    exercise=exercise.name,
                    set_number=index,
                    reps=workout_set.reps,
                    weight=workout_set.weight,
                    weight_unit=workout_set.weight_unit,
                )
            )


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
    is_private_chat = isinstance(chat, dict) and chat.get("type") == "private"
    chat_id = chat.get("id") if isinstance(chat, dict) else None
    message_id = callback_message.get("message_id") if isinstance(callback_message, dict) else None
    if isinstance(chat_id, bool) or not isinstance(chat_id, (int, str)):
        chat_id = None
    chat_id = str(chat_id) if chat_id is not None else None
    if isinstance(message_id, bool) or not isinstance(message_id, int):
        message_id = None

    parts = data.split(":") if isinstance(data, str) else []
    action = parts[1] if len(parts) == 3 and parts[0] == "workout" else None
    try:
        target_id = UUID(parts[2]) if len(parts) == 3 else None
    except ValueError:
        target_id = None

    feedback = "This workout action is invalid."
    if not is_private_chat:
        feedback = "For privacy, workout actions are only available in your private chat with RNR."
    elif action in ("confirm", "cancel") and target_id is not None:
        draft = session.scalar(
            select(WorkoutDraft)
            .where(WorkoutDraft.id == target_id, WorkoutDraft.user_id == user_id)
            .with_for_update()
        )
        if draft is None:
            feedback = "This workout preview has expired or was already handled."
        elif _is_expired(draft.expires_at):
            session.delete(draft)
            feedback = (
                "This workout edit expired. The saved workout is unchanged."
                if draft.target_session_id is not None
                else "This workout preview expired. Nothing was saved."
            )
        elif action == "cancel":
            is_edit = draft.target_session_id is not None
            session.delete(draft)
            feedback = (
                "Edit canceled. The saved workout is unchanged."
                if is_edit
                else "Canceled. Nothing was saved."
            )
        elif draft.target_session_id is not None:
            workout = session.scalar(
                select(WorkoutSession)
                .where(
                    WorkoutSession.id == draft.target_session_id,
                    WorkoutSession.user_id == user_id,
                )
                .with_for_update()
            )
            if workout is None:
                session.delete(draft)
                feedback = "The saved workout no longer exists; nothing was changed."
            else:
                extraction = WorkoutExtraction.model_validate(
                    {"status": "workout", "exercises": draft.exercises}
                )
                _replace_workout_sets(session, workout, extraction.exercises)
                session.delete(draft)
                feedback = "Workout updated."
        else:
            workout = WorkoutSession(
                user_id=user_id,
                started_at=draft.started_at or draft.created_at,
                ended_at=draft.ended_at,
            )
            session.add(workout)
            session.flush()
            extraction = WorkoutExtraction.model_validate(
                {"status": "workout", "exercises": draft.exercises}
            )
            _replace_workout_sets(session, workout, extraction.exercises)
            session.delete(draft)
            feedback = "Workout saved."
    elif action == "edit" and target_id is not None and chat_id is not None:
        feedback = _start_workout_edit(session, user_id, chat_id, target_id)
    elif action == "delete" and target_id is not None and chat_id is not None:
        feedback = _request_workout_delete(session, user_id, chat_id, target_id)
    elif action == "delete_confirm" and target_id is not None:
        feedback = _delete_workout(session, user_id, target_id)
    elif action == "delete_cancel" and target_id is not None:
        workout = session.scalar(
            select(WorkoutSession).where(
                WorkoutSession.id == target_id,
                WorkoutSession.user_id == user_id,
            )
        )
        feedback = (
            "Deletion canceled. The workout is unchanged."
            if workout is not None
            else "That workout is no longer available."
        )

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