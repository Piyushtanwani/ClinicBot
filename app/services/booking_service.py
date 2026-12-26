"""Platform-independent appointment booking engine.

All clinic hours, closed days, service durations, pricing, and dentist records
are loaded dynamically from PostgreSQL. The PostgreSQL GiST exclusion constraint
(`ex_appointments_no_overlap`) remains the final concurrency guard against
double bookings.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import Appointment, AppointmentStatus, Clinic, Dentist, Patient
from app.schemas.booking import AppointmentCreate, AppointmentReschedule, PatientInput
from app.services import clinic_service
from app.services.clinic_service import InvalidOperationError, ResourceNotFoundError


class BookingConflictError(Exception):
    """Raised when the requested slot cannot be booked due to dentist/slot conflict."""


def normalize_to_clinic_tz(dt: datetime, clinic_tz: ZoneInfo) -> datetime:
    """Convert a datetime to the clinic timezone (naive inputs are assumed local)."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=clinic_tz)
    return dt.astimezone(clinic_tz)


def validate_slot_within_clinic_hours(
    clinic: Clinic,
    start_local: datetime,
    end_local: datetime,
    *,
    now_utc: datetime,
) -> None:
    """Validate that an appointment slot is in the future and inside clinic hours."""
    if start_local.astimezone(timezone.utc) <= now_utc:
        raise InvalidOperationError("Appointment start time must be in the future.")

    if start_local.weekday() in clinic.closed_days:
        day_name = start_local.strftime("%A")
        raise InvalidOperationError(f"{clinic.name} is closed on {day_name}.")

    if start_local.date() != end_local.date():
        raise InvalidOperationError("Appointment must start and end on the same day.")

    if start_local.time() < clinic.opening_time:
        raise InvalidOperationError(
            f"Requested time is before {clinic.name}'s opening time "
            f"({clinic.opening_time.strftime('%H:%M')})."
        )

    if end_local.time() > clinic.closing_time:
        raise InvalidOperationError(
            f"Appointment ends at {end_local.strftime('%H:%M')}, after "
            f"{clinic.name}'s closing time ({clinic.closing_time.strftime('%H:%M')})."
        )


def _get_or_create_patient(
    db: Session, clinic_id: int, patient_input: PatientInput
) -> Patient:
    """Look up an existing messaging patient within the clinic, or create one."""
    if patient_input.platform and patient_input.external_user_id:
        existing = db.scalar(
            select(Patient).where(
                Patient.clinic_id == clinic_id,
                Patient.platform == patient_input.platform,
                Patient.external_user_id == patient_input.external_user_id,
            )
        )
        if existing is not None:
            if patient_input.name.strip():
                existing.name = patient_input.name.strip()
            if patient_input.phone is not None:
                existing.phone = patient_input.phone
            db.flush()
            return existing

    patient = Patient(
        clinic_id=clinic_id,
        name=patient_input.name.strip(),
        phone=patient_input.phone,
        platform=patient_input.platform,
        external_user_id=patient_input.external_user_id,
    )
    db.add(patient)
    db.flush()
    return patient


def _is_dentist_free(
    db: Session,
    dentist_id: int,
    start_time: datetime,
    end_time: datetime,
    *,
    exclude_appointment_id: int | None = None,
) -> bool:
    """Check whether a dentist has no overlapping non-cancelled appointment."""
    stmt = select(Appointment.id).where(
        Appointment.dentist_id == dentist_id,
        Appointment.status != AppointmentStatus.CANCELLED.value,
        Appointment.start_time < end_time,
        Appointment.end_time > start_time,
    )
    if exclude_appointment_id is not None:
        stmt = stmt.where(Appointment.id != exclude_appointment_id)
    return db.scalar(stmt.limit(1)) is None


def _get_candidate_dentist_ids(
    db: Session, clinic_id: int, requested_dentist_id: int | None
) -> list[int]:
    """Return validated candidate dentist IDs belonging to the clinic."""
    if requested_dentist_id is not None:
        dentist = db.scalar(
            select(Dentist).where(
                Dentist.id == requested_dentist_id,
                Dentist.clinic_id == clinic_id,
            )
        )
        if dentist is None:
            raise ResourceNotFoundError(
                f"Dentist {requested_dentist_id} not found for clinic {clinic_id}."
            )
        if not dentist.is_active:
            raise InvalidOperationError(f"Dentist '{dentist.name}' is inactive.")
        return [dentist.id]

    ids = list(
        db.scalars(
            select(Dentist.id)
            .where(Dentist.clinic_id == clinic_id, Dentist.is_active.is_(True))
            .order_by(Dentist.id)
        ).all()
    )
    if not ids:
        raise BookingConflictError("No active dentists are available at this clinic.")
    return ids


