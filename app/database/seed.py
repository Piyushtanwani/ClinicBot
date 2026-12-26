"""Idempotent database seed script for initial dental clinics.

Initial data lives strictly in this seed script rather than inside application
business logic so adding new clinics never requires code changes.

Run with:
    python -m app.database.seed
"""

from __future__ import annotations

from datetime import time
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database.connection import SessionLocal
from app.models import Clinic, Dentist, Service

INITIAL_CLINICS: list[dict[str, Any]] = [
    {
        "name": "Smile Dental",
        "slug": "smile-dental",
        "timezone": "Asia/Kolkata",
        "opening_time": time(10, 0),
        "closing_time": time(19, 0),
        "closed_days": [6],  # Sunday (Python weekday: 0=Monday ... 6=Sunday)
        "dentists": ["Dr. Sharma"],
        "services": [
            {
                "name": "Checkup",
                "slug": "checkup",
                "duration_minutes": 30,
                "price": Decimal("300.00"),
                "currency": "INR",
            },
            {
                "name": "Cleaning",
                "slug": "cleaning",
                "duration_minutes": 45,
                "price": Decimal("1000.00"),
                "currency": "INR",
            },
        ],
    },
    {
        "name": "City Dental",
        "slug": "city-dental",
        "timezone": "Asia/Kolkata",
        "opening_time": time(9, 0),
        "closing_time": time(14, 0),
        "closed_days": [2],  # Wednesday (Python weekday: 0=Monday ... 6=Sunday)
        "dentists": ["Dr. Mehta", "Dr. Verma"],
        "services": [
            {
                "name": "Checkup",
                "slug": "checkup",
                "duration_minutes": 30,
                "price": Decimal("500.00"),
                "currency": "INR",
            },
            {
                "name": "Cleaning",
                "slug": "cleaning",
                "duration_minutes": 45,
                "price": Decimal("1500.00"),
                "currency": "INR",
            },
        ],
    },
]


def seed_database(session: Session) -> dict[str, int]:
    """Insert initial clinics, dentists, and services if they do not already exist.

    Returns counts of newly created records.
    """
    created = {"clinics": 0, "dentists": 0, "services": 0}

    for clinic_data in INITIAL_CLINICS:
        clinic = session.scalar(
            select(Clinic).where(Clinic.slug == clinic_data["slug"])
        )
        if clinic is None:
            clinic = Clinic(
                name=clinic_data["name"],
                slug=clinic_data["slug"],
                timezone=clinic_data["timezone"],
                opening_time=clinic_data["opening_time"],
                closing_time=clinic_data["closing_time"],
                closed_days=clinic_data["closed_days"],
            )
            session.add(clinic)
            session.flush()
            created["clinics"] += 1

        existing_dentist_names = set(
            session.scalars(
                select(Dentist.name).where(Dentist.clinic_id == clinic.id)
            ).all()
        )
        for dentist_name in clinic_data["dentists"]:
            if dentist_name not in existing_dentist_names:
                session.add(Dentist(clinic_id=clinic.id, name=dentist_name))
                created["dentists"] += 1

        existing_service_slugs = set(
            session.scalars(
                select(Service.slug).where(Service.clinic_id == clinic.id)
            ).all()
        )
        for service_data in clinic_data["services"]:
            if service_data["slug"] not in existing_service_slugs:
                session.add(Service(clinic_id=clinic.id, **service_data))
                created["services"] += 1

    session.commit()
    return created


def main() -> None:
    """CLI entry point for seeding the database."""
    with SessionLocal() as session:
        summary = seed_database(session)
    print(f"Seed complete: {summary}")


if __name__ == "__main__":
    main()
