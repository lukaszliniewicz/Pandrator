"""What becomes of a job's records when it ends without having closed them itself.

A worker can die, a lease can run out, a job can be cancelled before it begins.
Whatever the job had made is then closed here, by one rule for each kind of record,
whether the job ends in the ordinary way, is found dead, or was left by an earlier
start of the program. Records that take their state from the job when they are read
(a sound, the check of a caption) need no rule; ``tests/test_job_records.py`` knows
them all, so that a new table with a ``job_id`` cannot be forgotten.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session, load_only

from pandrator.logic.dubbing.repair_markers import EARLY_REPAIR_MARKER_KEY

from ..db.database import Database
from ..db.models import (
    AgentRun,
    GenerationRun,
    Job,
    OutputAssembly,
    SourceCleaningDispatchRun,
    utcnow,
)
from .generation_scheduling import (
    GenerationJobQueue,
    interrupted_run_id,
    release_interrupted_run,
)
from .training_state import reconcile_training_runs_in_session

logger = logging.getLogger(__name__)

GENERATION_ACTIVE_STATUSES = frozenset(
    {"queued", "running", "pausing", "pause_requested", "cancel_requested"}
)
#: How a generation run ends with each end of its job.
GENERATION_JOB_TERMINAL_STATUS = {
    "succeeded": "completed",
    "failed": "failed",
    "canceled": "canceled",
    "interrupted": "canceled",
}
#: The kinds of jobs that may own a generation run.
GENERATION_RUN_OWNER_JOB_KINDS = frozenset(
    {
        "generation.run",
        "workflow.continue",
        "outputs.refresh",
        "generation.repair-existing",
    }
)
AGENT_RUN_ACTIVE_STATUSES = frozenset({"queued", "running", "retrying"})
# An agentic operation finishes its own run. A job that ended well without having
# done so has lost it; one that was stopped can be taken up again.
_AGENT_JOB_TERMINAL_STATUS = {
    "succeeded": "failed",
    "failed": "failed",
    "canceled": "interrupted",
    "interrupted": "interrupted",
}


def close_job_records(session: Session, job_ids: Sequence[str]) -> list[str]:
    """Close every record that these ended jobs own and left open.

    Returns the replacement runs that still hold the baton of a paused run.
    ``PausedRunReleases`` hands it back after the commit, never this
    transaction: a release that a review hold refuses would otherwise undo
    the end of the job and block the queue.
    """
    if not job_ids:
        return []
    resumes = _close_generation_runs(session, job_ids)
    _close_output_assemblies(session, job_ids)
    _close_source_cleaning_runs(session, job_ids)
    _close_agent_runs(session, job_ids)
    reconcile_training_runs_in_session(session, job_ids)
    return resumes


def repair_records(session: Session) -> None:
    """At start: close the open records of ended jobs, and those whose job is gone."""
    _repair_generation_runs(session)
    _repair_agent_runs(session)
    reconcile_training_runs_in_session(session)


def _close_output_assemblies(session: Session, job_ids: Sequence[str]) -> None:
    pairs = session.execute(
        select(OutputAssembly, Job)
        .join(Job, OutputAssembly.job_id == Job.id)
        .where(
            OutputAssembly.job_id.in_(job_ids),
            OutputAssembly.status.in_(("queued", "running", "cancel_requested")),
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


def _close_source_cleaning_runs(session: Session, job_ids: Sequence[str]) -> None:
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
            run.error_message = (job.error_message or "Source-cleaning preparation was cancelled.")[
                :2000
            ]
        else:
            continue
        run.updated_at = utcnow()


def _owns_generation_run(run: GenerationRun, job: Job) -> bool:
    if job.kind not in GENERATION_RUN_OWNER_JOB_KINDS:
        return False
    payload = job.payload_json if isinstance(job.payload_json, dict) else {}
    root_id = str(payload.get("generation_run_id") or "")
    if job.kind == "generation.run":
        return bool(job.session_id == run.session_id and root_id == run.id)
    if job.kind in {"outputs.refresh", "workflow.continue"}:
        return bool(job.session_id == run.session_id and run.job_id == job.id)
    # A repair of finished audio owns the children it staged, not the completed
    # root that its payload names.
    snapshot = run.settings_snapshot_json if isinstance(run.settings_snapshot_json, dict) else {}
    return bool(
        job.session_id == run.session_id
        and run.job_id == job.id
        and root_id
        and run.id != root_id
        and run.source_generation_run_id is not None
        and snapshot.get(EARLY_REPAIR_MARKER_KEY) == root_id
    )


def _close_generation_run(run: GenerationRun, job: Job) -> bool:
    """End one run as its job ended, if the job owns it."""
    status = GENERATION_JOB_TERMINAL_STATUS.get(str(job.status or ""))
    if status is None or not _owns_generation_run(run, job):
        return False
    if job.kind in {"generation.repair-existing", "workflow.continue"} and status == "completed":
        # A successful repair worker or workflow finalizes each run it
        # owns itself. A terminal queue success cannot fabricate missing
        # audio for a run that is still queued or running; fail that
        # orphan instead.
        status = "failed"
    if (
        status == "failed"
        and job.error_code == "worker_lease_expired"
        and run.pause_requested
        and not run.cancel_requested
    ):
        # The program ended while it waited for the end of a passage. What was
        # spoken is kept, and the recording can go on.
        run.status = "paused"
        run.updated_at = utcnow()
        return True
    if job.kind in {"generation.run", "workflow.continue"} and str(job.status or "") == "failed":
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
            and (job.kind == "generation.run" or result.get("first_pass_run_id") == run.id)
        ):
            status = first_pass
    run.status = status
    run.cancel_requested = False
    run.pause_requested = False
    run.updated_at = utcnow()
    return True


def _close_generation_runs(session: Session, job_ids: Sequence[str]) -> list[str]:
    pairs = session.execute(
        select(GenerationRun, Job)
        .join(Job, GenerationRun.job_id == Job.id)
        .where(
            GenerationRun.job_id.in_(job_ids),
            GenerationRun.status.in_(GENERATION_ACTIVE_STATUSES),
        )
    ).all()
    return [
        run.id
        for run, job in pairs
        if _close_generation_run(run, job)
        and job.kind == "generation.run"
        and run.resume_source_on_completion
    ]


def _repair_generation_runs(session: Session) -> None:
    """One startup repair for terminal jobs and every broken job link.

    Normal reads remain lock-free.  The outer join intentionally detects
    both NULL job IDs and dangling non-NULL IDs left by old databases or a
    partially restored backup.
    """
    pairs = session.execute(
        select(GenerationRun, Job)
        .outerjoin(Job, GenerationRun.job_id == Job.id)
        .where(GenerationRun.status.in_(GENERATION_ACTIVE_STATUSES))
    ).all()
    repaired_at = utcnow()
    for run, job in pairs:
        if job is None:
            run.status = "canceled" if run.status == "cancel_requested" else "failed"
        elif _close_generation_run(run, job) or _owns_generation_run(run, job):
            continue
        else:
            # A non-generation job (or a mismatched session/payload) can
            # never drive this run. Keeping it active would strand the UI.
            run.status = "failed"
        run.cancel_requested = False
        run.pause_requested = False
        run.updated_at = repaired_at


def _owns_agent_run(run: AgentRun, job: Job) -> bool:
    return bool(
        run.job_id == job.id and (job.session_id is None or job.session_id == run.session_id)
    )


def _close_agent_run(run: AgentRun, job: Job) -> bool:
    """End one agentic operation as its job ended, if the job owns it."""
    status = _AGENT_JOB_TERMINAL_STATUS.get(str(job.status or ""))
    if status is None or not _owns_agent_run(run, job):
        return False
    run.status = status
    if status == "failed" and not run.error_message:
        run.error_message = (
            job.error_message or "The job ended before the agentic operation was finalized."
        )
    run.updated_at = utcnow()
    return True


def _close_agent_runs(session: Session, job_ids: Sequence[str]) -> None:
    pairs = session.execute(
        select(AgentRun, Job)
        .join(Job, AgentRun.job_id == Job.id)
        .where(
            AgentRun.job_id.in_(job_ids),
            AgentRun.status.in_(AGENT_RUN_ACTIVE_STATUSES),
        )
    ).all()
    for run, job in pairs:
        _close_agent_run(run, job)


def _repair_agent_runs(session: Session) -> None:
    """Make interrupted checkpoints resumable after a process crash."""
    pairs = session.execute(
        select(AgentRun, Job)
        .outerjoin(Job, AgentRun.job_id == Job.id)
        .where(AgentRun.status.in_(AGENT_RUN_ACTIVE_STATUSES))
    ).all()
    repaired_at = utcnow()
    for run, job in pairs:
        if job is None:
            run.status = "interrupted"
            run.error_message = (
                run.error_message or "The owning job disappeared before this operation completed."
            )
        elif _close_agent_run(run, job) or _owns_agent_run(run, job):
            continue
        else:
            run.status = "failed"
            run.error_message = (
                run.error_message or "The operation was linked to a job from another session."
            )
        run.updated_at = repaired_at


class PausedRunReleases:
    """Lets runs go on that were paused for a replacement, once it has ended.

    A replacement keeps its baton until the release has been committed. One that
    fails (a review hold, a project in the bin, an update in progress, a busy
    writer) leaves the run paused and is tried again while this process lives,
    first after a few seconds, then at twice the interval after each failed
    round. A restart finds what this process did not get to.
    """

    RETRY_SECONDS = 5.0
    RETRY_MAX_SECONDS = 300.0
    #: The database is asked at most this often; every claim comes past here.
    SCAN_SECONDS = 2.0

    def __init__(
        self,
        database: Database,
        jobs: GenerationJobQueue,
        announce: Callable[[Session, str], object],
    ) -> None:
        self._database = database
        self._jobs = jobs
        self._announce = announce
        self._waiting: set[str] = set()
        self._retry_at = 0.0
        self._retry_seconds = self.RETRY_SECONDS
        self._scan_at = time.monotonic()
        self._lock = threading.Lock()

    @staticmethod
    def in_database(session: Session) -> list[str]:
        """The ended replacements that still hold a baton."""
        return list(
            session.scalars(
                select(GenerationRun.id).where(
                    GenerationRun.resume_source_on_completion.is_(True),
                    GenerationRun.status.not_in(GENERATION_ACTIVE_STATUSES),
                )
            )
        )

    def at_claim(self) -> None:
        """Look for ended replacements, and try again those that are due.

        This also covers a cancellation from the process of the web server and a
        release that failed after a regeneration.
        """
        if time.monotonic() - self._scan_at >= self.SCAN_SECONDS:
            self._scan_at = time.monotonic()
            with self._database.session() as session:
                found = self.in_database(session)
            with self._lock:
                self._waiting.update(found)
        self.retry()

    def at_start(self) -> None:
        self._scan_at = time.monotonic()

    def retry(self) -> None:
        """Try again the releases that failed in this process, when due."""
        with self._lock:
            if not self._waiting or time.monotonic() < self._retry_at:
                return
            due = sorted(self._waiting)
        self.release(due)

    def release(self, run_ids: Sequence[str]) -> None:
        """Release the paused runs behind these replacements, one write each."""
        if not run_ids:
            return
        failed = False
        for run_id in run_ids:
            try:
                self._release_one(run_id)
            except Exception:
                failed = True
                with self._lock:
                    first = run_id not in self._waiting
                    self._waiting.add(run_id)
                logger.log(
                    logging.WARNING if first else logging.DEBUG,
                    "Could not release the paused parent of generation run %s; "
                    "it stays paused and is tried again.",
                    run_id,
                    exc_info=True,
                )
            else:
                with self._lock:
                    self._waiting.discard(run_id)
        with self._lock:
            if failed:
                self._retry_at = time.monotonic() + self._retry_seconds
                self._retry_seconds = min(self._retry_seconds * 2, self.RETRY_MAX_SECONDS)
            elif not self._waiting:
                self._retry_seconds = self.RETRY_SECONDS

    def _release_one(self, run_id: str) -> None:
        with self._database.immediate_session() as session:
            child = session.get(GenerationRun, run_id)
            if (
                child is None
                or not child.resume_source_on_completion
                or child.status in GENERATION_ACTIVE_STATUSES
            ):
                return
            source_id = interrupted_run_id(child)
            source = session.get(GenerationRun, source_id) if source_id else None
            was_pausing = source is not None and source.status == "pausing"
            release_interrupted_run(session, self._jobs, child)
            if was_pausing and source and source.status != "pausing" and source.job_id:
                # The child's terminal event committed earlier, so
                # nothing else tells a view the parent runs again.
                self._announce(session, source.job_id)
