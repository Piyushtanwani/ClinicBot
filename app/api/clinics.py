"""REST endpoints for clinics and dentists with platform admin & tenant API key auth."""

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.core.security import (
    assert_clinic_access,
    get_authenticated_clinic,
    require_platform_admin,
)
from app.database.connection import get_db
from app.models import Clinic
from app.schemas.channel import ChannelRegisterRequest, ChannelResponse
from app.schemas.clinic import (
    ClinicCreate,
    ClinicCreateResponse,
    ClinicHoursUpdate,
    ClinicResponse,
    DentistCreate,
    DentistResponse,
)
from app.services import clinic_service
from app.services.clinic_service import (
    InvalidOperationError,
    ResourceConflictError,
    ResourceNotFoundError,
)

router = APIRouter(prefix="/api/v1/clinics", tags=["Clinics"])


@router.post(
    "",
    response_model=ClinicCreateResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_platform_admin)],
)
def create_clinic(
    payload: ClinicCreate, db: Session = Depends(get_db)
) -> ClinicCreateResponse:
    """Create a new dental clinic and return its initial API key exactly once."""
    try:
        clinic, raw_api_key = clinic_service.create_clinic(db, payload)
    except ResourceConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc

    return ClinicCreateResponse(
        id=clinic.id,
        name=clinic.name,
        slug=clinic.slug,
        timezone=clinic.timezone,
        opening_time=clinic.opening_time,
        closing_time=clinic.closing_time,
        closed_days=clinic.closed_days,
        is_active=clinic.is_active,
        created_at=clinic.created_at,
        updated_at=clinic.updated_at,
        api_key=raw_api_key,
    )


@router.get(
    "",
    response_model=list[ClinicResponse],
    dependencies=[Depends(require_platform_admin)],
)
def list_clinics(
    include_inactive: bool = Query(default=False),
    db: Session = Depends(get_db),
) -> list[ClinicResponse]:
    """List all clinics (platform administrator only)."""
    return clinic_service.list_clinics(db, include_inactive=include_inactive)


@router.get("/{clinic_id}", response_model=ClinicResponse)
def get_clinic(
    clinic_id: int,
    current_clinic: Clinic = Depends(get_authenticated_clinic),
    db: Session = Depends(get_db),
) -> ClinicResponse:
    """Retrieve the authenticated clinic's details."""
    assert_clinic_access(clinic_id, current_clinic)
    try:
        return clinic_service.get_clinic(db, current_clinic.id)
    except ResourceNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc


@router.patch("/{clinic_id}/hours", response_model=ClinicResponse)
def update_clinic_hours(
    clinic_id: int,
    payload: ClinicHoursUpdate,
    current_clinic: Clinic = Depends(get_authenticated_clinic),
    db: Session = Depends(get_db),
) -> ClinicResponse:
    """Update opening hours and/or closed days for the authenticated clinic."""
    assert_clinic_access(clinic_id, current_clinic)
    try:
        return clinic_service.update_clinic_hours(db, current_clinic.id, payload)
    except ResourceNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    except InvalidOperationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc


@router.get("/{clinic_id}/dentists", response_model=list[DentistResponse])
def list_dentists(
    clinic_id: int,
    include_inactive: bool = Query(default=False),
    current_clinic: Clinic = Depends(get_authenticated_clinic),
    db: Session = Depends(get_db),
) -> list[DentistResponse]:
    """List dentists belonging to the authenticated clinic."""
    assert_clinic_access(clinic_id, current_clinic)
    try:
        return clinic_service.list_dentists(
            db, current_clinic.id, include_inactive=include_inactive
        )
    except ResourceNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc


@router.post(
    "/{clinic_id}/dentists",
    response_model=DentistResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_dentist(
    clinic_id: int,
    payload: DentistCreate,
    current_clinic: Clinic = Depends(get_authenticated_clinic),
    db: Session = Depends(get_db),
) -> DentistResponse:
    """Create a dentist inside the authenticated clinic."""
    assert_clinic_access(clinic_id, current_clinic)
    try:
        return clinic_service.create_dentist(db, current_clinic.id, payload)
    except ResourceNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc


@router.put(
    "/{clinic_id}/channels",
    response_model=ChannelResponse,
    dependencies=[Depends(require_platform_admin)],
)
def register_channel(
    clinic_id: int,
    payload: ChannelRegisterRequest,
    db: Session = Depends(get_db),
) -> ChannelResponse:
    """Register or update a clinic's messaging channel mapping (platform admin only)."""
    try:
        return clinic_service.register_clinic_channel(db, clinic_id, payload)
    except ResourceNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    except ResourceConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc
