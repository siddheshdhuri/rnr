"""Track estimated fiber in nutrition logs and drafts.

Revision ID: 0005_nutrition_fiber
Revises: 0004_nutrition_drafts
"""

import sqlalchemy as sa
from alembic import op

revision = "0005_nutrition_fiber"
down_revision = "0004_nutrition_drafts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "nutrition_logs",
        sa.Column("fiber_grams", sa.Float(), nullable=True),
    )
    op.add_column(
        "nutrition_drafts",
        sa.Column("fiber_grams", sa.Float(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("nutrition_drafts", "fiber_grams")
    op.drop_column("nutrition_logs", "fiber_grams")
