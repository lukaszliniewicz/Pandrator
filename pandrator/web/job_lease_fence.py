"""Check, inside a transaction, that this thread's worker still holds its job.

A worker that has lost its lease may not yet see its cancellation. Writes a
successor would trust (the active plan revision, a repair attempt's decision,
the run's restored status) are fenced with this check in the same transaction.
"""

from __future__ import annotations

from sqlalchemy.orm import Session

from .job_execution import current_job_lease
from .model_base import as_utc
from .models import Job, utcnow

#: A worker still owns a job its user asked to stop until it settles the stop.
OWNED_JOB_STATUSES = frozenset({"running", "cancel_requested"})


class JobLeaseLost(RuntimeError):
    code = "worker_lease_lost"

    def __init__(self) -> None:
        super().__init__("The worker no longer holds this job.")


def job_lease_held(
    session: Session, *, statuses: frozenset[str] = frozenset({"running"})
) -> bool:
    """Whether the worker on this thread still holds its job's lease.

    Without a worker lease (a direct call outside the queue) there is nothing
    to fence, so the answer is yes.
    """

    lease = current_job_lease.get()
    if lease is None:
        return True
    job = session.get(Job, lease["job_id"], populate_existing=True)
    return bool(
        job is not None
        and job.status in statuses
        and job.lease_owner == lease["owner_id"]
        and job.lease_generation == lease["lease_generation"]
        and job.lease_expires_at is not None
        and as_utc(job.lease_expires_at) > utcnow()
    )


def require_job_lease(session: Session) -> None:
    """Stop before a write that belongs to whoever runs the job now.

    A write can wait for the database longer than the lease lasts. By the time it
    gets the lock, the job may be closed or in another worker's hands.
    """

    if not job_lease_held(session, statuses=OWNED_JOB_STATUSES):
        raise JobLeaseLost()


__all__ = ["OWNED_JOB_STATUSES", "JobLeaseLost", "job_lease_held", "require_job_lease"]
