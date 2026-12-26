"""Allow workout confirmation drafts to edit existing sessions.

Revision ID: 0003_workout_edit_drafts
Revises: 0002_workout_drafts
"""

import sqlalchemy as sa
from alembic import op

revision = "0003_workout_edit_drafts"
down_revision = "0002_workout_drafts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "workout_drafts",
        sa.Column("target_session_id", sa.Uuid(), nullable=True),
    )
    op.create_foreign_key(
        "fk_workout_drafts_target_session_id_workout_sessions",
        "workout_drafts",
        "workout_sessions",
        ["target_session_id"],
        ["id"],
    )


def downgrade() -> None:
    op.drop_constraint(
        "fk_workout_drafts_target_session_id_workout_sessions",
        "workout_drafts",
        type_="foreignkey",
    )
    op.drop_column("workout_drafts", "target_session_id")
