"""Pydantic schemas for the platform-independent chatbot service and Gemini NLU."""

from enum import StrEnum

from pydantic import BaseModel, Field


class ChatIntent(StrEnum):
    """Supported patient intents extracted by Gemini."""

    BOOK_APPOINTMENT = "book_appointment"
    RESCHEDULE_APPOINTMENT = "reschedule_appointment"
    CANCEL_APPOINTMENT = "cancel_appointment"
    ASK_SERVICES = "ask_services"
    ASK_HOURS = "ask_hours"
    ASK_PRICE = "ask_price"
    GENERAL_QUESTION = "general_question"
    UNKNOWN = "unknown"


class ConfirmationIntent(StrEnum):
    """Explicit confirmation classification."""

    CONFIRM = "confirm"
    DECLINE = "decline"
    NONE = "none"


class ParsedPatientIntent(BaseModel):
    """Structured NLU extraction returned by Gemini."""

    intent: ChatIntent = ChatIntent.UNKNOWN
    service_name: str | None = None
    appointment_date: str | None = Field(
        default=None, description="ISO date YYYY-MM-DD if provided or resolvable."
    )
    appointment_time: str | None = Field(
        default=None, description="24-hour time HH:MM if provided."
    )
    patient_name: str | None = None
    phone: str | None = None
    appointment_id: int | None = None
    confirmation: ConfirmationIntent = ConfirmationIntent.NONE
    reply_hint: str | None = Field(
        default=None,
        description="Optional cautious informational note for general_question only.",
    )


class ChatbotRequest(BaseModel):
    """Platform-independent incoming message payload."""

    clinic_id: int = Field(..., gt=0)
    platform: str = Field(..., min_length=1, max_length=32)
    external_user_id: str = Field(..., min_length=1, max_length=128)
    message: str = Field(..., min_length=1)


class ChatbotResponse(BaseModel):
    """Platform-independent outgoing response payload."""

    reply: str
    status: str
    action: str | None = None
    appointment_id: int | None = None
