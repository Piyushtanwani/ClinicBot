"""PostgreSQL-backed tests for Phase 8 Telegram adapter and webhook endpoint.

All Telegram HTTP calls and Gemini AI calls are mocked.
"""

from __future__ import annotations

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
from app.api.webhooks import get_telegram_adapter
from app.core.config import get_settings
from app.database.connection import get_db
from app.database.seed import seed_database
from app.integrations.telegram import TelegramAdapter, TelegramBotClient
from app.integrations.telegram.client import split_telegram_message
from app.main import app
from app.models import Clinic, ProcessedTelegramUpdate
from app.schemas.booking import AppointmentCreate, PatientInput
from app.schemas.chatbot import ChatIntent, ParsedPatientIntent
from app.services.booking_service import book_appointment
from app.services.chatbot_service import ChatbotService

WEBHOOK_SECRET = "test-telegram-webhook-secret"
WEBHOOK_HEADERS = {"X-Telegram-Bot-Api-Secret-Token": WEBHOOK_SECRET}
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


class FakeBotClient:
    def __init__(self, *, should_succeed: bool = True) -> None:
        self.sent: list[tuple[str, str]] = []
        self.should_succeed = should_succeed

    def send_message(self, chat_id: str, text: str) -> bool:
        self.sent.append((chat_id, text))
        return self.should_succeed


