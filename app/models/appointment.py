"""Appointment ORM model with PostgreSQL exclusion constraint for overlap prevention."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    String,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ExcludeConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database.base import Base

if TYPE_CHECKING:
    from app.models.clinic import Clinic
    from app.models.dentist import Dentist
    from app.models.patient import Patient
    from app.models.service import Service


class AppointmentStatus(StrEnum):
    """Allowed lifecycle states for an appointment."""

    CONFIRMED = "confirmed"
    CANCELLED = "cancelled"
    COMPLETED = "completed"


class Appointment(Base):
    """Represents a booked appointment scoped to a clinic, dentist, service, and patient.

    Composite foreign keys guarantee at the database level that dentist, service, and
    patient all belong to the same clinic as the appointment.

    The PostgreSQL GiST exclusion constraint (`ex_appointments_no_overlap`) prevents
    overlapping non-cancelled appointments for the same dentist atomically under
    concurrent transactions. Half-open ranges `[)` allow back-to-back bookings.
    """

    __tablename__ = "appointments"
    __table_args__ = (
        ForeignKeyConstraint(
            ["dentist_id", "clinic_id"],
            ["dentists.id", "dentists.clinic_id"],
            ondelete="RESTRICT",
            name="fk_appointments_dentist_clinic",
        ),
        ForeignKeyConstraint(
            ["service_id", "clinic_id"],
            ["services.id", "services.clinic_id"],
            ondelete="RESTRICT",
            name="fk_appointments_service_clinic",
        ),
        ForeignKeyConstraint(
            ["patient_id", "clinic_id"],
            ["patients.id", "patients.clinic_id"],
            ondelete="CASCADE",
            name="fk_appointments_patient_clinic",
        ),
        CheckConstraint("end_time > start_time", name="valid_time_range"),
        CheckConstraint(
            "status IN ('confirmed', 'cancelled', 'completed')",
            name="valid_status",
        ),
        ExcludeConstraint(
            (text("dentist_id"), "="),
            (text("tstzrange(start_time, end_time, '[)')"), "&&"),
            name="ex_appointments_no_overlap",
            using="gist",
            where=text("status != 'cancelled'"),
        ),
        Index("ix_appointments_clinic_start", "clinic_id", "start_time"),
        Index("ix_appointments_dentist_start", "dentist_id", "start_time"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    clinic_id: Mapped[int] = mapped_column(
        ForeignKey("clinics.id", ondelete="CASCADE"), nullable=False, index=True
    )
    dentist_id: Mapped[int] = mapped_column(nullable=False, index=True)
    service_id: Mapped[int] = mapped_column(nullable=False, index=True)
    patient_id: Mapped[int] = mapped_column(nullable=False, index=True)
    start_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    end_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=AppointmentStatus.CONFIRMED.value
    )
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    clinic: Mapped[Clinic] = relationship(
        back_populates="appointments",
        overlaps="dentist,service,patient,appointments",
    )
    dentist: Mapped[Dentist] = relationship(
        back_populates="appointments",
        foreign_keys=[dentist_id, clinic_id],
        overlaps="clinic,service,patient,appointments",
    )
    service: Mapped[Service] = relationship(
        back_populates="appointments",
        foreign_keys=[service_id, clinic_id],
        overlaps="clinic,dentist,patient,appointments",
    )
    patient: Mapped[Patient] = relationship(
        back_populates="appointments",
        foreign_keys=[patient_id, clinic_id],
        overlaps="clinic,dentist,service,appointments",
    )
