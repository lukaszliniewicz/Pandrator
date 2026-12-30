"""Check, inside a transaction, that this thread's worker still holds its job.

A worker that has lost its lease may not yet see its cancellation. Writes a
successor would trust (the active plan revision, a repair attempt's decision,
the run's restored status) are fenced with this check in the same transaction.
"""

from __future__ import annotations

from typing import TypeGuard

from sqlalchemy import and_
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from ..db.job_execution import current_job_lease
from ..db.models import Job
from ..settings.settings_policy import RevisionConflict

#: A worker still owns a job its user asked to stop until it settles the stop.
OWNED_JOB_STATUSES = frozenset({"running", "cancel_requested"})


class JobLeaseLost(RuntimeError):
    code = "worker_lease_lost"

    def __init__(self) -> None:
        super().__init__("The worker no longer holds this job.")


def owns_job_lease(
    job: Job | None,
    worker_id: str,
    lease_generation: int,
    *,
    statuses: frozenset[str] = OWNED_JOB_STATUSES,
) -> TypeGuard[Job]:
    """Whether this worker still owns the exact lease generation of a job.

    The expiry timestamp is not a fence: after the computer sleeps, the wall
    clock can pass it while the owner is still alive. Only the reaper judges
    time; a takeover, cancellation or completion changes the status, owner or
    generation, and one of those fences every write. The checks of a job's
    authority (``access/*_execution_policy.py``) go by the same rule.
    """

    return bool(
        job is not None
        and job.status in statuses
        and job.lease_owner == worker_id
        and job.lease_generation == lease_generation
        and job.lease_expires_at is not None
    )


def job_lease_owned_filter(
    worker_id: str,
    lease_generation: int,
    *,
    statuses: frozenset[str] = OWNED_JOB_STATUSES,
) -> ColumnElement[bool]:
    """SQL form of ``owns_job_lease``, for queries and conditional updates."""

    return and_(
        Job.status.in_(statuses),
        Job.lease_owner == worker_id,
        Job.lease_generation == lease_generation,
        Job.lease_expires_at.is_not(None),
    )


def job_lease_held(session: Session, *, statuses: frozenset[str] = frozenset({"running"})) -> bool:
    """Whether the worker on this thread still holds its job's lease.

    Without a worker lease (a direct call outside the queue) there is nothing
    to fence, so the answer is yes.
    """

    lease = current_job_lease.get()
    if lease is None:
        return True
    job = session.get(Job, lease["job_id"], populate_existing=True)
    return owns_job_lease(
        job,
        lease["owner_id"],
        lease["lease_generation"],
        statuses=statuses,
    )


def require_job_lease(session: Session) -> None:
    """Stop before a write that belongs to whoever runs the job now.

    A write can wait for the database longer than the lease lasts. By the time it
    gets the lock, the job may be closed or in another worker's hands.
    """

    if not job_lease_held(session, statuses=OWNED_JOB_STATUSES):
        raise JobLeaseLost()


def require_inline_job_lease(session: Session, session_id: str, job_id: str) -> None:
    """Refuse to stage an inline child unless its parent lease is current."""
    lease = current_job_lease.get()
    if (
        not isinstance(lease, dict)
        or lease.get("job_id") != job_id
        or not isinstance(lease.get("owner_id"), str)
        or not lease.get("owner_id")
        or type(lease.get("lease_generation")) is not int
        or lease["lease_generation"] <= 0
    ):
        raise RevisionConflict("The inline job lease is no longer current.")
    job = session.get(Job, job_id)
    if (
        job is None
        or job.session_id != session_id
        or job.status != "running"
        or job.lease_owner != lease["owner_id"]
        or job.lease_generation != lease["lease_generation"]
        or job.lease_expires_at is None
    ):
        raise RevisionConflict("The inline job lease is no longer current.")


__all__ = [
    "OWNED_JOB_STATUSES",
    "JobLeaseLost",
    "job_lease_held",
    "job_lease_owned_filter",
    "owns_job_lease",
    "require_inline_job_lease",
    "require_job_lease",
]
