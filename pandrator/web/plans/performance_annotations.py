from sqlalchemy import select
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
