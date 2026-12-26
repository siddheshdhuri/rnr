"""Add pending nutrition confirmation drafts.

Revision ID: 0004_nutrition_drafts
Revises: 0003_workout_edit_drafts
"""

import sqlalchemy as sa
from alembic import op

revision = "0004_nutrition_drafts"
down_revision = "0003_workout_edit_drafts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "nutrition_drafts",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("description", sa.String(length=1000), nullable=False),
        sa.Column("calories", sa.Integer(), nullable=False),
        sa.Column("protein_grams", sa.Float(), nullable=False),
        sa.Column("carbohydrates_grams", sa.Float(), nullable=False),
        sa.Column("fat_grams", sa.Float(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["user_id"], ["user_profiles.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", name="uq_nutrition_drafts_user_id"),
    )
    op.create_index(
        "ix_nutrition_drafts_expires_at", "nutrition_drafts", ["expires_at"]
    )


def downgrade() -> None:
    op.drop_index("ix_nutrition_drafts_expires_at", table_name="nutrition_drafts")
    op.drop_table("nutrition_drafts")
