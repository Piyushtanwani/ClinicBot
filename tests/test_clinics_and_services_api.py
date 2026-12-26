"""PostgreSQL-backed API tests for Phase 3 clinic, dentist, and service endpoints."""

from __future__ import annotations

import os
from collections.abc import Generator

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import get_settings
from app.database.connection import get_db
from app.main import app

ADMIN_KEY = "test-platform-admin-key"
ADMIN_HEADERS = {"X-Platform-Admin-Key": ADMIN_KEY}
TEST_DATABASE_URL = os.getenv(
    "TEST_DATABASE_URL",
    "postgresql+psycopg2://postgres:testpass@localhost:5433/dental_receptionist_test",
)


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
def client(pg_engine, monkeypatch: pytest.MonkeyPatch) -> Generator[TestClient, None, None]:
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
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()
    get_settings.cache_clear()


def _create_clinic(
    client: TestClient,
    *,
    name: str = "Bright Dental",
    slug: str = "bright-dental",
    opening_time: str = "09:00:00",
    closing_time: str = "18:00:00",
    closed_days: list[int] | None = None,
) -> tuple[dict, dict[str, str]]:
    resp = client.post(
        "/api/v1/clinics",
        headers=ADMIN_HEADERS,
        json={
            "name": name,
            "slug": slug,
            "timezone": "Asia/Kolkata",
            "opening_time": opening_time,
            "closing_time": closing_time,
            "closed_days": closed_days if closed_days is not None else [6],
        },
    )
    assert resp.status_code == 201, resp.text
    data = resp.json()
    return data, {"X-API-Key": data["api_key"]}


def test_create_list_and_get_clinic(client: TestClient) -> None:
    created, headers = _create_clinic(client)
    assert created["slug"] == "bright-dental"
    assert created["opening_time"] == "09:00:00"
    assert created["closing_time"] == "18:00:00"
    assert created["closed_days"] == [6]

    list_resp = client.get("/api/v1/clinics", headers=ADMIN_HEADERS)
    assert list_resp.status_code == 200
    assert len(list_resp.json()) == 1

    get_resp = client.get(f"/api/v1/clinics/{created['id']}", headers=headers)
    assert get_resp.status_code == 200
    assert get_resp.json()["id"] == created["id"]


def test_prevent_duplicate_clinic_slug(client: TestClient) -> None:
    _create_clinic(client, slug="dup-dental")
    dup = client.post(
        "/api/v1/clinics",
        headers=ADMIN_HEADERS,
        json={
            "name": "Duplicate Dental",
            "slug": "dup-dental",
            "opening_time": "10:00:00",
            "closing_time": "17:00:00",
            "closed_days": [],
        },
    )
    assert dup.status_code == 409


def test_update_opening_hours_and_closed_days(client: TestClient) -> None:
    clinic, headers = _create_clinic(client)
    hours_resp = client.patch(
        f"/api/v1/clinics/{clinic['id']}/hours",
        headers=headers,
        json={"opening_time": "10:30:00", "closing_time": "19:30:00"},
    )
    assert hours_resp.status_code == 200
    assert hours_resp.json()["opening_time"] == "10:30:00"
    assert hours_resp.json()["closing_time"] == "19:30:00"

    closed_resp = client.patch(
        f"/api/v1/clinics/{clinic['id']}/hours",
        headers=headers,
        json={"closed_days": [2, 6, 2]},
    )
    assert closed_resp.status_code == 200
    assert closed_resp.json()["closed_days"] == [2, 6]

    invalid_resp = client.patch(
        f"/api/v1/clinics/{clinic['id']}/hours",
        headers=headers,
        json={"opening_time": "20:00:00"},
    )
    assert invalid_resp.status_code == 422


def test_create_and_list_dentists(client: TestClient) -> None:
    clinic, headers = _create_clinic(client)
    d1 = client.post(
        f"/api/v1/clinics/{clinic['id']}/dentists",
        headers=headers,
        json={"name": "Dr. Rao"},
    )
    assert d1.status_code == 201
    assert d1.json()["clinic_id"] == clinic["id"]

    listing = client.get(f"/api/v1/clinics/{clinic['id']}/dentists", headers=headers)
    assert listing.status_code == 200
    assert [d["name"] for d in listing.json()] == ["Dr. Rao"]