def find_available_dentist(
    db: Session,
    clinic_id: int,
    start_time: datetime,
    end_time: datetime,
    *,
    requested_dentist_id: int | None = None,
    exclude_appointment_id: int | None = None,
) -> int:
    """Return the first free active dentist ID for the requested slot."""
    candidate_ids = _get_candidate_dentist_ids(db, clinic_id, requested_dentist_id)
    for dentist_id in candidate_ids:
        if _is_dentist_free(
            db,
            dentist_id,
            start_time,
            end_time,
            exclude_appointment_id=exclude_appointment_id,
        ):
            return dentist_id
    raise BookingConflictError("No dentist is available for the requested time slot.")


def book_appointment(
    db: Session,
    payload: AppointmentCreate,
    *,
    now: datetime | None = None,
) -> Appointment:
    """Validate and atomically create an appointment inside PostgreSQL."""
    clinic = clinic_service.get_clinic(db, payload.clinic_id)
    if not clinic.is_active:
        raise InvalidOperationError(f"Clinic '{clinic.name}' is inactive.")

    service = clinic_service.get_service(db, clinic.id, payload.service_id)
    if not service.is_active:
        raise InvalidOperationError(f"Service '{service.name}' is inactive.")

    clinic_tz = ZoneInfo(clinic.timezone)
    start_local = normalize_to_clinic_tz(payload.start_time, clinic_tz)
    end_local = start_local + timedelta(minutes=service.duration_minutes)
    now_utc = (
        now.astimezone(timezone.utc)
        if now is not None and now.tzinfo is not None
        else (now.replace(tzinfo=timezone.utc) if now is not None else datetime.now(timezone.utc))
    )

    validate_slot_within_clinic_hours(
        clinic, start_local, end_local, now_utc=now_utc
    )

    candidate_ids = _get_candidate_dentist_ids(db, clinic.id, payload.dentist_id)

    # Save primitive IDs so a rollback on concurrent IntegrityError doesn't fail
    # on expired ORM attributes while trying the next available dentist.
    clinic_id = clinic.id
    service_id = service.id

    for dentist_id in candidate_ids:
        if not _is_dentist_free(db, dentist_id, start_local, end_local):
            continue

        patient = _get_or_create_patient(db, clinic_id, payload.patient)
        appointment = Appointment(
            clinic_id=clinic_id,
            dentist_id=dentist_id,
            service_id=service_id,
            patient_id=patient.id,
            start_time=start_local,
            end_time=end_local,
            status=AppointmentStatus.CONFIRMED.value,
            notes=payload.notes,
        )
        db.add(appointment)
        try:
            db.commit()
        except IntegrityError as exc:
            db.rollback()
            # Exclusion violation (23P01): slot was taken concurrently; try next dentist.
            if getattr(exc.orig, "pgcode", None) == "23P01":
                continue
            raise BookingConflictError(
                "Appointment could not be booked due to a database constraint conflict."
            ) from exc

        db.refresh(appointment)
        return appointment

    raise BookingConflictError(
        "No dentist is available for the requested time slot."
    )


def get_appointment(
    db: Session,
    appointment_id: int,
    *,
    clinic_id: int | None = None,
) -> Appointment:
    """Fetch a single appointment, optionally scoped to a specific clinic."""
    stmt = select(Appointment).where(Appointment.id == appointment_id)
    if clinic_id is not None:
        stmt = stmt.where(Appointment.clinic_id == clinic_id)
    appointment = db.scalar(stmt)
    if appointment is None:
        raise ResourceNotFoundError(f"Appointment {appointment_id} not found.")
    return appointment


