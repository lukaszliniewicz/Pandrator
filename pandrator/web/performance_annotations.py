"""Read stored performance annotations without importing planning services."""

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import models as m
from . import performance_entries


def performance_batches(session: Session, plan_id: str) -> list[m.PerformanceBatch]:
    return list(
        session.scalars(
            select(m.PerformanceBatch)
            .where(m.PerformanceBatch.performance_plan_id == plan_id)
            .order_by(m.PerformanceBatch.ordinal)
        )
    )


def plan_annotations(session: Session, plan: m.PerformancePlan) -> dict[str, dict[str, Any]]:
    """The plan's records, one per block, as its entries hold them.

    A completed batch writes its records into the plan's entries and keeps its
    own copy; a manual record is never replaced by a batch, so the two need not
    be merged here.
    """

    return performance_entries.annotations(session, plan)
