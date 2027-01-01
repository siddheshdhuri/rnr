"""Add standalone cardio activities and confirmation drafts.

Revision ID: 0015_cardio_activities
Revises: 0014_fasting_goal
"""

import sqlalchemy as sa
from alembic import op

revision = "0015_cardio_activities"
down_revision = "0014_fasting_goal"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "cardio_activities",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("user_profiles.id"), nullable=False),
        sa.Column("activity", sa.String(80), nullable=False),
        sa.Column("duration_minutes", sa.Integer(), nullable=False),
        sa.Column("distance", sa.Float(), nullable=True),
        sa.Column("distance_unit", sa.String(2), nullable=True),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("duration_minutes BETWEEN 1 AND 1440", name="ck_cardio_activity_duration"),
        sa.CheckConstraint(
            "(distance IS NULL AND distance_unit IS NULL) OR "
            "(distance IS NOT NULL AND distance_unit IS NOT NULL AND distance BETWEEN 0 AND 10000 "
            "AND distance_unit IN ('km', 'mi'))",
            name="ck_cardio_activity_distance",
        ),
    )
    op.create_index("ix_cardio_activities_user_id", "cardio_activities", ["user_id"])
    op.create_table(
        "cardio_drafts",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("user_profiles.id"), nullable=False),
        sa.Column("target_id", sa.Uuid(), sa.ForeignKey("cardio_activities.id", ondelete="CASCADE"), nullable=True),
        sa.Column("activity", sa.String(80), nullable=False),
        sa.Column("duration_minutes", sa.Integer(), nullable=False),
        sa.Column("distance", sa.Float(), nullable=True),
        sa.Column("distance_unit", sa.String(2), nullable=True),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("user_id", name="uq_cardio_drafts_user_id"),
        sa.CheckConstraint("duration_minutes BETWEEN 1 AND 1440", name="ck_cardio_draft_duration"),
        sa.CheckConstraint(
            "(distance IS NULL AND distance_unit IS NULL) OR "
            "(distance IS NOT NULL AND distance_unit IS NOT NULL AND distance BETWEEN 0 AND 10000 "
            "AND distance_unit IN ('km', 'mi'))",
            name="ck_cardio_draft_distance",
        ),
    )
    op.create_index("ix_cardio_drafts_expires_at", "cardio_drafts", ["expires_at"])


def downgrade() -> None:
    op.drop_index("ix_cardio_drafts_expires_at", table_name="cardio_drafts")
    op.drop_table("cardio_drafts")
    op.drop_index("ix_cardio_activities_user_id", table_name="cardio_activities")
    op.drop_table("cardio_activities")
