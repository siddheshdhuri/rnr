"""Add reusable workout routines and active routine progress.

Revision ID: 0012_workout_routines
Revises: 0011_reusable_meals
"""

import sqlalchemy as sa
from alembic import op

revision = "0012_workout_routines"
down_revision = "0011_reusable_meals"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("active_workout_sessions", sa.Column("routine_plan", sa.JSON(), nullable=True))
    op.add_column(
        "active_workout_sessions",
        sa.Column("revision", sa.Integer(), server_default="0", nullable=False),
    )
    op.create_table(
        "workout_routines",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(60), nullable=False),
        sa.Column("name_key", sa.String(120), nullable=False),
        sa.Column("exercises", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["user_profiles.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", "name_key", name="uq_workout_routines_user_name"),
    )
    op.create_table(
        "workout_routine_setups",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("workout_id", sa.Uuid(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["user_profiles.id"]),
        sa.ForeignKeyConstraint(["workout_id"], ["workout_sessions.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", name="uq_workout_routine_setups_user_id"),
    )
    op.create_index("ix_workout_routine_setups_expires_at", "workout_routine_setups", ["expires_at"])


def downgrade() -> None:
    op.drop_index("ix_workout_routine_setups_expires_at", table_name="workout_routine_setups")
    op.drop_table("workout_routine_setups")
    op.drop_table("workout_routines")
    op.drop_column("active_workout_sessions", "revision")
    op.drop_column("active_workout_sessions", "routine_plan")
