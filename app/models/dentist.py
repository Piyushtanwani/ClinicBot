"""Dentist ORM model."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import Boolean, DateTime, ForeignKey, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database.base import Base

if TYPE_CHECKING:
    from app.models.appointment import Appointment
    from app.models.clinic import Clinic


class Dentist(Base):
    """Represents a dentist practicing at a specific clinic."""

    __tablename__ = "dentists"
    __table_args__ = (
        UniqueConstraint("id", "clinic_id", name="uq_dentists_id_clinic"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    clinic_id: Mapped[int] = mapped_column(
        ForeignKey("clinics.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    clinic: Mapped[Clinic] = relationship(back_populates="dentists")
    appointments: Mapped[list[Appointment]] = relationship(
        back_populates="dentist",
        overlaps="clinic,appointments",
    )
