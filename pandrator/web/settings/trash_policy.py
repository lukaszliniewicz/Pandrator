"""How long something stays in the trash before Pandrator deletes it for good."""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from ..db.models import AppSetting

TRASH_POLICY = "session.trash_policy"


def trash_days(session: Session) -> int | None:
    """The days, or None while nothing is deleted by itself."""
    row = session.get(AppSetting, TRASH_POLICY)
    return (row.value_json or {}).get("days") if row else None


def deleted_after(session: Session, trashed_at: datetime) -> datetime | None:
    days = trash_days(session)
    return trashed_at + timedelta(days=days) if days is not None else None
