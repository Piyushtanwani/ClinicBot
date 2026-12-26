"""PostgreSQL-backed tests for Phase 6 API key authentication and tenant isolation."""

from __future__ import annotations

import os
from collections.abc import Generator
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import get_settings
from app.core.security import hash_api_key
from app.database.connection import get_db
from app.main import app
from app.models import APIKey, Clinic

ADMIN_KEY = "test-platform-admin-secret"
ADMIN_HEADERS = {"X-Platform-Admin-Key": ADMIN_KEY}
IST = ZoneInfo("Asia/Kolkata")
TEST_DATABASE_URL = os.getenv(
    "TEST_DATABASE_URL",
    "postgresql+psycopg2://postgres:testpass@localhost:5433/dental_receptionist_test",
)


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
def db_and_client(
    pg_engine, monkeypatch: pytest.MonkeyPatch
) -> Generator[tuple[Session, TestClient], None, None]:
    monkeypatch.setenv("PLATFORM_ADMIN_API_KEY", ADMIN_KEY)
    get_settings.cache_clear()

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

    def override_get_db() -> Generator[Session, None, None]:
        db = TestingSessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    session = TestingSessionLocal()
    with TestClient(app) as client:
        yield session, client
    session.close()
    app.dependency_overrides.clear()
    get_settings.cache_clear()


def _provision_clinic(client: TestClient, name: str, slug: str) -> tuple[dict, str]:
    resp = client.post(
        "/api/v1/clinics",
        headers=ADMIN_HEADERS,
        json={
            "name": name,
            "slug": slug,
            "timezone": "Asia/Kolkata",
            "opening_time": "09:00:00",
            "closing_time": "18:00:00",
            "closed_days": [6],
        },
    )
    assert resp.status_code == 201, resp.text
    data = resp.json()
    return data, data["api_key"]


def test_public_health_endpoint_needs_no_key(db_and_client) -> None:
    _, client = db_and_client
    assert client.get("/health").status_code == 200


def test_clinic_creation_auth_and_one_time_key_storage(db_and_client) -> None:
    sess, client = db_and_client

    # Missing / invalid platform admin key rejected
    body = {
        "name": "Alpha Dental",
        "slug": "alpha-dental",
        "opening_time": "09:00:00",
        "closing_time": "18:00:00",
        "closed_days": [],
    }
    assert client.post("/api/v1/clinics", json=body).status_code == 401
    assert (
        client.post(
            "/api/v1/clinics",
            headers={"X-Platform-Admin-Key": "wrong-key"},
            json=body,
        ).status_code
        == 401
    )

    # Valid platform admin key creates two clinics with unique API keys
    c1, key1 = _provision_clinic(client, "Alpha Dental", "alpha-dental")
    c2, key2 = _provision_clinic(client, "Beta Dental", "beta-dental")
    assert key1 != key2
    assert key1.startswith("cb_")

    # Clinic API key cannot create clinics
    assert (
        client.post(
            "/api/v1/clinics",
            headers={"X-API-Key": key1},
            json={**body, "slug": "gamma-dental"},
        ).status_code
        == 401
    )

    # Raw API key is NOT stored in PostgreSQL; only SHA-256 hash is stored
    stored = sess.scalar(select(APIKey).where(APIKey.clinic_id == c1["id"]))
    assert stored is not None
    assert stored.key_hash == hash_api_key(key1)
    assert key1 not in stored.key_hash
    assert stored.key_prefix == key1[:12]

    # Raw API key is NOT returned by normal list/detail endpoints
    listing = client.get("/api/v1/clinics", headers=ADMIN_HEADERS).json()
    for item in listing:
        assert "api_key" not in item
        assert "key_hash" not in item

    detail = client.get(
        f"/api/v1/clinics/{c1['id']}", headers={"X-API-Key": key1}
    ).json()
    assert "api_key" not in detail
    assert "key_hash" not in detail


