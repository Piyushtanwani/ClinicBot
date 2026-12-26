"""Add telegram_user_contexts and processed_telegram_updates tables.

Revision ID: 0003_telegram_tables
Revises: 0002_conversation_sessions
Create Date: 2026-12-25
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0003_telegram_tables"
down_revision: Union[str, None] = "0002_conversation_sessions"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "telegram_user_contexts",
        sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
        sa.Column("telegram_user_id", sa.String(length=64), nullable=False),
        sa.Column("clinic_id", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.ForeignKeyConstraint(
            ["clinic_id"],
            ["clinics.id"],
            name="fk_telegram_user_contexts_clinic_id_clinics",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_telegram_user_contexts"),
        sa.UniqueConstraint(
            "telegram_user_id", name="uq_telegram_user_contexts_telegram_user_id"
        ),
    )
    op.create_index(
        "ix_telegram_user_contexts_telegram_user_id",
        "telegram_user_contexts",
        ["telegram_user_id"],
        unique=True,
    )
    op.create_index(
        "ix_telegram_user_contexts_clinic_id",
        "telegram_user_contexts",
        ["clinic_id"],
    )

    op.create_table(
        "processed_telegram_updates",
        sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
        sa.Column("update_id", sa.BigInteger(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.PrimaryKeyConstraint("id", name="pk_processed_telegram_updates"),
        sa.UniqueConstraint(
            "update_id", name="uq_processed_telegram_updates_update_id"
        ),
    )
    op.create_index(
        "ix_processed_telegram_updates_update_id",
        "processed_telegram_updates",
        ["update_id"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_table("processed_telegram_updates")
    op.drop_table("telegram_user_contexts")
