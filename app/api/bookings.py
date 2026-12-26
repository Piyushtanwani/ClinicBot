"""REST endpoints for appointments with strict tenant API key isolation."""

from datetime import date
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.core.security import assert_clinic_access, get_authenticated_clinic
from app.database.connection import get_db
from app.models import Appointment, Clinic
from app.schemas.booking import (
    AppointmentCreate,
    AppointmentReschedule,
    AppointmentResponse,
)
from app.services import booking_service
from app.services.booking_service import BookingConflictError
from app.services.clinic_service import InvalidOperationError, ResourceNotFoundError

router = APIRouter(prefix="/api/v1/appointments", tags=["Appointments"])
clinic_bookings_router = APIRouter(
    prefix="/api/v1/clinics/{clinic_id}/bookings", tags=["Appointments"]
)


def _to_response(appointment: Appointment) -> AppointmentResponse:
    """Serialize an Appointment ORM object into an enriched response schema."""
    clinic_tz = ZoneInfo(appointment.clinic.timezone)
    return AppointmentResponse(
        id=appointment.id,
        clinic_id=appointment.clinic_id,
        clinic_name=appointment.clinic.name,
        dentist_id=appointment.dentist_id,
        dentist_name=appointment.dentist.name,
        service_id=appointment.service_id,
        service_name=appointment.service.name,
        duration_minutes=appointment.service.duration_minutes,
        price=appointment.service.price,
        currency=appointment.service.currency,
        patient_id=appointment.patient_id,
        patient_name=appointment.patient.name,
        patient_phone=appointment.patient.phone,
        start_time=appointment.start_time.astimezone(clinic_tz),
        end_time=appointment.end_time.astimezone(clinic_tz),
        status=appointment.status,
        notes=appointment.notes,
        created_at=appointment.created_at,
        updated_at=appointment.updated_at,
    )


@router.post(
    "", response_model=AppointmentResponse, status_code=status.HTTP_201_CREATED
)
def create_appointment(
    payload: AppointmentCreate,
    current_clinic: Clinic = Depends(get_authenticated_clinic),
    db: Session = Depends(get_db),
) -> AppointmentResponse:
    """Book a new appointment scoped strictly to the authenticated clinic."""
    assert_clinic_access(payload.clinic_id, current_clinic)
    scoped_payload = payload.model_copy(update={"clinic_id": current_clinic.id})
    try:
        appointment = booking_service.book_appointment(db, scoped_payload)
    except ResourceNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    except InvalidOperationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc
    except BookingConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc

    return _to_response(appointment)


@router.get("/{appointment_id}", response_model=AppointmentResponse)
def get_appointment(
    appointment_id: int,
    current_clinic: Clinic = Depends(get_authenticated_clinic),
    db: Session = Depends(get_db),
) -> AppointmentResponse:
    """Retrieve a single appointment belonging to the authenticated clinic."""
    try:
        appointment = booking_service.get_appointment(
            db, appointment_id, clinic_id=current_clinic.id
        )
    except ResourceNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc

    return _to_response(appointment)


@router.patch("/{appointment_id}/reschedule", response_model=AppointmentResponse)
def reschedule_appointment(
    appointment_id: int,
    payload: AppointmentReschedule,
    current_clinic: Clinic = Depends(get_authenticated_clinic),
    db: Session = Depends(get_db),
) -> AppointmentResponse:
    """Reschedule an appointment belonging to the authenticated clinic."""
    try:
        appointment = booking_service.reschedule_appointment(
            db, appointment_id, payload, clinic_id=current_clinic.id
        )
    except ResourceNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    except InvalidOperationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc
    except BookingConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc

    return _to_response(appointment)


@router.post("/{appointment_id}/cancel", response_model=AppointmentResponse)
def cancel_appointment(
    appointment_id: int,
    current_clinic: Clinic = Depends(get_authenticated_clinic),
    db: Session = Depends(get_db),
) -> AppointmentResponse:
    """Cancel an appointment belonging to the authenticated clinic."""
    try:
        appointment = booking_service.cancel_appointment(
            db, appointment_id, clinic_id=current_clinic.id
        )
    except ResourceNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    except InvalidOperationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc

    return _to_response(appointment)


@clinic_bookings_router.get("", response_model=list[AppointmentResponse])
def list_clinic_bookings(
    clinic_id: int,
    booking_status: str | None = Query(default=None, alias="status"),
    booking_date: date | None = Query(default=None, alias="date"),
    current_clinic: Clinic = Depends(get_authenticated_clinic),
    db: Session = Depends(get_db),
) -> list[AppointmentResponse]:
    """List bookings for the authenticated clinic with optional filters."""
    assert_clinic_access(clinic_id, current_clinic)
    try:
        appointments = booking_service.list_clinic_bookings(
            db, current_clinic.id, status=booking_status, booking_date=booking_date
        )
    except ResourceNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    except InvalidOperationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc

    return [_to_response(appt) for appt in appointments]
