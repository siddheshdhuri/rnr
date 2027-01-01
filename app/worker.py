import logging
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
import math
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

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
    describe_meal_photo,
    extract_nutrition,
    extract_photo_nutrition,
    extract_workout,
    extract_workout_sets,
)
from app.adapters.telegram import (
    TelegramDeliveryError,
    answer_callback_query,
    download_photo,
    remove_inline_keyboard,
    send_message,
)
from app.core.cardio import parse_cardio
from app.core.config import get_settings
from app.core.fasting import as_utc, format_fast_duration, parse_fast_time
from app.core.nutrition import NutritionExtraction, PhotoMealObservation, nutrition_preview
from app.core.nutrition_goals import (
    NutritionGoalInputs,
    NutritionGoalType,
    NutritionTargets,
    calculate_nutrition_targets,
    goal_label,
)
from app.core.reports import nutrition_day, nutrition_meals_by_day
from app.core.reports import nutrition_day_bounds as _nutrition_day_bounds
from app.core.reports import user_timezone as _user_timezone
from app.core.routines import ActiveRoutine, build_active_routine, parse_routine, parse_set
from app.core.workout import (
    ExerciseDraft,
    WorkoutExtraction,
    WorkoutSetBatch,
    WorkoutSetDraft,
    WorkoutSetEntry,
    classify_exercise,
    format_workout_preview,
)
from app.db.models import (
    ActiveWorkoutSession,
    AgentJob,
    CardioActivity,
    CardioDraft,
    ChannelUserLink,
    FastingLog,
    InboundEvent,
    NutritionDraft,
    NutritionGoal,
    NutritionGoalSetup,
    NutritionLog,
    NutritionPhotoSetup,
    OutboxMessage,
    ReusableMeal,
    ReusableMealSetup,
    UserProfile,
    WorkoutDraft,
    WorkoutRoutine,
    WorkoutRoutineSetup,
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
CARDIO_DRAFT_TTL = timedelta(minutes=30)
ACTIVE_WORKOUT_TTL = timedelta(hours=8)
NUTRITION_GOAL_SETUP_TTL = timedelta(hours=24)
NUTRITION_PHOTO_SETUP_TTL = timedelta(minutes=30)
NUTRITION_PHOTO_MAX_ANSWERS = 5
RECENT_WORKOUT_LIMIT = 5
RECENT_NUTRITION_LIMIT = 10
WORKOUT_HISTORY_MESSAGE_LIMIT = 3500
SUMMARY_MESSAGE_LIMIT = 3500
NUTRITION_GOAL_STEPS = (
    "age",
    "equation_sex",
    "height_cm",
    "weight_kg",
    "training_sessions_per_week",
    "average_steps_per_day",
    "goal",
)
NUTRITION_GOAL_PROMPTS = {
    "age": "How old are you in years? This calculator is for adults (18+).",
    "equation_sex": (
        "Which sex marker should the Mifflin-St Jeor equation use: female or male? "
        "This is only the equation's coefficient; reply /cancelgoals if neither fits."
    ),
    "height_cm": "What is your height in centimeters? For example: 175",
    "weight_kg": "What is your current weight in kilograms? For example: 72.5",
    "training_sessions_per_week": (
        "How many training sessions do you usually do per week? Send a number from 0 to 14."
    ),
    "average_steps_per_day": (
        "What is your average daily step count? Send a number from 0 to 50000."
    ),
    "goal": (
        "Choose your primary goal: fat loss, recomp, muscle gain, or endurance."
    ),
}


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
            "Use /routines to create and start reusable workout routines. "
            "Use /startfast, /endfast, and /fasts to track fasting; "
            "/fastgoal sets an optional goal for the active fast. "
            "Use /cardio and /cardios to log and view standalone cardio. "
            "Use /meal to log food, /nutrition to see today's intake, and "
            "/meals to browse or manage saved meals, and "
            "/nutritionweek for a weekly nutrition summary. Use "
            "/nutritiontrends to compare weeks, and /reusable to reuse meals. "
            "/setgoals to propose optional daily targets. "
            "Send a meal photo in private for analysis by DigitalOcean, then "
            "clarify portions with /photo before confirming. "
            "Use /timezone Europe/London to set your local timezone."
        )
    return (
        "Log a full strength workout in one message, or use /startworkout to log "
        "sets as you train. Use /endworkout to review and confirm, or /cancelworkout "
        "to discard the in-progress session. Full-workout previews have Confirm and "
        "Cancel buttons; nothing is saved before confirmation. "
        "Corrections to a pending preview replace it with an updated preview. "
        "Use /meal to log food, /nutrition to see today's intake, and "
        "/meals to browse or manage saved meals, and "
        "/nutritionweek for a weekly nutrition summary. Use "
        "/nutritiontrends to compare weeks, and /reusable to reuse meals. "
        "/setgoals to propose optional daily targets. "
        "Send a meal photo in private for analysis by DigitalOcean, then "
        "clarify portions with /photo before confirming. "
        "Use /timezone Europe/London to set your local timezone. "
        "Use /workouts to view, edit, or delete recent sessions, or /summary "
        "for your weekly activity. Use /routines for reusable workout routines. "
        "Use /startfast, /endfast, and /fasts to track fasting; "
        "/fastgoal sets an optional goal for the active fast. "
        "Use /cardio and /cardios to log and view standalone cardio."
    )


def _message_text(payload: dict[str, object]) -> str | None:
    message = _telegram_message(payload)
    text = message.get("text") if message else None
    return text if isinstance(text, str) else None


