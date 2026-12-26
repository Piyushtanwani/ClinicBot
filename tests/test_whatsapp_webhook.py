"""PostgreSQL-backed tests for Phase 9 WhatsApp Cloud API adapter and webhooks.

All Meta Graph API HTTP calls and Gemini AI calls are mocked.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
from collections.abc import Generator
from datetime import datetime, timedelta
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session, sessionmaker

from app.ai.gemini_service import GeminiAIService
from app.api.webhooks import get_telegram_adapter, get_whatsapp_adapter
from app.core.config import get_settings
from app.core.security import create_clinic_api_key
from app.database.connection import get_db
from app.database.seed import seed_database
from app.integrations.telegram import TelegramAdapter
from app.integrations.whatsapp import WhatsAppAdapter, WhatsAppCloudClient
from app.main import app
from app.models import Clinic, ClinicChannel, ConversationSession
from app.schemas.booking import AppointmentCreate, PatientInput
from app.schemas.chatbot import ChatIntent, ParsedPatientIntent
from app.services.booking_service import book_appointment
from app.services.chatbot_service import ChatbotService

ADMIN_KEY = "test-platform-admin"
VERIFY_TOKEN = "test-wa-verify-token"
APP_SECRET = "test-wa-app-secret"
TG_SECRET = "test-tg-secret"
IST = ZoneInfo("Asia/Kolkata")
TEST_DATABASE_URL = os.getenv(
    "TEST_DATABASE_URL",
    "postgresql+psycopg2://postgres:testpass@localhost:5433/dental_receptionist_test",
)


class FakeAI:
    def __init__(self, responses: list[ParsedPatientIntent] | None = None) -> None:
        self.responses = list(responses or [])

    def extract_intent(self, message: str, **kwargs) -> ParsedPatientIntent:
        if self.responses:
            return self.responses.pop(0)
        return ParsedPatientIntent(intent=ChatIntent.UNKNOWN)


class FakeWhatsAppClient:
    def __init__(self, *, should_succeed: bool = True) -> None:
        self.sent: list[dict[str, str]] = []
        self.should_succeed = should_succeed

    def send_text_message(
        self, *, phone_number_id: str, to: str, text: str
    ) -> bool:
        self.sent.append(
            {"phone_number_id": phone_number_id, "to": to, "text": text}
        )
        return self.should_succeed


class FakeTelegramClient:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    def send_message(self, chat_id: str, text: str) -> bool:
        self.sent.append((chat_id, text))
        return True


def _sign(body_bytes: bytes, secret: str = APP_SECRET) -> str:
    return (
        "sha256="
        + hmac.new(secret.encode("utf-8"), body_bytes, hashlib.sha256).hexdigest()
    )


def _wa_payload(
    *,
    wamid: str = "wamid.HBg1",
    phone_number_id: str = "pn_smile",
    sender: str = "+91 98765-43210",
    msg_type: str = "text",
    text_body: str = "Checkup price?",
) -> dict:
    message: dict = {"id": wamid, "from": sender, "type": msg_type}
    if msg_type == "text":
        message["text"] = {"body": text_body}
    elif msg_type == "image":
        message["image"] = {"id": "img_1"}
    elif msg_type == "audio":
        message["audio"] = {"id": "aud_1"}
    return {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "changes": [
                    {
                        "value": {
                            "metadata": {"phone_number_id": phone_number_id},
                            "messages": [message],
                        }
                    }
                ]
            }
        ],
    }


def _post_wa(client: TestClient, payload: dict, *, signature: str | None = None):
    raw = json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if signature is not None:
        headers["X-Hub-Signature-256"] = signature
    return client.post("/api/v1/webhooks/whatsapp", content=raw, headers=headers)


def _next_weekday(target_weekday: int, hour: int) -> datetime:
    base = datetime.now(IST).replace(hour=hour, minute=0, second=0, microsecond=0) + timedelta(
        days=1
    )
    while base.weekday() != target_weekday:
        base += timedelta(days=1)
    return base


@pytest.fixture(scope="module")
def pg_engine():
    engine = create_engine(TEST_DATABASE_URL, pool_pre_ping=True, future=True)
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception as exc:
        engine.dispose()
        pytest.skip(f"PostgreSQL test DB unavailable at {TEST_DATABASE_URL}: {exc}")

    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", TEST_DATABASE_URL)
    command.upgrade(cfg, "head")
    yield engine
    engine.dispose()


@pytest.fixture()
def env(
    pg_engine, monkeypatch: pytest.MonkeyPatch
) -> Generator[tuple[Session, TestClient, FakeWhatsAppClient, FakeAI, dict], None, None]:
    monkeypatch.setenv("PLATFORM_ADMIN_API_KEY", ADMIN_KEY)
    monkeypatch.setenv("WHATSAPP_VERIFY_TOKEN", VERIFY_TOKEN)
    monkeypatch.setenv("WHATSAPP_APP_SECRET", APP_SECRET)
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", TG_SECRET)
    get_settings.cache_clear()

    with pg_engine.begin() as conn:
        conn.execute(
            text(
                "TRUNCATE TABLE processed_whatsapp_messages, clinic_channels, "
                "processed_telegram_updates, telegram_user_contexts, "
                "conversation_sessions, appointments, api_keys, patients, "
                "services, dentists, clinics RESTART IDENTITY CASCADE"
            )
        )

    TestingSessionLocal = sessionmaker(
        bind=pg_engine, autocommit=False, autoflush=False, expire_on_commit=False
    )
    sess = TestingSessionLocal()
    seed_database(sess)
    smile = sess.scalar(select(Clinic).where(Clinic.slug == "smile-dental"))
    city = sess.scalar(select(Clinic).where(Clinic.slug == "city-dental"))
    assert smile is not None and city is not None

    _, smile_key = create_clinic_api_key(sess, smile.id)
    sess.commit()

    fake_ai = FakeAI()
    fake_wa = FakeWhatsAppClient()
    fake_tg = FakeTelegramClient()
    wa_adapter = WhatsAppAdapter(
        chatbot_service=ChatbotService(fake_ai),  # type: ignore[arg-type]
        cloud_client=fake_wa,  # type: ignore[arg-type]
    )
    tg_adapter = TelegramAdapter(
        chatbot_service=ChatbotService(fake_ai),  # type: ignore[arg-type]
        bot_client=fake_tg,  # type: ignore[arg-type]
    )

    def override_get_db() -> Generator[Session, None, None]:
        db = TestingSessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_whatsapp_adapter] = lambda: wa_adapter
    app.dependency_overrides[get_telegram_adapter] = lambda: tg_adapter

    refs = {
        "smile": smile,
        "smile_key": smile_key,
        "smile_checkup": next(s for s in smile.services if s.slug == "checkup"),
        "city": city,
        "fake_tg": fake_tg,
    }
    with TestClient(app) as client:
        yield sess, client, fake_wa, fake_ai, refs

    app.dependency_overrides.clear()
    sess.close()
    get_settings.cache_clear()


def test_webhook_get_verification(env) -> None:
    _, client, _, _, _ = env
    ok = client.get(
        "/api/v1/webhooks/whatsapp",
        params={
            "hub.mode": "subscribe",
            "hub.verify_token": VERIFY_TOKEN,
            "hub.challenge": "123456",
        },
    )
    assert ok.status_code == 200
    assert ok.text == "123456"

    bad_token = client.get(
        "/api/v1/webhooks/whatsapp",
        params={
            "hub.mode": "subscribe",
            "hub.verify_token": "wrong",
            "hub.challenge": "123456",
        },
    )
    assert bad_token.status_code == 403

    bad_mode = client.get(
        "/api/v1/webhooks/whatsapp",
        params={
            "hub.mode": "unsubscribe",
            "hub.verify_token": VERIFY_TOKEN,
            "hub.challenge": "123456",
        },
    )
    assert bad_mode.status_code == 403


def test_webhook_post_signature_validation(env) -> None:
    _, client, _, _, _ = env
    payload = _wa_payload()
    raw = json.dumps(payload).encode("utf-8")

    assert _post_wa(client, payload, signature=None).status_code == 401
    assert _post_wa(client, payload, signature="sha256=bad").status_code == 401
    assert _post_wa(client, payload, signature=_sign(raw)).status_code == 200


def test_channel_registration_routing_and_unknown_inactive(env) -> None:
    sess, client, fake_wa, fake_ai, refs = env

    # Ordinary clinic API key CANNOT register channels
    assert (
        client.put(
            f"/api/v1/clinics/{refs['smile'].id}/channels",
            headers={"X-API-Key": refs["smile_key"]},
            json={"platform": "whatsapp", "external_channel_id": "pn_smile"},
        ).status_code
        == 401
    )

    # Platform admin registers Smile Dental and City Dental numbers
    r1 = client.put(
        f"/api/v1/clinics/{refs['smile'].id}/channels",
        headers={"X-Platform-Admin-Key": ADMIN_KEY},
        json={"platform": "whatsapp", "external_channel_id": "pn_smile"},
    )
    assert r1.status_code == 200
    r2 = client.put(
        f"/api/v1/clinics/{refs['city'].id}/channels",
        headers={"X-Platform-Admin-Key": ADMIN_KEY},
        json={"platform": "whatsapp", "external_channel_id": "pn_city"},
    )
    assert r2.status_code == 200

    # Duplicate phone_number_id assigned to another clinic rejected
    conflict = client.put(
        f"/api/v1/clinics/{refs['city'].id}/channels",
        headers={"X-Platform-Admin-Key": ADMIN_KEY},
        json={"platform": "whatsapp", "external_channel_id": "pn_smile"},
    )
    assert conflict.status_code == 409

    # Unknown phone_number_id ignored safely
    unknown_p = _wa_payload(wamid="wamid.unk", phone_number_id="pn_unknown")
    res_unk = _post_wa(
        client, unknown_p, signature=_sign(json.dumps(unknown_p).encode("utf-8"))
    )
    assert res_unk.json()["results"][0]["status"] == "unknown_channel"
    assert fake_wa.sent == []

    # Valid message to Smile Dental routes with correct clinic & normalized sender
    fake_ai.responses = [
        ParsedPatientIntent(intent=ChatIntent.ASK_PRICE, service_name="checkup")
    ]
    smile_p = _wa_payload(
        wamid="wamid.s1",
        phone_number_id="pn_smile",
        sender="+91 98765-43210",
        text_body="Checkup price?",
    )
    res_smile = _post_wa(
        client, smile_p, signature=_sign(json.dumps(smile_p).encode("utf-8"))
    )
    assert res_smile.json()["results"][0]["status"] == "processed"
    assert fake_wa.sent[-1] == {
        "phone_number_id": "pn_smile",
        "to": "919876543210",
        "text": fake_wa.sent[-1]["text"],
    }
    assert "300.00" in fake_wa.sent[-1]["text"]

    # Inactive mapping returns inactive_channel without calling AI or replying
    ch = sess.scalar(
        select(ClinicChannel).where(ClinicChannel.external_channel_id == "pn_city")
    )
    assert ch is not None
    ch.is_active = False
    sess.commit()
    city_p = _wa_payload(wamid="wamid.c_off", phone_number_id="pn_city")
    res_off = _post_wa(
        client, city_p, signature=_sign(json.dumps(city_p).encode("utf-8"))
    )
    assert res_off.json()["results"][0]["status"] == "inactive_channel"


def test_duplicate_wamid_media_and_cross_platform_isolation(env) -> None:
    sess, client, fake_wa, fake_ai, refs = env
    client.put(
        f"/api/v1/clinics/{refs['smile'].id}/channels",
        headers={"X-Platform-Admin-Key": ADMIN_KEY},
        json={"platform": "whatsapp", "external_channel_id": "pn_smile"},
    )
    client.put(
        f"/api/v1/clinics/{refs['city'].id}/channels",
        headers={"X-Platform-Admin-Key": ADMIN_KEY},
        json={"platform": "whatsapp", "external_channel_id": "pn_city"},
    )

    # Create a Smile Dental WhatsApp appointment
    appt = book_appointment(
        sess,
        AppointmentCreate(
            clinic_id=refs["smile"].id,
            service_id=refs["smile_checkup"].id,
            patient=PatientInput(
                name="WA User", platform="whatsapp", external_user_id="919999900000"
            ),
            start_time=_next_weekday(0, 11),
        ),
    )

    # Cross-clinic cancel attempt via City Dental WhatsApp number is blocked
    fake_ai.responses = [
        ParsedPatientIntent(intent=ChatIntent.CANCEL_APPOINTMENT, appointment_id=appt.id),
        ParsedPatientIntent(intent=ChatIntent.ASK_PRICE, service_name="checkup"),
    ]
    cross_p = _wa_payload(
        wamid="wamid.cross",
        phone_number_id="pn_city",
        sender="919999900000",
        text_body=f"Cancel {appt.id}",
    )
    _post_wa(client, cross_p, signature=_sign(json.dumps(cross_p).encode("utf-8")))
    assert "could not find" in fake_wa.sent[-1]["text"].lower()

    # Duplicate wamid is not processed twice
    dup_res = _post_wa(
        client, cross_p, signature=_sign(json.dumps(cross_p).encode("utf-8"))
    )
    assert dup_res.json()["results"][0]["status"] == "duplicate"

    # Media message receives friendly fallback
    img_p = _wa_payload(
        wamid="wamid.img1", phone_number_id="pn_smile", msg_type="image"
    )
    _post_wa(client, img_p, signature=_sign(json.dumps(img_p).encode("utf-8")))
    assert "text messages only" in fake_wa.sent[-1]["text"].lower()

    # Telegram and WhatsApp conversation sessions remain separate
    client.post(
        "/api/v1/webhooks/telegram",
        headers={"X-Telegram-Bot-Api-Secret-Token": TG_SECRET},
        json={
            "update_id": 999,
            "message": {
                "from": {"id": 919999900000},
                "chat": {"id": 919999900000},
                "text": "/start smile-dental",
            },
        },
    )
    client.post(
        "/api/v1/webhooks/telegram",
        headers={"X-Telegram-Bot-Api-Secret-Token": TG_SECRET},
        json={
            "update_id": 1000,
            "message": {
                "from": {"id": 919999900000},
                "chat": {"id": 919999900000},
                "text": "Price?",
            },
        },
    )
    platforms = set(
        sess.scalars(
            select(ConversationSession.platform).where(
                ConversationSession.external_user_id == "919999900000"
            )
        ).all()
    )
    assert platforms == {"whatsapp", "telegram"}


def test_meta_api_and_gemini_failures_handled_gracefully(env) -> None:
    _, client, _, _, refs = env

    # Meta Graph API failure returns False safely without raising
    failing_http = MagicMock()
    failing_http.post.side_effect = RuntimeError("Meta timeout")
    wa_client = WhatsAppCloudClient(
        access_token="fake-token", api_version="v21.0", http_client=failing_http
    )
    assert (
        wa_client.send_text_message(
            phone_number_id="pn_smile", to="919876543210", text="hi"
        )
        is False
    )

    # Gemini failure produces a safe patient-facing reply
    client.put(
        f"/api/v1/clinics/{refs['smile'].id}/channels",
        headers={"X-Platform-Admin-Key": ADMIN_KEY},
        json={"platform": "whatsapp", "external_channel_id": "pn_smile"},
    )
    failing_ai_client = MagicMock()
    failing_ai_client.models.generate_content.side_effect = RuntimeError("boom")
    real_ai = GeminiAIService(
        api_key="dummy", model="gemini-2.5-flash", client=failing_ai_client
    )
    safe_wa = FakeWhatsAppClient()
    app.dependency_overrides[get_whatsapp_adapter] = lambda: WhatsAppAdapter(
        chatbot_service=ChatbotService(real_ai),
        cloud_client=safe_wa,  # type: ignore[arg-type]
    )
    p = _wa_payload(wamid="wamid.gfail", phone_number_id="pn_smile", text_body="hi")
    _post_wa(client, p, signature=_sign(json.dumps(p).encode("utf-8")))
    assert "boom" not in safe_wa.sent[-1]["text"].lower()
    assert "Smile Dental" in safe_wa.sent[-1]["text"]


def test_missing_config_auth_header_and_db_failure_retry(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    sess, client, _, fake_ai, refs = env

    # 1. Missing WHATSAPP_ACCESS_TOKEN fails safely without raising
    unconfigured_client = WhatsAppCloudClient(access_token="", api_version="v21.0")
    assert (
        unconfigured_client.send_text_message(
            phone_number_id="pn_smile", to="919876543210", text="hi"
        )
        is False
    )

    # 2. WhatsAppCloudClient sends Bearer token to official Graph API URL
    mock_http = MagicMock()
    mock_http.post.return_value = MagicMock(status_code=200)
    ok_client = WhatsAppCloudClient(
        access_token="tok_abc", api_version="v21.0", http_client=mock_http
    )
    assert (
        ok_client.send_text_message(
            phone_number_id="pn_smile", to="919876543210", text="hello"
        )
        is True
    )
    call_args, call_kwargs = mock_http.post.call_args
    assert call_args[0] == "https://graph.facebook.com/v21.0/pn_smile/messages"
    assert call_kwargs["headers"]["Authorization"] == "Bearer tok_abc"

    # 3. Missing WHATSAPP_VERIFY_TOKEN fails GET verification with 403
    monkeypatch.setenv("WHATSAPP_VERIFY_TOKEN", "")
    get_settings.cache_clear()
    bad_verify = client.get(
        "/api/v1/webhooks/whatsapp",
        params={
            "hub.mode": "subscribe",
            "hub.verify_token": "anything",
            "hub.challenge": "999",
        },
    )
    assert bad_verify.status_code == 403

    # 4. Missing WHATSAPP_APP_SECRET fails POST with 401
    monkeypatch.setenv("WHATSAPP_APP_SECRET", "")
    get_settings.cache_clear()
    p = _wa_payload(wamid="wamid.nosecret")
    assert _post_wa(client, p, signature="sha256=abc").status_code == 401

    # Restore secrets for retry test
    monkeypatch.setenv("WHATSAPP_VERIFY_TOKEN", VERIFY_TOKEN)
    monkeypatch.setenv("WHATSAPP_APP_SECRET", APP_SECRET)
    get_settings.cache_clear()

    # 5. Failed DB/business step rolls back wamid so retry succeeds;
    #    failed outbound send reports delivered=False.
    client.put(
        f"/api/v1/clinics/{refs['smile'].id}/channels",
        headers={"X-Platform-Admin-Key": ADMIN_KEY},
        json={"platform": "whatsapp", "external_channel_id": "pn_smile"},
    )
    flaky_bot = MagicMock()
    flaky_bot.handle_message.side_effect = [
        RuntimeError("transient DB failure"),
        MagicMock(reply="Smile Dental checkup is INR 300.00"),
    ]
    failing_outbound = FakeWhatsAppClient(should_succeed=False)
    app.dependency_overrides[get_whatsapp_adapter] = lambda: WhatsAppAdapter(
        chatbot_service=flaky_bot,
        cloud_client=failing_outbound,  # type: ignore[arg-type]
    )

    retry_payload = _wa_payload(wamid="wamid.retry1", phone_number_id="pn_smile")
    sig = _sign(json.dumps(retry_payload).encode("utf-8"))

    first = _post_wa(client, retry_payload, signature=sig)
    assert first.json()["results"][0]["status"] == "error"

    second = _post_wa(client, retry_payload, signature=sig)
    assert second.json()["results"][0]["status"] == "processed"
    assert second.json()["results"][0]["delivered"] is False

