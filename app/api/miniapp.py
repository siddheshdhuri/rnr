"""Read-only JSON API for the Telegram Mini App."""

import logging
from datetime import UTC, date, datetime, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError

from app.api.auth import current_user_id
from app.core.fasting import fasting_calendar_start
from app.core.nutrition_goals import goal_label
from app.core.reports import (
    exercise_names, exercise_progress, fasting_calendar, nutrition_day, nutrition_day_bounds, nutrition_history,
    nutrition_meals_by_day, user_timezone, workout_history, workout_weekly_counts,
    WorkoutWeekStats,
)
from app.db.models import CardioActivity, FastingLog, NutritionLog
from app.db.session import get_session_factory

router = APIRouter(prefix="/api")
logger = logging.getLogger(__name__)

NUTRIENTS = ("calories", "protein_grams", "carbohydrates_grams", "fat_grams", "fiber_grams")
WORKOUT_PAGE_SIZE = 10
NUTRITION_PAGE_SIZE = 10
FASTING_PAGE_SIZE = 10
CARDIO_PAGE_SIZE = 10
WORKOUT_FREQUENCY_WEEKS = 4


def local_time(value: datetime, timezone: ZoneInfo) -> datetime:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(timezone)


class Nutrients(BaseModel):
    calories: float | None
    protein_grams: float | None
    carbohydrates_grams: float | None
    fat_grams: float | None
    fiber_grams: float | None


def nutrition_totals(
    meals: list[NutritionLog], *, zero_if_empty: bool = False
) -> tuple[Nutrients, dict[str, int]]:
    totals: dict[str, float | None] = {}
    missing: dict[str, int] = {}
    for name in NUTRIENTS:
        recorded = [value for meal in meals if (value := getattr(meal, name)) is not None]
        missing[name] = len(meals) - len(recorded)
        totals[name] = sum(recorded) if recorded or (zero_if_empty and not meals) else None
    return Nutrients(**totals), missing


class Meal(Nutrients):
    id: UUID
    time: str
    description: str | None


class Goal(Nutrients):
    label: str


class NutritionDay(BaseModel):
    date: date
    timezone: str
    timezone_configured: bool
    goal: Goal | None
    totals: Nutrients
    # Number of meals without an estimate, so partial totals can be flagged.
    missing: dict[str, int]
    meals: list[Meal]


class HistoricalMeal(Nutrients):
    id: UUID
    logged_at: datetime
    used_saved_time: bool
    description: str | None


class NutritionHistory(BaseModel):
    timezone: str
    meals: list[HistoricalMeal]
    has_more: bool
    page_size: int


class NutritionTrendDay(BaseModel):
    date: date
    meal_count: int
    totals: Nutrients
    missing: dict[str, int]


class NutritionTrends(BaseModel):
    timezone: str
    timezone_configured: bool
    days: list[NutritionTrendDay]


class ExerciseSet(BaseModel):
    id: UUID
    set_number: int
    reps: int | None
    weight: float | None
    weight_unit: str | None


class Exercise(BaseModel):
    name: str
    sets: list[ExerciseSet]


class Workout(BaseModel):
    id: UUID
    logged_at: datetime
    used_saved_time: bool
    ended_at: datetime | None
    exercises: list[Exercise]


class WorkoutHistory(BaseModel):
    timezone: str
    timezone_configured: bool
    workouts: list[Workout]
    has_more: bool
    page_size: int


class CardioItem(BaseModel):
    id: UUID
    activity: str
    duration_minutes: int
    distance: float | None
    distance_unit: str | None
    logged_at: datetime
    used_saved_time: bool


class CardioHistory(BaseModel):
    timezone: str
    timezone_configured: bool
    activities: list[CardioItem]
    has_more: bool
    page_size: int


class Fast(BaseModel):
    id: UUID
    started_at: datetime
    ended_at: datetime | None
    goal_hours: int | None


class FastingHistory(BaseModel):
    timezone: str
    timezone_configured: bool
    server_now: datetime
    active: Fast | None
    fasts: list[Fast]
    has_more: bool
    page_size: int


class FastingCalendarDay(BaseModel):
    date: date
    longest_seconds: int
    fast_count: int


class FastingCalendar(BaseModel):
    timezone: str
    timezone_configured: bool
    first_date: date
    through_date: date
    days: list[FastingCalendarDay]
    invalid_fasts: int


class WeeklyExerciseSets(BaseModel):
    name: str
    sets: int


