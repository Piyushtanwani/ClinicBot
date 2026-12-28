"""PostgreSQL-backed tests for Phase 7 platform-independent chatbot service.

External Gemini API calls are mocked for deterministic testing.
"""

from __future__ import annotations

import os
from collections.abc import Generator
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session, sessionmaker

from app.ai.gemini_service import GeminiAIService
from app.database.seed import seed_database
from app.models import Appointment, Clinic, ConversationSession
from app.schemas.booking import AppointmentCreate, PatientInput
from app.schemas.chatbot import (
    ChatbotRequest,
    ChatIntent,
    ConfirmationIntent,
    ParsedPatientIntent,
)
from app.services.booking_service import book_appointment
from app.services.chatbot_service import ChatbotService

IST = ZoneInfo("Asia/Kolkata")
TEST_DATABASE_URL = os.getenv(
    "TEST_DATABASE_URL",
    "postgresql+psycopg2://postgres:testpass@localhost:5433/dental_receptionist_test",
)


def _next_weekday(target_weekday: int, hour: int, minute: int = 0) -> datetime:
    base = datetime.now(IST).replace(
        hour=hour, minute=minute, second=0, microsecond=0
    ) + timedelta(days=1)
    while base.weekday() != target_weekday:
        base += timedelta(days=1)
    return base


