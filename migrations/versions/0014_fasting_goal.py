"""Add an optional goal for the active fast.

Revision ID: 0014_fasting_goal
Revises: 0013_fasting_active
"""

import sqlalchemy as sa
from alembic import op

revision = "0014_fasting_goal"
down_revision = "0013_fasting_active"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("fasting_logs", sa.Column("goal_hours", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("fasting_logs", "goal_hours")
