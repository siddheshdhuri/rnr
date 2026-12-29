"""Read-only JSON API for the Telegram Mini App."""

from datetime import UTC, date, datetime
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel
from sqlalchemy.exc import SQLAlchemyError

from app.api.auth import current_user_id
from app.core.nutrition_goals import goal_label
from app.core.reports import nutrition_day, user_timezone
from app.db.session import get_session_factory

router = APIRouter(prefix="/api")

NUTRIENTS = ("calories", "protein_grams", "carbohydrates_grams", "fat_grams", "fiber_grams")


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
