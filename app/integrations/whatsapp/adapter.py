"""WhatsApp Cloud API adapter routing messages to the platform-independent ChatbotService."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.integrations.base import MessagingAdapter, NormalizedMessage
from app.integrations.whatsapp.client import WhatsAppCloudClient
from app.models import Clinic, ClinicChannel, ProcessedWhatsAppMessage
from app.schemas.chatbot import ChatbotRequest
from app.services.chatbot_service import ChatbotService

logger = logging.getLogger(__name__)


def normalize_phone_id(phone: str) -> str:
    """Normalize a WhatsApp phone number to digits only for consistent identity."""
    return re.sub(r"\D", "", phone)


@dataclass(slots=True)
class WhatsAppInboundEvent:
    """Parsed inbound WhatsApp Cloud API message event."""

    wamid: str
    phone_number_id: str
    sender_phone: str
    message_type: str
    text: str | None


class WhatsAppAdapter(MessagingAdapter):
    """Translates Meta WhatsApp Cloud API webhooks into ChatbotService calls."""

    PLATFORM = "whatsapp"

    def __init__(
        self,
        *,
        chatbot_service: ChatbotService,
        cloud_client: WhatsAppCloudClient | None = None,
    ) -> None:
        self.chatbot_service = chatbot_service
        self.cloud_client = cloud_client or WhatsAppCloudClient()

    def extract_events(self, payload: dict[str, Any]) -> list[WhatsAppInboundEvent]:
        """Extract all inbound message events from a Meta webhook payload."""
        events: list[WhatsAppInboundEvent] = []
        for entry in payload.get("entry") or []:
            if not isinstance(entry, dict):
                continue
            for change in entry.get("changes") or []:
                if not isinstance(change, dict):
                    continue
                value = change.get("value")
                if not isinstance(value, dict):
                    continue
                metadata = value.get("metadata") or {}
                phone_number_id = str(metadata.get("phone_number_id") or "").strip()
                if not phone_number_id:
                    continue
                for msg in value.get("messages") or []:
                    if not isinstance(msg, dict):
                        continue
                    wamid = str(msg.get("id") or "").strip()
                    raw_from = str(msg.get("from") or "").strip()
                    sender_phone = normalize_phone_id(raw_from)
                    if not wamid or not sender_phone:
                        continue
                    msg_type = str(msg.get("type") or "unknown").lower()
                    text_body: str | None = None
                    if msg_type == "text":
                        text_obj = msg.get("text")
                        if isinstance(text_obj, dict) and isinstance(
                            text_obj.get("body"), str
                        ):
                            text_body = text_obj["body"]
                    events.append(
                        WhatsAppInboundEvent(
                            wamid=wamid,
                            phone_number_id=phone_number_id,
                            sender_phone=sender_phone,
                            message_type=msg_type,
                            text=text_body,
                        )
                    )
        return events

    def normalize_message(self, payload: dict[str, Any]) -> NormalizedMessage | None:
        """Return the first inbound message as a common NormalizedMessage."""
        events = self.extract_events(payload)
        if not events:
            return None
        first = events[0]
        return NormalizedMessage(
            platform=self.PLATFORM,
            update_id=None,
            external_user_id=first.sender_phone,
            chat_id=f"{first.phone_number_id}:{first.sender_phone}",
            text=first.text,
        )

    def send_message(self, chat_id: str, text: str) -> bool:
        """Send a reply where `chat_id` is `<phone_number_id>:<recipient>` or `<recipient>`."""
        if ":" in chat_id:
            phone_number_id, recipient = chat_id.split(":", maxsplit=1)
        else:
            phone_number_id = get_settings().WHATSAPP_PHONE_NUMBER_ID
            recipient = chat_id
        if not phone_number_id:
            logger.warning("Missing phone_number_id for outbound WhatsApp reply.")
            return False
        return self.cloud_client.send_text_message(
            phone_number_id=phone_number_id, to=recipient, text=text
        )

    def receive_message(self, db: Session, payload: dict[str, Any]) -> dict[str, Any]:
        """Process all inbound messages in a WhatsApp webhook payload."""
        events = self.extract_events(payload)
        if not events:
            return {"ok": True, "status": "ignored", "processed": 0}

        results: list[dict[str, Any]] = []
        for event in events:
            results.append(self._process_event(db, event))

        return {"ok": True, "processed": len(results), "results": results}

    def _process_event(
        self, db: Session, event: WhatsAppInboundEvent
    ) -> dict[str, Any]:
        # Pre-check for duplicate wamid retries.
        if db.scalar(
            select(ProcessedWhatsAppMessage.id).where(
                ProcessedWhatsAppMessage.wamid == event.wamid
            )
        ):
            return {"wamid": event.wamid, "status": "duplicate"}

        channel = db.scalar(
            select(ClinicChannel).where(
                ClinicChannel.platform == self.PLATFORM,
                ClinicChannel.external_channel_id == event.phone_number_id,
            )
        )
        if channel is None:
            logger.warning(
                "Received WhatsApp message for unknown phone_number_id=%s.",
                event.phone_number_id,
            )
            return {"wamid": event.wamid, "status": "unknown_channel"}
        if not channel.is_active:
            return {"wamid": event.wamid, "status": "inactive_channel"}

        clinic = db.get(Clinic, channel.clinic_id)
        if clinic is None or not clinic.is_active:
            return {"wamid": event.wamid, "status": "inactive_clinic"}

        # Reserve wamid inside the same DB transaction as business logic.
        db.add(ProcessedWhatsAppMessage(wamid=event.wamid))
        try:
            db.flush()
        except IntegrityError:
            db.rollback()
            return {"wamid": event.wamid, "status": "duplicate"}

        try:
            reply = self._build_reply(db, clinic, event)
            db.commit()
        except Exception:
            db.rollback()
            logger.exception("Failed processing WhatsApp wamid=%s.", event.wamid)
            return {"wamid": event.wamid, "status": "error"}

        delivered = self.cloud_client.send_text_message(
            phone_number_id=event.phone_number_id,
            to=event.sender_phone,
            text=reply,
        )
        return {
            "wamid": event.wamid,
            "status": "processed",
            "delivered": delivered,
        }

    def _build_reply(
        self, db: Session, clinic: Clinic, event: WhatsAppInboundEvent
    ) -> str:
        if event.message_type != "text":
            return (
                "I currently understand text messages only. "
                "Please type your request in English or Hinglish."
            )

        text = (event.text or "").strip()
        if not text:
            return (
                "Please send a text message in English or Hinglish so I can help you "
                "with appointments, services, prices, or clinic hours."
            )

        response = self.chatbot_service.handle_message(
            db,
            ChatbotRequest(
                clinic_id=clinic.id,
                platform=self.PLATFORM,
                external_user_id=event.sender_phone,
                message=text,
            ),
        )
        return response.reply
