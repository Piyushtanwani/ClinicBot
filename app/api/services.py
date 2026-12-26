"""REST endpoints for clinic services with strict tenant API key isolation."""

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.core.security import assert_clinic_access, get_authenticated_clinic
from app.database.connection import get_db
from app.models import Clinic
from app.schemas.service import ServiceCreate, ServiceResponse, ServiceUpdate
from app.services import clinic_service
from app.services.clinic_service import (
    ResourceConflictError,
    ResourceNotFoundError,
)

router = APIRouter(prefix="/api/v1/clinics/{clinic_id}/services", tags=["Services"])


@router.get("", response_model=list[ServiceResponse])
def list_services(
    clinic_id: int,
    include_inactive: bool = Query(default=False),
    current_clinic: Clinic = Depends(get_authenticated_clinic),
    db: Session = Depends(get_db),
) -> list[ServiceResponse]:
    """List services offered by the authenticated clinic."""
    assert_clinic_access(clinic_id, current_clinic)
    try:
        return clinic_service.list_services(
            db, current_clinic.id, include_inactive=include_inactive
        )
    except ResourceNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc


@router.post("", response_model=ServiceResponse, status_code=status.HTTP_201_CREATED)
def create_service(
    clinic_id: int,
    payload: ServiceCreate,
    current_clinic: Clinic = Depends(get_authenticated_clinic),
    db: Session = Depends(get_db),
) -> ServiceResponse:
    """Create a new service for the authenticated clinic."""
    assert_clinic_access(clinic_id, current_clinic)
    try:
        return clinic_service.create_service(db, current_clinic.id, payload)
    except ResourceNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    except ResourceConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc


@router.patch("/{service_id}", response_model=ServiceResponse)
def update_service(
    clinic_id: int,
    service_id: int,
    payload: ServiceUpdate,
    current_clinic: Clinic = Depends(get_authenticated_clinic),
    db: Session = Depends(get_db),
) -> ServiceResponse:
    """Update a service belonging to the authenticated clinic."""
    assert_clinic_access(clinic_id, current_clinic)
    try:
        return clinic_service.update_service(
            db, current_clinic.id, service_id, payload
        )
    except ResourceNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    except ResourceConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc


@router.delete("/{service_id}", response_model=ServiceResponse)
def deactivate_service(
    clinic_id: int,
    service_id: int,
    current_clinic: Clinic = Depends(get_authenticated_clinic),
    db: Session = Depends(get_db),
) -> ServiceResponse:
    """Deactivate a service belonging to the authenticated clinic."""
    assert_clinic_access(clinic_id, current_clinic)
    try:
        return clinic_service.deactivate_service(db, current_clinic.id, service_id)
    except ResourceNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
