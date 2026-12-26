"""PostgreSQL-backed tests for Phase 4 appointment booking engine."""

from __future__ import annotations

import os
from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session, sessionmaker

from app.core.security import create_clinic_api_key
from app.database.connection import get_db
from app.database.seed import seed_database
from app.main import app
from app.models import Clinic, Dentist, Service

IST = ZoneInfo("Asia/Kolkata")
TEST_DATABASE_URL = os.getenv(
    "TEST_DATABASE_URL",
    "postgresql+psycopg2://postgres:testpass@localhost:5433/dental_receptionist_test",
)


def _next_weekday(target_weekday: int, hour: int, minute: int = 0) -> datetime:
    """Return a future IST datetime matching target_weekday (0=Mon ... 6=Sun)."""
    base = datetime.now(IST).replace(
        hour=hour, minute=minute, second=0, microsecond=0
    ) + timedelta(days=1)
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
def db_and_client(pg_engine) -> Generator[tuple[Session, TestClient, dict], None, None]:
    with pg_engine.begin() as conn:
        conn.execute(
            text(
                "TRUNCATE TABLE appointments, api_keys, patients, services, dentists, clinics "
                "RESTART IDENTITY CASCADE"
            )
        )

    TestingSessionLocal = sessionmaker(
        bind=pg_engine, autocommit=False, autoflush=False, expire_on_commit=False
    )
    seed_sess = TestingSessionLocal()
    seed_database(seed_sess)
    smile = seed_sess.scalar(select(Clinic).where(Clinic.slug == "smile-dental"))
    city = seed_sess.scalar(select(Clinic).where(Clinic.slug == "city-dental"))
    assert smile is not None and city is not None

    _, smile_key = create_clinic_api_key(seed_sess, smile.id)
    _, city_key = create_clinic_api_key(seed_sess, city.id)
    seed_sess.commit()

    refs = {
        "smile": smile,
        "smile_headers": {"X-API-Key": smile_key},
        "smile_checkup": next(s for s in smile.services if s.slug == "checkup"),
        "smile_cleaning": next(s for s in smile.services if s.slug == "cleaning"),
        "smile_dentist": smile.dentists[0],
        "city": city,
        "city_headers": {"X-API-Key": city_key},
        "city_checkup": next(s for s in city.services if s.slug == "checkup"),
        "city_cleaning": next(s for s in city.services if s.slug == "cleaning"),
        "city_dentists": list(city.dentists),
    }

    def override_get_db() -> Generator[Session, None, None]:
        db = TestingSessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as client:
        yield seed_sess, client, refs
    app.dependency_overrides.clear()
    seed_sess.close()


def _book(
    client: TestClient,
    *,
    headers: dict[str, str],
    clinic_id: int,
    service_id: int,
    start_time: datetime,
    patient_name: str = "Aarav",
    dentist_id: int | None = None,
):
    body: dict = {
        "clinic_id": clinic_id,
        "service_id": service_id,
        "patient": {"name": patient_name, "phone": "+919999999999"},
        "start_time": start_time.isoformat(),
    }
    if dentist_id is not None:
        body["dentist_id"] = dentist_id
    return client.post("/api/v1/appointments", headers=headers, json=body)


def test_smile_dental_booking_duration_and_price(db_and_client) -> None:
    _, client, refs = db_and_client
    start = _next_weekday(0, 11, 0)  # Monday 11:00 IST
    resp = _book(
        client,
        headers=refs["smile_headers"],
        clinic_id=refs["smile"].id,
        service_id=refs["smile_checkup"].id,
        start_time=start,
    )
    assert resp.status_code == 201, resp.text
    data = resp.json()
    assert data["clinic_name"] == "Smile Dental"
    assert data["service_name"] == "Checkup"
    assert data["dentist_name"] == refs["smile_dentist"].name
    assert data["duration_minutes"] == 30
    assert data["price"] == "300.00"
    assert data["status"] == "confirmed"
    assert datetime.fromisoformat(data["end_time"]) == start + timedelta(minutes=30)


def test_city_dental_booking_duration_and_price(db_and_client) -> None:
    _, client, refs = db_and_client
    start = _next_weekday(1, 10, 0)  # Tuesday 10:00 IST
    resp = _book(
        client,
        headers=refs["city_headers"],
        clinic_id=refs["city"].id,
        service_id=refs["city_cleaning"].id,
        start_time=start,
        patient_name="Diya",
    )
    assert resp.status_code == 201, resp.text
    data = resp.json()
    assert data["clinic_name"] == "City Dental"
    assert data["service_name"] == "Cleaning"
    assert data["duration_minutes"] == 45
    assert data["price"] == "1500.00"
    assert datetime.fromisoformat(data["end_time"]) == start + timedelta(minutes=45)


def test_closed_day_rejected(db_and_client) -> None:
    _, client, refs = db_and_client
    sunday = _next_weekday(6, 11, 0)
    assert (
        _book(
            client,
            headers=refs["smile_headers"],
            clinic_id=refs["smile"].id,
            service_id=refs["smile_checkup"].id,
            start_time=sunday,
        ).status_code
        == 422
    )

    wednesday = _next_weekday(2, 10, 0)
    assert (
        _book(
            client,
            headers=refs["city_headers"],
            clinic_id=refs["city"].id,
            service_id=refs["city_checkup"].id,
            start_time=wednesday,
        ).status_code
        == 422
    )


