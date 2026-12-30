"""Confirmed plans and answers of a search that nobody can use any more.

A plan holds everything that a run was to do, about 400 kB for a book, and expires after an hour.
"""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import and_, delete, or_, select

from ..db.batches import in_batches
from ..db.database import Database
from ..db.models import (
    ResearchCacheEntry,
    TranslationProjectOperation,
    WorkflowExecutionPlan,
    utcnow,
)


def forget_old_plans(database: Database, days: int) -> int:
    """Remove plans nobody confirmed after a day, and the others after ``days``."""
    now = utcnow()
    plan = WorkflowExecutionPlan
    with database.snapshot_session() as session:
        # The work on all languages of a project finds its exports by the plan.
        named = {
            (capture.get("plan") or {}).get("plan_id")
            for preview in session.scalars(select(TranslationProjectOperation.preview_json))
            for capture in ((preview or {}).get("captures") or {}).values()
        }
        old = [
            plan_id
            for plan_id in session.scalars(
                select(plan.id).where(
                    or_(
                        plan.expires_at < now - timedelta(days=days),
                        and_(
                            plan.consumed_at.is_(None),
                            plan.expires_at < now - timedelta(days=1),
                        ),
                    )
                )
            )
            if plan_id not in named
        ]
    for some in in_batches(old, 50):
        with database.immediate_session() as session:
            session.execute(delete(plan).where(plan.id.in_(some)))
    with database.immediate_session() as session:
        session.execute(delete(ResearchCacheEntry).where(ResearchCacheEntry.expires_at < now))
    return len(old)
