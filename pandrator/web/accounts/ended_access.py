"""Sign-ins, visits through a link, password resets and tokens that ended long ago."""

from __future__ import annotations

from datetime import timedelta
from typing import Any, cast

from sqlalchemy import CursorResult, delete, or_

from ..db.database import Database
from ..db.models import ApiToken, utcnow
from .auth_models import BrowserAuthSession, PasswordResetGrant

_KEPT = timedelta(days=30)


def forget_ended_access(database: Database) -> int:
    before = utcnow() - _KEPT
    forgotten = 0
    with database.immediate_session() as session:
        for access in (BrowserAuthSession, PasswordResetGrant, ApiToken):
            ended = delete(access).where(
                or_(access.expires_at < before, access.revoked_at < before)
            )
            forgotten += cast(CursorResult[Any], session.execute(ended)).rowcount or 0
    return forgotten
