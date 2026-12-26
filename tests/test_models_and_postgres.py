"""PostgreSQL-backed tests for Phase 2 models, constraints, migrations, and seeding.

These tests require a real PostgreSQL instance because they verify PostgreSQL-only
features such as `btree_gist` and the `ex_appointments_no_overlap` exclusion constraint
under concurrent transactions.

Configure via environment variable `TEST_DATABASE_URL` (defaults to `DATABASE_URL`
if set, or `postgresql+psycopg2://postgres:postgres@localhost:5432/dental_receptionist_test`).
"""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.database.seed import seed_database
from app.models import (
    APIKey,
    Appointment,
    AppointmentStatus,
    Clinic,
    Dentist,
    Patient,
    Service,
)

IST = ZoneInfo("Asia/Kolkata")
TEST_DATABASE_URL = os.getenv(
    "TEST_DATABASE_URL",
    "postgresql+psycopg2://postgres:postgres@localhost:5432/dental_receptionist_test",
)


def _alembic_config(db_url: str) -> Config:
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", db_url)
    return cfg


@pytest.fixture(scope="module")
def pg_engine():
    """Connect to real PostgreSQL, run Alembic upgrade head, and yield engine."""
    engine = create_engine(TEST_DATABASE_URL, pool_pre_ping=True, future=True)
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception as exc:
        engine.dispose()
        pytest.skip(
            f"Real PostgreSQL test database unavailable at {TEST_DATABASE_URL}: {exc}"
        )

    cfg = _alembic_config(TEST_DATABASE_URL)
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")

    yield engine

    engine.dispose()


@pytest.fixture()
def db_session(pg_engine) -> Session:
    """Provide a clean database session with all tables truncated before each test."""
    with pg_engine.begin() as conn:
        conn.execute(
            text(
                "TRUNCATE TABLE appointments, api_keys, patients, services, dentists, clinics "
                "RESTART IDENTITY CASCADE"
            )
        )
    SessionTesting = sessionmaker(
        bind=pg_engine, autocommit=False, autoflush=False, expire_on_commit=False
    )
    session = SessionTesting()
    try:
        yield session
    finally:
        session.close()


def _create_basic_clinic_fixture(session: Session) -> tuple[Clinic, Dentist, Service, Patient]:
    clinic = Clinic(
        name="Test Dental",
        slug="test-dental",
        timezone="Asia/Kolkata",
        opening_time=time(9, 0),
        closing_time=time(18, 0),
        closed_days=[6],
    )
    session.add(clinic)
    session.flush()

    dentist = Dentist(clinic_id=clinic.id, name="Dr. One")
    service = Service(
        clinic_id=clinic.id,
        name="Checkup",
        slug="checkup",
        duration_minutes=30,
        price=Decimal("400.00"),
    )
    patient = Patient(
        clinic_id=clinic.id,
        name="Aarav",
        phone="+919999999999",
        platform="telegram",
        external_user_id="tg_101",
    )
    session.add_all([dentist, service, patient])
    session.commit()
    return clinic, dentist, service, patient


def test_schema_tables_and_btree_gist_extension(pg_engine) -> None:
    """Verify all six tables and the PostgreSQL btree_gist extension exist after migration."""
    with pg_engine.connect() as conn:
        ext = conn.execute(
            text("SELECT extname FROM pg_extension WHERE extname = 'btree_gist'")
        ).scalar()
        assert ext == "btree_gist"

        tables = set(
            conn.execute(
                text(
                    "SELECT tablename FROM pg_tables "
                    "WHERE schemaname = 'public'"
                )
            ).scalars().all()
        )
        expected = {
            "clinics",
            "dentists",
            "services",
            "patients",
            "appointments",
            "api_keys",
        }
        assert expected.issubset(tables)


def test_seed_script_inserts_expected_clinics_and_is_idempotent(db_session: Session) -> None:
    """Seed inserts Smile Dental (1 dentist, 2 services) and City Dental (2 dentists, 2 services)."""
    first_run = seed_database(db_session)
    assert first_run == {"clinics": 2, "dentists": 3, "services": 4}

    second_run = seed_database(db_session)
    assert second_run == {"clinics": 0, "dentists": 0, "services": 0}

    smile = db_session.scalar(select(Clinic).where(Clinic.slug == "smile-dental"))
    city = db_session.scalar(select(Clinic).where(Clinic.slug == "city-dental"))
    assert smile is not None and city is not None

    assert smile.opening_time == time(10, 0)
    assert smile.closing_time == time(19, 0)
    assert smile.closed_days == [6]
    assert len(smile.dentists) == 1
    assert {s.slug: (s.duration_minutes, s.price) for s in smile.services} == {
        "checkup": (30, Decimal("300.00")),
        "cleaning": (45, Decimal("1000.00")),
    }

    assert city.opening_time == time(9, 0)
    assert city.closing_time == time(14, 0)
    assert city.closed_days == [2]
    assert len(city.dentists) == 2
    assert {s.slug: (s.duration_minutes, s.price) for s in city.services} == {
        "checkup": (30, Decimal("500.00")),
        "cleaning": (45, Decimal("1500.00")),
    }


