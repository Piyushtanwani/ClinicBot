"""Add clinic_channels and processed_whatsapp_messages tables.

Revision ID: 0004_whatsapp_tables
Revises: 0003_telegram_tables
Create Date: 2026-12-25
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0004_whatsapp_tables"
down_revision: Union[str, None] = "0003_telegram_tables"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "clinic_channels",
        sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
        sa.Column("clinic_id", sa.Integer(), nullable=False),
        sa.Column("platform", sa.String(length=32), nullable=False),
        sa.Column("external_channel_id", sa.String(length=128), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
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
            name="fk_clinic_channels_clinic_id_clinics",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_clinic_channels"),
        sa.UniqueConstraint(
            "platform",
            "external_channel_id",
            name="uq_clinic_channels_platform_external_id",
        ),
    )
    op.create_index(
        "ix_clinic_channels_clinic_id", "clinic_channels", ["clinic_id"]
    )

    op.create_table(
        "processed_whatsapp_messages",
        sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
        sa.Column("wamid", sa.String(length=128), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.PrimaryKeyConstraint("id", name="pk_processed_whatsapp_messages"),
        sa.UniqueConstraint(
            "wamid", name="uq_processed_whatsapp_messages_wamid"
        ),
    )
    op.create_index(
        "ix_processed_whatsapp_messages_wamid",
        "processed_whatsapp_messages",
        ["wamid"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_table("processed_whatsapp_messages")
    op.drop_table("clinic_channels")
