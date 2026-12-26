"""Clinic ORM model."""

from __future__ import annotations

from datetime import datetime, time
from typing import TYPE_CHECKING

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    JSON,
    String,
    Time,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database.base import Base

if TYPE_CHECKING:
    from app.models.api_key import APIKey
    from app.models.appointment import Appointment
    from app.models.conversation_session import ConversationSession
    from app.models.dentist import Dentist
    from app.models.patient import Patient
    from app.models.service import Service


class Clinic(Base):
    """Represents a dental clinic tenant.

    `closed_days` stores Python weekday integers: 0=Monday ... 6=Sunday.
    """

    __tablename__ = "clinics"
    __table_args__ = (
        CheckConstraint("opening_time < closing_time", name="opening_before_closing"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    slug: Mapped[str] = mapped_column(String(100), nullable=False, unique=True, index=True)
    timezone: Mapped[str] = mapped_column(String(64), nullable=False, default="Asia/Kolkata")
    opening_time: Mapped[time] = mapped_column(Time, nullable=False)
    closing_time: Mapped[time] = mapped_column(Time, nullable=False)
    closed_days: Mapped[list[int]] = mapped_column(JSON, nullable=False, default=list)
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

    dentists: Mapped[list[Dentist]] = relationship(
        back_populates="clinic", cascade="all, delete-orphan"
    )
    services: Mapped[list[Service]] = relationship(
        back_populates="clinic", cascade="all, delete-orphan"
    )
    patients: Mapped[list[Patient]] = relationship(
        back_populates="clinic", cascade="all, delete-orphan"
    )
    appointments: Mapped[list[Appointment]] = relationship(
        back_populates="clinic", cascade="all, delete-orphan"
    )
    api_keys: Mapped[list[APIKey]] = relationship(
        back_populates="clinic", cascade="all, delete-orphan"
    )
    conversation_sessions: Mapped[list[ConversationSession]] = relationship(
        back_populates="clinic", cascade="all, delete-orphan"
    )
