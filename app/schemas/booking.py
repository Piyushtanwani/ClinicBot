"""Pydantic request and response schemas for appointments."""

from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, Field


class PatientInput(BaseModel):
    """Patient details supplied when creating an appointment."""

    name: str = Field(..., min_length=1, max_length=120)
    phone: str | None = Field(default=None, max_length=32)
    platform: str | None = Field(default=None, max_length=32)
    external_user_id: str | None = Field(default=None, max_length=128)


class AppointmentCreate(BaseModel):
    """Request body for booking a dental appointment."""

    clinic_id: int = Field(..., gt=0)
    service_id: int = Field(..., gt=0)
    patient: PatientInput
    start_time: datetime
    dentist_id: int | None = Field(default=None, gt=0)
    notes: str | None = None


class AppointmentReschedule(BaseModel):
    """Request body for rescheduling an existing appointment."""

    start_time: datetime
    dentist_id: int | None = Field(default=None, gt=0)


class AppointmentResponse(BaseModel):
    """Enriched appointment response returned after booking."""

    id: int
    clinic_id: int
    clinic_name: str
    dentist_id: int
    dentist_name: str
    service_id: int
    service_name: str
    duration_minutes: int
    price: Decimal
    currency: str
    patient_id: int
    patient_name: str
    patient_phone: str | None
    start_time: datetime
    end_time: datetime
    status: str
    notes: str | None
    created_at: datetime
    updated_at: datetime
