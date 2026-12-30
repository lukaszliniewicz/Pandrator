"""SQLite-backed durable jobs and worker execution."""

from __future__ import annotations

import logging
import math
import os
import random
import threading
import time
import traceback
from collections import deque
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, ClassVar, TypeGuard, TypeVar

from flask import g, has_request_context
from sqlalchemy import and_, case, delete, false, func, or_, select, update
from sqlalchemy.orm import Session, aliased, load_only
from sqlalchemy.sql.elements import ColumnElement

from pandrator.logic.dubbing.repair_markers import EARLY_REPAIR_MARKER_KEY
from pandrator.logic.job_failures import explain_job_failure
from pandrator.logic.tts_service_identity import normalize_service_id
from pandrator.runtime.service_logging import configure_service_logging
from pandrator.runtime.windows_paths import explain_long_path_error

from .access.contracts import AccessDenied
from .accounts.administration import PRIVILEGED_JOB_SCOPES, AdministratorRequired
from .accounts.execution_actor import (
    ExecutionActor,
    actor_from_storage,
    actor_to_storage,
    current_execution_actor,
    execution_actor_scope,
)
from .accounts.job_authorization import require_execution_actor_in_session
from .accounts.model_acquisition import model_acquisition_for_actor
from .credentials import SecretRedactor
from .database import Database, database_problem, is_sqlite_busy, write_scope
from .generation_progress import job_progress_state
from .job_execution import current_job_lease
from .job_identity import job_creation_ownership
from .job_lane_kinds import (
    DELIVERY_LANE_JOB_KINDS,
    QUICK_OVERTAKE_LIMIT,
    SESSION_BESIDE_JOB_KINDS,
)
from .job_lease_fence import (
    OWNED_JOB_STATUSES,
    job_lease_owned_filter,
    owns_job_lease,
)
from .model_base import as_utc
from .model_maintenance import ensure_app_job_allowed
from .models import (
    AgentRun,
    GenerationRun,
    Job,
    JobActorRecord,
    JobEvent,
    OutputAssembly,
    QuickTranscription,
    ResourceClaim,
    SessionPurge,
    SessionRecord,
    SourceCleaningDispatchRun,
    utcnow,
)
from .network_reach import workspace_reach_scope
from .output_storage import storage_effect_scope, storage_wait_detail
from .process_guard import WorkerLiveness, worker_is_alive, worker_liveness_dir
from .projects.copy_contracts import PROJECT_COPY_JOB_KIND, public_copy_job_result
from .resource_keys import canonical_resource_key
from .review_holds import (
    ReviewHoldActive,
    require_job_allowed_under_review_holds,
)
from .storage_admission import StoragePressure
from .training_state import reconcile_training_runs_in_session

_ATOMIC_COMPLETION_JOB_KINDS = frozenset({PROJECT_COPY_JOB_KIND, "subtitle.evidence"})

JobHandler = Callable[
    [dict[str, Any], Callable[[float, str | None], None], threading.Event],
    dict[str, Any] | None,
]
_Outcome = TypeVar("_Outcome")
logger = logging.getLogger(__name__)

WORKER_LEASE_SECONDS = 300
WORKER_LEASE_SAFETY_SECONDS = 2
# A running job whose last beat is older than this and whose worker proves no
# life is reaped: a dead worker must not hold a job for the whole lease.
DEAD_WORKER_SECONDS = 30
# How often a healthy job renews its lease while its handler runs.
WORKER_HEARTBEAT_SECONDS = 5.0
# How long the reaper spares a passed lease whose owner is alive after waking:
# three heartbeats give the monitor a chance to renew it without the clock.
PASSED_LEASE_GRACE_HEARTBEATS = 3
HEARTBEAT_WRITE_TIMEOUT_MS = 250
# How long a job's own write waits for the database lock. Nothing can renew the
# lease meanwhile, so a handler's failed wait and the wait to record that failure
# have to fit into one lease together.
JOB_WRITE_WAIT_MS = 120_000
# How long a worker keeps trying to record how a job ended.
OUTCOME_WAIT_SECONDS = 900.0
DATABASE_BUSY_CODE = "database_busy"
DATABASE_BUSY_MESSAGE = (
    "The database stayed busy for too long, so this job had to stop. "
    "What it had already saved is kept. Run it again to continue."
)
# The job kinds that may own a generation run. The repair at start and the
# reaper both read this one set.
GENERATION_RUN_OWNER_JOB_KINDS = frozenset(
    {
        "generation.run",
        "workflow.continue",
        "outputs.refresh",
        "generation.repair-existing",
    }
)
# A paused parent whose release failed after its replacement ended is tried
# again from the reaper's pass, first after this many seconds, then at twice
# the interval after each failed round, up to the maximum.
UNRELEASED_RESUME_RETRY_SECONDS = 5.0
UNRELEASED_RESUME_RETRY_MAX_SECONDS = 300.0
_UNSET: Any = object()


def _canonical_tts_resource_key(key: str) -> str:
    candidate = key.strip()
    prefix = "service:tts:"
    if candidate.startswith(prefix):
        return prefix + normalize_service_id(candidate.removeprefix(prefix))
    return key


def _request_principal_without_actor() -> bool:
    """Report an authenticated HTTP request that lost its actor binding.

    CLI and internal callers have no request context and legitimately enqueue
    without an actor. Inside a request the resolved principal is authoritative:
    when it is authenticated but no actor is bound, job provenance would be
    silently dropped, so admission must fail closed instead.
    """

    return has_request_context() and getattr(g, "principal", None) is not None


def _older_unfinished_in_session() -> ColumnElement[bool]:
    """Whether the job's session has older unfinished work (correlated)."""

    older = aliased(Job)
    return (
        select(older.id)
        .where(
            older.session_id == Job.session_id,
            older.status.in_(("queued", "running", "cancel_requested")),
            or_(
                older.created_at < Job.created_at,
                and_(older.created_at == Job.created_at, older.id < Job.id),
            ),
        )
        .correlate(Job)
        .exists()
    )


def _main_claim_rank(now: datetime) -> ColumnElement[int]:
    """Where a queued job stands in the main lane before age; lower goes first.

    A job that has waited ``QUICK_OVERTAKE_LIMIT`` is not overtaken any more,
    and a quick job never overtakes older unfinished work of its session.
    """

    return case(
        (Job.created_at <= now - QUICK_OVERTAKE_LIMIT, 0),
        (and_(Job.quick.is_(True), ~_older_unfinished_in_session()), 1),
        else_=2,
    )


def _delivery_session_fence() -> ColumnElement[bool]:
    """A lane must not overtake older unfinished work in the same session.

    That includes work a lapsed lease left to be reclaimed: an export queued
    after an assembly has to see its output. A beside job is not downstream of
    the other kinds it runs beside.
    """

    beside = SESSION_BESIDE_JOB_KINDS
    older = aliased(Job)
    return ~(
        select(older.id)
        .where(
            older.session_id == Job.session_id,
            older.status.in_(("queued", "running", "cancel_requested")),
            or_(Job.kind.not_in(beside), older.kind.in_(beside)),
            or_(
                older.created_at < Job.created_at,
                and_(older.created_at == Job.created_at, older.id < Job.id),
            ),
        )
        .correlate(Job)
        .exists()
    )