class WorkoutWeek(BaseModel):
    week_start: date
    week_end: date
    sessions: int
    is_current: bool
    total_sets: int
    exercise_count: int
    active_days: int
    sets_per_active_day: float | None
    exercises: list[WeeklyExerciseSets]


class WorkoutFrequency(BaseModel):
    timezone: str
    timezone_configured: bool
    through_date: date
    weeks: list[WorkoutWeek]


class ExerciseOption(BaseModel):
    key: str
    name: str


class ExerciseList(BaseModel):
    exercises: list[ExerciseOption]


class ProgressPoint(BaseModel):
    session_id: UUID
    logged_at: datetime
    used_saved_time: bool
    weight_kg: float
    reps: int | None
    original_weight: float
    original_unit: str


class ExerciseProgress(BaseModel):
    timezone: str
    timezone_configured: bool
    points: list[ProgressPoint]
    excluded_sets: int
    sessions_without_valid_weight: int


@router.get("/nutrition/day")
def today_nutrition(
    response: Response, user_id: UUID = Depends(current_user_id)
) -> NutritionDay:
    response.headers["Cache-Control"] = "no-store"
    try:
        with get_session_factory()() as session:
            timezone, configured, _ = user_timezone(session, user_id)
            today = datetime.now(timezone).date()
            meals, goal = nutrition_day(session, user_id, today, timezone)
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Service temporarily unavailable") from exc

    totals, missing = nutrition_totals(meals, zero_if_empty=True)

    items = []
    for meal in meals:
        assert meal.consumed_at is not None
        items.append(
            Meal(
                id=meal.id,
                time=local_time(meal.consumed_at, timezone).strftime("%H:%M"),
                description=meal.description,
                **{name: getattr(meal, name) for name in NUTRIENTS},
            )
        )

    return NutritionDay(
        date=today,
        timezone=timezone.key,
        timezone_configured=configured,
        goal=goal
        and Goal(
            label=goal_label(goal.goal),
            **{name: getattr(goal, name) for name in NUTRIENTS},
        ),
        totals=totals,
        missing=missing,
        meals=items,
    )


@router.get("/nutrition/trends")
def nutrition_trends(
    response: Response, user_id: UUID = Depends(current_user_id)
) -> NutritionTrends:
    response.headers["Cache-Control"] = "no-store"
    try:
        with get_session_factory()() as session:
            timezone, configured, _ = user_timezone(session, user_id)
            today = datetime.now(timezone).date()
            first_day = today - timedelta(days=6)
            meals_by_day = nutrition_meals_by_day(
                session, user_id, first_day, today, timezone
            )
    except SQLAlchemyError as exc:
        logger.warning("Could not load nutrition trends: %s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Service temporarily unavailable") from exc

    days = []
    for offset in range(7):
        day = first_day + timedelta(days=offset)
        meals = meals_by_day.get(day, [])
        totals, missing = nutrition_totals(meals)
        days.append(NutritionTrendDay(
            date=day, meal_count=len(meals), totals=totals, missing=missing
        ))
    return NutritionTrends(timezone=timezone.key, timezone_configured=configured, days=days)


@router.get("/nutrition/history")
def past_nutrition(
    response: Response,
    offset: int = Query(default=0, ge=0),
    user_id: UUID = Depends(current_user_id),
) -> NutritionHistory:
    response.headers["Cache-Control"] = "no-store"
    try:
        with get_session_factory()() as session:
            timezone, _, _ = user_timezone(session, user_id)
            today_start, _ = nutrition_day_bounds(datetime.now(timezone).date(), timezone)
            meals, has_more = nutrition_history(
                session, user_id, today_start, offset, NUTRITION_PAGE_SIZE
            )
    except SQLAlchemyError as exc:
        logger.warning("Could not load nutrition history: %s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Service temporarily unavailable") from exc

    return NutritionHistory(
        timezone=timezone.key,
        meals=[
            HistoricalMeal(
                id=meal.id,
                logged_at=local_time(meal.consumed_at or meal.created_at, timezone),
                used_saved_time=meal.consumed_at is None,
                description=meal.description,
                **{name: getattr(meal, name) for name in NUTRIENTS},
            )
            for meal in meals
        ],
        has_more=has_more,
        page_size=NUTRITION_PAGE_SIZE,
    )


