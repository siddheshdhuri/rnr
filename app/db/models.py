from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, JSON, String, UniqueConstraint, Uuid, func, text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class UserProfile(Base):
    __tablename__ = "user_profiles"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    timezone: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class ChannelUserLink(Base):
    __tablename__ = "channel_user_links"
    __table_args__ = (
        UniqueConstraint("provider", "provider_user_id", "provider_chat_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("user_profiles.id"), index=True)
    provider: Mapped[str] = mapped_column(String(32))
    provider_user_id: Mapped[str] = mapped_column(String(128))
    provider_chat_id: Mapped[str | None] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class WorkoutSession(Base):
    __tablename__ = "workout_sessions"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("user_profiles.id"), index=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    notes: Mapped[str | None] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class WorkoutDraft(Base):
    __tablename__ = "workout_drafts"
    __table_args__ = (UniqueConstraint("user_id", name="uq_workout_drafts_user_id"),)

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("user_profiles.id"))
    target_session_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("workout_sessions.id")
    )
    exercises: Mapped[list[dict[str, Any]]] = mapped_column(JSON)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ActiveWorkoutSession(Base):
    __tablename__ = "active_workout_sessions"
    __table_args__ = (
        UniqueConstraint("user_id", name="uq_active_workout_sessions_user_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("user_profiles.id"))
    exercises: Mapped[list[dict[str, Any]]] = mapped_column(JSON)
    current_exercise: Mapped[str | None] = mapped_column(String(80))
    routine_plan: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    revision: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class WorkoutSet(Base):
    __tablename__ = "workout_sets"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    session_id: Mapped[UUID] = mapped_column(ForeignKey("workout_sessions.id"), index=True)
    exercise: Mapped[str] = mapped_column(String(160))
    set_number: Mapped[int] = mapped_column(Integer)
    reps: Mapped[int | None] = mapped_column(Integer)
    weight: Mapped[float | None]
    weight_unit: Mapped[str | None] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class CardioActivity(Base):
    __tablename__ = "cardio_activities"
    __table_args__ = (
        CheckConstraint("duration_minutes BETWEEN 1 AND 1440", name="ck_cardio_activity_duration"),
        CheckConstraint(
            "(distance IS NULL AND distance_unit IS NULL) OR "
            "(distance IS NOT NULL AND distance_unit IS NOT NULL AND distance BETWEEN 0 AND 10000 "
            "AND distance_unit IN ('km', 'mi'))",
            name="ck_cardio_activity_distance",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("user_profiles.id"), index=True)
    activity: Mapped[str] = mapped_column(String(80))
    duration_minutes: Mapped[int] = mapped_column(Integer)
    distance: Mapped[float | None]
    distance_unit: Mapped[str | None] = mapped_column(String(2))
    occurred_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class CardioDraft(Base):
    __tablename__ = "cardio_drafts"
    __table_args__ = (
        UniqueConstraint("user_id", name="uq_cardio_drafts_user_id"),
        CheckConstraint("duration_minutes BETWEEN 1 AND 1440", name="ck_cardio_draft_duration"),
        CheckConstraint(
            "(distance IS NULL AND distance_unit IS NULL) OR "
            "(distance IS NOT NULL AND distance_unit IS NOT NULL AND distance BETWEEN 0 AND 10000 "
            "AND distance_unit IN ('km', 'mi'))",
            name="ck_cardio_draft_distance",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("user_profiles.id"))
    target_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("cardio_activities.id", ondelete="CASCADE")
    )
    activity: Mapped[str] = mapped_column(String(80))
    duration_minutes: Mapped[int] = mapped_column(Integer)
    distance: Mapped[float | None]
    distance_unit: Mapped[str | None] = mapped_column(String(2))
    occurred_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class WorkoutRoutine(Base):
    __tablename__ = "workout_routines"
    __table_args__ = (
        UniqueConstraint("user_id", "name_key", name="uq_workout_routines_user_name"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("user_profiles.id"))
    name: Mapped[str] = mapped_column(String(60))
    name_key: Mapped[str] = mapped_column(String(120))
    exercises: Mapped[list[dict[str, Any]]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class WorkoutRoutineSetup(Base):
    __tablename__ = "workout_routine_setups"
    __table_args__ = (
        UniqueConstraint("user_id", name="uq_workout_routine_setups_user_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("user_profiles.id"))
    workout_id: Mapped[UUID] = mapped_column(ForeignKey("workout_sessions.id", ondelete="CASCADE"))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class NutritionDraft(Base):
    __tablename__ = "nutrition_drafts"
    __table_args__ = (UniqueConstraint("user_id", name="uq_nutrition_drafts_user_id"),)

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("user_profiles.id"))
    target_log_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("nutrition_logs.id", ondelete="CASCADE"), index=True
    )
    description: Mapped[str] = mapped_column(String(1000))
    calories: Mapped[int] = mapped_column(Integer)
    protein_grams: Mapped[float]
    carbohydrates_grams: Mapped[float]
    fat_grams: Mapped[float]
    fiber_grams: Mapped[float | None]
    ingredients: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class FastingLog(Base):
    __tablename__ = "fasting_logs"
    __table_args__ = (
        Index(
            "uq_fasting_logs_active_user",
            "user_id",
            unique=True,
            postgresql_where=text("ended_at IS NULL"),
            sqlite_where=text("ended_at IS NULL"),
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("user_profiles.id"), index=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    goal_hours: Mapped[int | None] = mapped_column(Integer)
    notes: Mapped[str | None] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class NutritionLog(Base):
    __tablename__ = "nutrition_logs"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("user_profiles.id"), index=True)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    description: Mapped[str | None] = mapped_column(String)
    calories: Mapped[int | None] = mapped_column(Integer)
    protein_grams: Mapped[float | None]
    carbohydrates_grams: Mapped[float | None]
    fat_grams: Mapped[float | None]
    fiber_grams: Mapped[float | None]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ReusableMeal(Base):
    __tablename__ = "reusable_meals"
    __table_args__ = (
        UniqueConstraint("user_id", "name_key", name="uq_reusable_meals_user_name"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("user_profiles.id"))
    name: Mapped[str] = mapped_column(String(60))
    name_key: Mapped[str] = mapped_column(String(120))
    description: Mapped[str] = mapped_column(String(1000))
    calories: Mapped[int] = mapped_column(Integer)
    protein_grams: Mapped[float]
    carbohydrates_grams: Mapped[float]
    fat_grams: Mapped[float]
    fiber_grams: Mapped[float | None]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ReusableMealSetup(Base):
    __tablename__ = "reusable_meal_setups"
    __table_args__ = (
        UniqueConstraint("user_id", name="uq_reusable_meal_setups_user_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("user_profiles.id"))
    nutrition_log_id: Mapped[UUID] = mapped_column(
        ForeignKey("nutrition_logs.id", ondelete="CASCADE")
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class NutritionGoal(Base):
    __tablename__ = "nutrition_goals"
    __table_args__ = (
        UniqueConstraint("user_id", name="uq_nutrition_goals_user_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("user_profiles.id"))
    goal: Mapped[str] = mapped_column(String(32))
    calories: Mapped[int] = mapped_column(Integer)
    protein_grams: Mapped[int] = mapped_column(Integer)
    carbohydrates_grams: Mapped[int] = mapped_column(Integer)
    fat_grams: Mapped[int] = mapped_column(Integer)
    fiber_grams: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class NutritionGoalSetup(Base):
    __tablename__ = "nutrition_goal_setups"
    __table_args__ = (
        UniqueConstraint("user_id", name="uq_nutrition_goal_setups_user_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("user_profiles.id"))
    step: Mapped[str] = mapped_column(String(32))
    answers: Mapped[dict[str, Any]] = mapped_column(JSON)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class NutritionPhotoSetup(Base):
    __tablename__ = "nutrition_photo_setups"
    __table_args__ = (
        UniqueConstraint("user_id", name="uq_nutrition_photo_setups_user_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("user_profiles.id"))
    description: Mapped[str] = mapped_column(String(1000))
    caption: Mapped[str | None] = mapped_column(String(1024))
    answers: Mapped[list[str]] = mapped_column(JSON)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PhotoExtraction(Base):
    __tablename__ = "photo_extractions"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("user_profiles.id"), index=True)
    provider_file_id: Mapped[str | None] = mapped_column(String(256))
    extraction: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(32), default="pending")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class InboundEvent(Base):
    __tablename__ = "inbound_events"
    __table_args__ = (
        UniqueConstraint(
            "provider", "provider_event_id", name="uq_inbound_events_provider_provider_event_id"
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    provider: Mapped[str] = mapped_column(String(32))
    provider_event_id: Mapped[str] = mapped_column(String(128))
    payload: Mapped[dict[str, Any]] = mapped_column(JSON)
    delivery_attempts: Mapped[int] = mapped_column(Integer, default=1)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AgentJob(Base):
    __tablename__ = "agent_jobs"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    inbound_event_id: Mapped[UUID] = mapped_column(
        ForeignKey("inbound_events.id"), unique=True, index=True
    )
    status: Mapped[str] = mapped_column(String(32), default="pending", index=True)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class OutboxMessage(Base):
    __tablename__ = "outbox_messages"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("user_profiles.id"), index=True)
    provider: Mapped[str] = mapped_column(String(32))
    payload: Mapped[dict[str, Any]] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(32), default="pending", index=True)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    provider_message_id: Mapped[str | None] = mapped_column(String(128))
    last_error: Mapped[str | None] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )