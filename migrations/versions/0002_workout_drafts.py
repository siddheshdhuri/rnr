"""Add pending workout confirmation drafts.

Revision ID: 0002_workout_drafts
Revises: 0001_initial_schema
"""

import sqlalchemy as sa
from alembic import op

revision = "0002_workout_drafts"
down_revision = "0001_initial_schema"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "workout_drafts",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("exercises", sa.JSON(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["user_id"], ["user_profiles.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", name="uq_workout_drafts_user_id"),
    )
    op.create_index("ix_workout_drafts_expires_at", "workout_drafts", ["expires_at"])


def downgrade() -> None:
    op.drop_index("ix_workout_drafts_expires_at", table_name="workout_drafts")
    op.drop_table("workout_drafts")
