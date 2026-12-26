"""PostgreSQL-backed tests for Phase 5 listing, rescheduling, and cancellation."""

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
from app.models import Appointment, AppointmentStatus, Clinic
from app.schemas.booking import AppointmentCreate, AppointmentReschedule, PatientInput
from app.services.booking_service import (
    BookingConflictError,
    book_appointment,
    reschedule_appointment,
)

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
        "city": city,
        "city_headers": {"X-API-Key": city_key},
        "city_checkup": next(s for s in city.services if s.slug == "checkup"),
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


def _create_booking(
    client: TestClient,
    headers: dict[str, str],
    clinic_id: int,
    service_id: int,
    start_time: datetime,
    name: str = "Aarav",
) -> dict:
    resp = client.post(
        "/api/v1/appointments",
        headers=headers,
        json={
            "clinic_id": clinic_id,
            "service_id": service_id,
            "patient": {"name": name},
            "start_time": start_time.isoformat(),
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def test_get_appointment_and_list_with_filters(db_and_client) -> None:
    _, client, refs = db_and_client
    headers = refs["smile_headers"]
    monday = _next_weekday(0, 11, 0)
    tuesday = monday + timedelta(days=1)

    a1 = _create_booking(
        client, headers, refs["smile"].id, refs["smile_checkup"].id, monday, "A1"
    )
    a2 = _create_booking(
        client, headers, refs["smile"].id, refs["smile_checkup"].id, tuesday, "A2"
    )

    get_resp = client.get(f"/api/v1/appointments/{a1['id']}", headers=headers)
    assert get_resp.status_code == 200
    assert get_resp.json()["id"] == a1["id"]

    client.post(f"/api/v1/appointments/{a2['id']}/cancel", headers=headers)

    all_bookings = client.get(
        f"/api/v1/clinics/{refs['smile'].id}/bookings", headers=headers
    )
    assert all_bookings.status_code == 200
    assert len(all_bookings.json()) == 2

    confirmed_only = client.get(
        f"/api/v1/clinics/{refs['smile'].id}/bookings?status=confirmed",
        headers=headers,
    )
    assert [b["id"] for b in confirmed_only.json()] == [a1["id"]]

    cancelled_only = client.get(
        f"/api/v1/clinics/{refs['smile'].id}/bookings?status=cancelled",
        headers=headers,
    )
    assert [b["id"] for b in cancelled_only.json()] == [a2["id"]]

    by_date = client.get(
        f"/api/v1/clinics/{refs['smile'].id}/bookings?date={monday.date().isoformat()}",
        headers=headers,
    )
    assert [b["id"] for b in by_date.json()] == [a1["id"]]


def test_reschedule_success_and_preserves_original_on_conflict(db_and_client) -> None:
    _, client, refs = db_and_client
    headers = refs["smile_headers"]
    slot1 = _next_weekday(0, 10, 0)
    slot2 = _next_weekday(0, 12, 0)
    slot3 = _next_weekday(0, 15, 0)

    a1 = _create_booking(
        client, headers, refs["smile"].id, refs["smile_checkup"].id, slot1, "P1"
    )
    _create_booking(
        client, headers, refs["smile"].id, refs["smile_checkup"].id, slot2, "P2"
    )

    conflict = client.patch(
        f"/api/v1/appointments/{a1['id']}/reschedule",
        headers=headers,
        json={"start_time": slot2.isoformat()},
    )
    assert conflict.status_code == 409
    unchanged = client.get(f"/api/v1/appointments/{a1['id']}", headers=headers).json()
    assert datetime.fromisoformat(unchanged["start_time"]) == slot1

    moved = client.patch(
        f"/api/v1/appointments/{a1['id']}/reschedule",
        headers=headers,
        json={"start_time": slot3.isoformat()},
    )
    assert moved.status_code == 200
    assert datetime.fromisoformat(moved.json()["start_time"]) == slot3
    assert datetime.fromisoformat(moved.json()["end_time"]) == slot3 + timedelta(minutes=30)


def test_reschedule_and_cancel_reject_invalid_statuses(db_and_client) -> None:
    sess, client, refs = db_and_client
    headers = refs["smile_headers"]
    start = _next_weekday(0, 11, 0)
    new_time = _next_weekday(0, 14, 0)

    appt = _create_booking(
        client, headers, refs["smile"].id, refs["smile_checkup"].id, start
    )
    cancel_resp = client.post(
        f"/api/v1/appointments/{appt['id']}/cancel", headers=headers
    )
    assert cancel_resp.status_code == 200
    assert cancel_resp.json()["status"] == "cancelled"

    assert (
        client.post(
            f"/api/v1/appointments/{appt['id']}/cancel", headers=headers
        ).status_code
        == 422
    )
    assert (
        client.patch(
            f"/api/v1/appointments/{appt['id']}/reschedule",
            headers=headers,
            json={"start_time": new_time.isoformat()},
        ).status_code
        == 422
    )

    rebooked = _create_booking(
        client, headers, refs["smile"].id, refs["smile_checkup"].id, start, "New"
    )
    assert rebooked["id"] != appt["id"]

    db_appt = sess.get(Appointment, rebooked["id"])
    assert db_appt is not None
    db_appt.status = AppointmentStatus.COMPLETED.value
    sess.commit()

    assert (
        client.post(
            f"/api/v1/appointments/{rebooked['id']}/cancel", headers=headers
        ).status_code
        == 422
    )
    assert (
        client.patch(
            f"/api/v1/appointments/{rebooked['id']}/reschedule",
            headers=headers,
            json={"start_time": new_time.isoformat()},
        ).status_code
        == 422
    )


def test_cross_clinic_appointment_access_rejected(db_and_client) -> None:
    _, client, refs = db_and_client
    start = _next_weekday(0, 11, 0)
    smile_appt = _create_booking(
        client, refs["smile_headers"], refs["smile"].id, refs["smile_checkup"].id, start
    )
    city_headers = refs["city_headers"]

    assert (
        client.get(
            f"/api/v1/appointments/{smile_appt['id']}", headers=city_headers
        ).status_code
        == 404
    )
    assert (
        client.patch(
            f"/api/v1/appointments/{smile_appt['id']}/reschedule",
            headers=city_headers,
            json={"start_time": _next_weekday(1, 10, 0).isoformat()},
        ).status_code
        == 404
    )
    assert (
        client.post(
            f"/api/v1/appointments/{smile_appt['id']}/cancel", headers=city_headers
        ).status_code
        == 404
    )


def test_concurrent_booking_and_reschedule_conflict(pg_engine, db_and_client) -> None:
    _, client, refs = db_and_client
    original_slot = _next_weekday(0, 10, 0)
    contested_slot = _next_weekday(0, 15, 0)

    existing = _create_booking(
        client,
        refs["smile_headers"],
        refs["smile"].id,
        refs["smile_checkup"].id,
        original_slot,
        "Mover",
    )
    TestingSessionLocal = sessionmaker(
        bind=pg_engine, autocommit=False, autoflush=False, expire_on_commit=False
    )

    def do_book() -> bool:
        with TestingSessionLocal() as sess:
            try:
                book_appointment(
                    sess,
                    AppointmentCreate(
                        clinic_id=refs["smile"].id,
                        service_id=refs["smile_checkup"].id,
                        patient=PatientInput(name="Newcomer"),
                        start_time=contested_slot,
                    ),
                )
                return True
            except BookingConflictError:
                return False

    def do_reschedule() -> bool:
        with TestingSessionLocal() as sess:
            try:
                reschedule_appointment(
                    sess,
                    existing["id"],
                    AppointmentReschedule(start_time=contested_slot),
                )
                return True
            except BookingConflictError:
                return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_book = pool.submit(do_book)
        f_move = pool.submit(do_reschedule)
        results = [f_book.result(), f_move.result()]

    assert results.count(True) == 1
    assert results.count(False) == 1
