"""Pydantic schemas for registering clinic messaging channels."""

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator


class ChannelRegisterRequest(BaseModel):
    """Platform-admin request to register or update a clinic channel mapping."""

    platform: str = Field(default="whatsapp", min_length=1, max_length=32)
    external_channel_id: str = Field(..., min_length=1, max_length=128)
    is_active: bool = True

    @field_validator("platform")
    @classmethod
    def normalize_platform(cls, value: str) -> str:
        return value.strip().lower()

    @field_validator("external_channel_id")
    @classmethod
    def normalize_channel_id(cls, value: str) -> str:
        return value.strip()


class ChannelResponse(BaseModel):
    """Response representation of a clinic messaging channel mapping."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    clinic_id: int
    platform: str
    external_channel_id: str
    is_active: bool
    created_at: datetime
    updated_at: datetime
