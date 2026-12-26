"""Messaging channel routing and WhatsApp webhook idempotency models."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import Boolean, DateTime, ForeignKey, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database.base import Base

if TYPE_CHECKING:
    from app.models.clinic import Clinic


class ClinicChannel(Base):
    """Maps an external messaging channel (e.g. WhatsApp phone_number_id) to a clinic."""

    __tablename__ = "clinic_channels"
    __table_args__ = (
        UniqueConstraint(
            "platform",
            "external_channel_id",
            name="uq_clinic_channels_platform_external_id",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    clinic_id: Mapped[int] = mapped_column(
        ForeignKey("clinics.id", ondelete="CASCADE"), nullable=False, index=True
    )
    platform: Mapped[str] = mapped_column(String(32), nullable=False)
    external_channel_id: Mapped[str] = mapped_column(String(128), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    clinic: Mapped[Clinic] = relationship()


class ProcessedWhatsAppMessage(Base):
    """Tracks processed WhatsApp message IDs (`wamid`) to prevent duplicate handling."""

    __tablename__ = "processed_whatsapp_messages"

    id: Mapped[int] = mapped_column(primary_key=True)
    wamid: Mapped[str] = mapped_column(
        String(128), nullable=False, unique=True, index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
