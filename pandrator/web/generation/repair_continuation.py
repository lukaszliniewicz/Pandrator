"""Continue an early-finish timing repair that stopped after an acceptance.

The repair pass keeps its placement state in memory. When it stops before the
end of the block list, the accepted repair is the active revision and the
root's own revision is no longer active, so nothing could pick the pass up
again. This module answers, from durable rows alone, whether the pass under a
run was interrupted and where it stopped, so admission, the pass and history
share one definition.

It imports only the models (and SQLAlchemy's session types), the shared
second-pass markers and the standard library, so every service module can
import it without a cycle.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from pandrator.logic.dubbing.repair_markers import (
    EARLY_REPAIR_MARKER_KEY,
    EARLY_REPAIR_REASON,
    REPAIR_CHAIN_LIMIT,
)

from ..db.models import (
    GenerationPlan,
    GenerationPlanRevision,
    GenerationRun,
    GenerationSegment,
    Job,
)

#: Counters a timing repair writes into its job result.
REPAIR_RECEIPT_KEYS = (
    "repair_checked_blocks",
    "repair_candidate_blocks",
    "repair_attempted_blocks",
    "repaired_blocks",
    "repair_completed",
)

#: Keys that identify a job result as the optional pass receipt. Regroup
#: receipts use group counters but live in the same place, including inside a
#: workflow continuation's stage list.
PASS_RECEIPT_KEYS = (
    *REPAIR_RECEIPT_KEYS,
    "early_repair_status",
    "repair_effect",
    "regrouped_groups",
    "regroup_status",
    "regroup_attempted_groups",
)

REPAIR_JOB_KIND = "generation.repair-existing"
GENERATION_JOB_KIND = "generation.run"

#: The thresholds an explicit repair freezes into its job payload. The job was
#: admitted with bounded values, so a stored payload only has to carry them.
REPAIR_THRESHOLD_KEYS = (
    "min_shortfall_ms",
    "min_shortfall_percent",
    "min_advance_ms",
    "min_child_span_ms",
)

#: Attempt outcomes that are a decision about the block. A pending, stopped or
#: failed attempt was cut off before one, so its block is tried again.
SETTLED_ATTEMPT_STATUSES = frozenset({"applied", "not_applied"})

#: Reasons a ``not_applied`` attempt records when it was interrupted rather
#: than judged: a take choice changed under it, so its block is tried again.
INTERRUPTED_ATTEMPT_REASONS = frozenset({"selection_changed"})


def pass_receipt(result: Any) -> dict[str, Any]:
    """Return the optional-pass receipt carried by one job result.

    A generation job stores the pass counters at the top level. A workflow
    continuation (``workflow.continue``) instead appends each stage's result to
    ``artifacts`` as ``{"stage": key, **stage_result}``, so the pass counters
    sit one level down. Both shapes describe the same pass, and reading only
    the top level reported zero checked and zero candidate blocks for a
    workflow-driven run. The last matching stage wins because later stages
    cannot rewrite the generation stage's counters.

    History and admission both read receipts through this function, so a job
    cannot look finished to one and unfinished to the other.
    """

    if not isinstance(result, dict):
        return {}
    if any(key in result for key in PASS_RECEIPT_KEYS):
        return result
    artifacts = result.get("artifacts")
    if isinstance(artifacts, list):
        for entry in reversed(artifacts):
            if not isinstance(entry, dict):
                continue
            receipt = pass_receipt(
                {key: value for key, value in entry.items() if key != "artifacts"}
            )
            if receipt:
                return receipt
    return {}


def pass_completed(result: Any) -> bool:
    """Whether one job result proves its pass reached every block."""

    return pass_receipt(result).get("repair_completed") is True


@dataclass(frozen=True)
class InterruptedPass:
    """The pass an earlier request or automatic run left unfinished."""

    root_id: str
    #: The completed descendant whose revision the plan holds as active.
    active_run_id: str
    active_revision_id: str
    #: The first part's thresholds; ``None`` means the frozen ones.
    thresholds: dict[str, int] | None
    #: The last block of the root's revision this pass attempted.
    resume_after_source_id: str


def _thresholds(value: Any) -> dict[str, int] | None:
    """Read the four thresholds a repair payload froze, or nothing."""

    if not isinstance(value, dict) or set(value) != set(REPAIR_THRESHOLD_KEYS):
        return None
    if any(type(value[name]) is not int for name in REPAIR_THRESHOLD_KEYS):
        return None
    return {name: value[name] for name in REPAIR_THRESHOLD_KEYS}


def _jobs_of_kind(session: Session, session_id: str, kind: str, root_id: str) -> list[Job]:
    """The jobs of one kind that name ``root_id`` as their generation run."""

    # Filtered in SQL: history asks this for every run with a repair summary,
    # and a long session holds many generation jobs.
    return list(
        session.scalars(
            select(Job)
            .where(
                Job.session_id == session_id,
                Job.kind == kind,
                Job.payload_json["generation_run_id"].as_string() == root_id,
            )
            .order_by(Job.created_at, Job.id)
        ).all()
    )


def _chain_links():
    """What a walk along a pass reads of a run; snapshots stay in the database."""

    return select(
        GenerationRun.id,
        GenerationRun.session_id,
        GenerationRun.status,
        GenerationRun.source_generation_run_id,
        GenerationRun.job_id,
        GenerationRun.settings_snapshot_json[EARLY_REPAIR_MARKER_KEY].as_string().label("marker"),
    )


def _active_chain(
    session: Session, root: GenerationRun, active_revision_id: str
) -> list[Any] | None:
    """Return the completed, marker-bearing chain from the active run back to the root.

    The active revision may be owned by more than one run; the newest run that
    walks back to the root through completed repair children of this pass wins.
    Anything else (a plan edited after the stop, a newer unrelated run) is not
    a continuation.
    """

    owners = session.execute(
        _chain_links()
        .where(
            GenerationRun.session_id == root.session_id,
            GenerationRun.plan_revision_id == active_revision_id,
        )
        .order_by(GenerationRun.sequence_number.desc(), GenerationRun.created_at.desc())
    ).all()
    for owner in owners:
        chain = _chain_to_root(session, root, owner)
        if chain is not None:
            return chain
    return None


def on_active_chain(session: Session, root: GenerationRun, run_id: str) -> bool:
    """Whether ``run_id`` is a run the plan's active revision walks back through.

    An accepted repair child is on that chain; a child a later check rejected
    keeps its marker and its completed status but is not.
    """

    plan = session.scalar(
        select(GenerationPlan).where(GenerationPlan.session_id == root.session_id)
    )
    if plan is None or not plan.active_revision_id:
        return False
    chain = _active_chain(session, root, plan.active_revision_id)
    return chain is not None and any(item.id == run_id for item in chain)


def _chain_to_root(session: Session, root: GenerationRun, owner: Any) -> list[Any] | None:
    chain: list[Any] = []
    seen: set[str] = set()
    current = owner
    while current.id != root.id:
        if len(chain) >= REPAIR_CHAIN_LIMIT or current.id in seen:
            return None
        seen.add(current.id)
        chain.append(current)
        source_id = current.source_generation_run_id
        if not source_id:
            return None
        current = session.execute(_chain_links().where(GenerationRun.id == source_id)).first()
        if current is None or current.session_id != root.session_id:
            return None
    for run in chain:
        if run.status != "completed" or run.marker != root.id:
            return None
    return chain


def _resume_after(session: Session, root: GenerationRun) -> str | None:
    """The block of the root's revision after which this pass resumes.

    Each attempt stages one revision that records the ordinal of the block it
    split, taken from the root's own block list, and later the attempt's
    outcome. The latest attempt that reached a decision (accepted, or rejected
    on its merits) is where the pass resumes, so an attempt cut off before its
    decision is tried again instead of skipped. Taking the latest by revision
    number, not the highest ordinal, keeps an earlier pass that accepted
    nothing and was started again from lending this one its position.
    """

    revision = session.get(GenerationPlanRevision, root.plan_revision_id)
    if revision is None:
        return None
    attempts = session.execute(
        select(GenerationPlanRevision.operation_json)
        .where(
            GenerationPlanRevision.plan_id == revision.plan_id,
            GenerationPlanRevision.operation_json["reason"].as_string() == EARLY_REPAIR_REASON,
            GenerationPlanRevision.operation_json["source_generation_run_id"].as_string()
            == root.id,
        )
        .order_by(GenerationPlanRevision.revision_number.desc())
    ).scalars()
    ordinal = next(
        (
            operation.get("source_block_ordinal")
            for operation in attempts
            if isinstance(operation, dict)
            and operation.get("repair_status") in SETTLED_ATTEMPT_STATUSES
            and operation.get("repair_reason") not in INTERRUPTED_ATTEMPT_REASONS
        ),
        None,
    )
    if type(ordinal) is not int:
        return None
    return session.scalar(
        select(GenerationSegment.id).where(
            GenerationSegment.plan_revision_id == root.plan_revision_id,
            GenerationSegment.ordinal == ordinal,
            GenerationSegment.removed.is_(False),
        )
    )


#: Statuses after which a workflow continuation job has stopped running its own
#: automatic passes, so an explicit timing repair may queue behind it.
WORKFLOW_JOB_FINISHED_STATUSES = frozenset({"succeeded", "failed", "canceled", "interrupted"})


def repair_root_refusal(session: Session, root: GenerationRun) -> str | None:
    """Why a timing repair job cannot run against this root, or ``None``.

    A repair is accepted under a root whose own job is a generation run of the
    same session, and under a voiceover generated by a workflow once that
    workflow's job has finished. While the workflow job is active the workflow
    may still run its own automatic repair or regroup, and a stop sent from the
    voiceover would reach that job, so the explicit pass waits for it to end.
    Any other root job is refused, because the execution policy would refuse
    the repair at dispatch and the queued job could only fail.
    """

    if root.job_id is None:
        return None
    root_job = session.get(Job, root.job_id)
    if root_job is not None and root_job.session_id == root.session_id:
        if root_job.kind == GENERATION_JOB_KIND:
            return None
        if root_job.kind == "workflow.continue":
            if root_job.status in WORKFLOW_JOB_FINISHED_STATUSES:
                return None
            return (
                "This voiceover's workflow is still running. Request a timing "
                "repair once the workflow has finished."
            )
    return (
        "Timing repair can only be requested for a voiceover generated directly or by a workflow."
    )


def continuation_refusal(
    session: Session, root: GenerationRun, *, check_root_job: bool = True
) -> str | None:
    """Why the root's state refuses a continuation now, or ``None``.

    Admission refuses with this message and history offers the continuation
    only without one, so the button never leads to a refusal. The worker runs
    a continuation only for a completed root, and the policy only under a
    direct generation's job or under a workflow's finished one.
    ``check_root_job=False`` leaves out that last rule for a caller that
    applies it only to the repair job, not to a preview.
    """

    if root.status == "paused" or root.pause_requested:
        return "This voiceover is paused. Resume it to continue its timing repair."
    if root.status in {"queued", "running", "pausing"}:
        # The automatic pass runs inside the generation job, which holds the
        # root here until the pass ends; a second request would only queue
        # behind it and fail.
        return "This voiceover is still running. Its timing repair continues on its own."
    if root.status != "completed":
        return "Timing repair requires a completed voiceover on its active speech plan."
    return repair_root_refusal(session, root) if check_root_job else None


def interrupted_repair_pass(session: Session, run_id: str) -> InterruptedPass | None:
    """Return the unfinished pass under ``run_id``, or ``None`` when there is none.

    ``run_id`` may be the pass's root or any marker-bearing descendant. A
    continuation exists only while the plan holds a completed repair child of
    the same pass as its active revision and no job of that pass has proved it
    finished; once the pass completes, or the plan moves outside the chain,
    this returns ``None`` and the ordinary admission checks decide.
    """

    run = session.get(GenerationRun, run_id)
    if run is None:
        return None
    snapshot = run.settings_snapshot_json if isinstance(run.settings_snapshot_json, dict) else {}
    marker = snapshot.get(EARLY_REPAIR_MARKER_KEY)
    root_id = marker if isinstance(marker, str) and marker else run.id
    root = run if root_id == run.id else session.get(GenerationRun, root_id)
    if root is None or root.session_id != run.session_id:
        return None
    plan = session.scalar(
        select(GenerationPlan).where(GenerationPlan.session_id == root.session_id)
    )
    if plan is None or not plan.active_revision_id:
        return None
    if plan.active_revision_id == root.plan_revision_id:
        # Nothing was accepted, so there is nothing to continue: the ordinary
        # pass runs from the start.
        return None
    chain = _active_chain(session, root, plan.active_revision_id)
    if not chain:
        return None
    repair_jobs = _jobs_of_kind(session, root.session_id, REPAIR_JOB_KIND, root.id)
    generation_jobs = _jobs_of_kind(session, root.session_id, GENERATION_JOB_KIND, root.id)
    # The root's own job may be a workflow continuation, whose receipt sits in
    # its stage list and which names no generation run in its payload.
    root_job = session.get(Job, root.job_id) if root.job_id else None
    # Only a receipt of this pass ends it. The pass began with the job that
    # accepted its first repair (the chain's last child); an earlier job's
    # receipt, such as an automatic pass that completed without accepting
    # anything before an explicit pass began, belongs to another pass.
    first_job = session.get(Job, chain[-1].job_id) if chain[-1].job_id else None
    for job in (*repair_jobs, *generation_jobs, *([root_job] if root_job else [])):
        if (
            first_job is not None
            and job.id != first_job.id
            and job.created_at < first_job.created_at
        ):
            continue
        if pass_completed(job.result_json):
            return None
    resume_after = _resume_after(session, root)
    if resume_after is None:
        # An acceptance without a staged revision cannot be located; refuse to
        # guess where the pass stopped.
        return None
    thresholds = (
        _thresholds(repair_jobs[-1].payload_json.get("repair_thresholds")) if repair_jobs else None
    )
    return InterruptedPass(
        root_id=root.id,
        active_run_id=chain[0].id,
        active_revision_id=plan.active_revision_id,
        thresholds=thresholds,
        resume_after_source_id=resume_after,
    )


__all__ = [
    "GENERATION_JOB_KIND",
    "INTERRUPTED_ATTEMPT_REASONS",
    "SETTLED_ATTEMPT_STATUSES",
    "continuation_refusal",
    "InterruptedPass",
    "PASS_RECEIPT_KEYS",
    "REPAIR_JOB_KIND",
    "REPAIR_RECEIPT_KEYS",
    "interrupted_repair_pass",
    "pass_completed",
    "on_active_chain",
    "pass_receipt",
    "repair_root_refusal",
    "WORKFLOW_JOB_FINISHED_STATUSES",
]
