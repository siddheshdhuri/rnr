"""Support workouts logged set by set during a gym session.

Revision ID: 0006_live_workout_sessions
Revises: 0005_nutrition_fiber
"""

import sqlalchemy as sa
from alembic import op

revision = "0006_live_workout_sessions"
down_revision = "0005_nutrition_fiber"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "workout_drafts",
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "workout_drafts",
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_table(
        "active_workout_sessions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("exercises", sa.JSON(), nullable=False),
        sa.Column("current_exercise", sa.String(length=80), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["user_id"], ["user_profiles.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", name="uq_active_workout_sessions_user_id"),
    )
    op.create_index(
        "ix_active_workout_sessions_expires_at",
        "active_workout_sessions",
        ["expires_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_active_workout_sessions_expires_at",
        table_name="active_workout_sessions",
    )
    op.drop_table("active_workout_sessions")
    op.drop_column("workout_drafts", "ended_at")
    op.drop_column("workout_drafts", "started_at")
