"""Messaging webhook endpoints (authenticated via platform webhook secrets)."""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from fastapi.responses import PlainTextResponse
from sqlalchemy.orm import Session

from app.ai.gemini_service import GeminiAIService
from app.core.config import get_settings
from app.database.connection import get_db
from app.integrations.telegram import TelegramAdapter, TelegramBotClient
from app.integrations.whatsapp import WhatsAppAdapter, WhatsAppCloudClient
from app.services.chatbot_service import ChatbotService

router = APIRouter(prefix="/api/v1/webhooks", tags=["Webhooks"])


def get_telegram_adapter() -> TelegramAdapter:
    """Dependency factory so tests can cleanly override the Telegram adapter."""
    chatbot = ChatbotService(ai_service=GeminiAIService())
    client = TelegramBotClient()
    return TelegramAdapter(chatbot_service=chatbot, bot_client=client)


def get_whatsapp_adapter() -> WhatsAppAdapter:
    """Dependency factory so tests can cleanly override the WhatsApp adapter."""
    chatbot = ChatbotService(ai_service=GeminiAIService())
    client = WhatsAppCloudClient()
    return WhatsAppAdapter(chatbot_service=chatbot, cloud_client=client)


def verify_telegram_secret(
    secret_token: str | None = Header(
        default=None, alias="X-Telegram-Bot-Api-Secret-Token"
    ),
) -> None:
    """Verify the Telegram webhook secret header using constant-time comparison."""
    expected = get_settings().TELEGRAM_WEBHOOK_SECRET
    if not expected or not secret_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or invalid Telegram webhook secret.",
        )
    if not hmac.compare_digest(secret_token, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or invalid Telegram webhook secret.",
        )


def _verify_whatsapp_signature(raw_body: bytes, signature_header: str | None) -> None:
    """Verify Meta's `X-Hub-Signature-256` header using HMAC-SHA256."""
    app_secret = get_settings().WHATSAPP_APP_SECRET
    if not app_secret or not signature_header:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or invalid WhatsApp webhook signature.",
        )
    expected = (
        "sha256="
        + hmac.new(
            app_secret.encode("utf-8"), raw_body, hashlib.sha256
        ).hexdigest()
    )
    if not hmac.compare_digest(signature_header, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or invalid WhatsApp webhook signature.",
        )


@router.post("/telegram", dependencies=[Depends(verify_telegram_secret)])
def telegram_webhook(
    payload: dict[str, Any],
    db: Session = Depends(get_db),
    adapter: TelegramAdapter = Depends(get_telegram_adapter),
) -> dict[str, Any]:
    """Receive incoming Telegram Bot API updates and dispatch to ChatbotService."""
    return adapter.receive_message(db, payload)


@router.get("/whatsapp", response_class=PlainTextResponse)
def verify_whatsapp_webhook(
    mode: str | None = Query(default=None, alias="hub.mode"),
    verify_token: str | None = Query(default=None, alias="hub.verify_token"),
    challenge: str | None = Query(default=None, alias="hub.challenge"),
) -> PlainTextResponse:
    """Handle Meta WhatsApp Cloud API webhook verification challenge."""
    expected_token = get_settings().WHATSAPP_VERIFY_TOKEN
    if (
        mode != "subscribe"
        or not expected_token
        or not verify_token
        or not challenge
        or not hmac.compare_digest(verify_token, expected_token)
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="WhatsApp webhook verification failed.",
        )
    return PlainTextResponse(content=challenge, status_code=status.HTTP_200_OK)


@router.post("/whatsapp")
async def whatsapp_webhook(
    request: Request,
    signature: str | None = Header(default=None, alias="X-Hub-Signature-256"),
    db: Session = Depends(get_db),
    adapter: WhatsAppAdapter = Depends(get_whatsapp_adapter),
) -> dict[str, Any]:
    """Receive incoming Meta WhatsApp Cloud API webhook events."""
    raw_body = await request.body()
    _verify_whatsapp_signature(raw_body, signature)

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid JSON payload.",
        ) from exc

    if not isinstance(payload, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid webhook payload format.",
        )

    return adapter.receive_message(db, payload)
