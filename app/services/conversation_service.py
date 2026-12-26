"""PostgreSQL-backed conversation state manager."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import ConversationSession


def get_or_create_session(
    db: Session,
    *,
    clinic_id: int,
    platform: str,
    external_user_id: str,
) -> ConversationSession:
    """Fetch or create a conversation session scoped to (clinic, platform, user)."""
    session = db.scalar(
        select(ConversationSession).where(
            ConversationSession.clinic_id == clinic_id,
            ConversationSession.platform == platform,
            ConversationSession.external_user_id == external_user_id,
        )
    )
    if session is None:
        session = ConversationSession(
            clinic_id=clinic_id,
            platform=platform,
            external_user_id=external_user_id,
            conversation_state={},
        )
        db.add(session)
        db.commit()
        db.refresh(session)
    return session


def update_state(
    db: Session, session: ConversationSession, state: dict[str, Any]
) -> ConversationSession:
    """Persist updated JSON conversation state to PostgreSQL."""
    # Assign a fresh dict copy so SQLAlchemy always detects the JSON mutation.
    session.conversation_state = dict(state)
    db.commit()
    db.refresh(session)
    return session


def clear_state(db: Session, session: ConversationSession) -> ConversationSession:
    """Reset conversation state after completing or cancelling a workflow."""
    return update_state(db, session, {})
