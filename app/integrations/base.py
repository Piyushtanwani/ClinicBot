"""Platform-independent messaging adapter interface."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session


@dataclass(slots=True)
class NormalizedMessage:
    """Common representation of an incoming message across messaging platforms."""

    platform: str
    update_id: int | None
    external_user_id: str
    chat_id: str
    text: str | None


class MessagingAdapter(ABC):
    """Contract implemented by Telegram, WhatsApp, and future messaging adapters."""

    @abstractmethod
    def normalize_message(self, payload: dict[str, Any]) -> NormalizedMessage | None:
        """Convert a raw platform webhook payload into a NormalizedMessage."""

    @abstractmethod
    def receive_message(self, db: Session, payload: dict[str, Any]) -> dict[str, Any]:
        """Handle an incoming webhook payload and dispatch to ChatbotService."""

    @abstractmethod
    def send_message(self, chat_id: str, text: str) -> bool:
        """Send a text message to the given recipient chat."""
