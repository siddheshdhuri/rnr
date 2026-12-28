"""Add temporary photo meal clarification state.

Revision ID: 0009_nutrition_photo_setup
Revises: 0008_nutrition_log_edits
"""

import sqlalchemy as sa
from alembic import op

revision = "0009_nutrition_photo_setup"
down_revision = "0008_nutrition_log_edits"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "nutrition_photo_setups",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("description", sa.String(length=1000), nullable=False),
        sa.Column("caption", sa.String(length=1024), nullable=True),
        sa.Column("answers", sa.JSON(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["user_id"], ["user_profiles.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", name="uq_nutrition_photo_setups_user_id"),
    )
    op.create_index(
        "ix_nutrition_photo_setups_expires_at",
        "nutrition_photo_setups",
        ["expires_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_nutrition_photo_setups_expires_at",
        table_name="nutrition_photo_setups",
    )
    op.drop_table("nutrition_photo_setups")