class FakeGeminiAI:
    """Simple queue-based mock returning scripted ParsedPatientIntent objects."""

    def __init__(self, responses: list[ParsedPatientIntent]) -> None:
        self._responses = list(responses)

    def extract_intent(self, message: str, **kwargs) -> ParsedPatientIntent:
        assert self._responses, f"Unexpected extra call for message: {message!r}"
        return self._responses.pop(0)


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
def db_and_clinics(pg_engine) -> Generator[tuple[Session, sessionmaker, dict], None, None]:
    with pg_engine.begin() as conn:
        conn.execute(
            text(
                "TRUNCATE TABLE conversation_sessions, appointments, api_keys, "
                "patients, services, dentists, clinics RESTART IDENTITY CASCADE"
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
    refs = {
        "smile": smile,
        "smile_checkup": next(s for s in smile.services if s.slug == "checkup"),
        "city": city,
        "city_checkup": next(s for s in city.services if s.slug == "checkup"),
    }
    yield sess, TestingSessionLocal, refs
    sess.close()


def test_booking_multi_turn_english_and_hinglish_with_confirmation(db_and_clinics) -> None:
    sess, _, refs = db_and_clinics
    monday = _next_weekday(0, 11, 0)
    ai = FakeGeminiAI(
        [
            # Turn 1: English incomplete request
            ParsedPatientIntent(intent=ChatIntent.BOOK_APPOINTMENT),
            # Turn 2: Hinglish service + date + time
            ParsedPatientIntent(
                intent=ChatIntent.BOOK_APPOINTMENT,
                service_name="checkup",
                appointment_date=monday.date().isoformat(),
                appointment_time="11:00",
            ),
            # Turn 3: Patient supplies name -> bot asks for confirmation
            ParsedPatientIntent(
                intent=ChatIntent.BOOK_APPOINTMENT,
                patient_name="Aarav",
            ),
            # Turn 4: Vague reply does NOT book
            ParsedPatientIntent(
                intent=ChatIntent.UNKNOWN,
                confirmation=ConfirmationIntent.NONE,
            ),
            # Turn 5: Explicit Hinglish confirmation books appointment
            ParsedPatientIntent(
                intent=ChatIntent.UNKNOWN,
                confirmation=ConfirmationIntent.CONFIRM,
            ),
        ]
    )
    bot = ChatbotService(ai)  # type: ignore[arg-type]

    def send(msg: str):
        return bot.handle_message(
            sess,
            ChatbotRequest(
                clinic_id=refs["smile"].id,
                platform="telegram",
                external_user_id="user_1",
                message=msg,
            ),
        )

    r1 = send("I want an appointment.")
    assert r1.status == "collecting_info"
    assert "Which service" in r1.reply

    r2 = send("Mujhe kal 11 baje checkup karwana hai.")
    assert r2.status == "collecting_info"
    assert "name" in r2.reply.lower()

    r3 = send("My name is Aarav")
    assert r3.status == "awaiting_confirmation"
    assert "300.00" in r3.reply
    assert sess.scalars(select(Appointment)).all() == []

    r4 = send("okay")
    assert r4.status == "awaiting_confirmation"
    assert sess.scalars(select(Appointment)).all() == []

    r5 = send("Haan, confirm kar do")
    assert r5.status == "completed"
    assert r5.action == "booked"
    assert r5.appointment_id is not None
    assert len(sess.scalars(select(Appointment)).all()) == 1


def test_conversation_persists_across_new_service_instance(db_and_clinics) -> None:
    _, SessionMaker, refs = db_and_clinics
    monday = _next_weekday(0, 12, 0)

    # Simulate first app process
    with SessionMaker() as s1:
        bot1 = ChatbotService(
            FakeGeminiAI(
                [
                    ParsedPatientIntent(
                        intent=ChatIntent.BOOK_APPOINTMENT,
                        service_name="cleaning",
                        appointment_date=monday.date().isoformat(),
                    )
                ]
            )  # type: ignore[arg-type]
        )
        res1 = bot1.handle_message(
            s1,
            ChatbotRequest(
                clinic_id=refs["smile"].id,
                platform="whatsapp",
                external_user_id="wa_42",
                message="Book cleaning on Monday",
            ),
        )
        assert res1.status == "collecting_info"

    # Simulate restart with brand-new DB session and ChatbotService instance
    with SessionMaker() as s2:
        stored = s2.scalar(
            select(ConversationSession).where(
                ConversationSession.clinic_id == refs["smile"].id,
                ConversationSession.platform == "whatsapp",
                ConversationSession.external_user_id == "wa_42",
            )
        )
        assert stored is not None
        assert stored.conversation_state["service_name"] == "Cleaning"

        bot2 = ChatbotService(
            FakeGeminiAI(
                [
                    ParsedPatientIntent(
                        intent=ChatIntent.BOOK_APPOINTMENT,
                        appointment_time="12:00",
                        patient_name="Meera",
                    )
                ]
            )  # type: ignore[arg-type]
        )
        res2 = bot2.handle_message(
            s2,
            ChatbotRequest(
                clinic_id=refs["smile"].id,
                platform="whatsapp",
                external_user_id="wa_42",
                message="12 PM, I am Meera",
            ),
        )
        assert res2.status == "awaiting_confirmation"
        assert "Cleaning" in res2.reply


def test_unavailable_slot_rejected_before_confirmation(db_and_clinics) -> None:
    sess, _, refs = db_and_clinics
    sunday = _next_weekday(6, 11, 0)
    bot = ChatbotService(
        FakeGeminiAI(
            [
                ParsedPatientIntent(
                    intent=ChatIntent.BOOK_APPOINTMENT,
                    service_name="checkup",
                    appointment_date=sunday.date().isoformat(),
                    appointment_time="11:00",
                    patient_name="Rohan",
                )
            ]
        )  # type: ignore[arg-type]
    )
    res = bot.handle_message(
        sess,
        ChatbotRequest(
            clinic_id=refs["smile"].id,
            platform="telegram",
            external_user_id="u_sun",
            message="Book checkup Sunday 11 AM, Rohan",
        ),
    )
    assert res.status == "collecting_info"
    assert "closed" in res.reply.lower()


def test_reschedule_and_cancel_confirmation_and_ownership(db_and_clinics) -> None:
    sess, _, refs = db_and_clinics
    monday = _next_weekday(0, 11, 0)
    tuesday = _next_weekday(1, 15, 0)

    appt = book_appointment(
        sess,
        AppointmentCreate(
            clinic_id=refs["smile"].id,
            service_id=refs["smile_checkup"].id,
            patient=PatientInput(
                name="Owner", platform="telegram", external_user_id="owner_1"
            ),
            start_time=monday,
        ),
    )

    # Another patient knowing appt.id CANNOT reschedule or cancel it
    intruder_bot = ChatbotService(
        FakeGeminiAI(
            [
                ParsedPatientIntent(
                    intent=ChatIntent.CANCEL_APPOINTMENT,
                    appointment_id=appt.id,
                )
            ]
        )  # type: ignore[arg-type]
    )
    blocked = intruder_bot.handle_message(
        sess,
        ChatbotRequest(
            clinic_id=refs["smile"].id,
            platform="telegram",
            external_user_id="intruder_2",
            message=f"Cancel appointment {appt.id}",
        ),
    )
    assert blocked.status == "error"

    # Cross-clinic isolation: owner on City Dental cannot see Smile Dental booking
    cross_bot = ChatbotService(
        FakeGeminiAI(
            [
                ParsedPatientIntent(
                    intent=ChatIntent.CANCEL_APPOINTMENT,
                    appointment_id=appt.id,
                )
            ]
        )  # type: ignore[arg-type]
    )
    cross = cross_bot.handle_message(
        sess,
        ChatbotRequest(
            clinic_id=refs["city"].id,
            platform="telegram",
            external_user_id="owner_1",
            message=f"Cancel appointment {appt.id}",
        ),
    )
    assert cross.status == "error"

    # Owner reschedules with explicit confirmation
    owner_bot = ChatbotService(
        FakeGeminiAI(
            [
                ParsedPatientIntent(
                    intent=ChatIntent.RESCHEDULE_APPOINTMENT,
                    appointment_date=tuesday.date().isoformat(),
                    appointment_time="15:00",
                ),
                ParsedPatientIntent(
                    intent=ChatIntent.UNKNOWN,
                    confirmation=ConfirmationIntent.CONFIRM,
                ),
                ParsedPatientIntent(intent=ChatIntent.CANCEL_APPOINTMENT),
                ParsedPatientIntent(
                    intent=ChatIntent.UNKNOWN,
                    confirmation=ConfirmationIntent.CONFIRM,
                ),
            ]
        )  # type: ignore[arg-type]
    )
    res_ask = owner_bot.handle_message(
        sess,
        ChatbotRequest(
            clinic_id=refs["smile"].id,
            platform="telegram",
            external_user_id="owner_1",
            message="Reschedule to Tuesday 3 PM",
        ),
    )
    assert res_ask.status == "awaiting_confirmation"
    res_done = owner_bot.handle_message(
        sess,
        ChatbotRequest(
            clinic_id=refs["smile"].id,
            platform="telegram",
            external_user_id="owner_1",
            message="Yes confirm",
        ),
    )
    assert res_done.action == "rescheduled"

    # Owner cancels with explicit confirmation
    cancel_ask = owner_bot.handle_message(
        sess,
        ChatbotRequest(
            clinic_id=refs["smile"].id,
            platform="telegram",
            external_user_id="owner_1",
            message="Cancel my appointment",
        ),
    )
    assert cancel_ask.status == "awaiting_confirmation"
    cancel_done = owner_bot.handle_message(
        sess,
        ChatbotRequest(
            clinic_id=refs["smile"].id,
            platform="telegram",
            external_user_id="owner_1",
            message="Yes confirm",
        ),
    )
    assert cancel_done.action == "cancelled"


def test_db_driven_services_prices_hours_and_unknown_intent(db_and_clinics) -> None:
    sess, _, refs = db_and_clinics
    bot = ChatbotService(
        FakeGeminiAI(
            [
                ParsedPatientIntent(intent=ChatIntent.ASK_PRICE, service_name="checkup"),
                ParsedPatientIntent(intent=ChatIntent.ASK_SERVICES),
                ParsedPatientIntent(intent=ChatIntent.ASK_HOURS),
                ParsedPatientIntent(intent=ChatIntent.UNKNOWN),
            ]
        )  # type: ignore[arg-type]
    )

    p_smile = bot.handle_message(
        sess,
        ChatbotRequest(
            clinic_id=refs["smile"].id,
            platform="telegram",
            external_user_id="info_1",
            message="Checkup price?",
        ),
    )
    assert "300.00" in p_smile.reply

    s_city = bot.handle_message(
        sess,
        ChatbotRequest(
            clinic_id=refs["city"].id,
            platform="telegram",
            external_user_id="info_1",
            message="What services?",
        ),
    )
    assert "500.00" in s_city.reply and "1500.00" in s_city.reply

    h_city = bot.handle_message(
        sess,
        ChatbotRequest(
            clinic_id=refs["city"].id,
            platform="telegram",
            external_user_id="info_1",
            message="Opening hours?",
        ),
    )
    assert "09:00" in h_city.reply and "Wednesday" in h_city.reply

    unk = bot.handle_message(
        sess,
        ChatbotRequest(
            clinic_id=refs["city"].id,
            platform="telegram",
            external_user_id="info_1",
            message="blah blah",
        ),
    )
    assert unk.status == "idle"


def test_gemini_api_failure_and_invalid_json_handled_gracefully() -> None:
    failing_client = MagicMock()
    failing_client.models.generate_content.side_effect = RuntimeError("API quota error")
    ai_fail = GeminiAIService(api_key="dummy", model="gemini-2.5-flash", client=failing_client)
    parsed_fail = ai_fail.extract_intent(
        "hi",
        clinic_name="Smile Dental",
        current_date_iso="2026-12-25",
        available_services=["Checkup"],
        conversation_state={},
    )
    assert parsed_fail.intent == ChatIntent.UNKNOWN

    bad_json_client = MagicMock()
    bad_json_client.models.generate_content.return_value = SimpleNamespace(
        text="{not valid json"
    )
    ai_bad = GeminiAIService(api_key="dummy", model="gemini-2.5-flash", client=bad_json_client)
    parsed_bad = ai_bad.extract_intent(
        "hi",
        clinic_name="Smile Dental",
        current_date_iso="2026-12-25",
        available_services=["Checkup"],
        conversation_state={},
    )
    assert parsed_bad.intent == ChatIntent.UNKNOWN


def test_bare_name_reply_continues_active_booking_without_reset(db_and_clinics) -> None:
    """Regression test: bare name after service/date/time must show confirmation summary."""
    sess, _, refs = db_and_clinics
    monday = _next_weekday(0, 10, 0)
    ai = FakeGeminiAI(
        [
            # Turn 1: Hinglish date + time without service
            ParsedPatientIntent(
                intent=ChatIntent.BOOK_APPOINTMENT,
                appointment_date=monday.date().isoformat(),
                appointment_time="10:00",
            ),
            # Turn 2: Service only -> bot asks for full name
            ParsedPatientIntent(
                intent=ChatIntent.BOOK_APPOINTMENT,
                service_name="checkup",
            ),
            # Turn 3: Bare name where Gemini returns intent=unknown, patient_name=None
            ParsedPatientIntent(intent=ChatIntent.UNKNOWN),
            # Turn 4: Explicit confirmation books appointment
            ParsedPatientIntent(
                intent=ChatIntent.UNKNOWN,
                confirmation=ConfirmationIntent.CONFIRM,
            ),
        ]
    )
    bot = ChatbotService(ai)  # type: ignore[arg-type]

    def send(msg: str):
        return bot.handle_message(
            sess,
            ChatbotRequest(
                clinic_id=refs["smile"].id,
                platform="telegram",
                external_user_id="reg_user_1",
                message=msg,
            ),
        )

    r1 = send("mujhe kal subha 10 baje ki appointment chahiye")
    assert r1.status == "collecting_info"
    assert "which service" in r1.reply.lower()

    r2 = send("checkup")
    assert r2.status == "collecting_info"
    assert "full name" in r2.reply.lower()

    r3 = send("Piyush Tanwani")
    assert r3.status == "awaiting_confirmation"
    assert "Piyush Tanwani" in r3.reply
    assert "Checkup" in r3.reply
    assert "10:00" in r3.reply
    assert "300.00" in r3.reply
    assert "Welcome to" not in r3.reply
    # Must NOT create appointment before explicit confirmation
    assert sess.scalars(select(Appointment)).all() == []

    r4 = send("Yes, confirm")
    assert r4.status == "completed"
    assert r4.action == "booked"
    assert len(sess.scalars(select(Appointment)).all()) == 1

