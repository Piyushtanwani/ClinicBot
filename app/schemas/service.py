"""Pydantic schemas for dental clinic services."""

from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.schemas.clinic import _validate_slug


class ServiceCreate(BaseModel):
    """Request body for creating a service offered by a clinic."""

    name: str = Field(..., min_length=1, max_length=120)
    slug: str = Field(..., min_length=1, max_length=100)
    duration_minutes: int = Field(..., gt=0, le=480)
    price: Decimal = Field(..., ge=0, max_digits=10, decimal_places=2)
    currency: str = Field(default="INR", min_length=3, max_length=3)

    @field_validator("slug")
    @classmethod
    def check_slug(cls, value: str) -> str:
        return _validate_slug(value)

    @field_validator("currency")
    @classmethod
    def check_currency(cls, value: str) -> str:
        return value.upper()


class ServiceUpdate(BaseModel):
    """Request body for partially updating a clinic service."""

    name: str | None = Field(default=None, min_length=1, max_length=120)
    slug: str | None = Field(default=None, min_length=1, max_length=100)
    duration_minutes: int | None = Field(default=None, gt=0, le=480)
    price: Decimal | None = Field(
        default=None, ge=0, max_digits=10, decimal_places=2
    )
    currency: str | None = Field(default=None, min_length=3, max_length=3)
    is_active: bool | None = None

    @field_validator("slug")
    @classmethod
    def check_slug(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_slug(value)

    @field_validator("currency")
    @classmethod
    def check_currency(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return value.upper()

    @model_validator(mode="after")
    def check_has_updates(self) -> "ServiceUpdate":
        if not self.model_fields_set:
            raise ValueError("Provide at least one field to update.")
        return self


class ServiceResponse(BaseModel):
    """Response representation of a clinic service."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    clinic_id: int
    name: str
    slug: str
    duration_minutes: int
    price: Decimal
    currency: str
    is_active: bool
    created_at: datetime