@router.get("/workouts")
def workouts(
    response: Response,
    offset: int = Query(default=0, ge=0),
    user_id: UUID = Depends(current_user_id),
) -> WorkoutHistory:
    response.headers["Cache-Control"] = "no-store"
    try:
        with get_session_factory()() as session:
            timezone, configured, _ = user_timezone(session, user_id)
            saved, sets, has_more = workout_history(session, user_id, offset, WORKOUT_PAGE_SIZE)
    except SQLAlchemyError as exc:
        logger.warning("Could not load workout history: %s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Service temporarily unavailable") from exc

    exercises: dict[UUID, dict[str, list[ExerciseSet]]] = {}
    for workout_set in sets:
        exercises.setdefault(workout_set.session_id, {}).setdefault(workout_set.exercise, []).append(
            ExerciseSet(
                id=workout_set.id,
                set_number=workout_set.set_number,
                reps=workout_set.reps,
                weight=workout_set.weight,
                weight_unit=workout_set.weight_unit,
            )
        )

    return WorkoutHistory(
        timezone=timezone.key,
        timezone_configured=configured,
        workouts=[
            Workout(
                id=workout.id,
                logged_at=local_time(workout.started_at or workout.created_at, timezone),
                used_saved_time=workout.started_at is None,
                ended_at=local_time(workout.ended_at, timezone) if workout.ended_at else None,
                exercises=[
                    Exercise(name=name, sets=items)
                    for name, items in exercises.get(workout.id, {}).items()
                ],
            )
            for workout in saved
        ],
        has_more=has_more,
        page_size=WORKOUT_PAGE_SIZE,
    )


@router.get("/cardio")
def cardio_history(
    response: Response,
    offset: int = Query(default=0, ge=0),
    user_id: UUID = Depends(current_user_id),
) -> CardioHistory:
    response.headers["Cache-Control"] = "no-store"
    try:
        with get_session_factory()() as session:
            timezone, configured, _ = user_timezone(session, user_id)
            activities = list(session.scalars(
                select(CardioActivity)
                .where(CardioActivity.user_id == user_id)
                .order_by(
                    func.coalesce(CardioActivity.occurred_at, CardioActivity.created_at).desc(),
                    CardioActivity.id.desc(),
                )
                .offset(offset).limit(CARDIO_PAGE_SIZE + 1)
            ))
            items = [
                CardioItem(
                    id=item.id, activity=item.activity, duration_minutes=item.duration_minutes,
                    distance=item.distance, distance_unit=item.distance_unit,
                    logged_at=local_time(item.occurred_at or item.created_at, timezone),
                    used_saved_time=item.occurred_at is None,
                )
                for item in activities[:CARDIO_PAGE_SIZE]
            ]
    except SQLAlchemyError as exc:
        logger.warning("Could not load cardio history: %s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Service temporarily unavailable") from exc

    return CardioHistory(
        timezone=timezone.key, timezone_configured=configured, activities=items,
        has_more=len(activities) > CARDIO_PAGE_SIZE, page_size=CARDIO_PAGE_SIZE,
    )


@router.get("/fasting")
def fasting_history(
    response: Response,
    offset: int = Query(default=0, ge=0),
    user_id: UUID = Depends(current_user_id),
) -> FastingHistory:
    response.headers["Cache-Control"] = "no-store"
    try:
        with get_session_factory()() as session:
            timezone, configured, _ = user_timezone(session, user_id)
            active = session.scalar(select(FastingLog).where(
                FastingLog.user_id == user_id, FastingLog.ended_at.is_(None)
            ))
            completed = list(session.scalars(
                select(FastingLog)
                .where(FastingLog.user_id == user_id, FastingLog.ended_at.is_not(None))
                .order_by(FastingLog.started_at.desc(), FastingLog.id.desc())
                .offset(offset)
                .limit(FASTING_PAGE_SIZE + 1)
            ))
            def item(fast: FastingLog) -> Fast:
                return Fast(
                    id=fast.id,
                    started_at=local_time(fast.started_at, timezone),
                    ended_at=local_time(fast.ended_at, timezone) if fast.ended_at else None,
                    goal_hours=fast.goal_hours if fast.ended_at is None else None,
                )

            active_item = item(active) if active else None
            items = [item(fast) for fast in completed[:FASTING_PAGE_SIZE]]
    except SQLAlchemyError as exc:
        logger.warning("Could not load fasting history: %s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Service temporarily unavailable") from exc

    return FastingHistory(
        timezone=timezone.key,
        timezone_configured=configured,
        server_now=datetime.now(UTC),
        active=active_item,
        fasts=items,
        has_more=len(completed) > FASTING_PAGE_SIZE,
        page_size=FASTING_PAGE_SIZE,
    )