def test_missing_invalid_inactive_key_and_inactive_clinic(db_and_client) -> None:
    sess, client = db_and_client
    clinic, raw_key = _provision_clinic(client, "Smile Auth", "smile-auth")

    assert client.get(f"/api/v1/clinics/{clinic['id']}").status_code == 401
    assert (
        client.get(
            f"/api/v1/clinics/{clinic['id']}",
            headers={"X-API-Key": "cb_invalid"},
        ).status_code
        == 401
    )

    # Valid key works and populates last_used_at
    ok = client.get(
        f"/api/v1/clinics/{clinic['id']}", headers={"X-API-Key": raw_key}
    )
    assert ok.status_code == 200
    sess.expire_all()
    key_row = sess.scalar(select(APIKey).where(APIKey.clinic_id == clinic["id"]))
    assert key_row is not None and key_row.last_used_at is not None

    # Inactive clinic returns 403 Forbidden
    db_clinic = sess.get(Clinic, clinic["id"])
    assert db_clinic is not None
    db_clinic.is_active = False
    sess.commit()
    assert (
        client.get(
            f"/api/v1/clinics/{clinic['id']}", headers={"X-API-Key": raw_key}
        ).status_code
        == 403
    )

    # Inactive key returns 401 Unauthorized
    db_clinic.is_active = True
    key_row.is_active = False
    sess.commit()
    assert (
        client.get(
            f"/api/v1/clinics/{clinic['id']}", headers={"X-API-Key": raw_key}
        ).status_code
        == 401
    )


def test_strict_cross_clinic_isolation_across_all_resources(db_and_client) -> None:
    _, client = db_and_client
    c_a, key_a = _provision_clinic(client, "Clinic A", "clinic-a")
    c_b, key_b = _provision_clinic(client, "Clinic B", "clinic-b")
    h_a = {"X-API-Key": key_a}
    h_b = {"X-API-Key": key_b}

    # Provision dentist, service, and appointment in Clinic B
    client.post(
        f"/api/v1/clinics/{c_b['id']}/dentists",
        headers=h_b,
        json={"name": "Dr. B"},
    )
    svc_b = client.post(
        f"/api/v1/clinics/{c_b['id']}/services",
        headers=h_b,
        json={
            "name": "Checkup",
            "slug": "checkup",
            "duration_minutes": 30,
            "price": "500.00",
        },
    ).json()

    start = _next_weekday(0, 11)
    appt_b = client.post(
        "/api/v1/appointments",
        headers=h_b,
        json={
            "clinic_id": c_b["id"],
            "service_id": svc_b["id"],
            "patient": {"name": "Patient B"},
            "start_time": start.isoformat(),
        },
    ).json()

    # Clinic A cannot access Clinic B's clinic, dentists, services, or bookings
    assert client.get(f"/api/v1/clinics/{c_b['id']}", headers=h_a).status_code == 404
    assert (
        client.get(f"/api/v1/clinics/{c_b['id']}/dentists", headers=h_a).status_code
        == 404
    )
    assert (
        client.get(f"/api/v1/clinics/{c_b['id']}/services", headers=h_a).status_code
        == 404
    )
    assert (
        client.get(f"/api/v1/clinics/{c_b['id']}/bookings", headers=h_a).status_code
        == 404
    )

    # Clinic A cannot book using Clinic B's clinic_id
    assert (
        client.post(
            "/api/v1/appointments",
            headers=h_a,
            json={
                "clinic_id": c_b["id"],
                "service_id": svc_b["id"],
                "patient": {"name": "Intruder"},
                "start_time": _next_weekday(1, 11).isoformat(),
            },
        ).status_code
        == 404
    )

    # Clinic A cannot read, reschedule, or cancel Clinic B's appointment
    assert (
        client.get(f"/api/v1/appointments/{appt_b['id']}", headers=h_a).status_code
        == 404
    )
    assert (
        client.patch(
            f"/api/v1/appointments/{appt_b['id']}/reschedule",
            headers=h_a,
            json={"start_time": _next_weekday(2, 11).isoformat()},
        ).status_code
        == 404
    )
    assert (
        client.post(
            f"/api/v1/appointments/{appt_b['id']}/cancel", headers=h_a
        ).status_code
        == 404
    )