def _tg_update(
    update_id: int,
    *,
    user_id: int = 1001,
    chat_id: int = 1001,
    text: str | None = "hi",
) -> dict:
    msg: dict = {"from": {"id": user_id}, "chat": {"id": chat_id}}
    if text is not None:
        msg["text"] = text
    return {"update_id": update_id, "message": msg}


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
) -> Generator[tuple[Session, TestClient, FakeBotClient, FakeAI, dict], None, None]:
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", WEBHOOK_SECRET)
    monkeypatch.setenv("TELEGRAM_BOT_USERNAME", "test_dental_bot")
    get_settings.cache_clear()

    with pg_engine.begin() as conn:
        conn.execute(
            text(
                "TRUNCATE TABLE processed_telegram_updates, telegram_user_contexts, "
                "conversation_sessions, appointments, api_keys, patients, services, "
                "dentists, clinics RESTART IDENTITY CASCADE"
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

    bot_client = FakeBotClient()
    fake_ai = FakeAI()
    adapter = TelegramAdapter(
        chatbot_service=ChatbotService(fake_ai),  # type: ignore[arg-type]
        bot_client=bot_client,  # type: ignore[arg-type]
    )

    def override_get_db() -> Generator[Session, None, None]:
        db = TestingSessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_telegram_adapter] = lambda: adapter

    refs = {
        "smile": smile,
        "smile_checkup": next(s for s in smile.services if s.slug == "checkup"),
        "city": city,
    }
    with TestClient(app) as client:
        yield sess, client, bot_client, fake_ai, refs

    app.dependency_overrides.clear()
    sess.close()
    get_settings.cache_clear()


def test_webhook_secret_verification(env) -> None:
    _, client, _, _, _ = env
    payload = _tg_update(1, text="/help")

    assert client.post("/api/v1/webhooks/telegram", json=payload).status_code == 401
    assert (
        client.post(
            "/api/v1/webhooks/telegram",
            headers={"X-Telegram-Bot-Api-Secret-Token": "wrong-secret"},
            json=payload,
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/api/v1/webhooks/telegram", headers=WEBHOOK_HEADERS, json=payload
        ).status_code
        == 200
    )


def test_deep_links_unknown_slug_inactive_clinic_and_bare_start(env) -> None:
    sess, client, bot, _, refs = env

    # Valid Smile Dental deep link
    client.post(
        "/api/v1/webhooks/telegram",
        headers=WEBHOOK_HEADERS,
        json=_tg_update(10, user_id=101, chat_id=101, text="/start smile-dental"),
    )
    assert "Smile Dental" in bot.sent[-1][1]

    # Valid City Dental deep link for a second user
    client.post(
        "/api/v1/webhooks/telegram",
        headers=WEBHOOK_HEADERS,
        json=_tg_update(11, user_id=102, chat_id=102, text="/start city-dental"),
    )
    assert "City Dental" in bot.sent[-1][1]

    # Unknown slug includes dynamic clinic deep links
    client.post(
        "/api/v1/webhooks/telegram",
        headers=WEBHOOK_HEADERS,
        json=_tg_update(12, user_id=103, chat_id=103, text="/start no-such-clinic"),
    )
    unknown_reply = bot.sent[-1][1]
    assert "could not find" in unknown_reply.lower()
    assert "https://t.me/test_dental_bot?start=smile-dental" in unknown_reply
    assert "https://t.me/test_dental_bot?start=city-dental" in unknown_reply

    # Bare /start lists dynamic clinic deep links using TELEGRAM_BOT_USERNAME
    client.post(
        "/api/v1/webhooks/telegram",
        headers=WEBHOOK_HEADERS,
        json=_tg_update(13, user_id=104, chat_id=104, text="/start"),
    )
    start_reply = bot.sent[-1][1]
    assert "https://t.me/test_dental_bot?start=smile-dental" in start_reply
    assert "https://t.me/test_dental_bot?start=city-dental" in start_reply
    assert "clinic-slug" not in start_reply

    # Ordinary message before clinic selection also shows available clinic links
    client.post(
        "/api/v1/webhooks/telegram",
        headers=WEBHOOK_HEADERS,
        json=_tg_update(15, user_id=106, chat_id=106, text="Hello"),
    )
    unselected_reply = bot.sent[-1][1]
    assert "https://t.me/test_dental_bot?start=smile-dental" in unselected_reply
    assert "https://t.me/test_dental_bot?start=city-dental" in unselected_reply

    # Inactive clinic rejected and omitted from available clinic links
    city = sess.get(Clinic, refs["city"].id)
    assert city is not None
    city.is_active = False
    sess.commit()
    client.post(
        "/api/v1/webhooks/telegram",
        headers=WEBHOOK_HEADERS,
        json=_tg_update(14, user_id=105, chat_id=105, text="/start city-dental"),
    )
    assert "unavailable" in bot.sent[-1][1].lower()

    client.post(
        "/api/v1/webhooks/telegram",
        headers=WEBHOOK_HEADERS,
        json=_tg_update(16, user_id=107, chat_id=107, text="/start"),
    )
    active_only_reply = bot.sent[-1][1]
    assert "https://t.me/test_dental_bot?start=smile-dental" in active_only_reply
    assert "city-dental" not in active_only_reply


def test_text_message_reaches_chatbot_and_isolates_users_and_clinics(env) -> None:
    sess, client, bot, fake_ai, refs = env

    # User 201 connects to Smile Dental; User 202 connects to City Dental
    client.post(
        "/api/v1/webhooks/telegram",
        headers=WEBHOOK_HEADERS,
        json=_tg_update(20, user_id=201, chat_id=201, text="/start smile-dental"),
    )
    client.post(
        "/api/v1/webhooks/telegram",
        headers=WEBHOOK_HEADERS,
        json=_tg_update(21, user_id=202, chat_id=202, text="/start city-dental"),
    )

    # Create a real appointment for user 201 at Smile Dental
    appt = book_appointment(
        sess,
        AppointmentCreate(
            clinic_id=refs["smile"].id,
            service_id=refs["smile_checkup"].id,
            patient=PatientInput(
                name="User201", platform="telegram", external_user_id="201"
            ),
            start_time=_next_weekday(0, 11),
        ),
    )

    # User 201 asks Smile Dental price -> gets ₹300.00
    fake_ai.responses = [
        ParsedPatientIntent(intent=ChatIntent.ASK_PRICE, service_name="checkup"),
        ParsedPatientIntent(intent=ChatIntent.ASK_PRICE, service_name="checkup"),
        ParsedPatientIntent(intent=ChatIntent.CANCEL_APPOINTMENT, appointment_id=appt.id),
    ]
    client.post(
        "/api/v1/webhooks/telegram",
        headers=WEBHOOK_HEADERS,
        json=_tg_update(22, user_id=201, chat_id=201, text="Checkup price?"),
    )
    assert bot.sent[-1][0] == "201"
    assert "300.00" in bot.sent[-1][1]

    # User 202 asks City Dental price -> gets ₹500.00 (no context leak)
    client.post(
        "/api/v1/webhooks/telegram",
        headers=WEBHOOK_HEADERS,
        json=_tg_update(23, user_id=202, chat_id=202, text="Checkup price?"),
    )
    assert bot.sent[-1][0] == "202"
    assert "500.00" in bot.sent[-1][1]

    # User 202 cannot cancel User 201's appointment
    client.post(
        "/api/v1/webhooks/telegram",
        headers=WEBHOOK_HEADERS,
        json=_tg_update(24, user_id=202, chat_id=202, text=f"Cancel {appt.id}"),
    )
    assert "could not find" in bot.sent[-1][1].lower()


def test_duplicate_update_processed_only_once_and_unsupported_ignored(env) -> None:
    sess, client, bot, fake_ai, _ = env
    client.post(
        "/api/v1/webhooks/telegram",
        headers=WEBHOOK_HEADERS,
        json=_tg_update(30, user_id=301, chat_id=301, text="/start smile-dental"),
    )
    sent_before = len(bot.sent)

    # Duplicate update_id=30 must be skipped
    dup = client.post(
        "/api/v1/webhooks/telegram",
        headers=WEBHOOK_HEADERS,
        json=_tg_update(30, user_id=301, chat_id=301, text="/start smile-dental"),
    )
    assert dup.status_code == 200
    assert dup.json()["status"] == "duplicate"
    assert len(bot.sent) == sent_before

    # Unsupported update type (no message object) ignored safely
    unsupported = client.post(
        "/api/v1/webhooks/telegram",
        headers=WEBHOOK_HEADERS,
        json={"update_id": 31, "channel_post": {"text": "ignored"}},
    )
    assert unsupported.status_code == 200
    assert unsupported.json()["status"] == "ignored"
    assert (
        sess.scalar(
            select(ProcessedTelegramUpdate).where(
                ProcessedTelegramUpdate.update_id == 31
            )
        )
        is not None
    )

    # Non-text / media message receives friendly fallback
    client.post(
        "/api/v1/webhooks/telegram",
        headers=WEBHOOK_HEADERS,
        json=_tg_update(32, user_id=301, chat_id=301, text=None),
    )
    assert "text messages only" in bot.sent[-1][1].lower()


def test_telegram_api_failure_and_gemini_failure_handled_gracefully(env) -> None:
    _, client, _, _, _ = env

    # TelegramBotClient handles HTTP error safely and never raises
    failing_http = MagicMock()
    failing_http.post.side_effect = RuntimeError("Network timeout")
    tg_client = TelegramBotClient(bot_token="fake-token", http_client=failing_http)
    assert tg_client.send_message("123", "Hello") is False

    # Long messages are split into <= 4096 chunks
    chunks = split_telegram_message("a" * 5000)
    assert len(chunks) == 2
    assert all(len(c) <= 4096 for c in chunks)

    # Gemini API failure inside real GeminiAIService yields safe patient-facing reply
    failing_gemini_client = MagicMock()
    failing_gemini_client.models.generate_content.side_effect = RuntimeError("boom")
    real_ai = GeminiAIService(
        api_key="dummy", model="gemini-2.5-flash", client=failing_gemini_client
    )
    safe_bot = FakeBotClient()
    safe_adapter = TelegramAdapter(
        chatbot_service=ChatbotService(real_ai),
        bot_client=safe_bot,  # type: ignore[arg-type]
    )
    app.dependency_overrides[get_telegram_adapter] = lambda: safe_adapter
    client.post(
        "/api/v1/webhooks/telegram",
        headers=WEBHOOK_HEADERS,
        json=_tg_update(40, user_id=401, chat_id=401, text="/start smile-dental"),
    )
    client.post(
        "/api/v1/webhooks/telegram",
        headers=WEBHOOK_HEADERS,
        json=_tg_update(41, user_id=401, chat_id=401, text="Hello there"),
    )
    assert "boom" not in safe_bot.sent[-1][1].lower()
    assert "Smile Dental" in safe_bot.sent[-1][1]


def test_native_telegram_slash_commands_and_ownership(env) -> None:
    sess, client, bot, fake_ai, refs = env

    # /help lists all 9 native commands
    client.post(
        "/api/v1/webhooks/telegram",
        headers=WEBHOOK_HEADERS,
        json=_tg_update(100, user_id=501, chat_id=501, text="/help"),
    )
    help_text = bot.sent[-1][1]
    for cmd in [
        "/start",
        "/book",
        "/services",
        "/hours",
        "/mybookings",
        "/reschedule",
        "/cancel",
        "/contact",
        "/help",
    ]:
        assert cmd in help_text

    # Clinic commands before selecting a clinic show dynamic clinic links
    for idx, cmd in enumerate(
        ["/services", "/hours", "/mybookings", "/book", "/reschedule", "/cancel", "/contact"],
        start=200,
    ):
        client.post(
            "/api/v1/webhooks/telegram",
            headers=WEBHOOK_HEADERS,
            json=_tg_update(idx, user_id=501, chat_id=501, text=cmd),
        )
        assert "https://t.me/test_dental_bot?start=smile-dental" in bot.sent[-1][1]

    # Bind user 501 to Smile Dental and user 502 to City Dental
    client.post(
        "/api/v1/webhooks/telegram",
        headers=WEBHOOK_HEADERS,
        json=_tg_update(101, user_id=501, chat_id=501, text="/start smile-dental"),
    )
    client.post(
        "/api/v1/webhooks/telegram",
        headers=WEBHOOK_HEADERS,
        json=_tg_update(102, user_id=502, chat_id=502, text="/start city-dental"),
    )

    # /services and /hours and /contact reflect live DB clinic data
    client.post(
        "/api/v1/webhooks/telegram",
        headers=WEBHOOK_HEADERS,
        json=_tg_update(103, user_id=501, chat_id=501, text="/services@test_dental_bot"),
    )
    assert "300.00" in bot.sent[-1][1] and "1000.00" in bot.sent[-1][1]

    client.post(
        "/api/v1/webhooks/telegram",
        headers=WEBHOOK_HEADERS,
        json=_tg_update(104, user_id=502, chat_id=502, text="/hours"),
    )
    assert "09:00" in bot.sent[-1][1] and "Wednesday" in bot.sent[-1][1]

    client.post(
        "/api/v1/webhooks/telegram",
        headers=WEBHOOK_HEADERS,
        json=_tg_update(105, user_id=501, chat_id=501, text="/contact"),
    )
    assert "Smile Dental" in bot.sent[-1][1] and "10:00" in bot.sent[-1][1]

    # /mybookings shows empty message before booking
    client.post(
        "/api/v1/webhooks/telegram",
        headers=WEBHOOK_HEADERS,
        json=_tg_update(106, user_id=501, chat_id=501, text="/mybookings"),
    )
    assert "no upcoming" in bot.sent[-1][1].lower()

    # Book an appointment for user 501 at Smile Dental
    appt = book_appointment(
        sess,
        AppointmentCreate(
            clinic_id=refs["smile"].id,
            service_id=refs["smile_checkup"].id,
            patient=PatientInput(
                name="CmdUser", platform="telegram", external_user_id="501"
            ),
            start_time=_next_weekday(0, 11),
        ),
    )

    # User 501 sees their booking; user 502 (City Dental) does NOT
    client.post(
        "/api/v1/webhooks/telegram",
        headers=WEBHOOK_HEADERS,
        json=_tg_update(107, user_id=501, chat_id=501, text="/mybookings"),
    )
    assert f"#{appt.id}" in bot.sent[-1][1]

    client.post(
        "/api/v1/webhooks/telegram",
        headers=WEBHOOK_HEADERS,
        json=_tg_update(108, user_id=502, chat_id=502, text="/mybookings"),
    )
    assert f"#{appt.id}" not in bot.sent[-1][1]

    # /book starts booking workflow without creating an appointment
    client.post(
        "/api/v1/webhooks/telegram",
        headers=WEBHOOK_HEADERS,
        json=_tg_update(109, user_id=502, chat_id=502, text="/book"),
    )
    assert "which service" in bot.sent[-1][1].lower()

    # /reschedule finds user 501's appointment and asks for new date/time
    client.post(
        "/api/v1/webhooks/telegram",
        headers=WEBHOOK_HEADERS,
        json=_tg_update(110, user_id=501, chat_id=501, text="/reschedule"),
    )
    assert f"#{appt.id}" in bot.sent[-1][1] and "new date" in bot.sent[-1][1].lower()

    # /cancel asks for explicit confirmation and does NOT cancel immediately
    client.post(
        "/api/v1/webhooks/telegram",
        headers=WEBHOOK_HEADERS,
        json=_tg_update(111, user_id=501, chat_id=501, text="/cancel"),
    )
    assert "confirm" in bot.sent[-1][1].lower()
    sess.expire_all()
    assert sess.get(Clinic, refs["smile"].id) is not None
    assert sess.execute(text("SELECT status FROM appointments WHERE id = :id"), {"id": appt.id}).scalar() == "confirmed"

