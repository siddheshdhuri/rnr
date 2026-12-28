"""Store ingredient review details for temporary meal drafts.

Revision ID: 0010_nutrition_ingredients
Revises: 0009_nutrition_photo_setup
"""

import sqlalchemy as sa
from alembic import op

revision = "0010_nutrition_ingredients"
down_revision = "0009_nutrition_photo_setup"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "nutrition_drafts", sa.Column("ingredients", sa.JSON(), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("nutrition_drafts", "ingredients")
