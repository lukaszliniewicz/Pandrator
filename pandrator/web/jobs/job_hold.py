"""No worker takes a new job while the Manager is about to end the program.

The hold ends by itself, so that a Manager that was stopped in between cannot
leave the queue standing.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import delete
from sqlalchemy.orm import Session

from ..db.models import AppSetting, utcnow

_HOLD = "jobs.hold"


def hold_new_jobs(session: Session, seconds: float) -> None:
    until = (utcnow() + timedelta(seconds=seconds)).isoformat()
    session.merge(AppSetting(key=_HOLD, value_json={"until": until}, updated_at=utcnow()))


def release_new_jobs(session: Session) -> None:
    session.execute(delete(AppSetting).where(AppSetting.key == _HOLD))


def new_jobs_held(session: Session) -> bool:
    setting = session.get(AppSetting, _HOLD)
    return setting is not None and utcnow() < datetime.fromisoformat(setting.value_json["until"])