def test_model_relationships_and_api_key(db_session: Session) -> None:
    """Verify relationships across Clinic, Dentist, Service, Patient, Appointment, and APIKey."""
    clinic, dentist, service, patient = _create_basic_clinic_fixture(db_session)

    api_key = APIKey(
        clinic_id=clinic.id,
        name="Primary Key",
        key_prefix="cb_test",
        key_hash="a" * 64,
    )
    start = datetime(2026, 12, 28, 10, 0, tzinfo=IST)
    appt = Appointment(
        clinic_id=clinic.id,
        dentist_id=dentist.id,
        service_id=service.id,
        patient_id=patient.id,
        start_time=start,
        end_time=start + timedelta(minutes=30),
    )
    db_session.add_all([api_key, appt])
    db_session.commit()

    db_session.refresh(clinic)
    assert len(clinic.api_keys) == 1
    assert len(clinic.appointments) == 1
    assert appt.dentist.name == "Dr. One"
    assert appt.service.slug == "checkup"
    assert appt.patient.name == "Aarav"


def test_overlap_constraint_rejects_overlapping_appointment(db_session: Session) -> None:
    """PostgreSQL exclusion constraint rejects overlapping bookings for the same dentist."""
    clinic, dentist, service, patient = _create_basic_clinic_fixture(db_session)
    start = datetime(2026, 12, 28, 10, 0, tzinfo=IST)

    db_session.add(
        Appointment(
            clinic_id=clinic.id,
            dentist_id=dentist.id,
            service_id=service.id,
            patient_id=patient.id,
            start_time=start,
            end_time=start + timedelta(minutes=30),
        )
    )
    db_session.commit()

    # Overlaps 10:15 - 10:45 with 10:00 - 10:30
    db_session.add(
        Appointment(
            clinic_id=clinic.id,
            dentist_id=dentist.id,
            service_id=service.id,
            patient_id=patient.id,
            start_time=start + timedelta(minutes=15),
            end_time=start + timedelta(minutes=45),
        )
    )
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()

    # Back-to-back 10:30 - 11:00 is allowed because range is half-open [)
    db_session.add(
        Appointment(
            clinic_id=clinic.id,
            dentist_id=dentist.id,
            service_id=service.id,
            patient_id=patient.id,
            start_time=start + timedelta(minutes=30),
            end_time=start + timedelta(minutes=60),
        )
    )
    db_session.commit()


def test_cancelled_appointment_excluded_from_overlap_constraint(db_session: Session) -> None:
    """A cancelled appointment frees its slot for a new confirmed appointment."""
    clinic, dentist, service, patient = _create_basic_clinic_fixture(db_session)
    start = datetime(2026, 12, 28, 11, 0, tzinfo=IST)

    cancelled = Appointment(
        clinic_id=clinic.id,
        dentist_id=dentist.id,
        service_id=service.id,
        patient_id=patient.id,
        start_time=start,
        end_time=start + timedelta(minutes=30),
        status=AppointmentStatus.CANCELLED.value,
    )
    db_session.add(cancelled)
    db_session.commit()

    replacement = Appointment(
        clinic_id=clinic.id,
        dentist_id=dentist.id,
        service_id=service.id,
        patient_id=patient.id,
        start_time=start,
        end_time=start + timedelta(minutes=30),
        status=AppointmentStatus.CONFIRMED.value,
    )
    db_session.add(replacement)
    db_session.commit()
    assert replacement.id is not None


def test_cross_clinic_composite_fk_rejected(db_session: Session) -> None:
    """Database rejects linking a clinic A appointment to clinic B's service or dentist."""
    seed_database(db_session)
    smile = db_session.scalar(select(Clinic).where(Clinic.slug == "smile-dental"))
    city = db_session.scalar(select(Clinic).where(Clinic.slug == "city-dental"))
    assert smile is not None and city is not None

    patient = Patient(clinic_id=smile.id, name="Riya")
    db_session.add(patient)
    db_session.commit()

    start = datetime(2026, 12, 28, 12, 0, tzinfo=IST)
    db_session.add(
        Appointment(
            clinic_id=smile.id,
            dentist_id=smile.dentists[0].id,
            service_id=city.services[0].id,  # Wrong clinic!
            patient_id=patient.id,
            start_time=start,
            end_time=start + timedelta(minutes=30),
        )
    )
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_concurrent_bookings_allow_only_one_winner(pg_engine, db_session: Session) -> None:
    """Two simultaneous transactions booking the exact same slot result in exactly 1 success."""
    clinic, dentist, service, patient = _create_basic_clinic_fixture(db_session)
    start = datetime(2026, 12, 28, 15, 0, tzinfo=IST)
    end = start + timedelta(minutes=30)

    def attempt_booking(_: int) -> bool:
        SessionLocal = sessionmaker(bind=pg_engine, autocommit=False, autoflush=False)
        with SessionLocal() as sess:
            sess.add(
                Appointment(
                    clinic_id=clinic.id,
                    dentist_id=dentist.id,
                    service_id=service.id,
                    patient_id=patient.id,
                    start_time=start,
                    end_time=end,
                )
            )
            try:
                sess.commit()
                return True
            except IntegrityError:
                sess.rollback()
                return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt_booking, [1, 2]))

    assert results.count(True) == 1
    assert results.count(False) == 1
