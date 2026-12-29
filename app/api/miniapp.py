"""Read-only JSON API for the Telegram Mini App."""

import logging
from datetime import UTC, date, datetime
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel
from sqlalchemy.exc import SQLAlchemyError

from app.api.auth import current_user_id
from app.core.nutrition_goals import goal_label
from app.core.reports import nutrition_day, user_timezone, workout_history
from app.db.session import get_session_factory

router = APIRouter(prefix="/api")
logger = logging.getLogger(__name__)

NUTRIENTS = ("calories", "protein_grams", "carbohydrates_grams", "fat_grams", "fiber_grams")
WORKOUT_PAGE_SIZE = 10


class Nutrients(BaseModel):
    calories: float | None
    protein_grams: float | None
    carbohydrates_grams: float | None
    fat_grams: float | None
    fiber_grams: float | None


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

    totals: dict[str, float | None] = {}
    missing: dict[str, int] = {}
    for name in NUTRIENTS:
        recorded = [value for meal in meals if (value := getattr(meal, name)) is not None]
        missing[name] = len(meals) - len(recorded)
        # No meals means zero; meals with no estimates means unknown.
        totals[name] = sum(recorded) if recorded or not meals else None

    items = []
    for meal in meals:
        consumed_at = meal.consumed_at
        if consumed_at.tzinfo is None:
            consumed_at = consumed_at.replace(tzinfo=UTC)
        items.append(
            Meal(
                id=meal.id,
                time=consumed_at.astimezone(timezone).strftime("%H:%M"),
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
        totals=Nutrients(**totals),
        missing=missing,
        meals=items,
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

    def local_time(value: datetime) -> datetime:
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.astimezone(timezone)

    return WorkoutHistory(
        timezone=timezone.key,
        timezone_configured=configured,
        workouts=[
            Workout(
                id=workout.id,
                logged_at=local_time(workout.started_at or workout.created_at),
                used_saved_time=workout.started_at is None,
                ended_at=local_time(workout.ended_at) if workout.ended_at else None,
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
