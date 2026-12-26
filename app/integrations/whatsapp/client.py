"""Minimal httpx client for the official Meta WhatsApp Cloud API."""

from __future__ import annotations

import logging

import httpx

from app.core.config import get_settings

logger = logging.getLogger(__name__)


class WhatsAppCloudClient:
    """Sends outbound WhatsApp text replies via the Meta Graph API.

    Never logs access tokens or authorization headers.
    """

    def __init__(
        self,
        *,
        access_token: str | None = None,
        api_version: str | None = None,
        http_client: httpx.Client | None = None,
    ) -> None:
        settings = get_settings()
        self._access_token = (
            access_token if access_token is not None else settings.WHATSAPP_ACCESS_TOKEN
        )
        self._api_version = (
            api_version if api_version is not None else settings.WHATSAPP_API_VERSION
        )
        self._http_client = http_client

    def send_text_message(
        self, *, phone_number_id: str, to: str, text: str
    ) -> bool:
        """Send a text message from `phone_number_id` to recipient `to`."""
        if not self._access_token:
            logger.warning(
                "WHATSAPP_ACCESS_TOKEN is not configured; outbound message skipped."
            )
            return False

        url = f"https://graph.facebook.com/{self._api_version}/{phone_number_id}/messages"
        headers = {
            "Authorization": f"Bearer {self._access_token}",
            "Content-Type": "application/json",
        }
        payload = {
            "messaging_product": "whatsapp",
            "to": to,
            "type": "text",
            "text": {"body": text},
        }

        try:
            if self._http_client is not None:
                response = self._http_client.post(
                    url, headers=headers, json=payload, timeout=10.0
                )
            else:
                with httpx.Client(timeout=10.0) as client:
                    response = client.post(url, headers=headers, json=payload)

            if response.status_code >= 400:
                logger.warning(
                    "WhatsApp Graph API returned HTTP %s.", response.status_code
                )
                return False
            return True
        except Exception:
            logger.error("Failed to send message via WhatsApp Cloud API.")
            return False
