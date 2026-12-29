"""Read queries shared by the Telegram bot replies and the Mini App API."""

import logging
from datetime import UTC, date, datetime, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import NutritionGoal, NutritionLog, UserProfile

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
