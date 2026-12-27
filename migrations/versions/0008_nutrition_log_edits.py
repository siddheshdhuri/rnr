"""Allow nutrition drafts to edit confirmed meal logs.

Revision ID: 0008_nutrition_log_edits
Revises: 0007_nutrition_goals
"""

import sqlalchemy as sa
from alembic import op

revision = "0008_nutrition_log_edits"
down_revision = "0007_nutrition_goals"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "nutrition_drafts",
        sa.Column("target_log_id", sa.Uuid(), nullable=True),
    )
    op.create_foreign_key(
        "fk_nutrition_drafts_target_log_id_nutrition_logs",
        "nutrition_drafts",
        "nutrition_logs",
        ["target_log_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_index(
        "ix_nutrition_drafts_target_log_id",
        "nutrition_drafts",
        ["target_log_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_nutrition_drafts_target_log_id",
        table_name="nutrition_drafts",
    )
    op.drop_constraint(
        "fk_nutrition_drafts_target_log_id_nutrition_logs",
        "nutrition_drafts",
        type_="foreignkey",
    )
    op.drop_column("nutrition_drafts", "target_log_id")
