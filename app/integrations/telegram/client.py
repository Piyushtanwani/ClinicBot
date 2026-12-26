"""Minimal httpx client for the Telegram Bot API."""

from __future__ import annotations

import logging

import httpx

from app.core.config import get_settings

logger = logging.getLogger(__name__)

TELEGRAM_MAX_MESSAGE_LENGTH = 4096


def split_telegram_message(
    text: str, max_length: int = TELEGRAM_MAX_MESSAGE_LENGTH
) -> list[str]:
    """Split a long reply into Telegram-safe chunks without dropping text."""
    if len(text) <= max_length:
        return [text]

    chunks: list[str] = []
    remaining = text
    while remaining:
        if len(remaining) <= max_length:
            chunks.append(remaining)
            break
        split_at = remaining.rfind("\n", 0, max_length)
        if split_at <= 0:
            split_at = remaining.rfind(" ", 0, max_length)
        if split_at <= 0:
            split_at = max_length
        chunks.append(remaining[:split_at].rstrip())
        remaining = remaining[split_at:].lstrip()
    return chunks


class TelegramBotClient:
    """Sends outbound messages through the Telegram Bot API without logging secrets."""

    def __init__(
        self,
        *,
        bot_token: str | None = None,
        http_client: httpx.Client | None = None,
    ) -> None:
        self._bot_token = (
            bot_token if bot_token is not None else get_settings().TELEGRAM_BOT_TOKEN
        )
        self._http_client = http_client

    def send_message(self, chat_id: str, text: str) -> bool:
        """Send a message (split into safe chunks if needed). Returns True on success."""
        if not self._bot_token:
            logger.warning("TELEGRAM_BOT_TOKEN is not configured; outbound message skipped.")
            return False

        url = f"https://api.telegram.org/bot{self._bot_token}/sendMessage"
        chunks = split_telegram_message(text)
        success = True

        for chunk in chunks:
            payload = {"chat_id": chat_id, "text": chunk}
            try:
                if self._http_client is not None:
                    response = self._http_client.post(url, json=payload, timeout=10.0)
                else:
                    with httpx.Client(timeout=10.0) as client:
                        response = client.post(url, json=payload)

                if response.status_code >= 400:
                    logger.warning(
                        "Telegram sendMessage returned HTTP %s.", response.status_code
                    )
                    success = False
            except Exception:
                # Never log the request URL because it contains the bot token.
                logger.error("Failed to send message via Telegram Bot API.")
                success = False

        return success
