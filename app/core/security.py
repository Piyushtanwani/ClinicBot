"""API key generation, hashing, and FastAPI authentication dependencies."""

from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import datetime, timezone

from fastapi import Depends, HTTPException, Security, status
from fastapi.security import APIKeyHeader
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.database.connection import get_db
from app.models import APIKey, Clinic

CLINIC_KEY_PREFIX = "cb_"

_clinic_api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)
_platform_admin_key_header = APIKeyHeader(
    name="X-Platform-Admin-Key", auto_error=False
)


def hash_api_key(raw_key: str) -> str:
    """Compute the SHA-256 hex digest of an API key."""
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def generate_api_key() -> tuple[str, str, str]:
    """Generate a cryptographically secure API key.

    Returns a tuple of `(raw_key, key_prefix, key_hash)`. Only `key_prefix`
    and `key_hash` should ever be persisted in PostgreSQL.
    """
    raw_key = f"{CLINIC_KEY_PREFIX}{secrets.token_urlsafe(32)}"
    key_prefix = raw_key[:12]
    key_hash = hash_api_key(raw_key)
    return raw_key, key_prefix, key_hash


def create_clinic_api_key(
    db: Session, clinic_id: int, *, name: str = "Initial API Key"
) -> tuple[APIKey, str]:
    """Create and attach a hashed API key to a clinic inside the caller's transaction."""
    raw_key, key_prefix, key_hash = generate_api_key()
    api_key = APIKey(
        clinic_id=clinic_id,
        name=name,
        key_prefix=key_prefix,
        key_hash=key_hash,
        is_active=True,
    )
    db.add(api_key)
    db.flush()
    return api_key, raw_key


def require_platform_admin(
    api_key: str | None = Security(_platform_admin_key_header),
) -> None:
    """Verify the platform administrator API key using constant-time comparison."""
    expected = get_settings().PLATFORM_ADMIN_API_KEY
    if not expected or not api_key:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or invalid platform admin API key.",
        )
    if not hmac.compare_digest(api_key, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or invalid platform admin API key.",
        )


def get_authenticated_clinic(
    api_key: str | None = Security(_clinic_api_key_header),
    db: Session = Depends(get_db),
) -> Clinic:
    """Authenticate a clinic from the `X-API-Key` header and update `last_used_at`."""
    if not api_key or not api_key.strip():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing API key.",
        )

    computed_hash = hash_api_key(api_key.strip())
    record = db.scalar(select(APIKey).where(APIKey.key_hash == computed_hash))
    if (
        record is None
        or not hmac.compare_digest(record.key_hash, computed_hash)
        or not record.is_active
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or inactive API key.",
        )

    clinic = db.get(Clinic, record.clinic_id)
    if clinic is None or not clinic.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Clinic is inactive or access is forbidden.",
        )

    record.last_used_at = datetime.now(timezone.utc)
    db.commit()
    return clinic


def assert_clinic_access(clinic_id: int, current_clinic: Clinic) -> None:
    """Enforce that the path `clinic_id` matches the authenticated clinic.

    Returns 404 (not 403) so one clinic cannot probe whether another clinic exists.
    """
    if clinic_id != current_clinic.id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Clinic {clinic_id} not found.",
        )
