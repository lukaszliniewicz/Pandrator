from collections.abc import Collection
from dataclasses import dataclass

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from ..db import models as m


def performance_batches(session: Session, plan_id: str) -> list[m.PerformanceBatch]:
    return list(
        session.scalars(
            select(m.PerformanceBatch)
            .where(m.PerformanceBatch.performance_plan_id == plan_id)
            .order_by(m.PerformanceBatch.ordinal)
        )
    )


@dataclass(frozen=True, slots=True)
class BatchSummary:
    """A batch as a description of its plan shows it."""

    id: str
    ordinal: int
    status: str
    unit_count: int


def batch_summaries(session: Session, plan_ids: Collection[str]) -> dict[str, list[BatchSummary]]:
    """Each plan's batches, in order, without what they hold."""

    result: dict[str, list[BatchSummary]] = {}
    batches = m.PerformanceBatch
    for row in session.execute(
        select(
            batches.performance_plan_id,
            batches.id,
            batches.ordinal,
            batches.status,
            func.json_array_length(batches.segment_ids_json),
        )
        .where(batches.performance_plan_id.in_(plan_ids))
        .order_by(batches.performance_plan_id, batches.ordinal)
    ):
        result.setdefault(row[0], []).append(BatchSummary(row[1], row[2], row[3], int(row[4])))
    return result


def batch_counts(session: Session, plan_id: str) -> tuple[int, int]:
    """How many batches a plan has, and how many of them are done."""

    batches = m.PerformanceBatch
    total, completed = session.execute(
        select(
            func.count(),
            func.sum(case((batches.status == "completed", 1), else_=0)),
        ).where(batches.performance_plan_id == plan_id)
    ).one()
    return int(total), int(completed or 0)
