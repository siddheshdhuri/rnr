"""Add user nutrition goals and temporary setup state.

Revision ID: 0007_nutrition_goals
Revises: 0006_live_workout_sessions
"""

import sqlalchemy as sa
from alembic import op

revision = "0007_nutrition_goals"
down_revision = "0006_live_workout_sessions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "nutrition_goals",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("goal", sa.String(length=32), nullable=False),
        sa.Column("calories", sa.Integer(), nullable=False),
        sa.Column("protein_grams", sa.Integer(), nullable=False),
        sa.Column("carbohydrates_grams", sa.Integer(), nullable=False),
        sa.Column("fat_grams", sa.Integer(), nullable=False),
        sa.Column("fiber_grams", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["user_id"], ["user_profiles.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", name="uq_nutrition_goals_user_id"),
    )
    op.create_table(
        "nutrition_goal_setups",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("step", sa.String(length=32), nullable=False),
        sa.Column("answers", sa.JSON(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["user_id"], ["user_profiles.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", name="uq_nutrition_goal_setups_user_id"),
    )
    op.create_index(
        "ix_nutrition_goal_setups_expires_at",
        "nutrition_goal_setups",
        ["expires_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_nutrition_goal_setups_expires_at",
        table_name="nutrition_goal_setups",
    )
    op.drop_table("nutrition_goal_setups")
    op.drop_table("nutrition_goals")
