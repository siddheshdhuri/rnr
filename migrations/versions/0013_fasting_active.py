"""Ensure a user has at most one active fast.

Revision ID: 0013_fasting_active
Revises: 0012_workout_routines
"""

import sqlalchemy as sa
from alembic import op

revision = "0013_fasting_active"
down_revision = "0012_workout_routines"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "uq_fasting_logs_active_user",
        "fasting_logs",
        ["user_id"],
        unique=True,
        postgresql_where=sa.text("ended_at IS NULL"),
        sqlite_where=sa.text("ended_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_fasting_logs_active_user", table_name="fasting_logs")