def _telegram_photo(payload: dict[str, object]) -> tuple[str, str | None] | None:
    message = _telegram_message(payload)
    photos = message.get("photo") if message else None
    if not isinstance(photos, list) or not photos:
        return None
    photo = photos[-1]
    if not isinstance(photo, dict):
        return None
    file_id = photo.get("file_id")
    caption = message.get("caption") if message else None
    if (
        not isinstance(file_id, str)
        or not file_id
        or (caption is not None and (not isinstance(caption, str) or len(caption) > 1024))
    ):
        return None
    return file_id, caption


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
        UUID, list[ExerciseDraft], str | None, bool, int, list[str]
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
    nutrition_correction_expired = False
    nutrition_goal_setup_target: tuple[UUID, bool] | None = None
    photo_message = _telegram_message(payload)
    has_photo = photo_message is not None and "photo" in photo_message
    photo_observation: PhotoMealObservation | None = None
    photo_failed = False
    photo_blocked = False
    photo_caption: str | None = None
    photo_target: tuple[UUID, str, str | None, list[str], bool] | None = None
    photo_answer = _command_arguments(text) if text and command == "/photo" else ""
    photo_extraction: NutritionExtraction | None = None
    photo_extraction_failed = False
    if has_photo and _message_is_private(payload) and _telegram_identity(payload) is not None:
        with session_factory() as session:
            existing_draft = _pending_nutrition_correction(session, payload)
            existing_photo = _pending_nutrition_photo(session, payload)
        photo_blocked = (
            existing_draft is not None and not existing_draft[2]
        ) or (existing_photo is not None and not existing_photo[4])
        parsed_photo = _telegram_photo(payload)
        settings = get_settings()
        if not photo_blocked:
            if (
                parsed_photo is None
                or settings.vision_api_key is None
                or not settings.vision_model
            ):
                photo_failed = True
            else:
                file_id, photo_caption = parsed_photo
                try:
                    image, mime_type = download_photo(file_id)
                    photo_observation = describe_meal_photo(image, mime_type, photo_caption)
                except (TelegramDeliveryError, NutritionExtractionError) as error:
                    logger.warning("Meal photo analysis failed (%s)", type(error).__name__)
                    photo_failed = True
    elif (
        _telegram_callback(payload) is None
        and _message_is_private(payload)
        and command == "/photo"
        and photo_answer
        and len(photo_answer) <= 1000
    ):
        with session_factory() as session:
            photo_target = _pending_nutrition_photo(session, payload)
        if photo_target is not None:
            _, description, caption, answers, expired = photo_target
            if not expired and len(answers) < NUTRITION_PHOTO_MAX_ANSWERS:
                try:
                    photo_extraction = extract_photo_nutrition(
                        description, caption, [*answers, photo_answer]
                    )
                except NutritionExtractionError:
                    photo_extraction_failed = True
    if (
        _telegram_callback(payload) is None
        and _message_is_private(payload)
        and not has_photo
        and text
        and not _is_command(text)
    ):
        with session_factory() as session:
            nutrition_goal_setup_target = _pending_nutrition_goal_setup(
                session, payload
            )
            if nutrition_goal_setup_target is None:
                active_workout_target = _pending_active_workout(session, payload)

    if (
        _telegram_callback(payload) is None
        and _message_is_private(payload)
        and not has_photo
        and text
        and command == "/meal"
        and meal_description
    ):
        with session_factory() as session:
            correction_target = _pending_nutrition_correction(session, payload)
        if correction_target is not None:
            (
                nutrition_correction_id,
                current_nutrition,
                nutrition_correction_expired,
            ) = correction_target
        if not nutrition_correction_expired:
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
        and not has_photo
        and text
        and not _is_command(text)
        and nutrition_goal_setup_target is None
    ):
        if active_workout_target is not None:
            _, active_exercises, current_exercise, expired, _, planned_names = active_workout_target
            if not expired:
                try:
                    active_set_batch = extract_workout_sets(
                        text,
                        list(dict.fromkeys(
                            [exercise.name for exercise in active_exercises] + planned_names
                        )),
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
            session.execute(
                delete(CardioDraft).where(CardioDraft.expires_at <= datetime.now(UTC))
            )
            session.execute(
                delete(NutritionGoalSetup).where(
                    NutritionGoalSetup.expires_at <= datetime.now(UTC)
                )
            )
            session.execute(
                delete(NutritionPhotoSetup).where(
                    NutritionPhotoSetup.expires_at <= datetime.now(UTC)
                )
            )
            session.execute(
                delete(ReusableMealSetup).where(
                    ReusableMealSetup.expires_at <= datetime.now(UTC)
                )
            )
            session.execute(
                delete(WorkoutRoutineSetup).where(
                    WorkoutRoutineSetup.expires_at <= datetime.now(UTC)
                )
            )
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
                    if isinstance(callback_data, str) and callback_data.startswith("fast:"):
                        _handle_fast_callback(session, user_id, event.payload)
                    elif isinstance(callback_data, str) and callback_data.startswith("cardio:"):
                        _handle_cardio_callback(session, user_id, event.payload)
                    elif isinstance(callback_data, str) and callback_data.startswith(
                        "rt:"
                    ):
                        _handle_routine_callback(session, user_id, event.payload)
                    elif isinstance(callback_data, str) and callback_data.startswith(
                        "nutrition_goals:"
                    ):
                        _handle_nutrition_goal_callback(
                            session, user_id, event.payload
                        )
                    elif isinstance(callback_data, str) and callback_data.startswith(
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
                        if has_photo:
                            if not _message_is_private(event.payload):
                                _add_text_outbox(
                                    session, user_id, chat_id,
                                    "For privacy, send meal photos in a private chat with RNR.",
                                )
                            elif photo_blocked:
                                _add_text_outbox(
                                    session, user_id, chat_id,
                                    "Finish or cancel your pending meal or photo before sending another photo.",
                                )
                            elif photo_failed or photo_observation is None:
                                _add_text_outbox(
                                    session, user_id, chat_id,
                                    "I couldn't analyze that photo. Photo analysis may be unavailable "
                                    "or the image may be unsupported. Nothing was saved; try /meal instead.",
                                )
                            else:
                                _start_nutrition_photo(
                                    session, user_id, chat_id, photo_observation, photo_caption
                                )
                        elif text and _is_command(text):
                            if command in ("/startfast", "/endfast", "/fasts", "/editfast", "/fastgoal"):
                                if not _message_is_private(event.payload):
                                    _add_text_outbox(
                                        session, user_id, chat_id,
                                        "For privacy, manage fasts in a private chat with RNR.",
                                    )
                                else:
                                    _handle_fast_command(
                                        session, user_id, chat_id, command,
                                        _command_arguments(text),
                                    )
                            elif command in ("/cardio", "/cardios", "/editcardio"):
                                if not _message_is_private(event.payload):
                                    _add_text_outbox(
                                        session, user_id, chat_id,
                                        "For privacy, manage cardio in a private chat with RNR.",
                                    )
                                else:
                                    _handle_cardio_command(
                                        session, user_id, chat_id, command,
                                        _command_arguments(text),
                                    )
                            elif command == "/setgoals" and not _message_is_private(
                                event.payload
                            ):
                                _add_text_outbox(
                                    session,
                                    user_id,
                                    chat_id,
                                    "For privacy, set nutrition targets in a private chat with RNR.",
                                )
                            elif command == "/setgoals":
                                _start_nutrition_goal_setup(session, user_id, chat_id)
                            elif command in ("/cancelgoals", "/cleargoals") and not _message_is_private(
                                event.payload
                            ):
                                _add_text_outbox(
                                    session,
                                    user_id,
                                    chat_id,
                                    "For privacy, manage nutrition targets in a private chat with RNR.",
                                )
                            elif command == "/cancelgoals":
                                _cancel_nutrition_goal_setup(session, user_id, chat_id)
                            elif command == "/cleargoals":
                                _clear_nutrition_goals(session, user_id, chat_id)
                            elif command == "/workouts" and not _message_is_private(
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
                            elif command in (
                                "/routines", "/newroutine", "/saveroutine",
                                "/cancelroutine", "/session", "/set", "/editset",
                            ) and not _message_is_private(event.payload):
                                _add_text_outbox(
                                    session, user_id, chat_id,
                                    "For privacy, manage routines and workouts in a private chat with RNR.",
                                )
                            elif command == "/routines":
                                reply, markup = _routine_list(session, user_id)
                                _add_text_outbox(session, user_id, chat_id, reply, markup)
                            elif command == "/newroutine":
                                _create_routine(session, user_id, chat_id, _command_arguments(text))
                            elif command == "/saveroutine":
                                _save_routine_from_workout(
                                    session, user_id, chat_id, _command_arguments(text)
                                )
                            elif command == "/cancelroutine":
                                result = session.execute(delete(WorkoutRoutineSetup).where(
                                    WorkoutRoutineSetup.user_id == user_id
                                ))
                                _add_text_outbox(
                                    session, user_id, chat_id,
                                    "Routine selection canceled." if result.rowcount
                                    else "No workout is waiting to be named.",
                                )
                            elif command == "/session":
                                _show_routine_session(session, user_id, chat_id)
                            elif command in ("/set", "/editset"):
                                _handle_direct_set(
                                    session, user_id, chat_id, _command_arguments(text),
                                    editing=command == "/editset",
                                )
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
                            elif command == "/meals" and not _message_is_private(
                                event.payload
                            ):
                                _add_text_outbox(
                                    session,
                                    user_id,
                                    chat_id,
                                    "For privacy, view or manage saved meals in a private chat with RNR.",
                                )
                            elif command == "/meals":
                                date_argument = _command_arguments(text)
                                try:
                                    selected_date = _parse_meals_date(date_argument)
                                except ValueError:
                                    reply = (
                                        "Use /meals or /meals YYYY-MM-DD with a valid date."
                                    )
                                    reply_markup = None
                                else:
                                    reply, reply_markup = _recent_meals_reply(
                                        session, user_id, selected_date=selected_date
                                    )
                                _add_text_outbox(
                                    session,
                                    user_id,
                                    chat_id,
                                    reply,
                                    reply_markup,
                                )
                            elif command == "/nutritionweek" and not _message_is_private(
                                event.payload
                            ):
                                _add_text_outbox(
                                    session,
                                    user_id,
                                    chat_id,
                                    "For privacy, view weekly nutrition in a private chat with RNR.",
                                )
                            elif command == "/nutritionweek":
                                _add_text_outbox(
                                    session,
                                    user_id,
                                    chat_id,
                                    _weekly_nutrition_reply(session, user_id),
                                )
                            elif command in (
                                "/nutritiontrends", "/reusable", "/savemeal",
                                "/cancelsavemeal",
                            ) and not _message_is_private(event.payload):
                                _add_text_outbox(
                                    session, user_id, chat_id,
                                    "For privacy, manage reusable meals and nutrition trends "
                                    "in a private chat with RNR.",
                                )
                            elif command == "/nutritiontrends":
                                _add_text_outbox(
                                    session, user_id, chat_id,
                                    _nutrition_trends_reply(session, user_id),
                                )
                            elif command == "/reusable":
                                reply, markup = _reusable_meals_reply(session, user_id)
                                _add_text_outbox(session, user_id, chat_id, reply, markup)
                            elif command == "/savemeal":
                                _save_reusable_meal(
                                    session, user_id, chat_id, _command_arguments(text)
                                )
                            elif command == "/cancelsavemeal":
                                result = session.execute(
                                    delete(ReusableMealSetup).where(
                                        ReusableMealSetup.user_id == user_id
                                    )
                                )
                                _add_text_outbox(
                                    session, user_id, chat_id,
                                    "Meal selection canceled." if result.rowcount
                                    else "No meal is waiting to be named.",
                                )
                            elif command == "/timezone" and not _message_is_private(
                                event.payload
                            ):
                                _add_text_outbox(
                                    session,
                                    user_id,
                                    chat_id,
                                    "For privacy, manage your timezone in a private chat with RNR.",
                                )
                            elif command == "/timezone":
                                requested_timezone = _command_arguments(text or "")
                                profile = session.get(UserProfile, user_id)
                                if not requested_timezone:
                                    current_timezone = (
                                        profile.timezone
                                        if profile is not None and profile.timezone
                                        else "UTC (default)"
                                    )
                                    reply = (
                                        f"Your timezone is {current_timezone}. "
                                        "Set it with /timezone Europe/London, using an "
                                        "IANA timezone name."
                                    )
                                else:
                                    try:
                                        validated_timezone = ZoneInfo(requested_timezone)
                                    except (ZoneInfoNotFoundError, ValueError):
                                        reply = (
                                            "I couldn't recognize that timezone. "
                                            "Use an IANA name such as "
                                            "/timezone Europe/London or /timezone UTC. "
                                            "Your current setting was not changed."
                                        )
                                    else:
                                        if profile is None:
                                            reply = (
                                                "I couldn't find your profile, so your "
                                                "timezone was not changed. Please try again."
                                            )
                                        else:
                                            profile.timezone = validated_timezone.key
                                            reply = (
                                                f"Timezone set to {validated_timezone.key}. "
                                                "Use /nutrition to see today's local totals."
                                            )
                                _add_text_outbox(session, user_id, chat_id, reply)
                            elif command in ("/photo", "/cancelphoto") and not _message_is_private(
                                event.payload
                            ):
                                _add_text_outbox(
                                    session, user_id, chat_id,
                                    "For privacy, manage meal photos in a private chat with RNR.",
                                )
                            elif command == "/cancelphoto":
                                _cancel_nutrition_photo(session, user_id, chat_id)
                            elif command == "/photo":
                                if not photo_answer or len(photo_answer) > 1000:
                                    _add_text_outbox(
                                        session, user_id, chat_id,
                                        "After sending a photo, use /photo followed by food, "
                                        "portion, and preparation details (up to 1000 characters).",
                                    )
                                elif photo_target is None:
                                    _add_text_outbox(
                                        session, user_id, chat_id,
                                        "There is no active photo to clarify, or it expired. "
                                        "Send a new meal photo or use /meal.",
                                    )
                                else:
                                    _handle_nutrition_photo_answer(
                                        session, user_id, chat_id, photo_target,
                                        photo_answer, photo_extraction, photo_extraction_failed,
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
                                elif nutrition_correction_id is not None:
                                    _handle_nutrition_correction(
                                        session,
                                        user_id,
                                        chat_id,
                                        nutrition_correction_id,
                                        nutrition_extraction,
                                    )
                                elif nutrition_extraction is not None:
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
                        elif nutrition_goal_setup_target is not None and text is not None:
                            setup_id, expired = nutrition_goal_setup_target
                            _handle_nutrition_goal_setup_answer(
                                session,
                                user_id,
                                chat_id,
                                setup_id,
                                text,
                                expired,
                            )
                        elif active_workout_target is not None:
                            active_id, active_exercises, current_exercise, expired, revision, _ = (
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
                                revision,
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


def _fast_time(value: datetime, timezone: ZoneInfo) -> str:
    return as_utc(value).astimezone(timezone).strftime("%Y-%m-%d %H:%M %Z")


def _handle_fast_command(
    session: Session, user_id: UUID, chat_id: str, command: str, arguments: str
) -> None:
    timezone, configured, _ = _user_timezone(session, user_id)
    if command == "/endfast" and arguments:
        _add_text_outbox(session, user_id, chat_id, "Use /endfast without arguments.")
        return

    goal_hours = None
    if command in ("/startfast", "/fastgoal") and arguments != "clear":
        if arguments:
            if (
                not arguments.isascii() or not arguments.isdigit()
                or len(arguments) > 3 or not 1 <= int(arguments) <= 168
            ):
                _add_text_outbox(session, user_id, chat_id, "Use a whole number of hours from 1 to 168.")
                return
            goal_hours = int(arguments)
        elif command == "/fastgoal":
            _add_text_outbox(session, user_id, chat_id, "Use /fastgoal HOURS or /fastgoal clear.")
            return
    if command == "/startfast" and arguments == "clear":
        _add_text_outbox(session, user_id, chat_id, "Use /startfast or /startfast HOURS.")
        return

    if command == "/fasts":
        if arguments and (not arguments.isascii() or not arguments.isdigit() or len(arguments) > 6):
            _add_text_outbox(session, user_id, chat_id, "Use /fasts or /fasts followed by a page number.")
            return
        page = int(arguments) if arguments else 1
        if page < 1:
            _add_text_outbox(session, user_id, chat_id, "Page numbers start at 1.")
            return
        active = session.scalar(select(FastingLog).where(
            FastingLog.user_id == user_id, FastingLog.ended_at.is_(None)
        ))
        completed = list(session.scalars(
            select(FastingLog)
            .where(FastingLog.user_id == user_id, FastingLog.ended_at.is_not(None))
            .order_by(FastingLog.started_at.desc(), FastingLog.id.desc())
            .offset((page - 1) * 5)
            .limit(6)
        ))
        has_more = len(completed) > 5
        completed = completed[:5]
        lines = [f"Fasts, page {page} (times in {timezone.key})"]
        if not configured:
            lines.append("Set your timezone with /timezone.")
        entries = ([active] if active else []) + completed
        if not entries:
            lines.append("No fasts on this page." if page > 1 else "No fasts recorded. Use /startfast to start one.")
        buttons = []
        now = datetime.now(UTC)
        for fast in entries:
            end = fast.ended_at or now
            status = "Active" if fast.ended_at is None else "Completed"
            lines.append(
                f"\n{status}: {_fast_time(fast.started_at, timezone)}"
                + (f" to {_fast_time(fast.ended_at, timezone)}" if fast.ended_at else "")
                + f"\nDuration: {format_fast_duration(fast.started_at, end)}"
                + (f"\nGoal: {fast.goal_hours}h" if fast.ended_at is None and fast.goal_hours is not None else "")
                + f"\nID: {fast.id}"
            )
            if has_more:
                lines.append(f"Older fasts: /fasts {page + 1}")
            if page > 1:
                lines.append(f"Newer fasts: /fasts {page - 1}")
            buttons.append([{
                "text": f"Delete {status.lower()} fast ({_fast_time(fast.started_at, timezone)})",
                "callback_data": f"fast:delete:{fast.id}",
            }])
        lines.append(
            "\nCorrect a time: /editfast ID YYYY-MM-DDTHH:MM"
            " [YYYY-MM-DDTHH:MM]. For completed fasts include both times;"
            " for an active fast include only the start. "
            "Set an optional active goal with /fastgoal HOURS, or remove it with /fastgoal clear."
        )
        _add_text_outbox(
            session, user_id, chat_id, "\n".join(lines),
            {"inline_keyboard": buttons} if buttons else None,
        )
        return

    session.scalar(select(UserProfile.id).where(UserProfile.id == user_id).with_for_update())
    now = datetime.now(UTC)
    if command in ("/startfast", "/endfast", "/fastgoal"):
        active = session.scalar(
            select(FastingLog)
            .where(FastingLog.user_id == user_id, FastingLog.ended_at.is_(None))
            .with_for_update()
        )
        if command == "/startfast":
            if active:
                reply = "You already have an active fast. Use /fasts to view it or /endfast to finish it."
            else:
                session.add(FastingLog(user_id=user_id, started_at=now, goal_hours=goal_hours))
                reply = f"Fast started at {_fast_time(now, timezone)}. Use /endfast when you finish."
                if goal_hours is not None:
                    reply += f" Goal: {goal_hours}h."
                else:
                    reply += " Set an optional goal with /fastgoal HOURS."
        elif active is None:
            reply = "There is no active fast. Use /startfast to start one."
        elif command == "/fastgoal":
            active.goal_hours = goal_hours
            reply = f"Fast goal set to {goal_hours}h." if goal_hours is not None else "Fast goal cleared."
        elif as_utc(active.started_at) > now:
            reply = "This fast starts in the future. Correct it with /editfast before ending it."
        else:
            active.ended_at = now
            active.goal_hours = None
            reply = (
                f"Fast ended at {_fast_time(now, timezone)}. "
                f"Duration: {format_fast_duration(active.started_at, now)}."
            )
        _add_text_outbox(session, user_id, chat_id, reply)
        return

    parts = arguments.split()
    if len(parts) not in (2, 3):
        reply = (
            "Use /editfast ID YYYY-MM-DDTHH:MM [YYYY-MM-DDTHH:MM]. "
            "Get the ID from /fasts; completed fasts require both start and end."
        )
    else:
        try:
            fast_id = UUID(parts[0])
            start = parse_fast_time(parts[1], timezone)
            end = parse_fast_time(parts[2], timezone) if len(parts) == 3 else None
        except ValueError:
            reply = (
                "Invalid ID or time. Use /fasts for the ID and YYYY-MM-DDTHH:MM for times. "
                "For ambiguous daylight-saving times, include an offset, e.g. -04:00; "
                "nonexistent local times cannot be used."
            )
        else:
            fast = session.scalar(
                select(FastingLog)
                .where(FastingLog.id == fast_id, FastingLog.user_id == user_id)
                .with_for_update()
            )
            if fast is None:
                reply = "That fast is not available."
            elif (fast.ended_at is None) != (end is None):
                reply = "Active fasts need a start time only; completed fasts need both start and end."
            elif start > now or (end is not None and end > now):
                reply = "Fast times cannot be in the future. Nothing was changed."
            elif end is not None and end < start:
                reply = "The end must not be before the start. Nothing was changed."
            else:
                fast.started_at = start
                fast.ended_at = end
                reply = "Fast times updated. Use /fasts to review them."
    _add_text_outbox(session, user_id, chat_id, reply)


def _handle_fast_callback(session: Session, user_id: UUID, payload: dict[str, object]) -> None:
    callback = _telegram_callback(payload)
    if callback is None or not isinstance(callback.get("id"), str):
        return
    callback_id = callback["id"]
    message = callback.get("message")
    chat = message.get("chat") if isinstance(message, dict) else None
    chat_id = chat.get("id") if isinstance(chat, dict) else None
    message_id = message.get("message_id") if isinstance(message, dict) else None
    data = callback.get("data")
    parts = data.split(":") if isinstance(data, str) else []
    try:
        fast_id = UUID(parts[2]) if len(parts) == 3 else None
    except ValueError:
        fast_id = None
    action = parts[1] if len(parts) == 3 and parts[0] == "fast" else ""
    feedback = "This fasting action is invalid."
    if not isinstance(chat, dict) or chat.get("type") != "private":
        feedback = "For privacy, manage fasts in a private chat with RNR."
    elif fast_id is not None and action in ("delete", "confirm", "cancel"):
        session.scalar(select(UserProfile.id).where(UserProfile.id == user_id).with_for_update())
        fast = session.scalar(
            select(FastingLog)
            .where(FastingLog.id == fast_id, FastingLog.user_id == user_id)
            .with_for_update()
        )
        if fast is None:
            feedback = "That fast is no longer available."
        elif action == "delete" and isinstance(chat_id, (int, str)) and not isinstance(chat_id, bool):
            timezone, _, _ = _user_timezone(session, user_id)
            _add_text_outbox(
                session, user_id, str(chat_id),
                f"Delete the fast started {_fast_time(fast.started_at, timezone)}? This cannot be undone.",
                {"inline_keyboard": [[
                    {"text": "Delete permanently", "callback_data": f"fast:confirm:{fast.id}"},
                    {"text": "Keep fast", "callback_data": f"fast:cancel:{fast.id}"},
                ]]},
            )
            feedback = "Please confirm deletion in the chat."
        elif action == "confirm":
            session.delete(fast)
            feedback = "Fast deleted."
        elif action == "cancel":
            feedback = "Deletion canceled. The fast is unchanged."
    session.add(OutboxMessage(
        user_id=user_id, provider="telegram",
        payload={"action": "answer_callback_query", "callback_query_id": callback_id, "text": feedback},
    ))
    if (
        isinstance(chat_id, (str, int)) and not isinstance(chat_id, bool)
        and isinstance(message_id, int) and not isinstance(message_id, bool)
    ):
        session.add(OutboxMessage(
            user_id=user_id, provider="telegram",
            payload={"action": "remove_inline_keyboard", "chat_id": str(chat_id), "message_id": message_id},
        ))


def _cardio_description(item: CardioActivity | CardioDraft, timezone: ZoneInfo) -> str:
    distance = "not recorded" if item.distance is None else f"{item.distance:g} {item.distance_unit}"
    if item.occurred_at is not None:
        when = f"Activity time: {_fast_time(item.occurred_at, timezone)}"
    elif isinstance(item, CardioActivity):
        when = f"Saved: {_fast_time(item.created_at, timezone)} (activity time not recorded)"
    else:
        when = (
            "Time: original save time (activity time not recorded)"
            if item.target_id else "Time: save time (activity time not recorded)"
        )
    return f"{item.activity} · {item.duration_minutes} min · distance: {distance}\n{when}"


def _handle_cardio_command(
    session: Session, user_id: UUID, chat_id: str, command: str, arguments: str
) -> None:
    timezone, configured, _ = _user_timezone(session, user_id)
    if command == "/cardios":
        if arguments and (not arguments.isascii() or not arguments.isdigit() or len(arguments) > 6):
            _add_text_outbox(session, user_id, chat_id, "Use /cardios or /cardios PAGE.")
            return
        page = int(arguments) if arguments else 1
        if page < 1:
            _add_text_outbox(session, user_id, chat_id, "Page numbers start at 1.")
            return
        items = list(session.scalars(
            select(CardioActivity).where(CardioActivity.user_id == user_id)
            .order_by(func.coalesce(CardioActivity.occurred_at, CardioActivity.created_at).desc(),
                      CardioActivity.id.desc())
            .offset((page - 1) * 5).limit(6)
        ))
        lines = [f"Cardio, page {page} (times in {timezone.key})"]
        if not configured:
            lines.append("Set your timezone with /timezone.")
        if not items:
            lines.append("No cardio on this page." if page > 1 else "No cardio saved yet. Use /cardio to log one.")
        buttons = []
        for item in items[:5]:
            lines.append(f"\n{_cardio_description(item, timezone)}\nID: {item.id}")
            buttons.append([{
                "text": f"Delete {item.activity[:30]}",
                "callback_data": f"cardio:delete:{item.id.hex}",
            }])
        if len(items) > 5:
            lines.append(f"Older entries: /cardios {page + 1}")
        if page > 1:
            lines.append(f"Newer entries: /cardios {page - 1}")
        lines.append("\nEdit: /editcardio ID activity 20 min [2 km] [@YYYY-MM-DDTHH:MM].")
        _add_text_outbox(
            session, user_id, chat_id, "\n".join(lines),
            {"inline_keyboard": buttons} if buttons else None,
        )
        return

    target_id = None
    if command == "/editcardio":
        parts = arguments.split(maxsplit=1)
        try:
            target_id = UUID(parts[0]) if len(parts) == 2 else None
        except ValueError:
            target_id = None
        if target_id is None:
            _add_text_outbox(session, user_id, chat_id, "Use /editcardio ID activity 20 min [2 km]. Get the ID from /cardios.")
            return
        arguments = parts[1]
    try:
        entry = parse_cardio(arguments)
        if entry.time_spec is None or entry.time_spec.lower() == "saved":
            occurred_at = None
        else:
            occurred_at = parse_fast_time(entry.time_spec, timezone)
            if occurred_at > datetime.now(UTC):
                raise ValueError("Activity time is in the future")
    except ValueError:
        usage = (
            "/editcardio ID treadmill 20 min [2 km] [@YYYY-MM-DDTHH:MM]"
            if command == "/editcardio"
            else "/cardio treadmill 20 min [2 km] [@YYYY-MM-DDTHH:MM]"
        )
        _add_text_outbox(
            session, user_id, chat_id,
            f"Use {usage}. "
            "Duration must be 1–1440 whole minutes; distance must be 0–10000 km or mi. "
            "Times must not be in the future; ambiguous local times need a UTC offset.",
        )
        return

    session.scalar(select(UserProfile.id).where(UserProfile.id == user_id).with_for_update())
    target = None
    if target_id is not None:
        target = session.scalar(
            select(CardioActivity)
            .where(CardioActivity.id == target_id, CardioActivity.user_id == user_id)
            .with_for_update()
        )
        if target is None:
            _add_text_outbox(session, user_id, chat_id, "That cardio entry is not available.")
            return
        if entry.time_spec is None:
            occurred_at = target.occurred_at

    session.execute(delete(CardioDraft).where(CardioDraft.user_id == user_id))
    draft = CardioDraft(
        user_id=user_id, target_id=target_id, activity=entry.activity,
        duration_minutes=entry.duration_minutes, distance=entry.distance,
        distance_unit=entry.distance_unit, occurred_at=occurred_at,
        expires_at=datetime.now(UTC) + CARDIO_DRAFT_TTL,
    )
    session.add(draft)
    session.flush()
    _add_text_outbox(
        session, user_id, chat_id,
        ("Review cardio edit:\n" if target else "Review cardio:\n")
        + _cardio_description(draft, timezone)
        + "\nConfirm to save; cancel to discard this preview."
        + ("" if configured else "\nSet your timezone with /timezone."),
        {"inline_keyboard": [[
            {"text": "Confirm", "callback_data": f"cardio:save:{draft.id.hex}"},
            {"text": "Cancel", "callback_data": f"cardio:cancel:{draft.id.hex}"},
        ]]},
    )


def _handle_cardio_callback(session: Session, user_id: UUID, payload: dict[str, object]) -> None:
    callback = _telegram_callback(payload)
    if callback is None or not isinstance(callback.get("id"), str):
        return
    callback_id = callback["id"]
    message = callback.get("message")
    chat = message.get("chat") if isinstance(message, dict) else None
    chat_id = chat.get("id") if isinstance(chat, dict) else None
    message_id = message.get("message_id") if isinstance(message, dict) else None
    data = callback.get("data")
    parts = data.split(":") if isinstance(data, str) else []
    try:
        target_id = UUID(parts[2]) if len(parts) == 3 else None
    except ValueError:
        target_id = None
    action = parts[1] if len(parts) == 3 and parts[0] == "cardio" else ""
    feedback = "This cardio action is invalid."
    if not isinstance(chat, dict) or chat.get("type") != "private":
        feedback = "For privacy, manage cardio in a private chat with RNR."
    elif target_id is not None and action in ("save", "cancel", "delete", "remove", "keep"):
        session.scalar(select(UserProfile.id).where(UserProfile.id == user_id).with_for_update())
        if action in ("save", "cancel"):
            draft = session.scalar(
                select(CardioDraft).where(CardioDraft.id == target_id, CardioDraft.user_id == user_id)
                .with_for_update()
            )
            if draft is None:
                feedback = "This cardio preview has expired or was already handled."
            elif _is_expired(draft.expires_at):
                session.delete(draft)
                feedback = "This cardio preview expired; nothing was changed."
            elif action == "cancel":
                session.delete(draft)
                feedback = "Cardio preview canceled; nothing was changed."
            else:
                item = None
                if draft.target_id is not None:
                    item = session.scalar(
                        select(CardioActivity)
                        .where(CardioActivity.id == draft.target_id, CardioActivity.user_id == user_id)
                        .with_for_update()
                    )
                if draft.target_id is not None and item is None:
                    feedback = "That cardio entry is no longer available; nothing was changed."
                else:
                    if item is None:
                        item = CardioActivity(user_id=user_id)
                        session.add(item)
                    item.activity = draft.activity
                    item.duration_minutes = draft.duration_minutes
                    item.distance = draft.distance
                    item.distance_unit = draft.distance_unit
                    item.occurred_at = draft.occurred_at
                    feedback = "Cardio updated." if draft.target_id is not None else "Cardio saved."
                session.delete(draft)
        else:
            item = session.scalar(
                select(CardioActivity)
                .where(CardioActivity.id == target_id, CardioActivity.user_id == user_id)
                .with_for_update()
            )
            if item is None:
                feedback = "That cardio entry is no longer available."
            elif action == "delete" and isinstance(chat_id, (int, str)) and not isinstance(chat_id, bool):
                timezone, _, _ = _user_timezone(session, user_id)
                _add_text_outbox(
                    session, user_id, str(chat_id),
                    f"Delete this cardio entry? This cannot be undone.\n{_cardio_description(item, timezone)}",
                    {"inline_keyboard": [[
                        {"text": "Delete permanently", "callback_data": f"cardio:remove:{item.id.hex}"},
                        {"text": "Keep cardio", "callback_data": f"cardio:keep:{item.id.hex}"},
                    ]]},
                )
                feedback = "Please confirm deletion in the chat."
            elif action == "remove":
                session.execute(delete(CardioDraft).where(CardioDraft.target_id == item.id))
                session.delete(item)
                feedback = "Cardio deleted."
            elif action == "keep":
                feedback = "Deletion canceled; cardio is unchanged."
    session.add(OutboxMessage(
        user_id=user_id, provider="telegram",
        payload={"action": "answer_callback_query", "callback_query_id": callback_id, "text": feedback},
    ))
    if (
        isinstance(chat_id, (str, int)) and not isinstance(chat_id, bool)
        and isinstance(message_id, int) and not isinstance(message_id, bool)
    ):
        session.add(OutboxMessage(
            user_id=user_id, provider="telegram",
            payload={"action": "remove_inline_keyboard", "chat_id": str(chat_id), "message_id": message_id},
        ))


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
                    {
                        "text": f"Save routine #{index}",
                        "callback_data": f"rt:save:{workout.id.hex}",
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


def _pending_nutrition_goal_setup(
    session: Session,
    payload: dict[str, object],
) -> tuple[UUID, bool] | None:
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
    setup = session.scalar(
        select(NutritionGoalSetup).where(
            NutritionGoalSetup.user_id == link.user_id
        )
    )
    if setup is None:
        return None
    return setup.id, _is_expired(setup.expires_at)


def _start_nutrition_goal_setup(
    session: Session,
    user_id: UUID,
    chat_id: str,
) -> None:
    session.scalar(
        select(UserProfile.id).where(UserProfile.id == user_id).with_for_update()
    )
    active_workout = session.scalar(
        select(ActiveWorkoutSession)
        .where(ActiveWorkoutSession.user_id == user_id)
        .with_for_update()
    )
    if active_workout is not None and _is_expired(active_workout.expires_at):
        session.delete(active_workout)
        session.flush()
        active_workout = None
    workout_draft = session.scalar(
        select(WorkoutDraft)
        .where(WorkoutDraft.user_id == user_id)
        .with_for_update()
    )
    if workout_draft is not None and _is_expired(workout_draft.expires_at):
        session.delete(workout_draft)
        session.flush()
        workout_draft = None
    if active_workout is not None or workout_draft is not None:
        _add_text_outbox(
            session,
            user_id,
            chat_id,
            "Finish or cancel your workout first, then set nutrition targets.",
        )
        return

    existing_setup = session.scalar(
        select(NutritionGoalSetup)
        .where(NutritionGoalSetup.user_id == user_id)
        .with_for_update()
    )
    if existing_setup is not None:
        session.delete(existing_setup)
        session.flush()
    session.add(
        NutritionGoalSetup(
            user_id=user_id,
            step=NUTRITION_GOAL_STEPS[0],
            answers={},
            expires_at=datetime.now(UTC) + NUTRITION_GOAL_SETUP_TTL,
        )
    )
    _add_text_outbox(
        session,
        user_id,
        chat_id,
        "Let's estimate optional daily nutrition targets. Enter the requested values "
        "in private chat. Your age, sex marker, height, weight, training, and steps are "
        "stored only while this setup is pending and deleted after confirmation or cancel. "
        "They are not kept with your saved targets.\n\n"
        + NUTRITION_GOAL_PROMPTS[NUTRITION_GOAL_STEPS[0]]
        + "\nUse /cancelgoals at any time. Existing targets stay active until you confirm new ones.",
    )


def _parse_nutrition_goal_answer(step: str, text: str) -> object:
    value = text.strip()
    if step == "equation_sex":
        normalized = value.casefold()
        if normalized not in ("female", "male"):
            raise ValueError("Please reply female or male.")
        return normalized
    if step == "goal":
        normalized = " ".join(value.casefold().replace("-", " ").split())
        goal_values: dict[str, NutritionGoalType] = {
            "fat loss": "fat_loss",
            "cut": "fat_loss",
            "recomp": "recomp",
            "maintenance": "recomp",
            "maintenance recomp": "recomp",
            "muscle gain": "muscle_gain",
            "lean bulk": "muscle_gain",
            "bulk": "muscle_gain",
            "endurance": "endurance",
            "performance": "endurance",
        }
        if normalized not in goal_values:
            raise ValueError(
                "Choose fat loss, recomp, muscle gain, or endurance."
            )
        return goal_values[normalized]
    try:
        if step in (
            "age",
            "training_sessions_per_week",
            "average_steps_per_day",
        ):
            parsed: int | float = int(value)
        else:
            parsed = float(value)
    except ValueError:
        raise ValueError("Please send a number in the requested format.") from None
    if isinstance(parsed, float) and not math.isfinite(parsed):
        raise ValueError("Please send a finite number.")
    ranges: dict[str, tuple[float, float]] = {
        "age": (18, 100),
        "height_cm": (130, 230),
        "weight_kg": (35, 300),
        "training_sessions_per_week": (0, 14),
        "average_steps_per_day": (0, 50000),
    }
    minimum, maximum = ranges[step]
    if not minimum <= parsed <= maximum:
        raise ValueError(
            f"Please enter a value from {minimum:g} to {maximum:g}."
        )
    return parsed


def _nutrition_goal_preview(targets: NutritionTargets) -> str:
    adjustment = targets.calorie_adjustment_percent
    adjustment_text = (
        f"{adjustment:+d}% from estimated maintenance"
        if adjustment
        else "maintenance calories"
    )
    message = (
        "Proposed daily nutrition targets (rough estimates):\n"
        f"Goal: {goal_label(targets.goal)}\n"
        f"Estimated maintenance: ~{targets.estimated_maintenance_calories} kcal\n"
        f"Adjustment: {adjustment_text}\n"
        f"Calories: ~{targets.calories} kcal\n"
        f"Protein: ~{targets.protein_grams} g\n"
        f"Carbohydrates: ~{targets.carbohydrates_grams} g\n"
        f"Fat: ~{targets.fat_grams} g\n"
        f"Fiber: ~{targets.fiber_grams} g\n\n"
        "Calculation uses Mifflin-St Jeor plus a broad activity estimate from steps and "
        "weekly sessions (using the higher activity band); carbs are the remaining "
        "calories after protein and fat. "
        "Endurance targets are a baseline and do not account for heavy-day fueling.\n\n"
        "These are approximate starting points, not medical advice. They are not intended "
        "for people under 18, pregnancy or breastfeeding, or people managing a medical "
        "condition or a history of disordered eating. Please consult a qualified clinician "
        "or dietitian in those cases. Nothing changes until you confirm."
    )
    return message


def _nutrition_goal_setup_reply_markup(setup_id: UUID) -> dict[str, object]:
    return {
        "inline_keyboard": [
            [
                {
                    "text": "Use these targets",
                    "callback_data": f"nutrition_goals:confirm:{setup_id}",
                },
                {
                    "text": "Cancel",
                    "callback_data": f"nutrition_goals:cancel:{setup_id}",
                },
            ]
        ]
    }


def _handle_nutrition_goal_setup_answer(
    session: Session,
    user_id: UUID,
    chat_id: str,
    setup_id: UUID,
    text: str,
    was_expired: bool,
) -> None:
    setup = session.scalar(
        select(NutritionGoalSetup)
        .where(
            NutritionGoalSetup.id == setup_id,
            NutritionGoalSetup.user_id == user_id,
        )
        .with_for_update()
    )
    if setup is None:
        reply = (
            "Nutrition-goal setup expired. No targets were changed; use /setgoals to restart."
            if was_expired
            else "Nutrition-goal setup is no longer active. Start again with /setgoals."
        )
    elif was_expired or _is_expired(setup.expires_at):
        session.delete(setup)
        reply = "Nutrition-goal setup expired. No targets were changed; use /setgoals to restart."
    elif setup.step == "confirm":
        reply = "Review the proposed targets and use the buttons, or send /cancelgoals."
    else:
        try:
            answer = _parse_nutrition_goal_answer(setup.step, text)
        except ValueError as error:
            reply = f"{error} {NUTRITION_GOAL_PROMPTS[setup.step]}"
        else:
            answers = {**setup.answers, setup.step: answer}
            current_step_index = NUTRITION_GOAL_STEPS.index(setup.step)
            if current_step_index + 1 < len(NUTRITION_GOAL_STEPS):
                setup.answers = answers
                setup.step = NUTRITION_GOAL_STEPS[current_step_index + 1]
                setup.expires_at = datetime.now(UTC) + NUTRITION_GOAL_SETUP_TTL
                reply = NUTRITION_GOAL_PROMPTS[setup.step]
            else:
                try:
                    inputs = NutritionGoalInputs.model_validate(answers)
                    targets = calculate_nutrition_targets(inputs)
                except ValueError as error:
                    session.delete(setup)
                    reply = (
                        f"{error} No targets were changed. You can continue logging "
                        "nutrition or consult a qualified professional."
                    )
                else:
                    setup.step = "confirm"
                    setup.answers = {
                        "inputs": inputs.model_dump(mode="json"),
                        "targets": targets.model_dump(mode="json"),
                    }
                    setup.expires_at = datetime.now(UTC) + NUTRITION_GOAL_SETUP_TTL
                    _add_text_outbox(
                        session,
                        user_id,
                        chat_id,
                        _nutrition_goal_preview(targets),
                        _nutrition_goal_setup_reply_markup(setup.id),
                    )
                    return
    _add_text_outbox(session, user_id, chat_id, reply)


def _cancel_nutrition_goal_setup(
    session: Session,
    user_id: UUID,
    chat_id: str,
) -> None:
    setup = session.scalar(
        select(NutritionGoalSetup)
        .where(NutritionGoalSetup.user_id == user_id)
        .with_for_update()
    )
    if setup is None:
        reply = "There is no nutrition-goal setup to cancel. Saved targets are unchanged."
    else:
        session.delete(setup)
        reply = "Nutrition-goal setup canceled. Saved targets are unchanged."
    _add_text_outbox(session, user_id, chat_id, reply)


def _clear_nutrition_goals(
    session: Session,
    user_id: UUID,
    chat_id: str,
) -> None:
    session.scalar(
        select(UserProfile.id).where(UserProfile.id == user_id).with_for_update()
    )
    goal = session.scalar(
        select(NutritionGoal)
        .where(NutritionGoal.user_id == user_id)
        .with_for_update()
    )
    setup = session.scalar(
        select(NutritionGoalSetup)
        .where(NutritionGoalSetup.user_id == user_id)
        .with_for_update()
    )
    if goal is not None:
        session.delete(goal)
    if setup is not None:
        session.delete(setup)
    reply = (
        "Nutrition targets and any in-progress setup were cleared."
        if goal is not None or setup is not None
        else "You have no saved nutrition targets."
    )
    _add_text_outbox(session, user_id, chat_id, reply)


def _handle_nutrition_goal_callback(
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
    action = (
        parts[1]
        if len(parts) == 3 and parts[0] == "nutrition_goals"
        else None
    )
    try:
        setup_id = UUID(parts[2]) if len(parts) == 3 else None
    except ValueError:
        setup_id = None

    feedback = "This nutrition-goal action is invalid."
    if not is_private_chat:
        feedback = "For privacy, nutrition-goal actions are only available in your private chat with RNR."
    elif action in ("confirm", "cancel") and setup_id is not None:
        setup = session.scalar(
            select(NutritionGoalSetup)
            .where(
                NutritionGoalSetup.id == setup_id,
                NutritionGoalSetup.user_id == user_id,
            )
            .with_for_update()
        )
        if setup is None:
            feedback = "This nutrition-goal proposal expired or was already handled."
        elif _is_expired(setup.expires_at):
            session.delete(setup)
            feedback = "This nutrition-goal proposal expired. Saved targets are unchanged."
        elif setup.step != "confirm":
            feedback = "This proposal is incomplete. Use /setgoals to restart."
        elif action == "cancel":
            session.delete(setup)
            feedback = "Nutrition-goal proposal canceled. Saved targets are unchanged."
        else:
            try:
                targets = NutritionTargets.model_validate(setup.answers["targets"])
            except (KeyError, TypeError, ValueError):
                session.delete(setup)
                feedback = "This proposal is invalid. Saved targets are unchanged; use /setgoals to restart."
            else:
                goal = session.scalar(
                    select(NutritionGoal)
                    .where(NutritionGoal.user_id == user_id)
                    .with_for_update()
                )
                if goal is None:
                    goal = NutritionGoal(user_id=user_id, goal=targets.goal)
                    session.add(goal)
                goal.goal = targets.goal
                goal.calories = targets.calories
                goal.protein_grams = targets.protein_grams
                goal.carbohydrates_grams = targets.carbohydrates_grams
                goal.fat_grams = targets.fat_grams
                goal.fiber_grams = targets.fiber_grams
                session.delete(setup)
                feedback = (
                    "Nutrition targets saved. Use /nutrition to see today's logged progress. "
                    "You can replace them anytime with /setgoals or clear them with /cleargoals."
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
                    "chat_id": chat_id,
                    "message_id": message_id,
                },
            )
        )


def _nutrition_progress_line(
    label: str,
    values: list[int | float | None],
    target: int,
    unit: str,
) -> str:
    recorded = [value for value in values if value is not None]
    missing_count = len(values) - len(recorded)
    consumed = sum(recorded)
    if missing_count:
        return (
            f"{label}: ~{consumed:g} / {target:g} {unit}; "
            f"{missing_count} meal(s) missing an estimate, so progress is incomplete."
        )
    percentage = round(consumed / target * 100)
    if consumed > target:
        difference = consumed - target
        return (
            f"{label}: ~{consumed:g} / {target:g} {unit} ({percentage}%; "
            f"~{difference:g} {unit} over target)."
        )
    remaining = target - consumed
    return (
        f"{label}: ~{consumed:g} / {target:g} {unit} ({percentage}%; "
        f"~{remaining:g} {unit} remaining based on logged meals)."
    )


def _nutrition_summary_reply(session: Session, user_id: UUID) -> str:
    user_timezone, timezone_configured, invalid_timezone = _user_timezone(
        session, user_id
    )
    today = datetime.now(user_timezone).date()
    meals, goal = nutrition_day(session, user_id, today, user_timezone)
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
        f"Today's nutrition ({user_timezone.key}; estimated)",
        f"Meals: {len(meals)}",
    ]
    if invalid_timezone:
        lines.append("Your saved timezone is invalid; using UTC. Update it with /timezone.")
    elif not timezone_configured:
        lines.append("Using UTC by default. Set your local timezone with /timezone.")
    if meals:
        lines.append(
            "Totals: "
            f"calories {totals['calories']}, "
            f"protein {totals['protein']}, "
            f"carbohydrates {totals['carbohydrates']}, "
            f"fat {totals['fat']}, "
            f"fiber {totals['fiber']}"
        )
    else:
        lines.append("No meals recorded yet today. Use /meal to log food.")

    if goal is None:
        lines.extend(
            [
                "",
                "Targets not set. Use /setgoals for optional estimated targets.",
            ]
        )
    else:
        lines.extend(
            [
                "",
                f"Daily targets and progress - {goal_label(goal.goal)}:",
                "Progress is approximate and based only on meals logged here.",
                _nutrition_progress_line(
                    "Calories",
                    [meal.calories for meal in meals],
                    goal.calories,
                    "kcal",
                ),
                _nutrition_progress_line(
                    "Protein",
                    [meal.protein_grams for meal in meals],
                    goal.protein_grams,
                    "g",
                ),
                _nutrition_progress_line(
                    "Carbohydrates",
                    [meal.carbohydrates_grams for meal in meals],
                    goal.carbohydrates_grams,
                    "g",
                ),
                _nutrition_progress_line(
                    "Fat",
                    [meal.fat_grams for meal in meals],
                    goal.fat_grams,
                    "g",
                ),
                _nutrition_progress_line(
                    "Fiber",
                    [meal.fiber_grams for meal in meals],
                    goal.fiber_grams,
                    "g",
                ),
                "Replace targets with /setgoals or remove them with /cleargoals.",
            ]
        )

    if meals:
        lines.extend(["", "Meals:"])
    shown = 0
    for meal in meals:
        logged_at = meal.consumed_at
        if logged_at is not None and logged_at.tzinfo is None:
            logged_at = logged_at.replace(tzinfo=UTC)
        if logged_at is not None:
            logged_at = logged_at.astimezone(user_timezone)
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


def _parse_meals_date(value: str) -> date | None:
    if not value:
        return None
    try:
        selected = date.fromisoformat(value)
    except ValueError:
        raise ValueError("Invalid date") from None
    if value != selected.isoformat() or not 2 <= selected.year <= 9998:
        raise ValueError("Invalid date")
    return selected


def _recent_meals_reply(
    session: Session,
    user_id: UUID,
    *,
    page: int = 0,
    selected_date: date | None = None,
) -> tuple[str, dict[str, object] | None]:
    user_timezone, _, invalid_timezone = _user_timezone(session, user_id)
    logged_at_column = func.coalesce(NutritionLog.consumed_at, NutritionLog.created_at)
    query = select(NutritionLog).where(NutritionLog.user_id == user_id)
    if selected_date is not None:
        day_start, day_end = _nutrition_day_bounds(selected_date, user_timezone)
        query = query.where(logged_at_column >= day_start, logged_at_column < day_end)
    meals = list(
        session.scalars(
            query.order_by(logged_at_column.desc(), NutritionLog.id.desc())
            .offset(page * RECENT_NUTRITION_LIMIT)
            .limit(RECENT_NUTRITION_LIMIT + 1)
        )
    )
    has_older = len(meals) > RECENT_NUTRITION_LIMIT
    meals = meals[:RECENT_NUTRITION_LIMIT]

    lines = ["Recent confirmed meals:"]
    if selected_date is not None:
        lines.append(f"Date: {selected_date.isoformat()} ({user_timezone.key})")
    lines.append(f"Page {page + 1}. Filter with /meals YYYY-MM-DD.")
    if invalid_timezone:
        lines.append("Your saved timezone is invalid; using UTC. Update it with /timezone.")
    displayed_meals: list[NutritionLog] = []
    for index, meal in enumerate(meals, start=1):
        logged_at = meal.consumed_at or meal.created_at
        if logged_at.tzinfo is None:
            logged_at = logged_at.replace(tzinfo=UTC)
        logged_at = logged_at.astimezone(user_timezone)
        description = " ".join((meal.description or "Meal details unavailable").split())
        if len(description) > 90:
            description = description[:87] + "..."
        time_note = " (saved time)" if meal.consumed_at is None else ""
        block = (
            f"Meal {index} - {logged_at:%Y-%m-%d %H:%M} ({user_timezone.key})\n"
            f"{description}{time_note}\n"
            f"{_nutrition_amount(meal.calories, 'kcal')}; "
            f"P {_nutrition_amount(meal.protein_grams, 'g')}; "
            f"C {_nutrition_amount(meal.carbohydrates_grams, 'g')}; "
            f"F {_nutrition_amount(meal.fat_grams, 'g')}; "
            f"fiber {_nutrition_amount(meal.fiber_grams, 'g')}"
        )
        lines.extend(["", block])
        displayed_meals.append(meal)
    if not meals:
        lines.extend([
            "",
            (
                "No confirmed meals on this page."
                if page
                else "No confirmed meals found for this selection. Use /meal to log food."
            ),
        ])
    keyboard: list[list[dict[str, str]]] = [
        [
            {
                "text": f"Edit #{index}",
                "callback_data": f"nutrition:edit:{meal.id}",
            },
            {
                "text": f"Delete #{index}",
                "callback_data": f"nutrition:delete:{meal.id}",
            },
            {
                "text": f"Save #{index}",
                "callback_data": f"nutrition:save:{meal.id}",
            },
        ]
        for index, meal in enumerate(displayed_meals, start=1)
    ]
    date_key = selected_date.isoformat() if selected_date else "all"
    navigation = []
    if page > 0:
        navigation.append(
            {"text": "Newer", "callback_data": f"nutrition:page:{page - 1}:{date_key}"}
        )
    if has_older:
        navigation.append(
            {"text": "Older", "callback_data": f"nutrition:page:{page + 1}:{date_key}"}
        )
    if navigation:
        keyboard.append(navigation)
    return "\n".join(lines), {"inline_keyboard": keyboard} if keyboard else None


def _weekly_nutrition_reply(session: Session, user_id: UUID) -> str:
    user_timezone, timezone_configured, invalid_timezone = _user_timezone(
        session, user_id
    )
    today = datetime.now(user_timezone).date()
    first_day = today - timedelta(days=6)
    meals_by_day = nutrition_meals_by_day(session, user_id, first_day, today, user_timezone)
    meals = [meal for day_meals in meals_by_day.values() for meal in day_meals]

    goal = session.scalar(
        select(NutritionGoal).where(NutritionGoal.user_id == user_id)
    )
    days_logged = len(meals_by_day)
    lines = [
        f"Weekly nutrition: {first_day.isoformat()} to {today.isoformat()} "
        f"({user_timezone.key}; estimated)",
        f"Meals logged on {days_logged} of 7 days; today may be incomplete.",
        "Averages use days with logged meals only, not unlogged days.",
    ]
    if invalid_timezone:
        lines.append("Your saved timezone is invalid; using UTC. Update it with /timezone.")
    elif not timezone_configured:
        lines.append("Using UTC by default. Set your local timezone with /timezone.")

    lines.extend(["", "Calories by day (bars scaled to the highest recorded day):"])
    daily_calories: dict[date, int] = {}
    for day, day_meals in meals_by_day.items():
        daily_calories[day] = sum(
            meal.calories for meal in day_meals if meal.calories is not None
        )
    max_calories = max(daily_calories.values(), default=0)
    for day_offset in range(7):
        day = first_day + timedelta(days=day_offset)
        day_meals = meals_by_day.get(day, [])
        if not day_meals:
            lines.append(f"{day.isoformat()}: not logged")
            continue
        missing = sum(meal.calories is None for meal in day_meals)
        recorded = len(day_meals) - missing
        if not recorded:
            lines.append(f"{day.isoformat()}: calories not recorded")
            continue
        total = daily_calories[day]
        bar_length = max(1, round(total / max_calories * 20)) if total else 0
        bar = "#" * bar_length or "-"
        suffix = f"; {missing} meal(s) missing estimate" if missing else ""
        lines.append(f"{day.isoformat()}: {bar} ~{total} kcal{suffix}")

    if not meals:
        lines.extend(["", "No meals recorded during this period. Use /meal to log food."])
        return "\n".join(lines)

    lines.extend(
        [
            "",
            "Average per logged day (approximate):",
            (
                f"Compared with current daily targets - {goal_label(goal.goal)}."
                if goal is not None
                else "Targets not set. Use /setgoals for optional estimated targets."
            ),
        ]
    )
    metrics = (
        (
            "Calories", [meal.calories for meal in meals],
            goal.calories if goal else None, "kcal",
        ),
        (
            "Protein", [meal.protein_grams for meal in meals],
            goal.protein_grams if goal else None, "g",
        ),
        (
            "Carbohydrates", [meal.carbohydrates_grams for meal in meals],
            goal.carbohydrates_grams if goal else None, "g",
        ),
        ("Fat", [meal.fat_grams for meal in meals], goal.fat_grams if goal else None, "g"),
        ("Fiber", [meal.fiber_grams for meal in meals], goal.fiber_grams if goal else None, "g"),
    )
    for label, values, target, unit in metrics:
        recorded_values = [value for value in values if value is not None]
        missing = len(values) - len(recorded_values)
        if not recorded_values:
            lines.append(f"{label}: not recorded")
            continue
        average = sum(recorded_values) / days_logged
        line = f"{label}: ~{average:.1f} {unit}/day"
        if missing:
            line += f" (incomplete: {missing} meal(s) missing estimate)"
        elif target is not None and target > 0:
            line += f" / {target} {unit} target ({average / target:.0%})"
        lines.append(line)
    lines.append("Progress reflects only logged meals and may be incomplete.")
    return "\n".join(lines)


def _nutrition_trends_reply(session: Session, user_id: UUID) -> str:
    timezone, configured, invalid = _user_timezone(session, user_id)
    today = datetime.now(timezone).date()
    current_monday = today - timedelta(days=today.weekday())
    first_monday = current_monday - timedelta(weeks=3)
    start, _ = _nutrition_day_bounds(first_monday, timezone)
    _, end = _nutrition_day_bounds(today, timezone)
    meals = list(session.scalars(select(NutritionLog).where(
        NutritionLog.user_id == user_id,
        NutritionLog.consumed_at >= start,
        NutritionLog.consumed_at < end,
    )))
    weeks: dict[date, list[tuple[date, NutritionLog]]] = defaultdict(list)
    for meal in meals:
        consumed_at = meal.consumed_at
        if consumed_at is None:
            continue
        if consumed_at.tzinfo is None:
            consumed_at = consumed_at.replace(tzinfo=UTC)
        day = consumed_at.astimezone(timezone).date()
        weeks[day - timedelta(days=day.weekday())].append((day, meal))

    goal = session.scalar(select(NutritionGoal).where(NutritionGoal.user_id == user_id))
    lines = [
        f"Nutrition trends (local Monday-Sunday weeks; {timezone.key}; approximate)",
        "Averages use logged days only; unlogged days are not zero.",
        "Current week may be incomplete. Estimates reflect only logged meals.",
        (
            "Progress compares each week with your current daily goals, not historical goals."
            if goal is not None else "No current goals. Use /setgoals to set targets."
        ),
    ]
    if invalid:
        lines.append("Your saved timezone is invalid; using UTC. Update it with /timezone.")
    elif not configured:
        lines.append("Using UTC by default. Set your local timezone with /timezone.")

    metrics = (
        ("Calories", "calories", goal.calories if goal else None, "kcal"),
        ("Protein", "protein_grams", goal.protein_grams if goal else None, "g"),
        ("Carbohydrates", "carbohydrates_grams", goal.carbohydrates_grams if goal else None, "g"),
        ("Fat", "fat_grams", goal.fat_grams if goal else None, "g"),
        ("Fiber", "fiber_grams", goal.fiber_grams if goal else None, "g"),
    )
    for offset in range(3, -1, -1):
        monday = current_monday - timedelta(weeks=offset)
        last_day = min(monday + timedelta(days=6), today)
        period = weeks.get(monday, [])
        days_logged = len({day for day, _ in period})
        days_elapsed = (last_day - monday).days + 1
        suffix = " (current, partial)" if offset == 0 and days_elapsed < 7 else ""
        lines.extend([
            "",
            f"{monday.isoformat()} to {last_day.isoformat()}{suffix}: "
            f"{days_logged}/{days_elapsed} days logged",
        ])
        if not period:
            lines.append("No meals logged.")
            continue
        for label, attribute, target, unit in metrics:
            values = [getattr(meal, attribute) for _, meal in period]
            recorded = [value for value in values if value is not None]
            if not recorded:
                lines.append(f"{label}: not recorded")
                continue
            average = sum(recorded) / days_logged
            line = f"{label}: ~{sum(recorded):g} {unit} total; ~{average:.1f} {unit}/logged day"
            missing = len(values) - len(recorded)
            if missing:
                line += f" (incomplete: {missing} missing)"
            elif target is not None and target > 0:
                line += f" ({average / target:.0%} of current goal)"
            lines.append(line)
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
) -> tuple[UUID, list[ExerciseDraft], str | None, bool, int, list[str]] | None:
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
    planned_names = (
        [exercise.name for exercise in ActiveRoutine.model_validate(active.routine_plan).exercises]
        if active.routine_plan else []
    )
    if expired or not active.exercises:
        return active.id, [], active.current_exercise, expired, active.revision, planned_names
    extraction = WorkoutExtraction.model_validate(
        {"status": "workout", "exercises": active.exercises}
    )
    return active.id, extraction.exercises, active.current_exercise, False, active.revision, planned_names


def _start_active_workout(
    session: Session,
    user_id: UUID,
    chat_id: str,
    routine: WorkoutRoutine | None = None,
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
    plan = None
    if routine is not None:
        extraction = WorkoutExtraction.model_validate(
            {"status": "workout", "exercises": routine.exercises}
        )
        plan = build_active_routine(routine.name, extraction.exercises).model_dump(mode="json")
    active = ActiveWorkoutSession(
        user_id=user_id,
        exercises=[],
        current_exercise=None,
        routine_plan=plan,
        started_at=now,
        expires_at=now + ACTIVE_WORKOUT_TTL,
    )
    session.add(active)
    session.flush()
    if plan is not None:
        text, markup = _routine_session_reply(active)
        _add_text_outbox(session, user_id, chat_id, f"Workout started.\n\n{text}", markup)
        return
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
    previous_revision: int,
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
        or active.revision != previous_revision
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
            if active.routine_plan:
                routine = ActiveRoutine.model_validate(active.routine_plan)
                for entry in batch.entries:
                    exercise = next(
                        (item for item in routine.exercises
                         if item.name.casefold() == entry.exercise.casefold()),
                        None,
                    )
                    if exercise is not None:
                        planned = next((item for item in exercise.sets if item.status == "pending"), None)
                        if planned is not None:
                            planned.status = "done"
                active.routine_plan = routine.model_dump(mode="json")
            active.current_exercise = grouped[batch.entries[-1].exercise.casefold()].name
            active.revision += 1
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
            if active.routine_plan:
                text, markup = _routine_session_reply(active)
                _add_text_outbox(session, user_id, chat_id, f"{reply}\n\n{text}", markup)
                return
    _add_text_outbox(session, user_id, chat_id, reply)


def _routine_list(
    session: Session, user_id: UUID, page: int = 0
) -> tuple[str, dict[str, object] | None]:
    routines = list(session.scalars(
        select(WorkoutRoutine).where(WorkoutRoutine.user_id == user_id)
        .order_by(WorkoutRoutine.name_key, WorkoutRoutine.id)
        .offset(page * RECENT_WORKOUT_LIMIT)
        .limit(RECENT_WORKOUT_LIMIT + 1)
    ))
    has_older = len(routines) > RECENT_WORKOUT_LIMIT
    routines = routines[:RECENT_WORKOUT_LIMIT]
    lines = [
        f"Workout routines - page {page + 1}:",
        "Create: /newroutine Upper body | Bench press: 3 x 8 @ 60 kg; Row: 3 x 10 @ 40 kg",
        "Or use /workouts and choose Save routine.",
    ]
    keyboard: list[list[dict[str, str]]] = []
    for index, routine in enumerate(routines, start=1):
        lines.append(f"{index}. {routine.name}")
        keyboard.append([
            {"text": f"Start #{index}", "callback_data": f"rt:start:{routine.id.hex}"},
            {"text": f"Delete #{index}", "callback_data": f"rt:delete:{routine.id.hex}"},
        ])
    navigation = []
    if page:
        navigation.append({"text": "Newer", "callback_data": f"rt:page:{page - 1}"})
    if has_older:
        navigation.append({"text": "Older", "callback_data": f"rt:page:{page + 1}"})
    if navigation:
        keyboard.append(navigation)
    return "\n".join(lines), {"inline_keyboard": keyboard} if keyboard else None


def _save_routine(
    session: Session, user_id: UUID, name: str, exercises: list[ExerciseDraft]
) -> tuple[bool, str]:
    name = " ".join(name.split())
    key = name.casefold()
    if not name or "\x00" in name or len(name) > 60 or len(key) > 120:
        return False, "Choose a routine name of 1 to 60 characters."
    try:
        workout = WorkoutExtraction(status="workout", exercises=exercises)
        build_active_routine(name, workout.exercises)
    except ValidationError:
        return False, "The routine must have unique exercises and at most 8 exercises and 30 valid sets."
    session.scalar(select(UserProfile.id).where(UserProfile.id == user_id).with_for_update())
    existing = session.scalar(select(WorkoutRoutine.id).where(
        WorkoutRoutine.user_id == user_id, WorkoutRoutine.name_key == key
    ))
    if existing is not None:
        return False, "That routine name is already in use. Choose another or delete it via /routines."
    session.add(WorkoutRoutine(
        user_id=user_id, name=name, name_key=key,
        exercises=[exercise.model_dump(mode="json") for exercise in workout.exercises],
    ))
    return True, f"Saved routine: {name}. Use /routines to start it."


def _create_routine(session: Session, user_id: UUID, chat_id: str, value: str) -> None:
    try:
        name, exercises = parse_routine(value)
    except (ValueError, ValidationError):
        reply = (
            "Use /newroutine Name | Exercise: 3 x 8 @ 100 kg; "
            "Exercise 2: 3 x 10 @ bodyweight. Maximum 8 exercises and 30 sets."
        )
    else:
        _, reply = _save_routine(session, user_id, name, exercises)
    _add_text_outbox(session, user_id, chat_id, reply)


def _saved_workout_exercises(
    session: Session, user_id: UUID, workout_id: UUID
) -> list[ExerciseDraft] | None:
    workout = session.scalar(select(WorkoutSession).where(
        WorkoutSession.id == workout_id, WorkoutSession.user_id == user_id
    ))
    if workout is None:
        return None
    sets = session.scalars(
        select(WorkoutSet).where(WorkoutSet.session_id == workout_id)
        .order_by(WorkoutSet.exercise, WorkoutSet.set_number)
    )
    grouped: dict[str, list[dict[str, object]]] = {}
    for item in sets:
        grouped.setdefault(item.exercise, []).append({
            "reps": item.reps, "weight": item.weight, "weight_unit": item.weight_unit,
        })
    extraction = WorkoutExtraction.model_validate({
        "status": "workout",
        "exercises": [{"name": name, "sets": values} for name, values in grouped.items()],
    })
    return extraction.exercises


def _select_workout_for_routine(
    session: Session, user_id: UUID, chat_id: str, workout_id: UUID
) -> str:
    session.scalar(select(UserProfile.id).where(UserProfile.id == user_id).with_for_update())
    try:
        exercises = _saved_workout_exercises(session, user_id, workout_id)
        if exercises is not None:
            build_active_routine("Routine", exercises)
    except ValidationError:
        return "This workout has incomplete or unsupported set details and cannot be reused."
    if exercises is None:
        return "That workout is no longer available."
    setup = session.scalar(select(WorkoutRoutineSetup).where(
        WorkoutRoutineSetup.user_id == user_id
    ).with_for_update())
    if setup is None:
        session.add(WorkoutRoutineSetup(
            user_id=user_id, workout_id=workout_id,
            expires_at=datetime.now(UTC) + WORKOUT_DRAFT_TTL,
        ))
    else:
        setup.workout_id = workout_id
        setup.expires_at = datetime.now(UTC) + WORKOUT_DRAFT_TTL
    _add_text_outbox(
        session, user_id, chat_id,
        "Send /saveroutine <name> to copy this workout as a routine. "
        "The selection expires in 30 minutes; /cancelroutine cancels it.",
    )
    return "Send /saveroutine with a name."


def _save_routine_from_workout(
    session: Session, user_id: UUID, chat_id: str, name: str
) -> None:
    session.scalar(select(UserProfile.id).where(UserProfile.id == user_id).with_for_update())
    setup = session.scalar(select(WorkoutRoutineSetup).where(
        WorkoutRoutineSetup.user_id == user_id
    ).with_for_update())
    if setup is None or _is_expired(setup.expires_at):
        if setup is not None:
            session.delete(setup)
        reply = "No workout is waiting to be named. Use /workouts and select Save routine."
    else:
        try:
            exercises = _saved_workout_exercises(session, user_id, setup.workout_id)
        except ValidationError:
            exercises = None
        if exercises is None:
            session.delete(setup)
            reply = "That workout is unavailable or incomplete; no routine was saved."
        else:
            saved, reply = _save_routine(session, user_id, name, exercises)
            if saved:
                session.delete(setup)
    _add_text_outbox(session, user_id, chat_id, reply)


def _routine_session_reply(active: ActiveWorkoutSession) -> tuple[str, dict[str, object]]:
    routine = ActiveRoutine.model_validate(active.routine_plan)
    lines = [
        f"Routine: {routine.name}. Select an exercise:",
        "Only completed sets are logged. Use /session to reopen this view.",
    ]
    keyboard: list[list[dict[str, str]]] = []
    selected_index: int | None = None
    for index, exercise in enumerate(routine.exercises):
        done = sum(item.status == "done" for item in exercise.sets)
        skipped = sum(item.status == "skipped" for item in exercise.sets)
        lines.append(f"{index + 1}. {exercise.name}: {done} done, {skipped} skipped / {len(exercise.sets)} planned")
        keyboard.append([{
            "text": f"{index + 1}. {exercise.name}",
            "callback_data": f"rt:select:{active.id.hex}:{active.revision}:{index}",
        }])
        if active.current_exercise and active.current_exercise.casefold() == exercise.name.casefold():
            selected_index = index
    if selected_index is not None:
        exercise = routine.exercises[selected_index]
        completed = next(
            (item for item in active.exercises
             if str(item["name"]).casefold() == exercise.name.casefold()),
            None,
        )
        lines.append(f"\nSelected: {exercise.name}")
        if completed:
            for index, item in enumerate(completed["sets"], start=1):
                target = WorkoutSetDraft.model_validate(item)
                weight = (
                    f"{target.weight:g} {target.weight_unit}"
                    if target.weight is not None else "bodyweight / unspecified"
                )
                lines.append(f"Completed {index}: {target.reps} reps @ {weight}")
        pending = next(
            ((index, item) for index, item in enumerate(exercise.sets) if item.status == "pending"),
            None,
        )
        if pending is not None:
            set_index, item = pending
            target = item.target
            weight = (
                f"{target.weight:g} {target.weight_unit}"
                if target.weight is not None else "bodyweight / unspecified"
            )
            lines.append(f"Next planned set {set_index + 1}: {target.reps} reps @ {weight}")
            suffix = f"{active.id.hex}:{active.revision}:{selected_index}:{set_index}"
            keyboard.append([
                {"text": "Record as planned", "callback_data": f"rt:done:{suffix}"},
                {"text": "Skip set", "callback_data": f"rt:skip:{suffix}"},
            ])
        else:
            lines.append("No planned sets remaining for this exercise.")
        lines.append(
            "Log a different or extra set with /set 8 100kg or a message like '8 reps 100 kg'. "
            "Edit a completed set with /editset 1 8 90kg. Use /endworkout to review."
        )
    else:
        lines.append("Select an exercise, or use /endworkout to review completed sets.")
    return "\n".join(lines), {"inline_keyboard": keyboard}


def _show_routine_session(session: Session, user_id: UUID, chat_id: str) -> None:
    active = session.scalar(select(ActiveWorkoutSession).where(
        ActiveWorkoutSession.user_id == user_id
    ))
    if active is None or _is_expired(active.expires_at):
        reply, markup = "There is no active workout session.", None
    elif active.routine_plan:
        reply, markup = _routine_session_reply(active)
    elif active.exercises:
        extraction = WorkoutExtraction.model_validate({"status": "workout", "exercises": active.exercises})
        lines = ["Current workout (not yet confirmed):"]
        for exercise in extraction.exercises:
            lines.append(f"{exercise.name}:")
            for index, item in enumerate(exercise.sets, start=1):
                weight = (
                    f"{item.weight:g} {item.weight_unit}"
                    if item.weight is not None else "bodyweight / unspecified"
                )
                lines.append(f"  {index}. {item.reps} reps @ {weight}")
        lines.append(
            f"Current exercise: {active.current_exercise}. "
            "Use /editset 1 8 90kg to edit a completed set, or /endworkout to review."
        )
        reply = "\n".join(lines)
        markup = None
    else:
        reply, markup = "No sets recorded yet. Send a set or use /cancelworkout.", None
    _add_text_outbox(session, user_id, chat_id, reply, markup)


def _handle_direct_set(
    session: Session, user_id: UUID, chat_id: str, value: str, *, editing: bool
) -> None:
    session.scalar(select(UserProfile.id).where(UserProfile.id == user_id).with_for_update())
    active = session.scalar(select(ActiveWorkoutSession).where(
        ActiveWorkoutSession.user_id == user_id
    ).with_for_update())
    if active is None or _is_expired(active.expires_at):
        _add_text_outbox(session, user_id, chat_id, "There is no active workout session.")
        return
    if active.current_exercise is None:
        _add_text_outbox(session, user_id, chat_id, "Select an exercise or log a named set first.")
        return
    try:
        if editing:
            number, rest = value.split(maxsplit=1)
            index = int(number) - 1
            if index < 0:
                raise ValueError("Invalid set number")
        else:
            rest = value
            index = -1
        target = parse_set(rest)
    except (ValueError, ValidationError):
        _add_text_outbox(
            session, user_id, chat_id,
            "Use /set 8 100kg or /editset 1 8 100kg (also supports lb or bodyweight).",
        )
        return
    exercises = [
        ExerciseDraft.model_validate(item) for item in active.exercises
    ]
    if editing:
        exercise = next(
            (item for item in exercises if item.name.casefold() == active.current_exercise.casefold()),
            None,
        )
        if exercise is None or index >= len(exercise.sets):
            _add_text_outbox(session, user_id, chat_id, "That completed set does not exist.")
            return
        exercise.sets[index] = target
        active.exercises = [item.model_dump(mode="json") for item in exercises]
        active.revision += 1
        active.expires_at = datetime.now(UTC) + ACTIVE_WORKOUT_TTL
        if active.routine_plan:
            reply, markup = _routine_session_reply(active)
            _add_text_outbox(session, user_id, chat_id, f"Set updated.\n\n{reply}", markup)
        else:
            _add_text_outbox(session, user_id, chat_id, "Set updated. Use /session to review.")
        return
    batch = WorkoutSetBatch(status="sets", entries=[
        WorkoutSetEntry(exercise=active.current_exercise, set=target)
    ])
    _handle_active_workout_set(
        session, user_id, chat_id, active.id, exercises, active.current_exercise,
        False, active.revision, batch, False,
    )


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


def _nutrition_reply_markup(
    draft_id: UUID, *, editing_saved: bool = False
) -> dict[str, object]:
    return {
        "inline_keyboard": [
            [
                {
                    "text": "Confirm update" if editing_saved else "Confirm & save",
                    "callback_data": f"nutrition:confirm:{draft_id}",
                },
                {
                    "text": "Cancel",
                    "callback_data": f"nutrition:cancel:{draft_id}",
                },
            ]
        ]
    }


def _reusable_meals_reply(
    session: Session, user_id: UUID, page: int = 0
) -> tuple[str, dict[str, object] | None]:
    meals = list(session.scalars(
        select(ReusableMeal).where(ReusableMeal.user_id == user_id)
        .order_by(ReusableMeal.name_key, ReusableMeal.id)
        .offset(page * RECENT_NUTRITION_LIMIT)
        .limit(RECENT_NUTRITION_LIMIT + 1)
    ))
    has_older = len(meals) > RECENT_NUTRITION_LIMIT
    meals = meals[:RECENT_NUTRITION_LIMIT]
    lines = [f"Reusable meals - page {page + 1}:"]
    keyboard: list[list[dict[str, str]]] = []
    for index, meal in enumerate(meals, start=1):
        lines.append(f"{index}. {meal.name} - ~{meal.calories} kcal")
        keyboard.append([
            {"text": f"Log #{index}", "callback_data": f"nutrition:reuse:{meal.id}"},
            {"text": f"Delete #{index}", "callback_data": f"nutrition:rdelete:{meal.id}"},
        ])
    if not meals:
        lines.append("No reusable meals on this page. Use /meals and select Save to create one.")
    navigation = []
    if page:
        navigation.append({"text": "Newer", "callback_data": f"nutrition:rpage:{page - 1}"})
    if has_older:
        navigation.append({"text": "Older", "callback_data": f"nutrition:rpage:{page + 1}"})
    if navigation:
        keyboard.append(navigation)
    return "\n".join(lines), {"inline_keyboard": keyboard} if keyboard else None


def _nutrition_log_extraction(log: NutritionLog) -> NutritionExtraction:
    return NutritionExtraction.model_validate({
        "status": "meal", "description": log.description, "calories": log.calories,
        "protein_grams": log.protein_grams, "carbohydrates_grams": log.carbohydrates_grams,
        "fat_grams": log.fat_grams, "fiber_grams": log.fiber_grams,
    })


def _start_reusable_meal_setup(
    session: Session, user_id: UUID, chat_id: str, log_id: UUID
) -> str:
    session.scalar(select(UserProfile.id).where(UserProfile.id == user_id).with_for_update())
    log = session.scalar(select(NutritionLog).where(
        NutritionLog.id == log_id, NutritionLog.user_id == user_id
    ).with_for_update())
    if log is None:
        return "That meal is no longer available."
    try:
        _nutrition_log_extraction(log)
    except ValidationError:
        return "This meal is missing details needed to reuse it safely."
    setup = session.scalar(select(ReusableMealSetup).where(
        ReusableMealSetup.user_id == user_id
    ).with_for_update())
    if setup is None:
        setup = ReusableMealSetup(
            user_id=user_id, nutrition_log_id=log_id,
            expires_at=datetime.now(UTC) + WORKOUT_DRAFT_TTL,
        )
        session.add(setup)
    else:
        setup.nutrition_log_id = log_id
        setup.expires_at = datetime.now(UTC) + WORKOUT_DRAFT_TTL
    _add_text_outbox(
        session, user_id, chat_id,
        f"Selected: {log.description}\n"
        "Send /savemeal followed by a name (up to 60 characters), for example "
        "/savemeal Breakfast. This selection expires in 30 minutes. "
        "Use /cancelsavemeal to cancel.",
    )
    return "Send /savemeal with a name."


def _save_reusable_meal(
    session: Session, user_id: UUID, chat_id: str, name: str
) -> None:
    name = " ".join(name.split())
    key = name.casefold()
    session.scalar(select(UserProfile.id).where(UserProfile.id == user_id).with_for_update())
    setup = session.scalar(select(ReusableMealSetup).where(
        ReusableMealSetup.user_id == user_id
    ).with_for_update())
    if setup is None or _is_expired(setup.expires_at):
        if setup is not None:
            session.delete(setup)
        reply = "No meal is waiting to be named. Use /meals and select Save."
    elif not name or "\x00" in name or len(name) > 60 or len(key) > 120:
        reply = "Choose a meal name of 1 to 60 characters using /savemeal <name>."
    elif session.scalar(select(ReusableMeal.id).where(
        ReusableMeal.user_id == user_id, ReusableMeal.name_key == key
    )) is not None:
        reply = "That name is already in use. Choose another name or delete it via /reusable."
    else:
        log = session.scalar(select(NutritionLog).where(
            NutritionLog.id == setup.nutrition_log_id, NutritionLog.user_id == user_id
        ).with_for_update())
        if log is None:
            session.delete(setup)
            reply = "That meal is no longer available. Use /meals to select another."
        else:
            try:
                meal = _nutrition_log_extraction(log)
            except ValidationError:
                session.delete(setup)
                reply = "This meal is missing details needed to reuse it safely."
            else:
                assert meal.description is not None
                assert meal.calories is not None
                assert meal.protein_grams is not None
                assert meal.carbohydrates_grams is not None
                assert meal.fat_grams is not None
                session.add(ReusableMeal(
                    user_id=user_id, name=name, name_key=key,
                    description=meal.description, calories=meal.calories,
                    protein_grams=meal.protein_grams,
                    carbohydrates_grams=meal.carbohydrates_grams,
                    fat_grams=meal.fat_grams, fiber_grams=meal.fiber_grams,
                ))
                session.delete(setup)
                reply = f"Saved reusable meal: {name}. Use /reusable to log it."
    _add_text_outbox(session, user_id, chat_id, reply)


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
            "ingredients": draft.ingredients,
        }
    )


def _pending_nutrition_correction(
    session: Session, payload: dict[str, object]
) -> tuple[UUID, NutritionExtraction, bool] | None:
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
    if draft is None:
        return None
    return draft.id, _nutrition_extraction(draft), _is_expired(draft.expires_at)


def _pending_nutrition_photo(
    session: Session, payload: dict[str, object]
) -> tuple[UUID, str, str | None, list[str], bool] | None:
    identity = _telegram_identity(payload)
    if identity is None or identity[1] is None:
        return None
    link = session.scalar(
        select(ChannelUserLink).where(
            ChannelUserLink.provider == "telegram",
            ChannelUserLink.provider_user_id == identity[0],
            ChannelUserLink.provider_chat_id == identity[1],
        )
    )
    if link is None:
        return None
    setup = session.scalar(
        select(NutritionPhotoSetup).where(NutritionPhotoSetup.user_id == link.user_id)
    )
    if setup is None:
        return None
    return (
        setup.id, setup.description, setup.caption, list(setup.answers),
        _is_expired(setup.expires_at),
    )


def _start_nutrition_photo(
    session: Session,
    user_id: UUID,
    chat_id: str,
    observation: PhotoMealObservation,
    caption: str | None,
) -> None:
    if observation.status != "food" or observation.description is None:
        _add_text_outbox(
            session, user_id, chat_id,
            "I couldn't identify the food clearly. Nothing was saved. "
            "Try a clearer photo or describe the meal with /meal.",
        )
        return
    session.scalar(
        select(UserProfile.id).where(UserProfile.id == user_id).with_for_update()
    )
    draft = session.scalar(
        select(NutritionDraft)
        .where(NutritionDraft.user_id == user_id)
        .with_for_update()
    )
    if draft is not None and _is_expired(draft.expires_at):
        session.delete(draft)
        session.flush()
        draft = None
    setup = session.scalar(
        select(NutritionPhotoSetup)
        .where(NutritionPhotoSetup.user_id == user_id)
        .with_for_update()
    )
    if setup is not None and _is_expired(setup.expires_at):
        session.delete(setup)
        session.flush()
        setup = None
    if draft is not None or setup is not None:
        _add_text_outbox(
            session, user_id, chat_id,
            "Finish or cancel your pending meal or photo before sending another photo.",
        )
        return
    session.add(
        NutritionPhotoSetup(
            user_id=user_id,
            description=observation.description,
            caption=caption,
            answers=[],
            expires_at=datetime.now(UTC) + NUTRITION_PHOTO_SETUP_TTL,
        )
    )
    _add_text_outbox(
        session, user_id, chat_id,
        f"Photo analyzed by DigitalOcean. I might see: {observation.description}.\n\n"
        "Please confirm or correct the foods and tell me their amounts and preparation. "
        "For example: /photo yes, 150 g grilled chicken and 1 cup cooked rice. "
        "I won't estimate portions from the photo alone. "
        "Use /cancelphoto to discard; this request expires after 30 minutes.",
    )


def _cancel_nutrition_photo(session: Session, user_id: UUID, chat_id: str) -> None:
    session.scalar(
        select(UserProfile.id).where(UserProfile.id == user_id).with_for_update()
    )
    setup = session.scalar(
        select(NutritionPhotoSetup)
        .where(NutritionPhotoSetup.user_id == user_id)
        .with_for_update()
    )
    if setup is None:
        reply = "There is no active photo to cancel."
    else:
        session.delete(setup)
        reply = "Photo clarification canceled. No meal was saved."
    _add_text_outbox(session, user_id, chat_id, reply)


def _handle_nutrition_photo_answer(
    session: Session,
    user_id: UUID,
    chat_id: str,
    target: tuple[UUID, str, str | None, list[str], bool],
    answer: str,
    extraction: NutritionExtraction | None,
    extraction_failed: bool,
) -> None:
    setup_id, description, caption, previous_answers, expired = target
    session.scalar(
        select(UserProfile.id).where(UserProfile.id == user_id).with_for_update()
    )
    draft = session.scalar(
        select(NutritionDraft)
        .where(NutritionDraft.user_id == user_id)
        .with_for_update()
    )
    setup = session.scalar(
        select(NutritionPhotoSetup)
        .where(NutritionPhotoSetup.id == setup_id, NutritionPhotoSetup.user_id == user_id)
        .with_for_update()
    )
    if setup is None:
        reply = "That photo request expired or was canceled. Send a new photo; nothing was saved."
    elif expired or _is_expired(setup.expires_at):
        session.delete(setup)
        reply = "That photo request expired. Send a new photo; nothing was saved."
    elif (
        setup.description != description
        or setup.caption != caption
        or setup.answers != previous_answers
    ):
        reply = "Your photo details changed while processing. Send /photo with your latest details again."
    elif draft is not None and not _is_expired(draft.expires_at):
        reply = "Finish or cancel your pending meal estimate, then send /photo with the details again."
    elif len(previous_answers) >= NUTRITION_PHOTO_MAX_ANSWERS:
        reply = "Too many clarification attempts. Use /cancelphoto and start again."
    elif extraction_failed or extraction is None:
        reply = "I couldn't process those photo details. Nothing was saved; please try /photo again."
    elif extraction.status == "not_meal":
        reply = "I couldn't identify meal details. Nothing was saved; use /photo with foods and portions."
    elif extraction.status == "needs_clarification":
        setup.answers = [*previous_answers, answer]
        setup.expires_at = datetime.now(UTC) + NUTRITION_PHOTO_SETUP_TTL
        reply = (
            "I need clearer food, portion, or preparation details before estimating. "
            "Nothing was saved. Send more details with /photo or use /cancelphoto."
        )
    else:
        photo_created_at = setup.created_at
        session.delete(setup)
        _handle_nutrition_message(
            session, user_id, chat_id, extraction, created_at=photo_created_at
        )
        return
    _add_text_outbox(session, user_id, chat_id, reply)


def _start_nutrition_edit(
    session: Session,
    user_id: UUID,
    chat_id: str,
    log_id: UUID,
) -> str:
    session.scalar(
        select(UserProfile.id).where(UserProfile.id == user_id).with_for_update()
    )
    pending_draft = session.scalar(
        select(NutritionDraft)
        .where(NutritionDraft.user_id == user_id)
        .with_for_update()
    )
    if pending_draft is not None and _is_expired(pending_draft.expires_at):
        session.delete(pending_draft)
        session.flush()
        pending_draft = None
    if pending_draft is not None:
        return "Finish or cancel your pending meal estimate before editing a saved meal."

    photo_setup = session.scalar(
        select(NutritionPhotoSetup)
        .where(NutritionPhotoSetup.user_id == user_id)
        .with_for_update()
    )
    if photo_setup is not None and not _is_expired(photo_setup.expires_at):
        return "Finish or cancel your pending photo before editing a saved meal."

    log = session.scalar(
        select(NutritionLog)
        .where(NutritionLog.id == log_id, NutritionLog.user_id == user_id)
        .with_for_update()
    )
    if log is None:
        return "That meal is no longer available."
    try:
        current_meal = _nutrition_log_extraction(log)
    except ValidationError:
        return "This saved meal is missing estimates needed for a safe edit; it is unchanged."

    draft = NutritionDraft(
        user_id=user_id,
        target_log_id=log.id,
        description=current_meal.description,
        calories=current_meal.calories,
        protein_grams=current_meal.protein_grams,
        carbohydrates_grams=current_meal.carbohydrates_grams,
        fat_grams=current_meal.fat_grams,
        fiber_grams=current_meal.fiber_grams,
        expires_at=datetime.now(UTC) + WORKOUT_DRAFT_TTL,
    )
    session.add(draft)
    session.flush()
    _add_text_outbox(
        session,
        user_id,
        chat_id,
        f"Editing saved meal: {current_meal.description} "
        f"(about {current_meal.calories} kcal). Send /meal followed by a correction. "
        "The saved meal stays unchanged until you confirm the updated estimate.",
        {
            "inline_keyboard": [
                [
                    {
                        "text": "Cancel edit",
                        "callback_data": f"nutrition:cancel:{draft.id}",
                    }
                ]
            ]
        },
    )
    return "Edit started. Send a correction or cancel from the message."


def _request_nutrition_delete(
    session: Session,
    user_id: UUID,
    chat_id: str,
    log_id: UUID,
) -> str:
    log = session.scalar(
        select(NutritionLog).where(
            NutritionLog.id == log_id,
            NutritionLog.user_id == user_id,
        )
    )
    if log is None:
        return "That meal is no longer available."
    description = log.description or "Meal details unavailable"
    _add_text_outbox(
        session,
        user_id,
        chat_id,
        f"Delete this meal: {description}? This cannot be undone.",
        {
            "inline_keyboard": [
                [
                    {
                        "text": "Delete permanently",
                        "callback_data": f"nutrition:delete_confirm:{log.id}",
                    },
                    {
                        "text": "Keep meal",
                        "callback_data": f"nutrition:delete_cancel:{log.id}",
                    },
                ]
            ]
        },
    )
    return "Please confirm deletion in the chat."


def _delete_nutrition_log(
    session: Session,
    user_id: UUID,
    log_id: UUID,
) -> str:
    session.scalar(
        select(UserProfile.id).where(UserProfile.id == user_id).with_for_update()
    )
    edit_draft = session.scalar(
        select(NutritionDraft)
        .where(
            NutritionDraft.user_id == user_id,
            NutritionDraft.target_log_id == log_id,
        )
        .with_for_update()
    )
    log = session.scalar(
        select(NutritionLog)
        .where(NutritionLog.id == log_id, NutritionLog.user_id == user_id)
        .with_for_update()
    )
    if log is None:
        return "That meal is no longer available."
    if edit_draft is not None:
        session.delete(edit_draft)
    session.execute(delete(ReusableMealSetup).where(
        ReusableMealSetup.user_id == user_id,
        ReusableMealSetup.nutrition_log_id == log_id,
    ))
    session.delete(log)
    return "Meal deleted."


def _handle_nutrition_message(
    session: Session,
    user_id: UUID,
    chat_id: str,
    extraction: NutritionExtraction,
    *,
    created_at: datetime | None = None,
    reused_name: str | None = None,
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

    photo_setup = session.scalar(
        select(NutritionPhotoSetup)
        .where(NutritionPhotoSetup.user_id == user_id)
        .with_for_update()
    )
    if photo_setup is not None:
        if _is_expired(photo_setup.expires_at):
            session.delete(photo_setup)
        else:
            _add_text_outbox(
                session, user_id, chat_id,
                "Finish the pending photo with /photo or discard it with /cancelphoto first.",
            )
            return

    assert extraction.description is not None
    assert extraction.calories is not None
    assert extraction.protein_grams is not None
    assert extraction.carbohydrates_grams is not None
    assert extraction.fat_grams is not None
    draft = NutritionDraft(
        user_id=user_id,
        description=extraction.description,
        calories=extraction.calories,
        protein_grams=extraction.protein_grams,
        carbohydrates_grams=extraction.carbohydrates_grams,
        fat_grams=extraction.fat_grams,
        fiber_grams=extraction.fiber_grams,
        ingredients=(
            [item.model_dump(mode="json") for item in extraction.ingredients]
            if extraction.ingredients else None
        ),
        expires_at=datetime.now(UTC) + WORKOUT_DRAFT_TTL,
    )
    if created_at is not None:
        draft.created_at = created_at
    session.add(draft)
    session.flush()
    _add_text_outbox(
        session,
        user_id,
        chat_id,
        (
            f"Reusing {reused_name}; these are the saved estimates, not a new calculation.\n\n"
            if reused_name else ""
        ) + nutrition_preview(extraction),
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
        editing_saved = draft.target_log_id is not None
        session.delete(draft)
        reply = (
            "That meal edit expired. The saved meal is unchanged."
            if editing_saved
            else "That meal estimate expired. Nothing was changed or saved."
        )
    elif extraction is None:
        reply = (
            "I couldn't process that correction right now. "
            "The saved meal is unchanged; please try again."
            if draft.target_log_id is not None
            else "I couldn't process that correction right now. "
            "Your estimate is unchanged; please try again."
        )
    elif extraction.status == "not_meal":
        reply = (
            "I couldn't identify a meal correction. The saved meal is unchanged; "
            "send a correction or cancel the edit."
            if draft.target_log_id is not None
            else "I couldn't identify a meal correction. Your estimate is unchanged; "
            "send a correction or use its buttons."
        )
    elif extraction.status == "needs_clarification":
        reply = (
            "I couldn't confidently apply that correction. "
            + (
                "The saved meal is unchanged. "
                if draft.target_log_id is not None
                else "Your estimate is unchanged. "
            )
            + "Please clarify the food or portion."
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
            target_log_id=draft.target_log_id,
            description=extraction.description,
            calories=extraction.calories,
            protein_grams=extraction.protein_grams,
            carbohydrates_grams=extraction.carbohydrates_grams,
            fat_grams=extraction.fat_grams,
            fiber_grams=extraction.fiber_grams,
            ingredients=(
                [item.model_dump(mode="json") for item in extraction.ingredients]
                if extraction.ingredients else None
            ),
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
            nutrition_preview(
                extraction,
                updated=True,
                editing_saved=updated_draft.target_log_id is not None,
            ),
            _nutrition_reply_markup(
                updated_draft.id,
                editing_saved=updated_draft.target_log_id is not None,
            ),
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
    elif (
        len(parts) == 4
        and parts[:2] == ["nutrition", "page"]
        and chat_id is not None
    ):
        try:
            page = int(parts[2])
            if str(page) != parts[2] or not 0 <= page <= 100000:
                raise ValueError("Invalid page")
            selected_date = (
                None if parts[3] == "all" else _parse_meals_date(parts[3])
            )
            if parts[3] != "all" and selected_date is None:
                raise ValueError("Invalid date")
        except ValueError:
            feedback = "This meal page is invalid. Use /meals to start again."
        else:
            reply, reply_markup = _recent_meals_reply(
                session, user_id, page=page, selected_date=selected_date
            )
            _add_text_outbox(session, user_id, chat_id, reply, reply_markup)
            feedback = "Meal history updated."
    elif action == "rpage" and chat_id is not None:
        try:
            page = int(parts[2])
            if str(page) != parts[2] or not 0 <= page <= 100000:
                raise ValueError("Invalid page")
        except ValueError:
            feedback = "This reusable meal page is invalid. Use /reusable."
        else:
            reply, markup = _reusable_meals_reply(session, user_id, page)
            _add_text_outbox(session, user_id, chat_id, reply, markup)
            feedback = "Reusable meals updated."
    elif action in ("confirm", "cancel") and target_id is not None:
        draft = session.scalar(
            select(NutritionDraft)
            .where(NutritionDraft.id == target_id, NutritionDraft.user_id == user_id)
            .with_for_update()
        )
        if draft is None:
            feedback = "This meal estimate expired or was already handled."
        elif _is_expired(draft.expires_at):
            editing_saved = draft.target_log_id is not None
            session.delete(draft)
            feedback = (
                "This meal edit expired. The saved meal is unchanged."
                if editing_saved
                else "This meal estimate expired. Nothing was saved."
            )
        elif action == "cancel":
            editing_saved = draft.target_log_id is not None
            session.delete(draft)
            feedback = (
                "Meal edit canceled. The saved meal is unchanged."
                if editing_saved
                else "Meal canceled. Nothing was saved."
            )
        elif draft.target_log_id is not None:
            log = session.scalar(
                select(NutritionLog)
                .where(
                    NutritionLog.id == draft.target_log_id,
                    NutritionLog.user_id == user_id,
                )
                .with_for_update()
            )
            if log is None:
                session.delete(draft)
                feedback = "The saved meal no longer exists; nothing was changed."
            else:
                log.description = draft.description
                log.calories = draft.calories
                log.protein_grams = draft.protein_grams
                log.carbohydrates_grams = draft.carbohydrates_grams
                log.fat_grams = draft.fat_grams
                log.fiber_grams = draft.fiber_grams
                session.delete(draft)
                feedback = "Saved meal updated."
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
    elif action == "edit" and target_id is not None and chat_id is not None:
        feedback = _start_nutrition_edit(session, user_id, chat_id, target_id)
    elif action == "save" and target_id is not None and chat_id is not None:
        feedback = _start_reusable_meal_setup(session, user_id, chat_id, target_id)
    elif action == "reuse" and target_id is not None and chat_id is not None:
        reusable = session.scalar(select(ReusableMeal).where(
            ReusableMeal.id == target_id, ReusableMeal.user_id == user_id
        ))
        if reusable is None:
            feedback = "That reusable meal is no longer available."
        else:
            extraction = NutritionExtraction.model_validate({
                "status": "meal", "description": reusable.description,
                "calories": reusable.calories, "protein_grams": reusable.protein_grams,
                "carbohydrates_grams": reusable.carbohydrates_grams,
                "fat_grams": reusable.fat_grams, "fiber_grams": reusable.fiber_grams,
            })
            _handle_nutrition_message(
                session, user_id, chat_id, extraction, reused_name=reusable.name
            )
            feedback = "See the message for your meal preview."
    elif action == "rdelete" and target_id is not None and chat_id is not None:
        reusable = session.scalar(select(ReusableMeal).where(
            ReusableMeal.id == target_id, ReusableMeal.user_id == user_id
        ))
        if reusable is None:
            feedback = "That reusable meal is no longer available."
        else:
            _add_text_outbox(
                session, user_id, chat_id,
                f"Delete reusable meal {reusable.name}? Previously logged meals are unchanged.",
                {"inline_keyboard": [[
                    {"text": "Delete reusable meal", "callback_data": f"nutrition:rdc:{reusable.id}"},
                    {"text": "Keep meal", "callback_data": f"nutrition:rkeep:{reusable.id}"},
                ]]},
            )
            feedback = "Please confirm deletion in the chat."
    elif action == "rdc" and target_id is not None:
        reusable = session.scalar(select(ReusableMeal).where(
            ReusableMeal.id == target_id, ReusableMeal.user_id == user_id
        ).with_for_update())
        if reusable is None:
            feedback = "That reusable meal is no longer available."
        else:
            session.delete(reusable)
            feedback = "Reusable meal deleted. Logged meals are unchanged."
    elif action == "rkeep" and target_id is not None:
        feedback = "Reusable meal unchanged."
    elif action == "delete" and target_id is not None and chat_id is not None:
        feedback = _request_nutrition_delete(session, user_id, chat_id, target_id)
    elif action == "delete_confirm" and target_id is not None:
        feedback = _delete_nutrition_log(session, user_id, target_id)
    elif action == "delete_cancel" and target_id is not None:
        log = session.scalar(
            select(NutritionLog).where(
                NutritionLog.id == target_id,
                NutritionLog.user_id == user_id,
            )
        )
        feedback = (
            "Deletion canceled. The meal is unchanged."
            if log is not None
            else "That meal is no longer available."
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
    session.execute(delete(WorkoutRoutineSetup).where(
        WorkoutRoutineSetup.user_id == user_id,
        WorkoutRoutineSetup.workout_id == workout_id,
    ))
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


def _handle_routine_callback(
    session: Session, user_id: UUID, payload: dict[str, object]
) -> None:
    callback = _telegram_callback(payload)
    if callback is None or not isinstance(callback.get("id"), str):
        return
    callback_id = callback["id"]
    message = callback.get("message")
    chat = message.get("chat") if isinstance(message, dict) else None
    private = isinstance(chat, dict) and chat.get("type") == "private"
    chat_id = chat.get("id") if isinstance(chat, dict) else None
    if isinstance(chat_id, bool) or not isinstance(chat_id, (int, str)):
        chat_id = None
    chat_id = str(chat_id) if chat_id is not None else None
    message_id = message.get("message_id") if isinstance(message, dict) else None
    if isinstance(message_id, bool) or not isinstance(message_id, int):
        message_id = None
    data = callback.get("data")
    parts = data.split(":") if isinstance(data, str) else []
    action = parts[1] if len(parts) >= 3 and parts[0] == "rt" else None
    feedback = "This routine action is invalid."
    if not private:
        feedback = "For privacy, routines are only available in your private chat with RNR."
    elif action == "page" and len(parts) == 3 and chat_id is not None:
        try:
            page = int(parts[2])
            if str(page) != parts[2] or not 0 <= page <= 100000:
                raise ValueError("Invalid page")
        except ValueError:
            feedback = "This page is invalid. Use /routines."
        else:
            reply, markup = _routine_list(session, user_id, page)
            _add_text_outbox(session, user_id, chat_id, reply, markup)
            feedback = "Routine list updated."
    else:
        try:
            target_id = UUID(parts[2]) if len(parts) >= 3 else None
        except ValueError:
            target_id = None
        if action == "save" and len(parts) == 3 and target_id and chat_id is not None:
            feedback = _select_workout_for_routine(session, user_id, chat_id, target_id)
        elif action in ("start", "delete", "destroy", "keep") and len(parts) == 3 and target_id:
            routine = session.scalar(select(WorkoutRoutine).where(
                WorkoutRoutine.id == target_id, WorkoutRoutine.user_id == user_id
            ).with_for_update())
            if routine is None:
                feedback = "That routine is no longer available."
            elif action == "start" and chat_id is not None:
                _start_active_workout(session, user_id, chat_id, routine)
                feedback = "See the chat for your workout."
            elif action == "delete" and chat_id is not None:
                _add_text_outbox(
                    session, user_id, chat_id,
                    f"Delete routine {routine.name}? Previous workouts will not change.",
                    {"inline_keyboard": [[
                        {"text": "Delete routine", "callback_data": f"rt:destroy:{routine.id.hex}"},
                        {"text": "Keep routine", "callback_data": f"rt:keep:{routine.id.hex}"},
                    ]]},
                )
                feedback = "Please confirm deletion in the chat."
            elif action == "destroy":
                session.delete(routine)
                feedback = "Routine deleted. Previous workouts are unchanged."
            elif action == "keep":
                feedback = "Routine unchanged."
        elif action in ("select", "done", "skip") and target_id and chat_id is not None:
            expected_length = 5 if action == "select" else 6
            try:
                if len(parts) != expected_length:
                    raise ValueError("Invalid callback")
                revision = int(parts[3])
                exercise_index = int(parts[4])
                set_index = int(parts[5]) if len(parts) == 6 else None
                if revision < 0 or exercise_index < 0 or (set_index is not None and set_index < 0):
                    raise ValueError("Invalid callback")
            except ValueError:
                feedback = "This routine action is invalid."
            else:
                session.scalar(select(UserProfile.id).where(UserProfile.id == user_id).with_for_update())
                active = session.scalar(select(ActiveWorkoutSession).where(
                    ActiveWorkoutSession.id == target_id,
                    ActiveWorkoutSession.user_id == user_id,
                ).with_for_update())
                if active is None or not active.routine_plan or _is_expired(active.expires_at):
                    feedback = "This workout is no longer active."
                elif active.revision != revision:
                    feedback = "This view is outdated. Use /session for the current workout."
                else:
                    plan = ActiveRoutine.model_validate(active.routine_plan)
                    if exercise_index >= len(plan.exercises):
                        feedback = "This exercise is no longer available."
                    else:
                        exercise = plan.exercises[exercise_index]
                        if action == "select":
                            active.current_exercise = exercise.name
                            active.revision += 1
                            active.expires_at = datetime.now(UTC) + ACTIVE_WORKOUT_TTL
                            reply, markup = _routine_session_reply(active)
                            _add_text_outbox(session, user_id, chat_id, reply, markup)
                            feedback = "Exercise selected."
                        else:
                            next_index = next(
                                (i for i, item in enumerate(exercise.sets) if item.status == "pending"),
                                None,
                            )
                            if (
                                active.current_exercise != exercise.name
                                or set_index is None or set_index != next_index
                            ):
                                feedback = "That set is no longer pending. Use /session."
                            elif action == "skip":
                                exercise.sets[set_index].status = "skipped"
                                active.routine_plan = plan.model_dump(mode="json")
                                active.revision += 1
                                active.expires_at = datetime.now(UTC) + ACTIVE_WORKOUT_TTL
                                reply, markup = _routine_session_reply(active)
                                _add_text_outbox(session, user_id, chat_id, f"Set skipped.\n\n{reply}", markup)
                                feedback = "Set skipped."
                            else:
                                completed = [ExerciseDraft.model_validate(item) for item in active.exercises]
                                batch = WorkoutSetBatch(status="sets", entries=[
                                    WorkoutSetEntry(exercise=exercise.name, set=exercise.sets[set_index].target)
                                ])
                                _handle_active_workout_set(
                                    session, user_id, chat_id, active.id, completed,
                                    active.current_exercise, False, active.revision, batch, False,
                                )
                                feedback = "See the chat for your workout."
    session.add(OutboxMessage(
        user_id=user_id, provider="telegram",
        payload={"action": "answer_callback_query", "callback_query_id": callback_id, "text": feedback},
    ))
    if chat_id is not None and message_id is not None:
        session.add(OutboxMessage(
            user_id=user_id, provider="telegram",
            payload={"action": "remove_inline_keyboard", "chat_id": chat_id, "message_id": message_id},
        ))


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
            with get_session_factory()() as session, session.begin():
                session.execute(
                    delete(NutritionPhotoSetup).where(
                        NutritionPhotoSetup.expires_at <= datetime.now(UTC)
                    )
                )
                session.execute(
                    delete(ReusableMealSetup).where(
                        ReusableMealSetup.expires_at <= datetime.now(UTC)
                    )
                )
                session.execute(
                    delete(WorkoutRoutineSetup).where(
                        WorkoutRoutineSetup.expires_at <= datetime.now(UTC)
                    )
                )
            _deliver_pending_outbox_messages()
        except SQLAlchemyError as exc:
            logger.error("Worker maintenance failed (%s)", type(exc).__name__)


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