def test_service_crud_and_deactivation(client: TestClient) -> None:
    clinic, headers = _create_clinic(client)
    svc_resp = client.post(
        f"/api/v1/clinics/{clinic['id']}/services",
        headers=headers,
        json={
            "name": "Checkup",
            "slug": "checkup",
            "duration_minutes": 30,
            "price": "350.00",
            "currency": "inr",
        },
    )
    assert svc_resp.status_code == 201
    svc = svc_resp.json()
    assert svc["currency"] == "INR"
    assert svc["price"] == "350.00"

    # Update price and duration
    upd = client.patch(
        f"/api/v1/clinics/{clinic['id']}/services/{svc['id']}",
        headers=headers,
        json={"duration_minutes": 45, "price": "500.00"},
    )
    assert upd.status_code == 200
    assert upd.json()["duration_minutes"] == 45
    assert upd.json()["price"] == "500.00"

    # Deactivate (soft delete)
    deact = client.delete(
        f"/api/v1/clinics/{clinic['id']}/services/{svc['id']}", headers=headers
    )
    assert deact.status_code == 200
    assert deact.json()["is_active"] is False

    active_only = client.get(
        f"/api/v1/clinics/{clinic['id']}/services", headers=headers
    )
    assert active_only.status_code == 200
    assert active_only.json() == []

    with_inactive = client.get(
        f"/api/v1/clinics/{clinic['id']}/services?include_inactive=true",
        headers=headers,
    )
    assert with_inactive.status_code == 200
    assert len(with_inactive.json()) == 1


def test_invalid_service_price_and_duration_rejected(client: TestClient) -> None:
    clinic, headers = _create_clinic(client)
    bad_price = client.post(
        f"/api/v1/clinics/{clinic['id']}/services",
        headers=headers,
        json={
            "name": "Checkup",
            "slug": "checkup",
            "duration_minutes": 30,
            "price": "-10.00",
        },
    )
    assert bad_price.status_code == 422

    bad_duration = client.post(
        f"/api/v1/clinics/{clinic['id']}/services",
        headers=headers,
        json={
            "name": "Cleaning",
            "slug": "cleaning",
            "duration_minutes": 0,
            "price": "500.00",
        },
    )
    assert bad_duration.status_code == 422


def test_nonexistent_clinic_and_cross_clinic_service_isolation(client: TestClient) -> None:
    c1, h1 = _create_clinic(client, name="Clinic One", slug="clinic-one")
    c2, h2 = _create_clinic(client, name="Clinic Two", slug="clinic-two")

    assert client.get("/api/v1/clinics/999", headers=h1).status_code == 404
    assert client.get("/api/v1/clinics/999/dentists", headers=h1).status_code == 404
    assert client.get("/api/v1/clinics/999/services", headers=h1).status_code == 404
    assert (
        client.patch(
            "/api/v1/clinics/999/hours", headers=h1, json={"closed_days": [0]}
        ).status_code
        == 404
    )

    svc1 = client.post(
        f"/api/v1/clinics/{c1['id']}/services",
        headers=h1,
        json={
            "name": "Checkup",
            "slug": "checkup",
            "duration_minutes": 30,
            "price": "300.00",
        },
    ).json()

    # Same service slug is allowed in a different clinic
    svc2 = client.post(
        f"/api/v1/clinics/{c2['id']}/services",
        headers=h2,
        json={
            "name": "Checkup",
            "slug": "checkup",
            "duration_minutes": 30,
            "price": "500.00",
        },
    )
    assert svc2.status_code == 201

    # Clinic 2 cannot update or deactivate Clinic 1's service
    assert (
        client.patch(
            f"/api/v1/clinics/{c2['id']}/services/{svc1['id']}",
            headers=h2,
            json={"price": "1.00"},
        ).status_code
        == 404
    )
    assert (
        client.delete(
            f"/api/v1/clinics/{c2['id']}/services/{svc1['id']}",
            headers=h2,
        ).status_code
        == 404
    )
