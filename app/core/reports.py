"""Read queries shared by the Telegram bot replies and the Mini App API."""

import logging
import math
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core.fasting import as_utc
from app.core.workout import normalize_weight_unit
from app.db.models import FastingLog, NutritionGoal, NutritionLog, UserProfile, WorkoutSession, WorkoutSet

logger = logging.getLogger(__name__)


def user_timezone(session: Session, user_id: UUID) -> tuple[ZoneInfo, bool, bool]:
    """Return the user's timezone, whether it is configured, and whether it is invalid."""
    profile = session.get(UserProfile, user_id)
    configured_timezone = profile.timezone if profile is not None else None
    timezone_name = configured_timezone or "UTC"
    try:
        timezone = ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, ValueError):
        logger.warning("Ignoring invalid saved timezone; using UTC")
        return ZoneInfo("UTC"), False, True
    return timezone, configured_timezone is not None, False


def nutrition_day_bounds(today: date, timezone: ZoneInfo) -> tuple[datetime, datetime]:
    local_start = datetime.combine(today, datetime.min.time(), tzinfo=timezone)
    local_end = datetime.combine(
        today + timedelta(days=1), datetime.min.time(), tzinfo=timezone
    )
    return local_start.astimezone(UTC), local_end.astimezone(UTC)


def fasting_calendar(
    session: Session, user_id: UUID, first_day: date, now: datetime, timezone: ZoneInfo
) -> tuple[dict[date, tuple[int, int]], int]:
    """Group valid completed fasts by local end date: (longest seconds, count)."""
    start, _ = nutrition_day_bounds(first_day, timezone)
    rows = session.execute(
        select(FastingLog.started_at, FastingLog.ended_at).where(
            FastingLog.user_id == user_id,
            FastingLog.ended_at >= start,
            FastingLog.ended_at <= now,
        )
    )
    days: dict[date, tuple[int, int]] = {}
    invalid_count = 0
    for started_at, ended_at in rows:
        assert ended_at is not None
        duration = (as_utc(ended_at) - as_utc(started_at)).total_seconds()
        if duration < 0:
            invalid_count += 1
            continue
        day = as_utc(ended_at).astimezone(timezone).date()
        previous = days.get(day)
        seconds = int(duration)
        days[day] = (max(previous[0], seconds), previous[1] + 1) if previous else (seconds, 1)
    if invalid_count:
        logger.warning("Excluded %d completed fasts with invalid times from calendar", invalid_count)
    return days, invalid_count


def nutrition_day(
    session: Session, user_id: UUID, day: date, timezone: ZoneInfo
) -> tuple[list[NutritionLog], NutritionGoal | None]:
    """Return the meals consumed on a local day and the current targets."""
    day_start, day_end = nutrition_day_bounds(day, timezone)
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
    goal = session.scalar(
        select(NutritionGoal).where(NutritionGoal.user_id == user_id)
    )
    return meals, goal


def nutrition_meals_by_day(
    session: Session, user_id: UUID, first_day: date, last_day: date, timezone: ZoneInfo
) -> dict[date, list[NutritionLog]]:
    start, _ = nutrition_day_bounds(first_day, timezone)
    _, end = nutrition_day_bounds(last_day, timezone)
    meals = session.scalars(
        select(NutritionLog).where(
            NutritionLog.user_id == user_id,
            NutritionLog.consumed_at >= start,
            NutritionLog.consumed_at < end,
        )
    )
    grouped: dict[date, list[NutritionLog]] = defaultdict(list)
    for meal in meals:
        consumed_at = meal.consumed_at
        assert consumed_at is not None
        if consumed_at.tzinfo is None:
            consumed_at = consumed_at.replace(tzinfo=UTC)
        grouped[consumed_at.astimezone(timezone).date()].append(meal)
    return grouped


def nutrition_history(
    session: Session, user_id: UUID, today_start: datetime, offset: int, limit: int
) -> tuple[list[NutritionLog], bool]:
    logged_at = func.coalesce(NutritionLog.consumed_at, NutritionLog.created_at)
    meals = list(
        session.scalars(
            select(NutritionLog)
            .where(
                NutritionLog.user_id == user_id,
                or_(NutritionLog.consumed_at < today_start, NutritionLog.consumed_at.is_(None)),
            )
            .order_by(logged_at.desc(), NutritionLog.id.desc())
            .offset(offset)
            .limit(limit + 1)
        )
    )
    return meals[:limit], len(meals) > limit


