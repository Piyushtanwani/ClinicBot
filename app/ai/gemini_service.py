"""Google Gemini NLU service using the official google-genai SDK."""

from __future__ import annotations

import json
import logging
from typing import Any

from google import genai
from google.genai import types
from pydantic import ValidationError

from app.ai.prompts import INTENT_EXTRACTION_SYSTEM_PROMPT
from app.core.config import get_settings
from app.schemas.chatbot import ChatIntent, ParsedPatientIntent

logger = logging.getLogger(__name__)


class GeminiAIService:
    """Extracts structured patient intents from English/Hinglish text via Gemini.

    Gemini never accesses the database or mutates appointments directly.
    """

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model: str | None = None,
        client: Any | None = None,
    ) -> None:
        settings = get_settings()
        self.api_key = api_key if api_key is not None else settings.GEMINI_API_KEY
        self.model = model if model is not None else settings.GEMINI_MODEL
        self._client = client

    def _get_client(self) -> Any:
        if self._client is None:
            if not self.api_key:
                raise RuntimeError("GEMINI_API_KEY is not configured.")
            self._client = genai.Client(api_key=self.api_key)
        return self._client

    def extract_intent(
        self,
        message: str,
        *,
        clinic_name: str,
        current_date_iso: str,
        available_services: list[str],
        conversation_state: dict[str, Any],
    ) -> ParsedPatientIntent:
        """Parse a patient message into a validated ParsedPatientIntent.

        Gracefully returns `ChatIntent.UNKNOWN` on API errors or malformed output
        without leaking API keys or internal exceptions.
        """
        context_payload = {
            "clinic_name": clinic_name,
            "current_clinic_date": current_date_iso,
            "available_services": available_services,
            "conversation_state": conversation_state,
            "patient_message": message,
        }

        try:
            client = self._get_client()
            response = client.models.generate_content(
                model=self.model,
                contents=json.dumps(context_payload, ensure_ascii=False),
                config=types.GenerateContentConfig(
                    system_instruction=INTENT_EXTRACTION_SYSTEM_PROMPT,
                    response_mime_type="application/json",
                    response_schema=ParsedPatientIntent,
                    temperature=0.0,
                ),
            )
            raw_text = getattr(response, "text", None)
            if not raw_text:
                return ParsedPatientIntent(intent=ChatIntent.UNKNOWN)
            return ParsedPatientIntent.model_validate_json(raw_text)
        except (ValidationError, ValueError):
            logger.warning("Gemini returned invalid structured output.")
            return ParsedPatientIntent(intent=ChatIntent.UNKNOWN)
        except Exception:
            logger.exception("Gemini intent extraction failed.")
            return ParsedPatientIntent(intent=ChatIntent.UNKNOWN)