class JobQueue:
    TERMINAL_EVENT_TYPES: ClassVar[set[str]] = {
        "job.succeeded",
        "job.failed",
        "job.canceled",
    }
    EVENT_SCOPE_IDS = (
        "generation_run_id",
        "output_assembly_id",
        "source_id",
        "source_asset_id",
        "source_artifact_id",
        "artifact_id",
        "agent_run_id",
        "training_id",
        "training_run_id",
        "voice_id",
        "sample_id",
        "upload_id",
        "document_id",
        "model_id",
    )
    GENERATION_ACTIVE_STATUSES = frozenset(
        {
            "queued",
            "running",
            "pausing",
            "pause_requested",
            "cancel_requested",
        }
    )
    GENERATION_JOB_TERMINAL_STATUS: ClassVar[dict[str, str]] = {
        "succeeded": "completed",
        "failed": "failed",
        "canceled": "canceled",
        "interrupted": "canceled",
    }
    AGENT_RUN_ACTIVE_STATUSES = frozenset({"queued", "running", "retrying"})
    AGENT_JOB_TERMINAL_STATUS: ClassVar[dict[str, str]] = {
        "succeeded": "failed",
        "failed": "failed",
        "canceled": "interrupted",
        "interrupted": "interrupted",
    }

    def __init__(
        self,
        database: Database,
        secret_redactor: SecretRedactor | None = None,
    ):
        self.database = database
        self.secret_redactor = secret_redactor or SecretRedactor(database)
        # Replacements whose paused parent could not be released, tried again
        # by ``_retry_unreleased_resumes``; a restart's ``reconcile`` finds
        # any this process did not get to.
        self._unreleased_resumes: set[str] = set()
        self._unreleased_retry_at = 0.0
        self._unreleased_retry_seconds = UNRELEASED_RESUME_RETRY_SECONDS
        self._unreleased_lock = threading.Lock()
        # job id -> ((owner, generation, expiry), monotonic time that lease was
        # first seen passed by this reaper). Ownership and the generation are
        # the fences; the grace only decides when a silent live worker is taken
        # over.
        self._passed_lease_grace: dict[str, tuple[tuple[str, int, datetime], float]] = {}
        self._passed_lease_lock = threading.Lock()
        self._unreleased_scan_at = time.monotonic()

    def redact_diagnostic(self, value: Any) -> Any:
        """Remove credential-shaped fields and known secret values from diagnostics."""

        return self.secret_redactor.redact_value(value)

    @staticmethod
    def _changed_entities(job: Job, event_type: str) -> list[str]:
        entities = {"jobs"}
        kind = str(job.kind or "")
        if event_type == "job.progress":
            # Audio takes are committed incrementally while generation jobs are
            # still running.  Advertise that resource change so an open review
            # drawer can replace placeholders with playable takes as soon as
            # each unit completes.  Other broad workflow resources remain
            # terminal-only to avoid progress-event fan-out.
            if (
                kind.startswith("generation.")
                or kind
                in {
                    "workflow.continue",
                    "outputs.refresh",
                }
                or (kind == "rvc.convert" and bool(job.session_id))
            ):
                entities.add("generation")
            return sorted(entities)

        if job.session_id:
            entities.add("workflow")
        if event_type in JobQueue.TERMINAL_EVENT_TYPES and (
            job.session_id or kind.startswith("session.")
        ):
            entities.add("sessions")
        if event_type == "job.succeeded" and kind == PROJECT_COPY_JOB_KIND:
            entities.add("sessions")
        if kind.startswith(("source.", "pdf.")):
            entities.add("sources")
        if (
            kind.startswith("generation.")
            or kind
            in {
                "text.prepare",
                "text.optimize_tts",
                "speech.prepare",
                "speech.performance",
                "workflow.continue",
                "outputs.refresh",
            }
            or (kind == "rvc.convert" and bool(job.session_id))
        ):
            entities.add("generation")
        if (
            kind.startswith("generation.assemble")
            or kind.startswith("export.")
            or kind == "outputs.refresh"
        ):
            entities.add("output")
        if kind.startswith(("voice.", "tts.preview")):
            entities.add("voices")
        return sorted(entities)

    def _event(
        self, session, job_id: str, event_type: str, payload: dict | None = None
    ) -> JobEvent:
        if type(job_id) is not str or not job_id.strip():
            raise ValueError("A job event requires a job ID.")
        event_payload = (
            self.redact_diagnostic(payload) if isinstance(payload, dict) else {}
        )
        job = session.get(Job, job_id) if job_id else None
        if job is not None:
            job_payload = job.payload_json if isinstance(job.payload_json, dict) else {}
            for key in self.EVENT_SCOPE_IDS:
                value = job_payload.get(key)
                if isinstance(value, (str, int)) and value != "":
                    event_payload.setdefault(key, value)
            event_payload.update(
                {
                    "job_kind": job.kind,
                    "session_id": job.session_id,
                    "workflow_run_id": job.workflow_run_id,
                    "status": job.status,
                    "progress": float(job.progress or 0.0),
                    "changed_entities": self._changed_entities(job, event_type),
                }
            )
            if job.progress_detail and "detail" not in event_payload:
                event_payload["detail"] = job.progress_detail
        event_payload = self.redact_diagnostic(event_payload)
        event = JobEvent(
            job_id=job_id, event_type=event_type, payload_json=event_payload
        )
        session.add(event)
        return event

    @staticmethod
    def _stale_candidate_filter(now):
        """Running jobs whose last beat is old enough to be judged for staleness.

        The age of the last beat is read from the lease's expiry, which holds
        because every worker claims and renews for WORKER_LEASE_SECONDS. A
        caller passing another duration (tests do) shifts the dead-worker
        window by the difference; the lease's own expiry still applies.
        """
        return and_(
            Job.status.in_(("running", "cancel_requested")),
            or_(
                Job.lease_expires_at.is_(None),
                Job.lease_expires_at
                <= now + timedelta(seconds=WORKER_LEASE_SECONDS - DEAD_WORKER_SECONDS),
            ),
        )

    def _clear_passed_lease_grace(self, job_id: str) -> None:
        with self._passed_lease_lock:
            self._passed_lease_grace.pop(job_id, None)

    def _stale_ids_among(self, rows, now) -> list[str]:
        """Keep the candidates whose owner is gone or has stopped beating.

        A passed lease alone no longer proves a dead worker: when a computer
        sleeps the clock can pass the lease while its owner keeps running. The
        reaper spares such a lease for a few heartbeats while the owner's
        liveness record proves life, so the monitor's next beat renews it. A
        worker that lives but does not beat is taken over once the grace ends.
        Without a readable liveness record the owner is not provably alive, so
        a missing or unreadable file reaps at once.
        """

        directory = worker_liveness_dir(self.database.path)
        alive: dict[str, bool] = {}
        stale: list[str] = []
        grace = PASSED_LEASE_GRACE_HEARTBEATS * WORKER_HEARTBEAT_SECONDS
        monotonic_now = time.monotonic()
        for job_id, owner_id, generation, expires_at in rows:
            owner = str(owner_id or "")
            if owner not in alive:
                # One lookup per owner, however many jobs it holds.
                alive[owner] = bool(owner) and worker_is_alive(directory, owner)
            if expires_at is None:
                self._clear_passed_lease_grace(job_id)
                stale.append(job_id)
                continue
            # A renewal moves the expiry, and may have been heard only by
            # the owner's queue, so the expiry is part of what was observed.
            key = (owner, int(generation or 0), as_utc(expires_at))
            if as_utc(expires_at) <= now and alive[owner]:
                with self._passed_lease_lock:
                    seen = self._passed_lease_grace.get(job_id)
                    if seen is None or seen[0] != key:
                        self._passed_lease_grace[job_id] = (key, monotonic_now)
                        first_seen = monotonic_now
                    else:
                        first_seen = seen[1]
                if monotonic_now - first_seen < grace:
                    continue
                # Keep the expired grace with this expiry: a later reaper
                # pass must not start a fresh grace and let the dead beat live.
                stale.append(job_id)
                continue
            if not alive[owner]:
                self._clear_passed_lease_grace(job_id)
                stale.append(job_id)
        return stale

    def _stale_job_ids(
        self,
        session: Session,
        now,
        kinds: frozenset[str] | None = None,
    ) -> list[str]:
        """Return ids of running jobs whose owner is gone or no longer beats."""
        candidates = select(
            Job.id, Job.lease_owner, Job.lease_generation, Job.lease_expires_at
        ).where(self._stale_candidate_filter(now))
        if kinds is not None:
            candidates = candidates.where(Job.kind.in_(kinds))
        return self._stale_ids_among(session.execute(candidates), now)

    @staticmethod
    def _available_filter(now):
        return and_(
            Job.status == "queued",
            or_(Job.available_at.is_(None), Job.available_at <= now),
        )

    @staticmethod
    def _owns_lease(
        job: Job | None,
        worker_id: str,
        lease_generation: int,
        *,
        statuses: frozenset[str] = OWNED_JOB_STATUSES,
    ) -> TypeGuard[Job]:
        """Whether this worker still owns this claim, regardless of the clock."""

        return owns_job_lease(job, worker_id, lease_generation, statuses=statuses)

    def _fail_held_job_locked(
        self, session, job: Job, holds: list[dict], now, resumes: list[str]
    ) -> None:
        message = self.secret_redactor.redact(str(ReviewHoldActive(holds)))
        safe_holds = self.redact_diagnostic(holds)
        job.status = "failed"
        job.error_code = "review_hold_active"
        job.error_message = message
        job.result_json = {"holds": safe_holds}
        job.progress_detail = None
        job.lease_owner = None
        job.lease_expires_at = None
        job.finished_at = now
        job.updated_at = now
        self._event(
            session,
            job.id,
            "job.failed",
            {"code": "review_hold_active", "message": message, "holds": safe_holds},
        )
        resumes.extend(self._reconcile_job_terminal_records_locked(session, job))

    def _reconcile_job_terminal_records_locked(
        self, session: Session, job: Job
    ) -> list[str]:
        """Reconcile every linked domain record owned by one terminal job.

        Never release a paused parent in this transaction: a release that is
        refused by a review hold would roll back the terminal transition and
        poison the queue. The baton stays on the finished run until the
        worker's next claim releases it from the database.
        """

        resumes = self._reconcile_generation_run_for_job_locked(session, job)
        self._reconcile_output_assemblies_for_jobs_locked(session, [job.id])
        self._reconcile_source_cleaning_runs_for_jobs_locked(session, [job.id])
        self._reconcile_agent_runs_for_jobs_locked(session, [job.id])
        reconcile_training_runs_in_session(session, [job.id])
        return resumes

    def _reconcile_output_assemblies_for_jobs_locked(
        self, session: Session, job_ids: list[str]
    ) -> None:
        if not job_ids:
            return
        pairs = session.execute(
            select(OutputAssembly, Job)
            .join(Job, OutputAssembly.job_id == Job.id)
            .where(
                OutputAssembly.job_id.in_(job_ids),
                OutputAssembly.status.in_(
                    ("queued", "running", "cancel_requested")
                ),
            )
        ).all()
        for assembly, job in pairs:
            if job.status == "failed":
                assembly.status = "failed"
                assembly.error_message = job.error_message
            elif job.status in {"canceled", "interrupted"}:
                assembly.status = "canceled"
                assembly.error_message = None
            else:
                continue
            assembly.updated_at = utcnow()

    def _reconcile_source_cleaning_runs_for_jobs_locked(
        self, session: Session, job_ids: list[str]
    ) -> None:
        if not job_ids:
            return
        pairs = session.execute(
            select(SourceCleaningDispatchRun, Job)
            .options(
                load_only(
                    SourceCleaningDispatchRun.id,
                    SourceCleaningDispatchRun.job_id,
                    SourceCleaningDispatchRun.status,
                    SourceCleaningDispatchRun.error_code,
                    SourceCleaningDispatchRun.error_message,
                    SourceCleaningDispatchRun.updated_at,
                )
            )
            .join(Job, SourceCleaningDispatchRun.job_id == Job.id)
            .where(
                SourceCleaningDispatchRun.job_id.in_(job_ids),
                SourceCleaningDispatchRun.status.in_(("preparing", "retrying")),
            )
        ).all()
        for run, job in pairs:
            if job.status == "failed":
                run.status = "failed"
                run.error_code = job.error_code or "preparation_failed"
                run.error_message = (job.error_message or "Source-cleaning preparation failed.")[:2000]
            elif job.status in {"canceled", "interrupted"}:
                run.status = "cancelled"
                run.error_code = job.error_code or "preparation_cancelled"
                run.error_message = (
                    job.error_message or "Source-cleaning preparation was cancelled."
                )[:2000]
            else:
                continue
            run.updated_at = utcnow()

    def _reconcile_stale_locked(
        self, session, kinds: frozenset[str] | None = None,
    ) -> list[str]:
        """Close jobs whose worker lease vanished instead of leaving them running forever.

        Returns the reaped replacement runs that still hold a paused parent's
        baton. The caller releases them with ``_resume_released_runs`` once
        this transaction has committed, so a parent that cannot be requeued
        does not undo the whole pass.
        """
        now = utcnow()
        resumes: list[str] = []
        stale_ids = self._stale_job_ids(session, now, kinds)
        records = (
            list(session.scalars(select(Job).where(Job.id.in_(stale_ids))).all())
            if stale_ids
            else []
        )
        terminal_job_ids: list[str] = []
        for job in records:
            if job.status == "cancel_requested":
                job.status = "canceled"
                job.finished_at = now
                job.lease_owner = None
                job.lease_expires_at = None
                job.updated_at = now
                self._event(
                    session, job.id, "job.canceled", {"reason": "worker_lease_expired"}
                )
                terminal_job_ids.append(job.id)
            elif job.attempts >= job.max_attempts or job.lease_expires_at is None:
                job.status = "failed"
                job.error_code = job.error_code or "worker_lease_expired"
                job.error_message = (
                    job.error_message or "The worker stopped before this job completed."
                )
                job.finished_at = now
                job.lease_owner = None
                job.lease_expires_at = None
                job.updated_at = now
                self._event(
                    session,
                    job.id,
                    "job.failed",
                    {"code": job.error_code, "message": job.error_message},
                )
                terminal_job_ids.append(job.id)
            elif job.lease_owner is not None or as_utc(job.lease_expires_at) > now:
                # Attempts remain: put the job back into the queue by ending
                # its lease, which is what the claim path takes. An owner gone
                # before its lease ran out is retried now instead of when the
                # long lease would have passed.
                ended_at = as_utc(job.lease_expires_at)
                if ended_at > now:
                    ended_at = min(
                        now,
                        ended_at
                        - timedelta(seconds=WORKER_LEASE_SECONDS - DEAD_WORKER_SECONDS),
                    )
                self._end_lease_locked(session, job, ended_at, now)
        if terminal_job_ids:
            for job_id in terminal_job_ids:
                self._clear_passed_lease_grace(job_id)
            session.execute(
                delete(ResourceClaim).where(ResourceClaim.job_id.in_(terminal_job_ids))
            )
            self._reconcile_generation_runs_for_jobs_locked(
                session,
                terminal_job_ids,
                resumes,
            )
            self._reconcile_output_assemblies_for_jobs_locked(
                session, terminal_job_ids
            )
            self._reconcile_source_cleaning_runs_for_jobs_locked(
                session, terminal_job_ids
            )
            self._reconcile_agent_runs_for_jobs_locked(session, terminal_job_ids)
            reconcile_training_runs_in_session(session, terminal_job_ids)
        return resumes

    def _end_lease_locked(self, session: Session, job: Job, ended_at, now) -> None:
        """End a running job's lease and its resource claims at ``ended_at``.

        The job then reads exactly as a lease that ran out: the reaper closes
        it, or the claim path retries it if attempts remain, and the services
        it held are free for other jobs at once.
        """
        job.lease_expires_at = ended_at
        # An ended lease has no owner: a sleeping worker's passed lease is
        # different, and gets the reaper's grace instead of immediate reaping.
        job.lease_owner = None
        self._clear_passed_lease_grace(job.id)
        job.updated_at = now
        session.execute(
            update(ResourceClaim)
            .where(ResourceClaim.job_id == job.id, ResourceClaim.expires_at > ended_at)
            .values(expires_at=ended_at)
        )

    def end_leases_held_by(self, worker_id: str) -> int:
        """End every lease in a starting worker's name.

        A new process holds no job, so these belong to an earlier process
        under the same id: the Manager restarts its workers under fixed ids,
        and the new process's liveness record would otherwise vouch for its
        predecessor's jobs for the whole lease. Worker ids must be unique
        among running processes, as the presence check at start warns.
        """
        with self.database.immediate_session() as session:
            now = utcnow()
            held = list(
                session.scalars(
                    select(Job).where(
                        Job.status.in_(("running", "cancel_requested")),
                        Job.lease_owner == worker_id,
                        Job.lease_expires_at > now,
                    )
                )
            )
            for job in held:
                self._end_lease_locked(session, job, now, now)
            return len(held)

    def end_abandoned_leases(
        self, worker_id: str, leases: Sequence[tuple[str, int]]
    ) -> None:
        """End the leases of jobs this worker gave up without recording why.

        A live worker's record would keep them for the whole lease; ending
        them lets the reaper close or retry them as a stopped worker's jobs.
        Only the exact lease each job was claimed under is ended.
        """
        with self.database.immediate_session() as session:
            now = utcnow()
            for job_id, lease_generation in leases:
                job = session.get(Job, job_id)
                if (
                    job is not None
                    and job.lease_owner == worker_id
                    and job.lease_generation == lease_generation
                    and job.status in ("running", "cancel_requested")
                    and job.lease_expires_at is not None
                    and as_utc(job.lease_expires_at) > now
                ):
                    self._end_lease_locked(session, job, now, now)

    def _resume_released_runs(self, run_ids: Sequence[str]) -> None:
        """Release the paused parents of reaped replacements, one write each.

        Each replacement keeps its baton until its own release commits. A
        release that fails (a review hold, a trashed session, an update in
        progress, a busy writer) leaves the parent paused and the baton set;
        ``_retry_unreleased_resumes`` tries it again while this process runs,
        and a restart's ``reconcile`` after that.
        """
        if not run_ids:
            return
        from .generation_scheduling import interrupted_run_id, release_interrupted_run

        failed = False
        for run_id in run_ids:
            try:
                with self.database.immediate_session() as session:
                    child = session.get(GenerationRun, run_id)
                    if (
                        child is not None
                        and child.resume_source_on_completion
                        and child.status not in self.GENERATION_ACTIVE_STATUSES
                    ):
                        source_id = interrupted_run_id(child)
                        source = session.get(GenerationRun, source_id) if source_id else None
                        was_pausing = source is not None and source.status == "pausing"
                        release_interrupted_run(session, self, child)
                        if (
                            was_pausing
                            and source is not None
                            and source.status != "pausing"
                            and source.job_id
                        ):
                            # The child's terminal event committed earlier, so
                            # nothing else tells a view the parent runs again.
                            self._event(session, source.job_id, "job.progress")
            except Exception:
                failed = True
                with self._unreleased_lock:
                    first = run_id not in self._unreleased_resumes
                    self._unreleased_resumes.add(run_id)
                logger.log(
                    logging.WARNING if first else logging.DEBUG,
                    "Could not release the paused parent of generation run %s; "
                    "it stays paused and is tried again.",
                    run_id,
                    exc_info=True,
                )
            else:
                with self._unreleased_lock:
                    self._unreleased_resumes.discard(run_id)
        with self._unreleased_lock:
            if failed:
                self._unreleased_retry_at = (
                    time.monotonic() + self._unreleased_retry_seconds
                )
                self._unreleased_retry_seconds = min(
                    self._unreleased_retry_seconds * 2,
                    UNRELEASED_RESUME_RETRY_MAX_SECONDS,
                )
            elif not self._unreleased_resumes:
                self._unreleased_retry_seconds = UNRELEASED_RESUME_RETRY_SECONDS

    def _collect_unreleased_resumes(self) -> None:
        """Release paused parents of finished replacements found in the database.

        No queue transition releases a parent inside its own transaction: a
        hold or a busy writer would otherwise roll back the terminal job and
        block the queue. This runs on the worker's claim, so it also covers a
        cancellation from the API process and a release that failed after a
        regeneration.
        """

        with self.database.session() as session:
            ids = list(session.scalars(
                select(GenerationRun.id).where(
                    GenerationRun.resume_source_on_completion.is_(True),
                    GenerationRun.status.not_in(self.GENERATION_ACTIVE_STATUSES),
                )
            ))
        with self._unreleased_lock:
            self._unreleased_resumes.update(ids)
        self._retry_unreleased_resumes()

    def _retry_unreleased_resumes(self) -> None:
        """Try again the parent releases that failed in this process, when due."""
        with self._unreleased_lock:
            if (
                not self._unreleased_resumes
                or time.monotonic() < self._unreleased_retry_at
            ):
                return
            due = sorted(self._unreleased_resumes)
        self._resume_released_runs(due)

    @staticmethod
    def _is_generation_owner(run: GenerationRun, job: Job) -> bool:
        if job.kind not in GENERATION_RUN_OWNER_JOB_KINDS:
            return False
        payload = job.payload_json if isinstance(job.payload_json, dict) else {}
        root_id = str(payload.get("generation_run_id") or "")
        if job.kind == "generation.run":
            return bool(job.session_id == run.session_id and root_id == run.id)
        if job.kind in {"outputs.refresh", "workflow.continue"}:
            return bool(job.session_id == run.session_id and run.job_id == job.id)
        if job.kind == "generation.repair-existing":
            snapshot = (
                run.settings_snapshot_json
                if isinstance(run.settings_snapshot_json, dict)
                else {}
            )
            return bool(
                job.session_id == run.session_id
                and run.job_id == job.id
                and root_id
                and run.id != root_id
                and run.source_generation_run_id is not None
                and snapshot.get(EARLY_REPAIR_MARKER_KEY) == root_id
            )
        return False

    def _apply_generation_job_status(
        self,
        run: GenerationRun,
        job: Job,
    ) -> bool:
        """Project one safely linked terminal job onto its generation run."""

        status = self.GENERATION_JOB_TERMINAL_STATUS.get(str(job.status or ""))
        if status is None or not self._is_generation_owner(run, job):
            return False
        if job.kind in {"generation.repair-existing", "workflow.continue"} and status == "completed":
            # A successful repair worker or workflow finalizes each run it
            # owns itself. A terminal queue success cannot fabricate missing
            # audio for a run that is still queued or running; fail that
            # orphan instead.
            status = "failed"
        if (
            job.kind in {"generation.run", "workflow.continue"}
            and str(job.status or "") == "failed"
        ):
            # The optional second pass runs inside the generation job after the
            # first pass finished. Losing that job (dead worker, expired lease)
            # says nothing about the finished audio, so the first pass's own
            # status stands instead of a failure. A cancellation stays one.
            # A run the second pass staged under the same job earned nothing yet.
            result = job.result_json if isinstance(job.result_json, dict) else {}
            first_pass = result.get("first_pass_status")
            if (
                isinstance(first_pass, str)
                and first_pass
                and (
                    job.kind == "generation.run"
                    or result.get("first_pass_run_id") == run.id
                )
            ):
                status = first_pass
        run.status = status
        run.cancel_requested = False
        run.pause_requested = False
        run.updated_at = utcnow()
        return True

    def _reconcile_generation_run_for_job_locked(
        self,
        session: Session,
        job: Job,
    ) -> list[str]:
        """Reconcile only the domain record owned by a normal job transition."""

        resumes: list[str] = []
        if job.kind == "generation.repair-existing":
            # A post-run repair job owns the children it staged, not the
            # completed root named in its payload. Close every unfinished
            # child so a failure or cancellation cannot leave one queued.
            children = session.scalars(
                select(GenerationRun).where(
                    GenerationRun.job_id == job.id,
                    GenerationRun.status.in_(self.GENERATION_ACTIVE_STATUSES),
                )
            ).all()
            for child in children:
                self._apply_generation_job_status(child, job)
            return resumes
        if job.kind in {"outputs.refresh", "workflow.continue"}:
            runs = session.scalars(
                select(GenerationRun).where(
                    GenerationRun.job_id == job.id,
                    GenerationRun.status.in_(self.GENERATION_ACTIVE_STATUSES),
                )
            ).all()
            for run in runs:
                self._apply_generation_job_status(run, job)
            return resumes
        if job.kind != "generation.run":
            return resumes
        run_id = str(
            (job.payload_json or {}).get("generation_run_id")
            if isinstance(job.payload_json, dict)
            else ""
        )
        if not run_id:
            return resumes
        run = session.scalar(
            select(GenerationRun).where(
                GenerationRun.id == run_id,
                GenerationRun.job_id == job.id,
                GenerationRun.status.in_(self.GENERATION_ACTIVE_STATUSES),
            )
        )
        if run is not None:
            self._reconcile_generation_job_locked(session, run, job, resumes)
        return resumes

    def _reconcile_generation_job_locked(
        self,
        session: Session,
        run: GenerationRun,
        job: Job,
        resumes: list[str],
    ) -> bool:
        """Project one terminal job onto its run; leave any parent release for later.

        The normal terminal path and the reaper share this, so a replacement
        whose worker died hands its paused parent back as a failure of the
        replacement does. Its id is appended to ``resumes`` and its baton stays
        set until the worker's claim releases the parent in its own transaction.
        """

        transitioned = self._apply_generation_job_status(run, job)
        if (
            transitioned
            and job.kind == "generation.run"
            and run.resume_source_on_completion
        ):
            resumes.append(run.id)
        return transitioned

    def _reconcile_generation_runs_for_jobs_locked(
        self,
        session: Session,
        job_ids: list[str],
        resumes: list[str],
    ) -> None:
        """Bulk-project a small set of terminal job transitions.

        Replacements whose paused parent must be released are appended to
        ``resumes`` for the caller to release after commit.
        """

        if not job_ids:
            return
        pairs = session.execute(
            select(GenerationRun, Job)
            .join(Job, GenerationRun.job_id == Job.id)
            .where(
                GenerationRun.job_id.in_(job_ids),
                GenerationRun.status.in_(self.GENERATION_ACTIVE_STATUSES),
            )
        ).all()
        for run, job in pairs:
            self._reconcile_generation_job_locked(session, run, job, resumes)

    def _repair_generation_runs_locked(self, session: Session) -> None:
        """One startup repair for terminal jobs and every broken job link.

        Normal reads remain lock-free.  The outer join intentionally detects
        both NULL job IDs and dangling non-NULL IDs left by old databases or a
        partially restored backup.
        """

        pairs = session.execute(
            select(GenerationRun, Job)
            .outerjoin(Job, GenerationRun.job_id == Job.id)
            .where(GenerationRun.status.in_(self.GENERATION_ACTIVE_STATUSES))
        ).all()
        repaired_at = utcnow()
        for run, job in pairs:
            if job is None:
                run.status = (
                    "canceled" if run.status == "cancel_requested" else "failed"
                )
                run.cancel_requested = False
                run.pause_requested = False
                run.updated_at = repaired_at
                continue
            if self._apply_generation_job_status(run, job):
                continue
            if not self._is_generation_owner(run, job):
                # A non-generation job (or a mismatched session/payload) can
                # never drive this run. Keeping it active would strand the UI.
                run.status = "failed"
                run.cancel_requested = False
                run.pause_requested = False
                run.updated_at = repaired_at

    @staticmethod
    def _is_agent_run_owner(run: AgentRun, job: Job) -> bool:
        return bool(
            run.job_id == job.id
            and (job.session_id is None or job.session_id == run.session_id)
        )

    def _apply_agent_job_status(self, run: AgentRun, job: Job) -> bool:
        """Project a terminal job onto an unfinished durable agent run."""

        status = self.AGENT_JOB_TERMINAL_STATUS.get(str(job.status or ""))
        if status is None or not self._is_agent_run_owner(run, job):
            return False
        run.status = status
        if status == "failed" and not run.error_message:
            run.error_message = (
                job.error_message
                or "The job ended before the agentic operation was finalized."
            )
        run.updated_at = utcnow()
        return True

    def _reconcile_agent_runs_for_jobs_locked(
        self,
        session: Session,
        job_ids: list[str],
    ) -> None:
        if not job_ids:
            return
        pairs = session.execute(
            select(AgentRun, Job)
            .join(Job, AgentRun.job_id == Job.id)
            .where(
                AgentRun.job_id.in_(job_ids),
                AgentRun.status.in_(self.AGENT_RUN_ACTIVE_STATUSES),
            )
        ).all()
        for run, job in pairs:
            self._apply_agent_job_status(run, job)

    def _repair_agent_runs_locked(self, session: Session) -> None:
        """Make interrupted checkpoints resumable after a process crash."""

        pairs = session.execute(
            select(AgentRun, Job)
            .outerjoin(Job, AgentRun.job_id == Job.id)
            .where(AgentRun.status.in_(self.AGENT_RUN_ACTIVE_STATUSES))
        ).all()
        repaired_at = utcnow()
        for run, job in pairs:
            if job is None:
                run.status = "interrupted"
                run.error_message = (
                    run.error_message
                    or "The owning job disappeared before this operation completed."
                )
                run.updated_at = repaired_at
                continue
            if self._apply_agent_job_status(run, job):
                continue
            if not self._is_agent_run_owner(run, job):
                run.status = "failed"
                run.error_message = (
                    run.error_message
                    or "The operation was linked to a job from another session."
                )
                run.updated_at = repaired_at

    def reconcile(self) -> None:
        """Run the serialized startup repair once before serving requests."""

        self._unreleased_scan_at = time.monotonic()
        with self.database.immediate_session() as session:
            resumes = self._reconcile_stale_locked(session)
            self._repair_generation_runs_locked(session)
            self._repair_agent_runs_locked(session)
            reconcile_training_runs_in_session(session)
            # A release that failed after an earlier reaper pass left its
            # baton on a finished replacement: try it again.
            resumes.extend(
                run_id
                for run_id in session.scalars(
                    select(GenerationRun.id).where(
                        GenerationRun.resume_source_on_completion.is_(True),
                        GenerationRun.status.not_in(self.GENERATION_ACTIVE_STATUSES),
                    )
                )
                if run_id not in resumes
            )
        self._resume_released_runs(resumes)

    def _reconcile_stale(self) -> None:
        """Serialize the uncommon stale-job transition without locking normal reads.

        A read that finds the writer busy goes on without it: the next one, or
        the worker's own claim, ends the stale job.
        """
        self._retry_unreleased_resumes()
        now = utcnow()
        with self.database.session() as session:
            # The liveness filter runs in this read, before any writer is
            # taken: a live worker that merely missed a beat must not make
            # every job list and read queue behind the reaper's write lock.
            if not self._stale_job_ids(session, now):
                return
        try:
            with self.database.immediate_session(
                busy_timeout_ms=HEARTBEAT_WRITE_TIMEOUT_MS
            ) as session:
                resumes = self._reconcile_stale_locked(session)
        except Exception as error:
            if not is_sqlite_busy(error):
                raise
            return
        self._resume_released_runs(resumes)

    def enqueue(
        self,
        kind: str,
        payload: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        workflow_run_id: str | None = None,
        max_attempts: int = 1,
        resource_keys: list[str] | None = None,
        workspace_id: str | None = None,
        project_id: str | None = None,
    ) -> Job:
        with self.database.session() as session:
            job = self.enqueue_in_session(
                session,
                kind,
                payload,
                session_id=session_id,
                workflow_run_id=workflow_run_id,
                max_attempts=max_attempts,
                resource_keys=resource_keys,
                workspace_id=workspace_id,
                project_id=project_id,
            )
            session.flush()
            session.expunge(job)
            return job

    def enqueue_in_session(
        self,
        session: Session,
        kind: str,
        payload: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        workflow_run_id: str | None = None,
        max_attempts: int = 1,
        resource_keys: list[str] | None = None,
        workspace_id: str | None = None,
        project_id: str | None = None,
    ) -> Job:
        """Enqueue within a caller-owned transaction without committing it."""

        try:
            # Flush caller-owned roots, then acquire the writer even when that
            # flush had nothing to write. Resolve current authority only after
            # this fence, without inserting a temporarily unscoped job.
            session.flush()
            session.execute(
                update(Job).where(false()).values(id=Job.id),
                execution_options={"synchronize_session": False},
            )
            actor = current_execution_actor.get()
            if actor is None and _request_principal_without_actor():
                # An authenticated HTTP principal always binds an execution
                # actor. Losing it here would create an unattributed job while
                # authorization already succeeded, so reject before the insert.
                raise AccessDenied()
            actor_record = None
            if actor is not None:
                actor_record = actor_to_storage(actor)
                if actor_record is None:
                    raise ValueError("The current execution actor is invalid.")
            privileged_scopes = PRIVILEGED_JOB_SCOPES.get(kind)
            try:
                if privileged_scopes is not None:
                    require_execution_actor_in_session(
                        session,
                        actor,
                        required_scopes=privileged_scopes,
                        require_admin=True,
                        allow_host=True,
                    )
                elif actor is not None:
                    require_execution_actor_in_session(session, actor, allow_host=True)
            except PermissionError:
                if privileged_scopes is not None:
                    raise AdministratorRequired() from None
                raise
            ownership = job_creation_ownership(
                session,
                session_id=session_id,
                project_id=project_id,
                workspace_id=workspace_id,
            )
            job = Job(
                kind=kind,
                payload_json=payload or {},
                # Other quick work is marked by whoever knows how much it asks.
                quick=kind == "text.prepare",
                session_id=session_id,
                workflow_run_id=workflow_run_id,
                workspace_id=ownership.workspace_id,
                project_id=ownership.project_id,
                max_attempts=max(1, int(max_attempts)),
                resource_keys_json=sorted(
                    {
                        _canonical_tts_resource_key(str(key))
                        for key in (resource_keys or [])
                        if str(key).strip()
                    }
                ),
            )
            session.add(job)
            session.flush()
            if actor_record is not None:
                session.add(JobActorRecord(job_id=job.id, **actor_record))
            # Check after acquiring the SQLite writer lock, so an older read
            # cannot submit work after a purge has claimed the session.
            if session_id:
                owner = session.get(SessionRecord, session_id, populate_existing=True)
                if owner is None or owner.trashed_at is not None or owner.status == "purging":
                    raise ValueError(
                        "Restore the session before starting work; permanent deletion cannot be resumed as a session."
                    )
                require_job_allowed_under_review_holds(
                    session, session_id, kind, payload or {}
                )
            # The flush has acquired the app SQLite writer transaction.  The
            # manager guard must run before the queue event and return so a busy
            # check raises into the caller's transaction and removes this job.
            ensure_app_job_allowed(self.database.path)
            self._event(
                session,
                job.id,
                "job.queued",
                {"kind": kind, "session_id": session_id},
            )
            session.flush()
        except Exception:
            # Admission shares the caller's transaction.  A rejected enqueue
            # must also undo the domain work that led to it, so a caller cannot
            # catch the error and commit a partial, unscoped job or its inputs.
            session.rollback()
            raise
        return job

    @staticmethod
    def _live_claim_filter() -> ColumnElement[bool]:
        """Claims owned by the exact job lease, with no clock check."""

        return and_(
            Job.status.in_(OWNED_JOB_STATUSES),
            Job.lease_owner == ResourceClaim.lease_owner,
            Job.lease_generation == ResourceClaim.lease_generation,
            Job.lease_expires_at.is_not(None),
        )

    def acquire_resources(
        self,
        job_id: str,
        worker_id: str,
        keys: list[str],
        *,
        lease_generation: int,
        lease_seconds: int = WORKER_LEASE_SECONDS,
    ) -> bool:
        normalized_keys = sorted(
            {_canonical_tts_resource_key(str(key).strip()) for key in keys if str(key).strip()}
        )
        with self.database.immediate_session() as session:
            now = utcnow()
            expires = now + timedelta(seconds=max(5, lease_seconds))
            job = session.get(Job, job_id, populate_existing=True)
            if not self._owns_lease(job, worker_id, lease_generation):
                return False
            if not normalized_keys:
                return True
            live_claim = self._live_claim_filter()
            conflict = session.scalar(
                select(ResourceClaim.resource_key)
                .join(Job, Job.id == ResourceClaim.job_id)
                .where(
                    ResourceClaim.resource_key.in_(normalized_keys),
                    ResourceClaim.job_id != job_id,
                    live_claim,
                )
                .limit(1)
            )
            if conflict is not None:
                return False
            alias_filters = []
            if any(key.startswith("service:tts:") for key in normalized_keys):
                alias_filters.append(ResourceClaim.resource_key.like("service:tts:%"))
            if any(key.startswith("gpu:") for key in normalized_keys):
                alias_filters.append(ResourceClaim.resource_key.like("gpu:%"))
            if alias_filters:
                # Match legacy spellings without rewriting an active lease.
                identities = {canonical_resource_key(key) for key in normalized_keys}
                legacy_keys = session.scalars(
                    select(ResourceClaim.resource_key)
                    .join(Job, Job.id == ResourceClaim.job_id)
                    .where(
                        or_(*alias_filters),
                        ResourceClaim.job_id != job_id,
                        live_claim,
                    )
                )
                if any(canonical_resource_key(key) in identities for key in legacy_keys):
                    return False
            claims = {
                claim.resource_key: claim
                for claim in session.scalars(
                    select(ResourceClaim).where(ResourceClaim.resource_key.in_(normalized_keys))
                ).all()
            }
            for key in normalized_keys:
                claim = claims.get(key)
                if claim is None:
                    session.add(
                        ResourceClaim(
                            resource_key=key,
                            job_id=job_id,
                            lease_owner=worker_id,
                            lease_generation=lease_generation,
                            expires_at=expires,
                        )
                    )
                else:
                    claim.job_id = job_id
                    claim.lease_owner = worker_id
                    claim.lease_generation = lease_generation
                    claim.expires_at = expires
            return True

    def heartbeat_resources(
        self,
        job_id: str,
        worker_id: str,
        *,
        lease_generation: int,
        lease_seconds: int = WORKER_LEASE_SECONDS,
        expected_keys: Sequence[str] | None = None,
    ) -> bool:
        with self.database.immediate_session(
            busy_timeout_ms=HEARTBEAT_WRITE_TIMEOUT_MS, durable=False
        ) as session:
            now = utcnow()
            renewed_keys = list(session.scalars(
                update(ResourceClaim)
                .where(
                    ResourceClaim.job_id == job_id,
                    ResourceClaim.lease_owner == worker_id,
                    ResourceClaim.lease_generation == lease_generation,
                    select(Job.id)
                    .where(
                        Job.id == job_id,
                        job_lease_owned_filter(worker_id, lease_generation),
                    )
                    .exists(),
                )
                .values(expires_at=now + timedelta(seconds=max(5, lease_seconds)))
                .returning(ResourceClaim.resource_key)
            ))
            if expected_keys is None:
                return bool(renewed_keys)
            required = {canonical_resource_key(str(key)) for key in expected_keys if str(key).strip()}
            renewed = {canonical_resource_key(str(key)) for key in renewed_keys}
            return required.issubset(renewed)

    def release_resources(
        self,
        job_id: str,
        worker_id: str,
        *,
        lease_generation: int,
    ) -> None:
        with self.database.session() as session:
            self._release_claims_locked(session, job_id, worker_id, lease_generation)

    @staticmethod
    def _release_claims_locked(
        session: Session, job_id: str, worker_id: str | None, lease_generation: int
    ) -> None:
        """Free the services one attempt held, never a newer attempt's.

        The owned terminal writes call this too, so a worker whose own release
        fails afterwards does not hold the services for the rest of the lease.
        """
        if worker_id is None:
            return
        session.execute(
            delete(ResourceClaim).where(
                ResourceClaim.job_id == job_id,
                ResourceClaim.lease_owner == worker_id,
                ResourceClaim.lease_generation == lease_generation,
            )
        )

    def defer_for_resources(
        self,
        job_id: str,
        worker_id: str,
        *,
        lease_generation: int,
        retry_delay_seconds: float | None = None,
    ) -> bool:
        with self.database.immediate_session() as session:
            job = session.get(Job, job_id)
            if not self._owns_lease(
                job, worker_id, lease_generation, statuses=frozenset({"running"})
            ):
                return False
            delay = (
                random.uniform(0.05, 0.5)
                if retry_delay_seconds is None
                else max(0.01, min(float(retry_delay_seconds), 2.0))
            )
            now = utcnow()
            job.status = "queued"
            job.lease_owner = None
            job.lease_expires_at = None
            job.attempts = max(0, job.attempts - 1)
            job.available_at = now + timedelta(seconds=delay)
            # A deferred job is queued, not started: it was claimed only to
            # discover that its resources were busy. Keeping the first claim's
            # started_at made several waiters look like they began together.
            job.started_at = None
            job.progress_state_json = None
            job.updated_at = now
            self._event(
                session,
                job.id,
                "job.waiting_for_resource",
                {
                    "resources": job.resource_keys_json,
                    "retry_after_ms": round(delay * 1000),
                },
            )
            return True

    def defer_for_storage(
        self,
        job_id: str,
        worker_id: str,
        *,
        lease_generation: int,
        detail: str,
        retry_delay_seconds: float = 60.0,
    ) -> bool:
        delay = float(retry_delay_seconds)
        if not math.isfinite(delay):
            raise ValueError("Storage retry delay must be finite.")
        delay = max(1.0, min(delay, 300.0))
        safe_detail = self.secret_redactor.redact(detail)

        def defer(session: Session) -> bool:
            # The caller has already acquired BEGIN IMMEDIATE, so this time
            # and the lease check fence the exact claim that is being released.
            now = utcnow()
            job = session.get(Job, job_id, populate_existing=True)
            if not self._owns_lease(
                job, worker_id, lease_generation, statuses=frozenset({"running"})
            ):
                return False

            job.status = "queued"
            job.lease_owner = None
            job.lease_expires_at = None
            job.attempts = max(0, job.attempts - 1)
            job.available_at = now + timedelta(seconds=delay)
            job.started_at = None
            job.progress_state_json = None
            job.error_code = "storage_pressure"
            job.error_message = safe_detail
            job.progress_detail = safe_detail
            job.updated_at = now
            self._event(
                session,
                job.id,
                "job.waiting_for_storage",
                {"detail": safe_detail, "retry_after_ms": round(delay * 1000)},
            )
            return True

        with self.database.immediate_session() as session:
            return defer(session)

    def list(
        self, limit: int = 100, *, session_id: str | None = None, kind: str | None = None
    ) -> list[Job]:
        self._reconcile_stale()
        statement = select(Job)
        if session_id is not None:
            statement = statement.where(Job.session_id == session_id)
        if kind is not None:
            statement = statement.where(Job.kind == kind)
        with self.database.session() as session:
            jobs = list(
                session.scalars(
                    statement
                    .order_by(Job.created_at.desc())
                    .limit(max(1, min(limit, 500)))
                ).all()
            )
            for job in jobs:
                session.expunge(job)
            return jobs

    def get(self, job_id: str) -> Job:
        self._reconcile_stale()
        with self.database.session() as session:
            job = session.get(Job, job_id)
            if job is None:
                raise KeyError(job_id)
            session.expunge(job)
            return job

    def waiting_for_jobs_in_session(
        self, session: Session, records: list[Job], *,
        visibility: ColumnElement[bool] | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Select blockers in the caller's unit, optionally intersecting its policy."""
        keys_by_waiter: dict[str, Sequence[str]] = {}
        for record in records:
            if record.status != "queued":
                continue
            raw_keys = record.resource_keys_json
            if isinstance(raw_keys, list):
                keys_by_waiter[record.id] = raw_keys
        return self.blockers_for_waiters(session, keys_by_waiter, visibility=visibility)

    def blockers_for_waiters(
        self,
        session: Session,
        keys_by_waiter: dict[str, Sequence[str]],
        *,
        visibility: ColumnElement[bool] | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Resolve live holders for already-read waiter resource keys.

        Callers that must not load raw job columns (the bounded work list) read
        the keys in their own projection query and share this rule.
        """
        waiters_by_resource: dict[str, list[str]] = {}
        for waiter_id, raw_keys in keys_by_waiter.items():
            keys = {
                canonical_resource_key(str(key))
                for key in raw_keys
                if isinstance(key, str) and key.strip()
            }
            if not keys:
                continue
            for key in keys:
                waiters_by_resource.setdefault(key, []).append(waiter_id)

        if not waiters_by_resource:
            return {}

        requested_keys = set(waiters_by_resource)
        resource_filter = ResourceClaim.resource_key.in_(requested_keys)
        if any(key.startswith("service:tts:") for key in requested_keys):
            # Older workers can still hold an alias spelling of a TTS service.
            resource_filter = or_(
                resource_filter,
                ResourceClaim.resource_key.like("service:tts:%"),
            )
        if any(key.startswith("gpu:") for key in requested_keys):
            resource_filter = or_(resource_filter, ResourceClaim.resource_key.like("gpu:%"))

        waiting_for: dict[str, dict[str, Any]] = {}
        statement = (
            select(ResourceClaim, Job)
            .join(Job, Job.id == ResourceClaim.job_id)
            .where(
                resource_filter,
                self._live_claim_filter(),
                Job.kind != "transcription.quick",
                ~select(QuickTranscription.id)
                .where(QuickTranscription.job_id == Job.id)
                .exists(),
            )
            .order_by(Job.created_at.asc(), Job.id.asc(), ResourceClaim.resource_key.asc())
        )
        if visibility is not None:
            statement = statement.where(visibility)
        with session.no_autoflush:
            claims = session.execute(statement).all()
        for claim, blocker in claims:
            resource_key = canonical_resource_key(claim.resource_key)
            for waiter_id in waiters_by_resource.get(resource_key, ()):
                if waiter_id == blocker.id or waiter_id in waiting_for:
                    continue
                waiting_for[waiter_id] = {
                    "id": blocker.id,
                    "kind": blocker.kind,
                    "session_id": blocker.session_id,
                    "progress_detail": blocker.progress_detail,
                    "resource": resource_key,
                }
        return waiting_for

    def _next_claimable_job_id(
        self, session: Session, now, kinds: frozenset[str] | None = None,
    ) -> str | None:
        """Skip occupied resources without spending attempts or rewriting waiters."""
        beside = SESSION_BESIDE_JOB_KINDS
        # A job may run beside a different job in its session only when the
        # session fence below lets it through: another running job of the same
        # beside set still serialises it.
        running = aliased(Job)
        session_blocker = (
            select(running.id)
            .where(
                running.session_id == Job.session_id,
                running.id != Job.id,
                running.status.in_(OWNED_JOB_STATUSES),
                running.lease_expires_at.is_not(None),
                or_(Job.kind.not_in(beside), running.kind.in_(beside)),
            )
            .correlate(Job)
            .exists()
        )
        statement = (
            select(Job.id, Job.resource_keys_json)
            .where(
                or_(
                    self._available_filter(now),
                    # Only what the reconciliation has put back: a passed
                    # lease alone may belong to a sleeping owner, and a
                    # cancelled job is never started again.
                    and_(
                        Job.status == "running",
                        Job.lease_owner.is_(None),
                        Job.lease_expires_at.is_not(None),
                        Job.lease_expires_at <= now,
                    ),
                ),
                or_(Job.session_id.is_(None), ~session_blocker),
                Job.attempts < Job.max_attempts,
            )
        )
        if kinds is None:
            # ``queue_positions`` counts by the same order. A job that is
            # running is never interrupted.
            statement = statement.order_by(_main_claim_rank(now))
        statement = statement.order_by(Job.created_at.asc(), Job.id.asc())
        if kinds is not None:
            statement = statement.where(Job.kind.in_(kinds), _delivery_session_fence())
        occupied: dict[str, set[str]] = {}
        for key, owner_job_id in session.execute(
            select(ResourceClaim.resource_key, ResourceClaim.job_id)
            .join(Job, Job.id == ResourceClaim.job_id)
            .where(self._live_claim_filter())
        ):
            occupied.setdefault(canonical_resource_key(key), set()).add(owner_job_id)
        if not occupied:
            return session.scalar(statement.limit(1))
        candidates = session.execute(statement.execution_options(yield_per=128))
        try:
            for job_id, keys in candidates:
                if all(
                    occupied.get(canonical_resource_key(str(key)), set())
                    .issubset({job_id})
                    for key in (keys or [])
                ):
                    return job_id
        finally:
            candidates.close()
        return None

    def queue_positions(
        self, session: Session, job_ids: Collection[str]
    ) -> dict[str, int]:
        """Each of these jobs' place in its lane's claim order, 1 being next.

        Counted over the whole queue: the jobs its lane would consider that
        order before it, whether or not it can be claimed itself yet.
        """

        if not job_ids:
            return {}
        now = utcnow()
        delivery = Job.kind.in_(DELIVERY_LANE_JOB_KINDS)
        candidate = and_(
            self._available_filter(now),
            Job.attempts < Job.max_attempts,
            or_(~delivery, _delivery_session_fence()),
        )
        ahead = func.coalesce(
            func.sum(case((candidate, 1), else_=0)).over(
                partition_by=delivery,
                order_by=(
                    case((delivery, 0), else_=_main_claim_rank(now)),
                    Job.created_at,
                    Job.id,
                ),
                rows=(None, -1),
            ),
            0,
        )
        ranked = (
            select(Job.id.label("id"), ahead.label("ahead"))
            .where(Job.status == "queued", or_(candidate, Job.id.in_(job_ids)))
            .subquery()
        )
        return {
            row.id: 1 + int(row.ahead)
            for row in session.execute(
                select(ranked.c.id, ranked.c.ahead).where(ranked.c.id.in_(job_ids))
            )
        }

    def claim(
        self, worker_id: str, lease_seconds: int = WORKER_LEASE_SECONDS,
        *, kinds: Collection[str] | None = None,
    ) -> Job | None:
        """Lease the next runnable job, limited to ``kinds`` when given.

        Without ``kinds`` quick jobs go first; with them, the oldest.
        """
        kind_filter = frozenset(kinds) if kinds is not None else None
        # A worker's own polls release paused parents left by finished
        # replacements (including API-process cancellations). Throttle the
        # database look so an ordinary empty claim does not add a read on
        # every poll; reconcile() at startup checks immediately.
        if time.monotonic() - self._unreleased_scan_at >= 2.0:
            self._unreleased_scan_at = time.monotonic()
            self._collect_unreleased_resumes()
        else:
            self._retry_unreleased_resumes()
        now = utcnow()
        with self.database.session() as session:
            # One read answers whether there is anything to do at all: queued
            # work, or a running job that may have lost its owner.
            first = session.execute(
                select(
                    Job.id, Job.status, Job.lease_owner,
                    Job.lease_generation, Job.lease_expires_at,
                )
                .where(
                    or_(
                        self._available_filter(now),
                        self._stale_candidate_filter(now),
                    )
                )
                .limit(1)
            ).first()
            if first is None:
                return None
            if first[1] != "queued" and not self._stale_ids_among(
                [(first[0], first[2], first[3], first[4])], now
            ):
                # This candidate's owner is alive. Queued work may still exist
                # behind it, and another owner may still be gone.
                if (
                    session.scalar(
                        select(Job.id).where(self._available_filter(now)).limit(1)
                    )
                    is None
                    and not self._stale_job_ids(session, now)
                ):
                    return None
            potentially_available = self._next_claimable_job_id(session, now, kind_filter)
            if potentially_available is None:
                # Expired owners still need reconciliation even when their
                # resource claims temporarily hide all queued candidates.
                stale_ids = self._stale_job_ids(session, now, kind_filter)
                potentially_available = stale_ids[0] if stale_ids else None
        if potentially_available is None:
            return None
        resumes: list[str] = []
        with self.database.immediate_session() as session:
            job = self._claim_locked(
                session, worker_id, lease_seconds, kind_filter, resumes
            )
        self._resume_released_runs(resumes)
        return job

    def _claim_locked(
        self,
        session: Session,
        worker_id: str,
        lease_seconds: int,
        kind_filter: frozenset[str] | None,
        resumes: list[str],
    ) -> Job | None:
        """Reconcile, then lease the oldest runnable job, in one write."""
        now = utcnow()
        resumes.extend(self._reconcile_stale_locked(session, kind_filter))
        session.flush()
        while True:
            candidate_id = self._next_claimable_job_id(
                session, now, kind_filter
            )
            job = (
                session.get(Job, candidate_id)
                if candidate_id is not None
                else None
            )
            if job is None:
                return None
            if job.status == "queued" and job.session_id:
                try:
                    require_job_allowed_under_review_holds(
                        session,
                        job.session_id,
                        job.kind,
                        job.payload_json or {},
                    )
                except ReviewHoldActive as error:
                    self._fail_held_job_locked(
                        session, job, error.holds, now, resumes
                    )
                    session.flush()
                    continue
            break
        reclaimed = job.status == "running"
        if job.error_code == "storage_pressure":
            job.error_code = None
            job.error_message = None
            job.progress_detail = None
        job.status = "running"
        job.lease_owner = worker_id
        job.lease_expires_at = now + timedelta(seconds=max(5, lease_seconds))
        job.lease_generation = int(job.lease_generation or 0) + 1
        self._clear_passed_lease_grace(job.id)
        job.available_at = None
        job.attempts += 1
        job.started_at = job.started_at or now
        # One attempt's progress starts afresh: a later storage wait or
        # reclaim reports its own progress and detail from the beginning.
        job.progress = 0.0
        # Structured progress describes one attempt; a new one reports afresh
        # and measures its own pace from this moment, not the first claim.
        job.progress_state_json = {"attempt_started_at": now.isoformat()}
        job.updated_at = now
        self._event(
            session,
            job.id,
            "job.reclaimed" if reclaimed else "job.started",
            {
                "worker_id": worker_id,
                "lease_generation": job.lease_generation,
            },
        )
        session.flush()
        session.expunge(job)
        return job

    def heartbeat(
        self,
        job_id: str,
        worker_id: str,
        *,
        lease_generation: int,
        progress: float | None = None,
        detail: str | None = None,
        progress_state: dict[str, Any] | None | object = _UNSET,
        force_detail: bool = False,
        lease_seconds: int = WORKER_LEASE_SECONDS,
    ) -> bool:
        with self.database.immediate_session(
            busy_timeout_ms=HEARTBEAT_WRITE_TIMEOUT_MS, durable=False
        ) as session:
            now = utcnow()
            job = session.get(Job, job_id, populate_existing=True)
            if not self._owns_lease(job, worker_id, lease_generation):
                return False
            job.lease_expires_at = now + timedelta(seconds=max(5, lease_seconds))
            self._clear_passed_lease_grace(job_id)
            job.updated_at = now
            payload: dict[str, Any] = {}
            progress_was_current = True
            if progress is not None:
                requested_progress = max(0.0, min(1.0, float(progress)))
                # Concurrent child workers may finish close together. A late
                # callback from an earlier unit must never move the bar back.
                progress_was_current = requested_progress >= float(job.progress or 0.0)
                job.progress = max(float(job.progress or 0.0), requested_progress)
                payload["progress"] = job.progress
            if (detail is not None or force_detail) and (
                progress_was_current or force_detail
            ):
                # An explicit clear carries None: the retry suffix has expired.
                job.progress_detail = (
                    self.secret_redactor.redact(detail)
                    if detail is not None
                    else None
                )
                payload["detail"] = job.progress_detail
            if progress_state is not _UNSET:
                # Structured progress is replaced whole and carries no user
                # text, so it is written even when a late progress value lost.
                # The claim's attempt start is not a report: it survives every
                # structured write, even one that clears the rest.
                new_state = (
                    dict(progress_state) if isinstance(progress_state, dict) else None
                )
                attempt_started_at = (
                    job.progress_state_json.get("attempt_started_at")
                    if isinstance(job.progress_state_json, dict)
                    else None
                )
                if attempt_started_at is not None:
                    if new_state:
                        new_state.setdefault("attempt_started_at", attempt_started_at)
                    else:
                        new_state = {"attempt_started_at": attempt_started_at}
                job.progress_state_json = new_state
                payload["state"] = job.progress_state_json
            if payload:
                self._event(session, job.id, "job.progress", payload)
            return True

    def should_cancel(
        self,
        job_id: str,
        worker_id: str,
        *,
        lease_generation: int,
    ) -> bool:
        with self.database.session() as session:
            job = session.get(Job, job_id)
            return bool(
                job
                and job.lease_generation == lease_generation
                and job.status in {"cancel_requested", "canceled"}
                and (job.lease_owner in {None, worker_id})
            )

    def request_cancel_in_session(self, session: Session, job_id: str) -> Job:
        """Cancel a job and any safely linked generation child in one transaction."""

        job = session.get(Job, job_id)
        if job is None:
            raise KeyError(job_id)
        if job.kind == "maintenance.session_purge":
            target = (job.payload_json or {}).get("target_session_id")
            journal = session.get(SessionPurge, target) if isinstance(target, str) else None
            if journal is not None and journal.state in {"purging", "failed", "complete"}:
                raise ValueError("Session purge has claimed irreversible deletion and cannot be cancelled.")
        from .translation_projects import TRANSLATION_PROJECT_CREATE_JOB_KIND

        if (
            job.kind == TRANSLATION_PROJECT_CREATE_JOB_KIND
            and isinstance(job.payload_json, dict)
            and job.payload_json.get("committed_project_id")
        ):
            raise ValueError(
                "The translation project has already been created; this job can no longer be cancelled."
            )
        if job.status == "queued":
            job.status = "canceled"
            job.finished_at = utcnow()
            job.error_code = None
            job.error_message = None
            job.available_at = None
            job.progress_detail = None
            event_type = "job.canceled"
        elif job.status in {"running", "cancel_requested"}:
            # The lease owner must acknowledge cancellation.  Clearing its
            # lease here used to make that acknowledgement impossible and left
            # linked generation runs in cancel_requested forever.
            job.status = "cancel_requested"
            event_type = "job.cancel_requested"
        else:
            event_type = "job.cancel_ignored"
        job.updated_at = utcnow()
        self._event(session, job.id, event_type)
        self._reconcile_job_terminal_records_locked(session, job)
        if job.kind == "generation.admit" and isinstance(job.result_json, dict):
            marker = job.result_json
            run_id = str(marker.get("generation_run_id") or "")
            child_id = str(marker.get("job_id") or "")
            if run_id and child_id and job.session_id:
                run = session.get(GenerationRun, run_id)
                child = session.get(Job, child_id)
                if (
                    run is not None
                    and run.job_id == child_id
                    and run.session_id == job.session_id
                    and child is not None
                    and child.kind == "generation.run"
                    and child.session_id == job.session_id
                    and child.status in {"queued", "running", "cancel_requested"}
                    and isinstance(child.payload_json, dict)
                    and child.payload_json.get("generation_run_id") == run_id
                ):
                    self.request_cancel_in_session(session, child_id)
        session.flush()
        return job

    def request_cancel(self, job_id: str) -> Job:
        with self.database.immediate_session() as session:
            job = self.request_cancel_in_session(session, job_id)
            session.expunge(job)
            return job

    def complete(
        self,
        job_id: str,
        worker_id: str,
        result: dict[str, Any] | None = None,
        *,
        lease_generation: int,
        accept_expired_lease: bool = False,
    ) -> None:
        with self.database.immediate_session() as session:
            self.complete_in_session(
                session,
                job_id,
                worker_id,
                result,
                lease_generation=lease_generation,
                accept_expired_lease=accept_expired_lease,
            )

    def complete_in_session(
        self,
        session: Session,
        job_id: str,
        worker_id: str,
        result: dict[str, Any] | None = None,
        *,
        lease_generation: int,
        accept_expired_lease: bool = False,
    ) -> None:
        """Seal domain publication and terminal success in one caller writer.

        ``accept_expired_lease`` is for a worker whose handler finished while it
        held the lease and which then waited for the writer until the lease ran
        out. The job is still its own as long as the owner, the claim number and
        ``running`` are unchanged: a takeover, the reaper and a cancellation each
        change one of them, and none can do so inside this transaction.
        """
        job = session.get(Job, job_id, populate_existing=True)
        if job is None:
            raise RuntimeError("Job lease is no longer owned by this worker.")
        # A handler may have sealed its output atomically before returning to
        # Worker. This duplicate acknowledgement has no effects or new event.
        if (
            job.kind in _ATOMIC_COMPLETION_JOB_KINDS
            and job.status == "succeeded"
            and job.lease_generation == lease_generation
        ):
            if job.result_json == self.redact_diagnostic(result or {}):
                return
            raise RuntimeError("Job lease is no longer owned by this worker.")
        if not self._owns_lease(
            job, worker_id, lease_generation, statuses=frozenset({"running"})
        ):
            raise RuntimeError("Job lease is no longer owned by this worker.")
        safe_result = self.redact_diagnostic(result or {})
        self._release_claims_locked(session, job.id, worker_id, lease_generation)
        job.status = "succeeded"
        job.progress = 1.0
        job.result_json = safe_result
        job.error_code = None
        job.error_message = None
        retry_detail = f"Retry scheduled after attempt {job.attempts - 1} of {job.max_attempts}"
        if job.progress_detail == retry_detail:
            job.progress_detail = None
        job.lease_owner = None
        job.lease_expires_at = None
        finished_at = utcnow()
        job.finished_at = finished_at
        job.updated_at = finished_at
        self._event(
            session, job.id, "job.succeeded",
            public_copy_job_result(job.id) if job.kind == PROJECT_COPY_JOB_KIND else job.result_json,
        )
        self._reconcile_job_terminal_records_locked(session, job)

    def _finish_owned_cancellation_locked(self, session: Session, job: Job) -> None:
        """Seal an owned cancellation in the same writer transaction as its check."""
        now = utcnow()
        self._release_claims_locked(
            session, job.id, job.lease_owner, int(job.lease_generation or 0)
        )
        job.status = "canceled"
        job.lease_owner = None
        job.lease_expires_at = None
        job.finished_at = now
        job.updated_at = now
        self._event(session, job.id, "job.canceled")
        self._reconcile_job_terminal_records_locked(session, job)

    def fail(
        self,
        job_id: str,
        worker_id: str,
        code: str,
        message: str,
        *,
        lease_generation: int,
        trace: str | None = None,
        details: dict[str, Any] | None = None,
        accept_expired_lease: bool = False,
    ) -> bool:
        """End or retry an owned job; for an expired lease see ``complete_in_session``."""
        with self.database.immediate_session() as session:
            job = session.get(Job, job_id)
            # Cancellation can commit after Worker.should_cancel() but before
            # its failure acknowledgement. The cancellation must win, including
            # the linked generation run, rather than strand cancel_requested.
            if (
                job is not None
                and job.status == "cancel_requested"
                and self._owns_lease(job, worker_id, lease_generation)
            ):
                self._finish_owned_cancellation_locked(session, job)
                return True
            if not self._owns_lease(
                job, worker_id, lease_generation, statuses=frozenset({"running"})
            ):
                return False
            self._release_claims_locked(session, job.id, worker_id, lease_generation)
            retry = job.attempts < job.max_attempts
            job.status = "queued" if retry else "failed"
            if retry:
                job.progress_detail = f"Retry scheduled after attempt {job.attempts} of {job.max_attempts}"
            safe_code = self.secret_redactor.redact(code)
            safe_message = self.secret_redactor.redact(message)
            safe_trace = self.secret_redactor.redact(trace) if trace else ""
            job.error_code = safe_code
            job.error_message = safe_message
            safe_details = (
                self.redact_diagnostic(details)
                if isinstance(details, dict) and details
                else None
            )
            if safe_details is not None:
                job.result_json = safe_details
            job.lease_owner = None
            job.lease_expires_at = None
            job.finished_at = None if retry else utcnow()
            job.updated_at = utcnow()
            self._event(
                session,
                job.id,
                "job.retry_scheduled" if retry else "job.failed",
                {
                    "code": safe_code,
                    "message": safe_message,
                    "trace": safe_trace,
                    **({"details": safe_details} if safe_details is not None else {}),
                },
            )
            if not retry:
                self._reconcile_job_terminal_records_locked(session, job)
            else:
                # Handlers persist their own failure before the queue schedules
                # another attempt. Keep the run non-resumable while that retry
                # is already pending, then the next handler invocation will
                # restore its accepted checkpoints.
                session.execute(
                    update(AgentRun)
                    .where(
                        AgentRun.job_id == job.id,
                        AgentRun.status.in_(
                            (*self.AGENT_RUN_ACTIVE_STATUSES, "failed", "interrupted")
                        ),
                    )
                    .values(status="retrying", updated_at=utcnow())
                )
            return True

    def cancel_owned(
        self,
        job_id: str,
        worker_id: str,
        *,
        lease_generation: int,
        accept_expired_lease: bool = False,
    ) -> bool:
        with self.database.immediate_session() as session:
            job = session.get(Job, job_id)
            if not self._owns_lease(job, worker_id, lease_generation) or job.status not in {
                "running",
                "cancel_requested",
            }:
                return False
            self._finish_owned_cancellation_locked(session, job)
            return True

    def events_for(self, job_id: str, limit: int = 1000) -> list[JobEvent]:
        with self.database.session() as session:
            if session.get(Job, job_id) is None:
                raise KeyError(job_id)
            events = list(
                session.scalars(
                    select(JobEvent)
                    .where(JobEvent.job_id == job_id)
                    .order_by(JobEvent.id.desc())
                    .limit(max(1, min(int(limit), 5000)))
                ).all()
            )
            events.reverse()
            for event in events:
                session.expunge(event)
            return events


_JOB_LOG_CAPTURE_LOCK = threading.Lock()
_job_log_capture_count = 0
_job_log_previous_level = logging.NOTSET
_job_log_managed_level = False


@contextmanager
def _capture_job_logs(handler: logging.Handler) -> Iterator[None]:
    """Share root INFO admission and restore it only after the last capture."""
    global _job_log_capture_count, _job_log_previous_level, _job_log_managed_level
    root = logging.getLogger()
    with _JOB_LOG_CAPTURE_LOCK:
        if _job_log_capture_count == 0:
            _job_log_previous_level = root.level
            configure_service_logging(min(root.level, logging.INFO))
            _job_log_managed_level = _job_log_previous_level > logging.INFO
            if _job_log_managed_level:
                root.setLevel(logging.INFO)
        _job_log_capture_count += 1
        root.addHandler(handler)
    try:
        yield
    finally:
        with _JOB_LOG_CAPTURE_LOCK:
            root.removeHandler(handler)
            _job_log_capture_count -= 1
            if _job_log_capture_count == 0:
                # Respect an external level change made during capture.
                if _job_log_managed_level and root.level == logging.INFO:
                    root.setLevel(_job_log_previous_level)
                _job_log_managed_level = False


@dataclass(frozen=True, slots=True)
class _PendingJobLog:
    level: str
    message: str
    logger: str
    trace: str
    emitted_at: str


class _JobLogHandler(logging.Handler):
    """Buffer only this handler thread's logs; emitting never writes to SQLite.

    Child-thread diagnostics require explicit attribution in their own logging
    port. Thread attribution is deliberately not inherited from a parent worker.
    """

    MAX_RECORDS = 256
    MAX_TEXT_BYTES = 8192

    def __init__(
        self,
        queue: JobQueue,
        job_id: str,
        worker_id: str,
        lease_generation: int,
    ):
        super().__init__(level=logging.INFO)
        self.queue = queue
        self.job_id = job_id
        self.worker_id = worker_id
        self.lease_generation = lease_generation
        self.owner_thread_id = threading.get_ident()
        self._pending: deque[_PendingJobLog] = deque()
        self._pending_lock = threading.Lock()
        self._flush_lock = threading.Lock()
        self._dropped = 0
        self._dropped_at = ""
        self._persistence_errors = 0
        self._last_error_type = ""

    def _bounded_text(self, value: object) -> str:
        safe = self.queue.secret_redactor.redact(value)
        return safe.encode("utf-8")[: self.MAX_TEXT_BYTES].decode("utf-8", errors="ignore")

    def emit(self, record: logging.LogRecord) -> None:
        if record.thread != self.owner_thread_id:
            return
        try:
            trace = logging.Formatter().formatException(record.exc_info) if record.exc_info else ""
            pending = _PendingJobLog(
                self._bounded_text(record.levelname),
                self._bounded_text(record.getMessage()),
                self._bounded_text(record.name),
                self._bounded_text(trace),
                datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
            )
            with self._pending_lock:
                if len(self._pending) < self.MAX_RECORDS:
                    self._pending.append(pending)
                else:
                    self._dropped += 1
                    self._dropped_at = self._dropped_at or pending.emitted_at
        except Exception as error:
            # Never retain unsanitized text or invoke logging/handleError here.
            # The loss remains observable through the next durable summary.
            with self._pending_lock:
                self._dropped += 1
                self._dropped_at = self._dropped_at or utcnow().isoformat()
                self._persistence_errors += 1
                self._last_error_type = type(error).__name__[:100]

    def flush_pending(self, max_records: int = 20, *, deadline: float | None = None) -> int:
        """Persist one fenced batch; retain it on failure.

        Monitor flushing (no deadline) never waits, neither on another flusher
        nor on the SQLite writer: a busy writer only defers its batch. Terminal
        draining waits for both within its existing deadline. The fence after
        it waits for the same writer anyway, and a drain that gave up at the
        first busy writer lost the job's last logs whenever another write
        overlapped it, the job's own heartbeat included.
        """
        if max_records <= 0:
            return 0
        wait = max(0.0, deadline - time.monotonic()) if deadline is not None else 0.0
        if not self._flush_lock.acquire(timeout=wait):
            return 0
        try:
            if deadline is not None and time.monotonic() >= deadline:
                return 0
            limit = min(int(max_records), 20)
            with self._pending_lock:
                dropped, errors = self._dropped, self._persistence_errors
                batch: list[_PendingJobLog] = []
                if dropped:
                    batch.append(
                        _PendingJobLog(
                            "WARNING",
                            f"Job log capture dropped {dropped} record(s).",
                            __name__,
                            "",
                            self._dropped_at,
                        )
                    )
                if errors and len(batch) < limit:
                    batch.append(
                        _PendingJobLog(
                            "WARNING",
                            f"Job log capture recovered after {errors} error(s) ({self._last_error_type}).",
                            __name__,
                            "",
                            utcnow().isoformat(),
                        )
                    )
                else:
                    errors = 0
                records = list(self._pending)[: max(0, limit - len(batch))]
                batch.extend(records)
            if not batch:
                return 0
            # Taken after the lock wait, which may have used part of the budget.
            busy_timeout_ms = (
                0
                if deadline is None
                else max(0, int((deadline - time.monotonic()) * 1000))
            )
            try:
                with self.queue.database.immediate_session(
                    busy_timeout_ms=busy_timeout_ms
                ) as session:
                    job = session.get(Job, self.job_id)
                    if (
                        job is None
                        or job.lease_owner != self.worker_id
                        or job.lease_generation != self.lease_generation
                    ):
                        return 0
                    common: dict[str, Any] | None = None
                    log_fields = {"level", "message", "logger", "trace", "emitted_at"}
                    for pending in batch:
                        payload = {
                            "level": pending.level,
                            "message": pending.message,
                            "logger": pending.logger,
                            "emitted_at": pending.emitted_at,
                            **({"trace": pending.trace} if pending.trace else {}),
                        }
                        if common is None:
                            event = self.queue._event(session, self.job_id, "job.log", payload)
                            # Job context is invariant within this fenced writer.
                            # Redact it once per batch; keep each record's fields
                            # independently redacted against current credentials.
                            common = {
                                key: value
                                for key, value in event.payload_json.items()
                                if key not in log_fields
                            }
                        else:
                            session.add(
                                JobEvent(
                                    job_id=self.job_id,
                                    event_type="job.log",
                                    payload_json={
                                        **common,
                                        **self.queue.redact_diagnostic(payload),
                                    },
                                )
                            )
            except Exception as error:
                if not is_sqlite_busy(error):
                    # Bound the diagnostic and report recovery durably; never
                    # recursively log a storage failure or fail the job for it.
                    with self._pending_lock:
                        self._persistence_errors += 1
                        self._last_error_type = type(error).__name__[:100]
                return 0
            with self._pending_lock:
                for _ in records:
                    self._pending.popleft()
                self._dropped -= dropped
                self._persistence_errors -= errors
                if not self._dropped:
                    self._dropped_at = ""
            return len(batch)
        finally:
            self._flush_lock.release()


class Worker:
    def __init__(
        self,
        queue: JobQueue,
        worker_id: str,
        handlers: Mapping[str, JobHandler] | None = None,
        *,
        kinds: Collection[str] | None = None,
        data_root: str | os.PathLike[str] | None = None,
    ):
        self.queue = queue
        self.worker_id = worker_id
        self.data_root = data_root
        # Jobs whose outcome could not be recorded: (job id, lease generation).
        self._abandoned_leases: list[tuple[str, int]] = []
        # Set by serving(); a predecessor's leases still to be ended.
        self._predecessor_cleanup_pending = False
        self.handlers = dict(handlers or {})
        # A lane worker claims only these kinds; None claims any job.
        self.kinds = frozenset(kinds) if kinds is not None else None
        self.stop_event = threading.Event()

    def register(self, kind: str, handler: JobHandler) -> None:
        self.handlers[kind] = handler

    def stop(self) -> None:
        self.stop_event.set()

    def _report_exception(self, context: str, error: BaseException) -> tuple[str, str]:
        """Log the active exception without exposing configured credentials."""

        safe_context = self.queue.secret_redactor.redact(context)
        safe_message = self.queue.secret_redactor.redact(error)
        safe_trace = self.queue.secret_redactor.redact(traceback.format_exc())
        logging.error("%s: %s\n%s", safe_context, safe_message, safe_trace)
        return safe_message, safe_trace

    def _update_agent_run_status(
        self,
        job: Job,
        status: str,
        lease_generation: int,
        *,
        reason: str | None = None,
        accept_expired_lease: bool = False,
    ) -> None:
        """Record terminal state for this claim's active runs without reading bodies."""
        with self.queue.database.immediate_session() as session:
            now = utcnow()
            current_job = session.execute(
                select(Job.lease_generation, Job.lease_owner, Job.session_id).where(
                    Job.id == job.id,
                    Job.lease_expires_at.is_not(None),
                    Job.status.in_(OWNED_JOB_STATUSES),
                )
            ).one_or_none()
            if (
                current_job is None
                or current_job.lease_generation != lease_generation
                or current_job.lease_owner != self.worker_id
                or current_job.session_id != job.session_id
            ):
                return
            # The stored job link, not a payload-selected ID, owns bookkeeping.
            # A job may create several phase runs after its immutable enqueue.
            session.execute(
                update(AgentRun)
                .where(
                    AgentRun.job_id == job.id,
                    AgentRun.session_id == current_job.session_id,
                    AgentRun.status.in_({"queued", "running", "retrying"}),
                )
                .values(
                    status=status,
                    # A handler that wrote its own reason knew more.
                    error_message=func.coalesce(
                        AgentRun.error_message,
                        self.queue.secret_redactor.redact(reason) if reason else None,
                    ),
                    updated_at=now,
                )
                .execution_options(synchronize_session=False)
            )

    def _record_outcome(self, record: Callable[[], _Outcome]) -> _Outcome:
        """Write down how a job ended, however long the database is busy.

        The work is over, so giving up here would lose a result or its reason.
        Each attempt waits as long as this worker's writes do, rolls back as a
        whole, and checks again whose job it is.
        """
        deadline = time.monotonic() + OUTCOME_WAIT_SECONDS
        while True:
            try:
                return record()
            except Exception as error:
                if (
                    not is_sqlite_busy(error)
                    or time.monotonic() >= deadline
                    or self.stop_event.wait(0.1)
                ):
                    raise

    def _execution_actor_for_job(self, job_id: str) -> ExecutionActor | None:
        """Read and strictly decode only this job's private attribution row."""

        with self.queue.database.snapshot_session() as session:
            record = session.get(JobActorRecord, job_id)
            if record is None:
                return None
            actor = actor_from_storage(
                record.user_id,
                record.auth_revision,
                record.context_json,
            )
            if actor is None:
                raise ValueError("The job actor record is invalid.")
            return actor

    def _holds_lease(self, job_id: str, lease_generation: int) -> bool:
        with self.queue.database.snapshot_session() as session:
            return self.queue._owns_lease(
                session.get(Job, job_id), self.worker_id, lease_generation
            )

    def _record_cancellation(self, job: Job, lease_generation: int) -> None:
        self._record_outcome(
            lambda: self._update_agent_run_status(
                job, "interrupted", lease_generation, accept_expired_lease=True
            )
        )
        self._record_outcome(
            lambda: self.queue.cancel_owned(
                job.id, self.worker_id, lease_generation=lease_generation,
                accept_expired_lease=True,
            )
        )

    def _record_failure(
        self,
        job: Job,
        lease_generation: int,
        code: str,
        message: str,
        *,
        trace: str | None = None,
        details: dict[str, Any] | None = None,
        accept_expired_lease: bool = False,
    ) -> None:
        self._record_outcome(
            lambda: self._update_agent_run_status(
                job,
                "failed",
                lease_generation,
                reason=message,
                accept_expired_lease=accept_expired_lease,
            )
        )
        self._record_outcome(
            lambda: self.queue.fail(
                job.id,
                self.worker_id,
                code,
                message,
                lease_generation=lease_generation,
                trace=trace,
                details=details,
                accept_expired_lease=accept_expired_lease,
            )
        )

    def _run_claimed(
        self,
        job: Job,
        handler: JobHandler,
        lease_generation: int,
    ) -> None:
        held_lease: bool | None = None
        cancel_event = threading.Event()
        lease_lost_event = threading.Event()
        monitor_stop = threading.Event()
        log_handler = _JobLogHandler(
            self.queue,
            job.id,
            self.worker_id,
            lease_generation,
        )
        if job.kind == "transcription.quick":
            # ASR diagnostics can contain recognized speech. Temporary work
            # must not copy those diagnostics into durable job logs.
            log_handler.addFilter(lambda _record: False)
        log_capture = ExitStack()
        log_capture.enter_context(_capture_job_logs(log_handler))

        def flush_terminal_logs() -> None:
            # A bounded drain outside the handler's writer, before terminal
            # fencing clears ownership. Each batch waits for a busy writer
            # within the shared deadline; an error or the deadline stops it.
            # During DB failure persistence (including loss summaries) is best
            # effort.
            deadline = time.monotonic() + 0.5
            for _ in range((log_handler.MAX_RECORDS + 2 + 19) // 20):
                if time.monotonic() >= deadline or not log_handler.flush_pending(deadline=deadline):
                    break

        last_successful_heartbeat = time.monotonic()

        def renew_lease(
            *, progress_value: float | None = None, progress_detail: str | None = None
        ) -> bool | None:
            nonlocal last_successful_heartbeat
            state = job_progress_state(job.id)
            detail = progress_detail
            state_payload: Any = _UNSET
            force_detail = False
            try:
                # One heartbeat at a time per job: the lock spans the collection
                # of the pending values, their write and their acknowledgement,
                # so a concurrent heartbeat cannot acknowledge values that
                # another one collected but has not stored yet.
                with (
                    state.heartbeat_lock if state is not None else nullcontext()
                ):
                    if state is not None:
                        # A retry that a batch worker thread recorded is folded into
                        # this heartbeat, even when the caller had no detail of its own.
                        detail_changed, composed = state.desired_detail()
                        if detail_changed:
                            # A composed None clears an expired retry suffix; a retry-only
                            # update must reach the job even when a late progress value
                            # would otherwise keep its detail.
                            detail = composed
                            force_detail = True
                        changed, payload = state.consume_state()
                        if changed:
                            state_payload = payload
                    renewed = self.queue.heartbeat(
                        job.id,
                        self.worker_id,
                        lease_generation=lease_generation,
                        progress=progress_value,
                        detail=detail,
                        progress_state=state_payload,
                        force_detail=force_detail,
                        lease_seconds=WORKER_LEASE_SECONDS,
                    )
                    if not renewed:
                        lease_lost_event.set()
                        cancel_event.set()
                        return False
                    if state is not None:
                        # The write landed, so the returned values may be marked as
                        # reported; a busy writer leaves them pending for the retry.
                        state.acknowledge()
                expected_resources = {
                    _canonical_tts_resource_key(str(key).strip())
                    for key in (job.resource_keys_json or []) if str(key).strip()
                }
                resources_renewed = self.queue.heartbeat_resources(
                    job.id,
                    self.worker_id,
                    lease_generation=lease_generation,
                    lease_seconds=WORKER_LEASE_SECONDS,
                    expected_keys=sorted(expected_resources),
                )
                if expected_resources and not resources_renewed:
                    lease_lost_event.set()
                    cancel_event.set()
                    return False
                # Keep the grace clock aligned with the full job and resource lease.
                last_successful_heartbeat = time.monotonic()
                return True
            except Exception as error:
                if is_sqlite_busy(error):
                    if time.monotonic() - last_successful_heartbeat < (
                        WORKER_LEASE_SECONDS - WORKER_LEASE_SAFETY_SECONDS
                    ):
                        return None
                    lease_lost_event.set()
                    cancel_event.set()
                    return False
                raise

        def monitor() -> None:
            """Keep leases alive and observe cancellation even during quiet handlers."""
            heartbeat_at = 0.0
            try:
                while not monitor_stop.wait(0.2):
                    if self.queue.should_cancel(
                        job.id,
                        self.worker_id,
                        lease_generation=lease_generation,
                    ):
                        # A slow handler still needs its lease and its GPU or TTS
                        # claim until it has ended, so keep beating until it does.
                        cancel_event.set()
                    now = time.monotonic()
                    if now >= heartbeat_at:
                        renewed = renew_lease()
                        if renewed is False:
                            return
                        if renewed is True:
                            log_handler.flush_pending()
                        heartbeat_at = now + (
                            0.2 if renewed is None else WORKER_HEARTBEAT_SECONDS
                        )
            except Exception as error:
                self._report_exception(f"Worker monitor failed for job {job.id}", error)
                lease_lost_event.set()
                cancel_event.set()

        monitor_thread = threading.Thread(
            target=monitor,
            name=f"job-monitor-{job.id[:8]}",
            daemon=True,
        )

        def progress(value: float, detail: str | None = None) -> None:
            if self.queue.should_cancel(
                job.id,
                self.worker_id,
                lease_generation=lease_generation,
            ):
                cancel_event.set()
            state = job_progress_state(job.id)
            if state is not None:
                state.observe(detail, value)
            renew_lease(progress_value=value, progress_detail=detail)

        try:
            execution_actor = self._execution_actor_for_job(job.id)
            lease_token = current_job_lease.set(
                {
                    "job_id": job.id,
                    "owner_id": self.worker_id,
                    "lease_generation": lease_generation,
                }
            )
            try:
                with (
                    execution_actor_scope(execution_actor),
                    model_acquisition_for_actor(self.queue.database),
                    workspace_reach_scope(self.queue.database, job.workspace_id),
                ):
                    privileged_scopes = PRIVILEGED_JOB_SCOPES.get(job.kind)
                    if privileged_scopes is not None:
                        with self.queue.database.immediate_session() as session:
                            try:
                                require_execution_actor_in_session(
                                    session,
                                    execution_actor,
                                    required_scopes=privileged_scopes,
                                    require_admin=True,
                                    allow_host=True,
                                )
                            except PermissionError:
                                raise AdministratorRequired() from None
                    monitor_thread.start()
                    # Handlers occasionally create child domain records (for
                    # example a GenerationRun) while executing inside a durable
                    # job. Pass the owning job ID as internal context so those
                    # records can expose accurate status and cancellation.
                    if not isinstance(job.payload_json, dict):
                        raise TypeError("Job payload must be a JSON object.")
                    handler_payload = dict(job.payload_json)
                    handler_payload["_job_id"] = job.id
                    handler_payload["_lease_generation"] = lease_generation
                    with (
                        storage_effect_scope(self.queue.database),
                        write_scope(f"job {job.kind}"),
                    ):
                        try:
                            result = handler(handler_payload, progress, cancel_event)
                        except Exception:
                            # Asked before the cleanup of its files and space,
                            # which can wait until the lease has run out.
                            held_lease = self._holds_lease(job.id, lease_generation)
                            raise
                        # A handler stops early once its lease is lost, so only a
                        # result returned under the lease is a finished one. The
                        # event is always set before the handler is told to stop.
                        finished = not lease_lost_event.is_set()
            finally:
                current_job_lease.reset(lease_token)
            flush_terminal_logs()
            canceled = self.queue.should_cancel(
                job.id,
                self.worker_id,
                lease_generation=lease_generation,
            )
            if canceled:
                self._record_cancellation(job, lease_generation)
            elif not finished:
                self._record_failure(
                    job,
                    lease_generation,
                    "worker_lease_lost",
                    "The worker could not renew its job lease.",
                )
            else:
                self._record_outcome(
                    lambda: self.queue.complete(
                        job.id,
                        self.worker_id,
                        result,
                        lease_generation=lease_generation,
                        accept_expired_lease=True,
                    )
                )
        except StoragePressure as error:
            canceled = self.queue.should_cancel(
                job.id,
                self.worker_id,
                lease_generation=lease_generation,
            )
            if canceled:
                safe_message = self.queue.secret_redactor.redact(error)
                logging.warning(
                    "Worker job %s stopped after cancellation: %s",
                    job.id,
                    safe_message,
                )
                flush_terminal_logs()
                self._record_cancellation(job, lease_generation)
            elif not lease_lost_event.is_set():
                flush_terminal_logs()
                try:
                    detail = storage_wait_detail(error)
                    deferred = self._record_outcome(
                        lambda: self.queue.defer_for_storage(
                            job.id,
                            self.worker_id,
                            lease_generation=lease_generation,
                            detail=detail,
                        )
                    )
                except Exception as recovery_error:
                    self._report_exception(
                        f"Worker could not defer job {job.id} after storage pressure",
                        recovery_error,
                    )
                    deferred = False
                if not deferred:
                    # The wait was not recorded (a busy writer, or a cancellation
                    # that committed after the check above), so the job is still
                    # in this worker's name: end it, not wait for it.
                    self._abandoned_leases.append((job.id, lease_generation))
            else:
                # The monitor gave the lease up; if it was not taken over, the
                # job is still in this worker's name: end it, not wait for it.
                self._abandoned_leases.append((job.id, lease_generation))
        except Exception as error:
            safe_message = self.queue.secret_redactor.redact(error)
            safe_trace = self.queue.secret_redactor.redact(traceback.format_exc())
            # An error after the lease ran out can be a result of that, so it is
            # not given as the reason. The lease may still end while this waits.
            if held_lease is None:
                held_lease = self._holds_lease(job.id, lease_generation)
            canceled = self.queue.should_cancel(
                job.id,
                self.worker_id,
                lease_generation=lease_generation,
            )
            if canceled:
                logging.warning(
                    "Worker job %s stopped after cancellation: %s",
                    job.id,
                    safe_message,
                )
            else:
                logging.error(
                    "Worker job %s failed: %s\n%s", job.id, safe_message, safe_trace
                )
            flush_terminal_logs()
            if canceled:
                self._record_cancellation(job, lease_generation)
            elif is_sqlite_busy(error):
                # Asked first: SQLAlchemy's own ``code`` is a documentation link.
                self._record_failure(
                    job,
                    lease_generation,
                    DATABASE_BUSY_CODE,
                    DATABASE_BUSY_MESSAGE,
                    trace=safe_trace,
                    # Also what kept the lease from being renewed.
                    accept_expired_lease=True,
                )
            else:
                long_path_message = None
                if self.data_root is not None:
                    try:
                        long_path_message = explain_long_path_error(
                            error, self.data_root
                        )
                    except Exception:
                        long_path_message = None
                database_issue = database_problem(error)
                if database_issue is not None:
                    failure_code = database_issue.code
                    failure_message = database_issue.message
                else:
                    failure_code = getattr(error, "code", None)
                    if not isinstance(failure_code, str) or not failure_code:
                        failure_code = type(error).__name__
                    failure_message = (
                        self.queue.secret_redactor.redact(long_path_message)
                        if long_path_message
                        else safe_message
                    )
                    # A code of its own says that the message was written for people.
                    known = (
                        explain_job_failure(error)
                        if failure_code == type(error).__name__ and not long_path_message
                        else None
                    )
                    if known is not None:
                        failure_code = known.code
                        failure_message = self.queue.secret_redactor.redact(known.message)
                failure_details = getattr(error, "details", None)
                self._record_failure(
                    job,
                    lease_generation,
                    failure_code,
                    failure_message,
                    trace=safe_trace,
                    details=(
                        failure_details
                        if isinstance(failure_details, dict) and failure_details
                        else None
                    ),
                    accept_expired_lease=held_lease,
                )
        finally:
            monitor_stop.set()
            if monitor_thread.ident is not None:
                monitor_thread.join(timeout=1.0)
            log_handler.flush_pending()
            log_capture.close()

    @contextmanager
    def serving(self) -> Iterator[None]:
        """Publish this process's liveness record while it serves the queue.

        First ends the leases a stopped predecessor under the same id left
        (the Manager restarts its workers under fixed ids), unless another
        live process still serves that id. A cleanup that cannot reach the
        writer is retried before each claim, and nothing is claimed until it
        succeeds: this process's record would otherwise keep the
        predecessor's jobs for their whole lease.
        """
        self._predecessor_cleanup_pending = True
        self._end_predecessor_leases()
        with WorkerLiveness(
            worker_liveness_dir(self.queue.database.path), self.worker_id
        ):
            yield

    @property
    def claims_blocked(self) -> bool:
        """Whether this worker may not claim yet: its predecessor's leases have not ended."""
        return self._predecessor_cleanup_pending

    def _end_predecessor_leases(self) -> None:
        directory = worker_liveness_dir(self.queue.database.path)
        if worker_is_alive(directory, self.worker_id, excluding_pid=os.getpid()):
            # Another live process uses this id: its leases are its own.
            logging.warning(
                "Another live process is serving worker id %s; its jobs are left alone.",
                self.worker_id,
            )
            self._predecessor_cleanup_pending = False
            return
        try:
            self.queue.end_leases_held_by(self.worker_id)
        except Exception as error:
            self._report_exception(
                "Could not end leases left under this worker id", error
            )
            return
        self._predecessor_cleanup_pending = False

    def run_once(self) -> bool:
        """Claim and run at most one job without letting infrastructure errors escape."""
        job: Job | None = None
        lease_generation: int | None = None
        resources_acquired = False
        if self._predecessor_cleanup_pending:
            # This worker holds no job between runs, so every lease in its
            # name is a stopped predecessor's.
            self._end_predecessor_leases()
            if self._predecessor_cleanup_pending:
                return False
        if self._abandoned_leases:
            try:
                self.queue.end_abandoned_leases(self.worker_id, self._abandoned_leases)
                self._abandoned_leases.clear()
            except Exception as error:
                # Kept for the next loop; the lease ends on its own regardless.
                self._report_exception("Could not end abandoned job leases", error)
        try:
            job = (
                self.queue.claim(self.worker_id)
                if self.kinds is None
                else self.queue.claim(self.worker_id, kinds=self.kinds)
            )
            if job is None:
                return False
            lease_generation = int(job.lease_generation)
            if not self.queue.acquire_resources(
                job.id,
                self.worker_id,
                list(job.resource_keys_json or []),
                lease_generation=lease_generation,
            ):
                if not self.queue.defer_for_resources(
                    job.id,
                    self.worker_id,
                    lease_generation=lease_generation,
                ):
                    # A cancellation committed since the claim: the job is
                    # still in this worker's name.
                    self._abandoned_leases.append((job.id, lease_generation))
                return False
            resources_acquired = True

            handler = self.handlers.get(job.kind)
            if handler is None:
                self.queue.fail(
                    job.id,
                    self.worker_id,
                    "unknown_job_kind",
                    f"No handler is registered for '{job.kind}'.",
                    lease_generation=lease_generation,
                )
                return True

            self._run_claimed(job, handler, lease_generation)
            return True
        except Exception as error:
            safe_message, safe_trace = self._report_exception(
                "Worker infrastructure failure",
                error,
            )
            if job is not None and lease_generation is not None:
                # A full disk can stop the record of a failure as well.
                problem = database_problem(error)
                try:
                    if resources_acquired:
                        self.queue.fail(
                            job.id,
                            self.worker_id,
                            problem.code if problem else "worker_infrastructure_error",
                            problem.message if problem else safe_message,
                            lease_generation=lease_generation,
                            trace=safe_trace,
                        )
                    elif not self.queue.defer_for_resources(
                        job.id,
                        self.worker_id,
                        lease_generation=lease_generation,
                    ):
                        self._abandoned_leases.append((job.id, lease_generation))
                except Exception as recovery_error:
                    self._report_exception(
                        f"Worker could not recover job {job.id} after an infrastructure failure",
                        recovery_error,
                    )
                    # This worker no longer runs the job, but its liveness
                    # record would keep the job for the whole lease.
                    self._abandoned_leases.append((job.id, lease_generation))
            return job is not None
        finally:
            if resources_acquired and job is not None and lease_generation is not None:
                try:
                    self.queue.release_resources(
                        job.id,
                        self.worker_id,
                        lease_generation=lease_generation,
                    )
                except Exception as error:
                    self._report_exception(
                        f"Worker could not release resources for job {job.id}",
                        error,
                    )

    def run_forever(
        self,
        poll_interval: float = 0.5,
        *,
        stop_requested: Callable[[], bool] | None = None,
    ) -> None:
        # The record outlives every job this loop may hold: the reaper reads it
        # to tell a worker that is merely busy from one that is gone.
        with self.serving():
            while not self.stop_event.is_set():
                if stop_requested is not None and stop_requested():
                    break
                try:
                    processed = self.run_once()
                except Exception as error:
                    # Defense in depth: a future regression in run_once must not
                    # silently terminate the long-lived worker.
                    self._report_exception("Unexpected worker loop failure", error)
                    processed = False
                if not processed:
                    self.stop_event.wait(max(0.05, poll_interval))


def noop_handler(
    payload: dict[str, Any], progress, cancel_event: threading.Event
) -> dict[str, Any]:
    duration = max(0.0, min(float(payload.get("duration", 0.0) or 0.0), 30.0))
    if duration:
        steps = max(1, int(duration * 4))
        for index in range(steps):
            if cancel_event.is_set():
                break
            time.sleep(duration / steps)
            progress((index + 1) / steps, "Checking the worker pipeline")
    return {"echo": payload.get("echo"), "worker": "ready"}
