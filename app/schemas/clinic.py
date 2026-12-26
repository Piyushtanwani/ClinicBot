"""Pydantic schemas for clinics and dentists."""

from datetime import datetime, time
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


def _validate_closed_days(days: list[int]) -> list[int]:
    """Ensure closed_days contains unique Python weekdays (0=Monday ... 6=Sunday)."""
    for day in days:
        if day < 0 or day > 6:
            raise ValueError("Each closed day must be between 0 (Monday) and 6 (Sunday).")
    return sorted(set(days))


def _validate_slug(slug: str) -> str:
    """Normalize and validate URL-safe clinic/service slugs."""
    normalized = slug.strip().lower()
    if not normalized or not all(ch.isalnum() or ch == "-" for ch in normalized):
        raise ValueError("Slug must contain only lowercase letters, numbers, and hyphens.")
    if normalized.startswith("-") or normalized.endswith("-"):
        raise ValueError("Slug cannot start or end with a hyphen.")
    return normalized


class ClinicCreate(BaseModel):
    """Request body for creating a new dental clinic."""

    name: str = Field(..., min_length=1, max_length=120)
    slug: str = Field(..., min_length=1, max_length=100)
    timezone: str = Field(default="Asia/Kolkata", max_length=64)
    opening_time: time
    closing_time: time
    closed_days: list[int] = Field(default_factory=list)

    @field_validator("slug")
    @classmethod
    def check_slug(cls, value: str) -> str:
        return _validate_slug(value)

    @field_validator("timezone")
    @classmethod
    def check_timezone(cls, value: str) -> str:
        ZoneInfo(value)
        return value

    @field_validator("closed_days")
    @classmethod
    def check_closed_days(cls, value: list[int]) -> list[int]:
        return _validate_closed_days(value)

    @model_validator(mode="after")
    def check_hours(self) -> "ClinicCreate":
        if self.opening_time >= self.closing_time:
            raise ValueError("opening_time must be earlier than closing_time.")
        return self


class ClinicHoursUpdate(BaseModel):
    """Request body for updating a clinic's opening hours and/or closed days."""

    opening_time: time | None = None
    closing_time: time | None = None
    closed_days: list[int] | None = None

    @field_validator("closed_days")
    @classmethod
    def check_closed_days(cls, value: list[int] | None) -> list[int] | None:
        if value is None:
            return None
        return _validate_closed_days(value)

    @model_validator(mode="after")
    def check_non_empty_and_range(self) -> "ClinicHoursUpdate":
        if (
            self.opening_time is None
            and self.closing_time is None
            and self.closed_days is None
        ):
            raise ValueError("Provide at least one field to update.")
        if (
            self.opening_time is not None
            and self.closing_time is not None
            and self.opening_time >= self.closing_time
        ):
            raise ValueError("opening_time must be earlier than closing_time.")
        return self


class DentistCreate(BaseModel):
    """Request body for creating a dentist inside a clinic."""

    name: str = Field(..., min_length=1, max_length=120)


class DentistResponse(BaseModel):
    """Response representation of a dentist."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    clinic_id: int
    name: str
    is_active: bool
    created_at: datetime


class ClinicResponse(BaseModel):
    """Response representation of a clinic (never includes API keys or hashes)."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    slug: str
    timezone: str
    opening_time: time
    closing_time: time
    closed_days: list[int]
    is_active: bool
    created_at: datetime
    updated_at: datetime


class ClinicCreateResponse(ClinicResponse):
    """Response returned once on clinic creation containing the raw API key."""

    api_key: str = Field(
        ...,
        description=(
            "Raw clinic API key returned exactly once on creation. "
            "Store it securely; it cannot be retrieved later."
        ),
    )
