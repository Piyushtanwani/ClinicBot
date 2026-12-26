"""Telegram messaging adapter connecting webhooks to the platform-independent ChatbotService."""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.integrations.base import MessagingAdapter, NormalizedMessage
from app.integrations.telegram.client import TelegramBotClient
from app.models import Clinic, ProcessedTelegramUpdate, TelegramUserContext
from app.schemas.chatbot import ChatbotRequest
from app.services import clinic_service
from app.services.chatbot_service import ChatbotService
from app.services.clinic_service import ResourceNotFoundError

logger = logging.getLogger(__name__)


class TelegramAdapter(MessagingAdapter):
    """Translates Telegram webhook updates into platform-independent chatbot calls."""

    PLATFORM = "telegram"

    def __init__(
        self,
        *,
        chatbot_service: ChatbotService,
        bot_client: TelegramBotClient | None = None,
    ) -> None:
        self.chatbot_service = chatbot_service
        self.bot_client = bot_client or TelegramBotClient()

    def normalize_message(self, payload: dict[str, Any]) -> NormalizedMessage | None:
        """Extract a NormalizedMessage from a Telegram Update payload."""
        update_id = payload.get("update_id")
        message = payload.get("message")
        if not isinstance(message, dict):
            return None

        sender = message.get("from")
        chat = message.get("chat")
        if not isinstance(sender, dict) or not isinstance(chat, dict):
            return None

        user_id = sender.get("id")
        chat_id = chat.get("id")
        if user_id is None or chat_id is None:
            return None

        text = message.get("text")
        if text is not None and not isinstance(text, str):
            text = None

        return NormalizedMessage(
            platform=self.PLATFORM,
            update_id=int(update_id) if isinstance(update_id, int) else None,
            external_user_id=str(user_id),
            chat_id=str(chat_id),
            text=text,
        )

    def send_message(self, chat_id: str, text: str) -> bool:
        """Send an outbound Telegram reply."""
        return self.bot_client.send_message(chat_id, text)

    def receive_message(self, db: Session, payload: dict[str, Any]) -> dict[str, Any]:
        """Process a Telegram webhook update with persistent duplicate protection."""
        normalized = self.normalize_message(payload)
        update_id = payload.get("update_id")

        if not isinstance(update_id, int):
            return {"ok": True, "status": "ignored"}

        # Quick pre-check to skip already-processed retries without raising IntegrityError.
        if db.scalar(
            select(ProcessedTelegramUpdate.id).where(
                ProcessedTelegramUpdate.update_id == update_id
            )
        ):
            return {"ok": True, "status": "duplicate"}

        # Reserve update_id inside the current transaction; rolls back if processing fails.
        db.add(ProcessedTelegramUpdate(update_id=update_id))
        try:
            db.flush()
        except IntegrityError:
            db.rollback()
            return {"ok": True, "status": "duplicate"}

        try:
            if normalized is None:
                db.commit()
                return {"ok": True, "status": "ignored"}

            reply = self._route_message(db, normalized)
            db.commit()
        except Exception:
            db.rollback()
            logger.exception("Failed processing Telegram update_id=%s.", update_id)
            self.send_message(
                normalized.chat_id,
                "Sorry, something went wrong while processing your message. Please try again.",
            )
            return {"ok": False, "status": "error"}

        self.send_message(normalized.chat_id, reply)
        return {"ok": True, "status": "processed"}

    SUPPORTED_CLINIC_COMMANDS = {
        "/book",
        "/services",
        "/hours",
        "/mybookings",
        "/reschedule",
        "/cancel",
        "/contact",
    }

    @staticmethod
    def _extract_command(text: str) -> str | None:
        """Return normalized leading slash command (stripping optional @botname)."""
        if not text.startswith("/"):
            return None
        token = text.split(maxsplit=1)[0]
        return token.split("@", maxsplit=1)[0].lower()

    def _route_message(self, db: Session, msg: NormalizedMessage) -> str:
        text = (msg.text or "").strip()
        if not text:
            return (
                "I currently understand text messages only. "
                "Please type your request in English or Hinglish."
            )

        command = self._extract_command(text)
        if command == "/start":
            return self._handle_start(db, msg.external_user_id, text)

        if command == "/help":
            return (
                "Available commands:\n"
                "/start - Start the bot and select your clinic\n"
                "/book - Book a new appointment\n"
                "/services - View services and prices\n"
                "/hours - View opening and closing hours\n"
                "/mybookings - View your upcoming appointments\n"
                "/reschedule - Reschedule an appointment\n"
                "/cancel - Cancel an appointment\n"
                "/contact - View clinic contact info\n"
                "/help - Show this help message\n\n"
                "You can also message me naturally in English or Hinglish."
            )

        clinic = self._get_user_clinic(db, msg.external_user_id)
        if command in self.SUPPORTED_CLINIC_COMMANDS:
            if clinic is None:
                return self._build_clinic_selection_message(db)
            if not clinic.is_active:
                return f"Sorry, {clinic.name} is currently unavailable."
            return self.chatbot_service.handle_command(
                db,
                clinic_id=clinic.id,
                platform=self.PLATFORM,
                external_user_id=msg.external_user_id,
                command=command,
            ).reply

        if command is not None:
            return (
                "Sorry, I don't recognize that command. "
                "Send /help to see what I can do."
            )

        if clinic is None:
            return self._build_clinic_selection_message(db)
        if not clinic.is_active:
            return f"Sorry, {clinic.name} is currently unavailable."

        response = self.chatbot_service.handle_message(
            db,
            ChatbotRequest(
                clinic_id=clinic.id,
                platform=self.PLATFORM,
                external_user_id=msg.external_user_id,
                message=text,
            ),
        )
        return response.reply

    def _build_clinic_selection_message(
        self, db: Session, *, prefix: str | None = None
    ) -> str:
        """Build a welcome message listing dynamic deep links for active clinics."""
        bot_username = get_settings().TELEGRAM_BOT_USERNAME.lstrip("@").strip()
        clinics = clinic_service.list_clinics(db, include_inactive=False)
        intro = prefix or "Welcome! Please select your dental clinic to get started:"

        if not clinics:
            return f"{intro}\nNo active clinics are currently available."

        if not bot_username:
            clinic_names = "\n".join(f"- {c.name}" for c in clinics)
            return (
                f"{intro}\n{clinic_names}\n"
                "Please open this bot using the Telegram link provided by your clinic."
            )

        links = "\n".join(
            f"- {c.name}: https://t.me/{bot_username}?start={c.slug}"
            for c in clinics
        )
        return f"{intro}\n{links}"

    def _handle_start(self, db: Session, telegram_user_id: str, text: str) -> str:
        parts = text.split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            return self._build_clinic_selection_message(db)

        slug = parts[1].strip().lower()
        try:
            clinic = clinic_service.get_clinic_by_slug(db, slug)
        except ResourceNotFoundError:
            return self._build_clinic_selection_message(
                db,
                prefix=(
                    f"Sorry, I could not find a clinic for '{slug}'. "
                    "Please choose one of our available clinics:"
                ),
            )

        if not clinic.is_active:
            return f"Sorry, {clinic.name} is currently unavailable."

        ctx = db.scalar(
            select(TelegramUserContext).where(
                TelegramUserContext.telegram_user_id == telegram_user_id
            )
        )
        if ctx is None:
            db.add(
                TelegramUserContext(
                    telegram_user_id=telegram_user_id,
                    clinic_id=clinic.id,
                )
            )
        else:
            ctx.clinic_id = clinic.id

        db.flush()
        return (
            f"Welcome to {clinic.name}! I'm your AI dental receptionist.\n"
            "You can message me in English or Hinglish to book, reschedule, or cancel "
            "appointments, or ask about our services, prices, and opening hours."
        )

    @staticmethod
    def _get_user_clinic(db: Session, telegram_user_id: str) -> Clinic | None:
        ctx = db.scalar(
            select(TelegramUserContext).where(
                TelegramUserContext.telegram_user_id == telegram_user_id
            )
        )
        if ctx is None:
            return None
        return db.get(Clinic, ctx.clinic_id)