@router.get("/fasting/calendar")
def fasting_calendar_history(
    response: Response, user_id: UUID = Depends(current_user_id)
) -> FastingCalendar:
    response.headers["Cache-Control"] = "no-store"
    try:
        with get_session_factory()() as session:
            timezone, configured, _ = user_timezone(session, user_id)
            now = datetime.now(UTC)
            today = now.astimezone(timezone).date()
            first_day = fasting_calendar_start(today)
            days, invalid_fasts = fasting_calendar(session, user_id, first_day, now, timezone)
    except SQLAlchemyError as exc:
        logger.warning("Could not load fasting calendar: %s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Service temporarily unavailable") from exc

    return FastingCalendar(
        timezone=timezone.key,
        timezone_configured=configured,
        first_date=first_day,
        through_date=today,
        days=[
            FastingCalendarDay(date=day, longest_seconds=values[0], fast_count=values[1])
            for day, values in sorted(days.items())
        ],
        invalid_fasts=invalid_fasts,
    )


@router.get("/workouts/frequency")
def workout_frequency(
    response: Response, user_id: UUID = Depends(current_user_id)
) -> WorkoutFrequency:
    response.headers["Cache-Control"] = "no-store"
    try:
        with get_session_factory()() as session:
            timezone, configured, _ = user_timezone(session, user_id)
            today = datetime.now(timezone).date()
            current_week = today - timedelta(days=today.weekday())
            first_week = current_week - timedelta(weeks=WORKOUT_FREQUENCY_WEEKS - 1)
            counts = workout_weekly_counts(session, user_id, first_week, today, timezone)
    except SQLAlchemyError as exc:
        logger.warning("Could not load workout frequency: %s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Service temporarily unavailable") from exc

    weeks = []
    for index in range(WORKOUT_FREQUENCY_WEEKS):
        start = first_week + timedelta(weeks=index)
        stats = counts.get(start, WorkoutWeekStats())
        total_sets = sum(count for _, count in stats.exercises.values())
        active_days = len(stats.active_days)
        weeks.append(WorkoutWeek(
            week_start=start,
            week_end=start + timedelta(days=6),
            sessions=len(stats.session_ids),
            is_current=start == current_week,
            total_sets=total_sets,
            exercise_count=sum(bool(key) for key in stats.exercises),
            active_days=active_days,
            sets_per_active_day=total_sets / active_days if active_days else None,
            exercises=[
                WeeklyExerciseSets(name=name or "Exercise not recorded", sets=count)
                for _, (name, count) in sorted(
                    stats.exercises.items(), key=lambda item: (-item[1][1], item[0])
                )
            ],
        ))
    return WorkoutFrequency(
        timezone=timezone.key, timezone_configured=configured, through_date=today, weeks=weeks
    )


@router.get("/exercises")
def exercises(response: Response, user_id: UUID = Depends(current_user_id)) -> ExerciseList:
    response.headers["Cache-Control"] = "no-store"
    try:
        with get_session_factory()() as session:
            names = exercise_names(session, user_id)
    except SQLAlchemyError as exc:
        logger.warning("Could not load exercises: %s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Service temporarily unavailable") from exc
    return ExerciseList(
        exercises=[
            ExerciseOption(key=key, name=" ".join(variants[0].split()))
            for key, variants in sorted(names.items())
        ]
    )


@router.get("/exercises/progress")
def progress(
    response: Response,
    exercise: str = Query(min_length=1, max_length=480),
    user_id: UUID = Depends(current_user_id),
) -> ExerciseProgress:
    response.headers["Cache-Control"] = "no-store"
    try:
        with get_session_factory()() as session:
            timezone, configured, _ = user_timezone(session, user_id)
            result = exercise_progress(session, user_id, exercise)
    except SQLAlchemyError as exc:
        logger.warning("Could not load exercise progression: %s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Service temporarily unavailable") from exc
    if result is None:
        raise HTTPException(status_code=404, detail="Exercise not found.")
    points, excluded_sets, excluded_sessions = result
    chart_points = []
    for workout, workout_set, weight_kg in points:
        assert workout_set.weight is not None and workout_set.weight_unit is not None
        chart_points.append(
            ProgressPoint(
                session_id=workout.id,
                logged_at=local_time(workout.started_at or workout.created_at, timezone),
                used_saved_time=workout.started_at is None,
                weight_kg=weight_kg,
                reps=workout_set.reps,
                original_weight=workout_set.weight,
                original_unit=workout_set.weight_unit,
            )
        )
    return ExerciseProgress(
        timezone=timezone.key,
        timezone_configured=configured,
        points=chart_points,
        excluded_sets=excluded_sets,
        sessions_without_valid_weight=excluded_sessions,
    )
