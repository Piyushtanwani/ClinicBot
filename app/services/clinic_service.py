"""Database-driven business logic for clinics, dentists, and services."""

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.security import create_clinic_api_key
from app.models import Clinic, ClinicChannel, Dentist, Service
from app.schemas.channel import ChannelRegisterRequest
from app.schemas.clinic import ClinicCreate, ClinicHoursUpdate, DentistCreate
from app.schemas.service import ServiceCreate, ServiceUpdate


class ResourceNotFoundError(Exception):
    """Raised when a requested clinic, dentist, or service does not exist."""


class ResourceConflictError(Exception):
    """Raised when creating or updating a record violates a uniqueness constraint."""


class InvalidOperationError(Exception):
    """Raised when an update fails a domain invariant."""


def create_clinic(db: Session, payload: ClinicCreate) -> tuple[Clinic, str]:
    """Create a new clinic tenant and provision its initial hashed API key."""
    clinic = Clinic(
        name=payload.name.strip(),
        slug=payload.slug,
        timezone=payload.timezone,
        opening_time=payload.opening_time,
        closing_time=payload.closing_time,
        closed_days=payload.closed_days,
    )
    db.add(clinic)
    try:
        db.flush()
        _, raw_api_key = create_clinic_api_key(db, clinic.id)
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise ResourceConflictError(
            f"A clinic with slug '{payload.slug}' already exists."
        ) from exc
    db.refresh(clinic)
    return clinic, raw_api_key


def list_clinics(db: Session, *, include_inactive: bool = False) -> list[Clinic]:
    """Return clinics ordered by id."""
    stmt = select(Clinic).order_by(Clinic.id)
    if not include_inactive:
        stmt = stmt.where(Clinic.is_active.is_(True))
    return list(db.scalars(stmt).all())


def get_clinic(db: Session, clinic_id: int) -> Clinic:
    """Fetch a clinic by primary key or raise ResourceNotFoundError."""
    clinic = db.get(Clinic, clinic_id)
    if clinic is None:
        raise ResourceNotFoundError(f"Clinic {clinic_id} not found.")
    return clinic


def get_clinic_by_slug(db: Session, slug: str) -> Clinic:
    """Fetch a clinic by slug or raise ResourceNotFoundError."""
    clinic = db.scalar(select(Clinic).where(Clinic.slug == slug.strip().lower()))
    if clinic is None:
        raise ResourceNotFoundError(f"Clinic '{slug}' not found.")
    return clinic


def update_clinic_hours(
    db: Session, clinic_id: int, payload: ClinicHoursUpdate
) -> Clinic:
    """Update a clinic's opening hours and/or closed days."""
    clinic = get_clinic(db, clinic_id)

    new_open = (
        payload.opening_time
        if payload.opening_time is not None
        else clinic.opening_time
    )
    new_close = (
        payload.closing_time
        if payload.closing_time is not None
        else clinic.closing_time
    )
    if new_open >= new_close:
        raise InvalidOperationError("opening_time must be earlier than closing_time.")

    clinic.opening_time = new_open
    clinic.closing_time = new_close
    if payload.closed_days is not None:
        clinic.closed_days = payload.closed_days

    db.commit()
    db.refresh(clinic)
    return clinic


def list_dentists(
    db: Session, clinic_id: int, *, include_inactive: bool = False
) -> list[Dentist]:
    """List dentists belonging to the given clinic."""
    get_clinic(db, clinic_id)
    stmt = select(Dentist).where(Dentist.clinic_id == clinic_id).order_by(Dentist.id)
    if not include_inactive:
        stmt = stmt.where(Dentist.is_active.is_(True))
    return list(db.scalars(stmt).all())


def create_dentist(db: Session, clinic_id: int, payload: DentistCreate) -> Dentist:
    """Add a dentist to the specified clinic."""
    get_clinic(db, clinic_id)
    dentist = Dentist(clinic_id=clinic_id, name=payload.name.strip())
    db.add(dentist)
    db.commit()
    db.refresh(dentist)
    return dentist


def list_services(
    db: Session, clinic_id: int, *, include_inactive: bool = False
) -> list[Service]:
    """List services offered by the specified clinic."""
    get_clinic(db, clinic_id)
    stmt = select(Service).where(Service.clinic_id == clinic_id).order_by(Service.id)
    if not include_inactive:
        stmt = stmt.where(Service.is_active.is_(True))
    return list(db.scalars(stmt).all())


def get_service(db: Session, clinic_id: int, service_id: int) -> Service:
    """Fetch a service scoped strictly to the given clinic."""
    get_clinic(db, clinic_id)
    service = db.scalar(
        select(Service).where(
            Service.id == service_id,
            Service.clinic_id == clinic_id,
        )
    )
    if service is None:
        raise ResourceNotFoundError(
            f"Service {service_id} not found for clinic {clinic_id}."
        )
    return service


def create_service(db: Session, clinic_id: int, payload: ServiceCreate) -> Service:
    """Create a service scoped to the specified clinic."""
    get_clinic(db, clinic_id)
    service = Service(
        clinic_id=clinic_id,
        name=payload.name.strip(),
        slug=payload.slug,
        duration_minutes=payload.duration_minutes,
        price=payload.price,
        currency=payload.currency,
    )
    db.add(service)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise ResourceConflictError(
            f"Service slug '{payload.slug}' already exists for clinic {clinic_id}."
        ) from exc
    db.refresh(service)
    return service


def update_service(
    db: Session, clinic_id: int, service_id: int, payload: ServiceUpdate
) -> Service:
    """Partially update a service belonging to the specified clinic."""
    service = get_service(db, clinic_id, service_id)

    updates = payload.model_dump(exclude_unset=True)
    if "name" in updates and updates["name"] is not None:
        updates["name"] = updates["name"].strip()

    for field, value in updates.items():
        setattr(service, field, value)

    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise ResourceConflictError(
            f"Service slug '{payload.slug}' already exists for clinic {clinic_id}."
        ) from exc
    db.refresh(service)
    return service


def deactivate_service(db: Session, clinic_id: int, service_id: int) -> Service:
    """Soft-deactivate a service so historical appointments remain intact."""
    service = get_service(db, clinic_id, service_id)
    service.is_active = False
    db.commit()
    db.refresh(service)
    return service


def register_clinic_channel(
    db: Session, clinic_id: int, payload: ChannelRegisterRequest
) -> ClinicChannel:
    """Register or update an external messaging channel mapping for a clinic."""
    clinic = get_clinic(db, clinic_id)
    existing = db.scalar(
        select(ClinicChannel).where(
            ClinicChannel.platform == payload.platform,
            ClinicChannel.external_channel_id == payload.external_channel_id,
        )
    )
    if existing is not None:
        if existing.clinic_id != clinic.id:
            raise ResourceConflictError(
                f"Channel '{payload.external_channel_id}' on '{payload.platform}' "
                "is already assigned to another clinic."
            )
        existing.is_active = payload.is_active
        db.commit()
        db.refresh(existing)
        return existing

    channel = ClinicChannel(
        clinic_id=clinic.id,
        platform=payload.platform,
        external_channel_id=payload.external_channel_id,
        is_active=payload.is_active,
    )
    db.add(channel)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise ResourceConflictError(
            f"Channel '{payload.external_channel_id}' on '{payload.platform}' "
            "is already assigned to another clinic."
        ) from exc
    db.refresh(channel)
    return channel