def workout_history(
    session: Session, user_id: UUID, offset: int, limit: int
) -> tuple[list[WorkoutSession], list[WorkoutSet], bool]:
    workout_date = func.coalesce(WorkoutSession.started_at, WorkoutSession.created_at)
    workouts = list(
        session.scalars(
            select(WorkoutSession)
            .where(WorkoutSession.user_id == user_id)
            .order_by(workout_date.desc(), WorkoutSession.id.desc())
            .offset(offset)
            .limit(limit + 1)
        )
    )
    has_more = len(workouts) > limit
    workouts = workouts[:limit]
    if not workouts:
        return workouts, [], has_more
    sets = list(
        session.scalars(
            select(WorkoutSet)
            .where(WorkoutSet.session_id.in_([workout.id for workout in workouts]))
            .order_by(WorkoutSet.exercise, WorkoutSet.set_number, WorkoutSet.id)
        )
    )
    return workouts, sets, has_more


@dataclass
class WorkoutWeekStats:
    session_ids: set[UUID] = field(default_factory=set)
    active_days: set[date] = field(default_factory=set)
    exercises: dict[str, tuple[str, int]] = field(default_factory=dict)


def workout_weekly_counts(
    session: Session, user_id: UUID, first_week: date, today: date, timezone: ZoneInfo
) -> dict[date, WorkoutWeekStats]:
    start, _ = nutrition_day_bounds(first_week, timezone)
    _, end = nutrition_day_bounds(today, timezone)
    workout_date = func.coalesce(WorkoutSession.started_at, WorkoutSession.created_at)
    rows = session.execute(
        select(WorkoutSession.id, workout_date, WorkoutSet.exercise, func.count(WorkoutSet.id))
        .outerjoin(WorkoutSet, WorkoutSet.session_id == WorkoutSession.id)
        .where(
            WorkoutSession.user_id == user_id, workout_date >= start, workout_date < end,
        )
        .group_by(WorkoutSession.id, workout_date, WorkoutSet.exercise)
    )
    counts: dict[date, WorkoutWeekStats] = defaultdict(WorkoutWeekStats)
    for session_id, logged_at, exercise, set_count in rows:
        if logged_at.tzinfo is None:
            logged_at = logged_at.replace(tzinfo=UTC)
        local_day = logged_at.astimezone(timezone).date()
        week_start = local_day - timedelta(days=local_day.weekday())
        week = counts[week_start]
        week.session_ids.add(session_id)
        week.active_days.add(local_day)
        if set_count:
            name = " ".join((exercise or "").split())
            key = exercise_key(name)
            previous = week.exercises.get(key)
            display = (
                min((previous[0], name), key=lambda item: (item.casefold(), item))
                if previous else name
            )
            week.exercises[key] = (display, set_count + (previous[1] if previous else 0))
    return counts


def exercise_key(name: str) -> str:
    return " ".join(name.split()).casefold()


def exercise_names(session: Session, user_id: UUID) -> dict[str, list[str]]:
    names = session.scalars(
        select(WorkoutSet.exercise)
        .join(WorkoutSession, WorkoutSession.id == WorkoutSet.session_id)
        .where(WorkoutSession.user_id == user_id)
        .distinct()
    )
    grouped: dict[str, list[str]] = {}
    for name in sorted(names, key=lambda value: (value.casefold(), value)):
        key = exercise_key(name)
        if key:
            grouped.setdefault(key, []).append(name)
    return grouped


def exercise_progress(
    session: Session, user_id: UUID, key: str
) -> tuple[list[tuple[WorkoutSession, WorkoutSet, float]], int, int] | None:
    matching_names = exercise_names(session, user_id).get(exercise_key(key))
    if not matching_names:
        return None

    workout_date = func.coalesce(WorkoutSession.started_at, WorkoutSession.created_at)
    rows = session.execute(
        select(WorkoutSession, WorkoutSet)
        .join(WorkoutSet, WorkoutSet.session_id == WorkoutSession.id)
        .where(WorkoutSession.user_id == user_id, WorkoutSet.exercise.in_(matching_names))
        .order_by(workout_date, WorkoutSession.id, WorkoutSet.set_number, WorkoutSet.id)
    )
    best: dict[UUID, tuple[WorkoutSession, WorkoutSet, float]] = {}
    excluded_sessions: set[UUID] = set()
    excluded_sets = 0
    for workout, workout_set in rows:
        weight = workout_set.weight
        unit = normalize_weight_unit(workout_set.weight_unit or "")
        if weight is None or not math.isfinite(weight) or weight < 0 or unit not in ("kg", "lb"):
            excluded_sets += 1
            excluded_sessions.add(workout.id)
            continue
        kilograms = weight if unit == "kg" else weight * 0.45359237
        previous = best.get(workout.id)
        score = (
            kilograms,
            workout_set.reps if workout_set.reps is not None else -1,
            -workout_set.set_number,
        )
        if previous is None:
            best[workout.id] = (workout, workout_set, kilograms)
        else:
            previous_set, previous_kg = previous[1], previous[2]
            previous_score = (
                previous_kg,
                previous_set.reps if previous_set.reps is not None else -1,
                -previous_set.set_number,
            )
            if score > previous_score:
                best[workout.id] = (workout, workout_set, kilograms)
    return list(best.values()), excluded_sets, len(excluded_sessions.difference(best))
