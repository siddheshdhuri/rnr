"""Add named reusable meals and temporary selection state.

Revision ID: 0011_reusable_meals
Revises: 0010_nutrition_ingredients
"""

import sqlalchemy as sa
from alembic import op

revision = "0011_reusable_meals"
down_revision = "0010_nutrition_ingredients"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "reusable_meals",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(60), nullable=False),
        sa.Column("name_key", sa.String(120), nullable=False),
        sa.Column("description", sa.String(1000), nullable=False),
        sa.Column("calories", sa.Integer(), nullable=False),
        sa.Column("protein_grams", sa.Float(), nullable=False),
        sa.Column("carbohydrates_grams", sa.Float(), nullable=False),
        sa.Column("fat_grams", sa.Float(), nullable=False),
        sa.Column("fiber_grams", sa.Float(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["user_profiles.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", "name_key", name="uq_reusable_meals_user_name"),
    )
    op.create_table(
        "reusable_meal_setups",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("nutrition_log_id", sa.Uuid(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["user_profiles.id"]),
        sa.ForeignKeyConstraint(["nutrition_log_id"], ["nutrition_logs.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", name="uq_reusable_meal_setups_user_id"),
    )
    op.create_index("ix_reusable_meal_setups_expires_at", "reusable_meal_setups", ["expires_at"])


def downgrade() -> None:
    op.drop_index("ix_reusable_meal_setups_expires_at", table_name="reusable_meal_setups")
    op.drop_table("reusable_meal_setups")
    op.drop_table("reusable_meals")