def list_clinic_bookings(
    db: Session,
    clinic_id: int,
    *,
    status: str | None = None,
    booking_date: date | None = None,
) -> list[Appointment]:
    """List appointments for a clinic with optional status and local-date filters."""
    clinic = clinic_service.get_clinic(db, clinic_id)
    stmt = select(Appointment).where(Appointment.clinic_id == clinic.id)

    if status is not None:
        normalized = status.strip().lower()
        allowed = {s.value for s in AppointmentStatus}
        if normalized not in allowed:
            raise InvalidOperationError(
                f"Invalid status '{status}'. Must be one of: {', '.join(sorted(allowed))}."
            )
        stmt = stmt.where(Appointment.status == normalized)

    if booking_date is not None:
        clinic_tz = ZoneInfo(clinic.timezone)
        day_start = datetime.combine(booking_date, time.min, tzinfo=clinic_tz)
        day_end = day_start + timedelta(days=1)
        stmt = stmt.where(
            Appointment.start_time >= day_start,
            Appointment.start_time < day_end,
        )

    stmt = stmt.order_by(Appointment.start_time.asc(), Appointment.id.asc())
    return list(db.scalars(stmt).all())


def reschedule_appointment(
    db: Session,
    appointment_id: int,
    payload: AppointmentReschedule,
    *,
    clinic_id: int | None = None,
    now: datetime | None = None,
) -> Appointment:
    """Reschedule an active appointment atomically, leaving it unchanged on failure."""
    appointment = get_appointment(db, appointment_id, clinic_id=clinic_id)

    if appointment.status == AppointmentStatus.CANCELLED.value:
        raise InvalidOperationError("Cannot reschedule a cancelled appointment.")
    if appointment.status == AppointmentStatus.COMPLETED.value:
        raise InvalidOperationError("Cannot reschedule a completed appointment.")

    clinic = appointment.clinic
    service = appointment.service
    clinic_tz = ZoneInfo(clinic.timezone)
    start_local = normalize_to_clinic_tz(payload.start_time, clinic_tz)
    end_local = start_local + timedelta(minutes=service.duration_minutes)
    now_utc = (
        now.astimezone(timezone.utc)
        if now is not None and now.tzinfo is not None
        else (now.replace(tzinfo=timezone.utc) if now is not None else datetime.now(timezone.utc))
    )

    validate_slot_within_clinic_hours(
        clinic, start_local, end_local, now_utc=now_utc
    )

    # Prefer the existing dentist when no dentist override is specified.
    if payload.dentist_id is not None:
        candidate_ids = _get_candidate_dentist_ids(
            db, clinic.id, payload.dentist_id
        )
    else:
        all_active = _get_candidate_dentist_ids(db, clinic.id, None)
        if appointment.dentist_id in all_active:
            candidate_ids = [appointment.dentist_id] + [
                d_id for d_id in all_active if d_id != appointment.dentist_id
            ]
        else:
            candidate_ids = all_active

    appt_id = appointment.id
    for dentist_id in candidate_ids:
        if not _is_dentist_free(
            db,
            dentist_id,
            start_local,
            end_local,
            exclude_appointment_id=appt_id,
        ):
            continue

        target = db.get(Appointment, appt_id)
        assert target is not None
        target.dentist_id = dentist_id
        target.start_time = start_local
        target.end_time = end_local
        try:
            db.commit()
        except IntegrityError as exc:
            db.rollback()
            if getattr(exc.orig, "pgcode", None) == "23P01":
                continue
            raise BookingConflictError(
                "Appointment could not be rescheduled due to a database constraint conflict."
            ) from exc

        db.refresh(target)
        return target

    raise BookingConflictError(
        "No dentist is available for the requested reschedule slot."
    )


def cancel_appointment(
    db: Session,
    appointment_id: int,
    *,
    clinic_id: int | None = None,
) -> Appointment:
    """Soft-cancel an appointment so history is preserved and its slot is freed."""
    appointment = get_appointment(db, appointment_id, clinic_id=clinic_id)

    if appointment.status == AppointmentStatus.CANCELLED.value:
        raise InvalidOperationError("Appointment is already cancelled.")
    if appointment.status == AppointmentStatus.COMPLETED.value:
        raise InvalidOperationError("Cannot cancel a completed appointment.")

    appointment.status = AppointmentStatus.CANCELLED.value
    db.commit()
    db.refresh(appointment)
    return appointment