def test_outside_opening_hours_and_after_closing_rejected(db_and_client) -> None:
    _, client, refs = db_and_client
    before_open = _next_weekday(0, 9, 30)  # Smile opens at 10:00
    assert (
        _book(
            client,
            headers=refs["smile_headers"],
            clinic_id=refs["smile"].id,
            service_id=refs["smile_checkup"].id,
            start_time=before_open,
        ).status_code
        == 422
    )

    ends_after_close = _next_weekday(0, 18, 45)  # 30m checkup ends at 19:15 > 19:00
    assert (
        _book(
            client,
            headers=refs["smile_headers"],
            clinic_id=refs["smile"].id,
            service_id=refs["smile_checkup"].id,
            start_time=ends_after_close,
        ).status_code
        == 422
    )


def test_past_appointment_rejected(db_and_client) -> None:
    _, client, refs = db_and_client
    past = datetime.now(IST) - timedelta(days=2)
    assert (
        _book(
            client,
            headers=refs["smile_headers"],
            clinic_id=refs["smile"].id,
            service_id=refs["smile_checkup"].id,
            start_time=past,
        ).status_code
        == 422
    )


def test_inactive_service_and_inactive_dentist_rejected(db_and_client) -> None:
    sess, client, refs = db_and_client
    svc = sess.get(Service, refs["smile_checkup"].id)
    assert svc is not None
    svc.is_active = False
    sess.commit()

    start = _next_weekday(0, 12, 0)
    assert (
        _book(
            client,
            headers=refs["smile_headers"],
            clinic_id=refs["smile"].id,
            service_id=svc.id,
            start_time=start,
        ).status_code
        == 422
    )

    dentist = sess.get(Dentist, refs["smile_dentist"].id)
    assert dentist is not None
    dentist.is_active = False
    sess.commit()
    assert (
        _book(
            client,
            headers=refs["smile_headers"],
            clinic_id=refs["smile"].id,
            service_id=refs["smile_cleaning"].id,
            start_time=start,
            dentist_id=dentist.id,
        ).status_code
        == 422
    )


def test_auto_dentist_selection_at_city_dental(db_and_client) -> None:
    _, client, refs = db_and_client
    start = _next_weekday(3, 10, 0)  # Thursday 10:00 IST
    r1 = _book(
        client,
        headers=refs["city_headers"],
        clinic_id=refs["city"].id,
        service_id=refs["city_checkup"].id,
        start_time=start,
        patient_name="P1",
    )
    r2 = _book(
        client,
        headers=refs["city_headers"],
        clinic_id=refs["city"].id,
        service_id=refs["city_checkup"].id,
        start_time=start,
        patient_name="P2",
    )
    r3 = _book(
        client,
        headers=refs["city_headers"],
        clinic_id=refs["city"].id,
        service_id=refs["city_checkup"].id,
        start_time=start,
        patient_name="P3",
    )
    assert r1.status_code == 201
    assert r2.status_code == 201
    assert r1.json()["dentist_id"] != r2.json()["dentist_id"]
    assert r3.status_code == 409


def test_overlap_rejected_and_back_to_back_accepted(db_and_client) -> None:
    _, client, refs = db_and_client
    start = _next_weekday(0, 14, 0)
    r1 = _book(
        client,
        headers=refs["smile_headers"],
        clinic_id=refs["smile"].id,
        service_id=refs["smile_checkup"].id,
        start_time=start,
    )
    assert r1.status_code == 201

    overlap = _book(
        client,
        headers=refs["smile_headers"],
        clinic_id=refs["smile"].id,
        service_id=refs["smile_checkup"].id,
        start_time=start + timedelta(minutes=15),
    )
    assert overlap.status_code == 409

    back_to_back = _book(
        client,
        headers=refs["smile_headers"],
        clinic_id=refs["smile"].id,
        service_id=refs["smile_checkup"].id,
        start_time=start + timedelta(minutes=30),
    )
    assert back_to_back.status_code == 201


def test_cross_clinic_service_and_dentist_rejected(db_and_client) -> None:
    _, client, refs = db_and_client
    start = _next_weekday(0, 11, 0)
    bad_service = _book(
        client,
        headers=refs["smile_headers"],
        clinic_id=refs["smile"].id,
        service_id=refs["city_checkup"].id,
        start_time=start,
    )
    assert bad_service.status_code == 404

    bad_dentist = _book(
        client,
        headers=refs["smile_headers"],
        clinic_id=refs["smile"].id,
        service_id=refs["smile_checkup"].id,
        start_time=start,
        dentist_id=refs["city_dentists"][0].id,
    )
    assert bad_dentist.status_code == 404


def test_concurrent_booking_attempts_one_winner(pg_engine, db_and_client) -> None:
    _, _, refs = db_and_client
    start = _next_weekday(0, 16, 0)
    TestingSessionLocal = sessionmaker(
        bind=pg_engine, autocommit=False, autoflush=False, expire_on_commit=False
    )

    from app.schemas.booking import AppointmentCreate, PatientInput
    from app.services.booking_service import BookingConflictError, book_appointment

    def attempt(i: int) -> int:
        with TestingSessionLocal() as sess:
            payload = AppointmentCreate(
                clinic_id=refs["smile"].id,
                service_id=refs["smile_checkup"].id,
                patient=PatientInput(name=f"Patient {i}"),
                start_time=start,
            )
            try:
                book_appointment(sess, payload)
                return 201
            except BookingConflictError:
                return 409

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, [1, 2]))

    assert results.count(201) == 1
    assert results.count(409) == 1
