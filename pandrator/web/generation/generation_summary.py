"""Bounded generation status for the collapsed workspace drawer."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field
from sqlalchemy import and_, case, false, func, or_, select, true
from sqlalchemy.orm import Session

from ..access.contracts import ProjectAction
from ..access.current_session_policy import require_current_session_access
from ..cast import plan_blocks
from ..db.database import Database
from ..db.models import (
    Artifact,
    AudioTake,
    GenerationPlan,
    GenerationPlanRevision,
    GenerationRun,
    Job,
    OutputAssembly,
    SessionRecord,
    generation_blocks_table,
    generation_revision_blocks_table,
)
from ..jobs.usage import sql_usage_summary
from ..plans.pronunciation_marks import MARK_KEY as PRONUNCIATION_MARK_KEY


class GenerationActivitySummary(BaseModel):
    id: str
    status: str
    progress: float
    progress_detail: str | None
    job_id: str | None = None
    usage: dict[str, Any] | None = None
    failed_count: int = 0
    failed_segment_ids: list[str] = []
    failed_ordinals: list[int] = []
    kept_previous_count: int = 0
    kept_previous_segment_ids: list[str] = []
    kept_previous_ordinals: list[int] = []
    error_message: str | None = None


class GenerationSummary(BaseModel):
    session_id: str
    plan_revision_id: str | None
    plan_source_role: str | None = None
    total: int = Field(description="All blocks in the active plan, including excluded blocks.")
    included_total: int = Field(description="Nonexcluded blocks in the active plan.")
    changed_after_recording: int = 0
    active_run: GenerationActivitySummary | None
    assembly: GenerationActivitySummary | None


# Match preferredActiveRun's status priority, before recency. This status-only
# read deliberately keeps actual repair workers; expanded histories separately
# group those children under their original run for display and controls.
_ACTIVE_RUN_STATUSES = (
    "running",
    "pausing",
    "pause_requested",
    "cancel_requested",
    "queued",
    "paused",
)


def _activity(
    identifier: str,
    status: str,
    progress: float | None,
    detail: str | None,
    *,
    completed: frozenset[str] = frozenset({"completed"}),
    job_id: str | None = None,
    usage: dict[str, Any] | None = None,
) -> GenerationActivitySummary:
    return GenerationActivitySummary(
        id=identifier,
        status=status,
        progress=1.0 if status in completed else float(progress or 0.0),
        progress_detail=detail,
        job_id=job_id,
        usage=usage,
    )


def _generation_run_usage(
    db: Session, session_id: str, generation_run_id: str
) -> dict[str, Any] | None:
    """Aggregate only the selected run's compact usage fields in SQL."""

    return sql_usage_summary(db, session_id=session_id, generation_run_id=generation_run_id)


def _changed_after_recording(db: Session, plan_revision_id: str | None) -> int:
    """Count passages changed since their active take was made, in one SQL query.

    A take that records its words is judged by them (``take_words_match``): a passage
    marked stale for another voice still says the same. Only an older take without that
    record is judged by the passage's status.
    """

    if not plan_revision_id:
        return 0
    spoken = func.coalesce(
        func.nullif(generation_blocks_table.c.optimized_text, ""),
        generation_blocks_table.c.text,
    )
    return int(
        db.scalar(
            select(func.count())
            .select_from(generation_revision_blocks_table)
            .join(
                generation_blocks_table,
                generation_blocks_table.c.id == generation_revision_blocks_table.c.block_id,
            )
            .join(
                AudioTake,
                and_(
                    AudioTake.generation_segment_id == generation_blocks_table.c.id,
                    AudioTake.is_active.is_(True),
                    AudioTake.status.in_(("completed", "stale")),
                    AudioTake.artifact_id.is_not(None),
                ),
            )
            .join(Artifact, Artifact.id == AudioTake.artifact_id)
            .where(
                generation_revision_blocks_table.c.revision_id == plan_revision_id,
                generation_revision_blocks_table.c.removed.is_(False),
                or_(
                    and_(
                        generation_blocks_table.c.status == "stale",
                        func.coalesce(
                            func.json_type(Artifact.metadata_json, "$.synthesized_text") != "text",
                            true(),
                        ),
                    ),
                    and_(
                        func.json_type(Artifact.metadata_json, "$.synthesized_text") == "text",
                        func.json_extract(Artifact.metadata_json, "$.synthesized_text") != spoken,
                        # The text the take was made from stands in for its words
                        # only where the program worked out the spoken form.
                        ~and_(
                            func.coalesce(
                                func.json_extract(Artifact.metadata_json, "$.source_text")
                                == spoken,
                                false(),
                            ),
                            or_(
                                func.coalesce(
                                    func.json_type(
                                        Artifact.metadata_json, f"$.{PRONUNCIATION_MARK_KEY}"
                                    )
                                    == "array",
                                    false(),
                                ),
                                func.coalesce(
                                    func.json_extract(Artifact.metadata_json, "$.llm_model"), ""
                                )
                                != "",
                            ),
                        ),
                    ),
                ),
            )
        )
        or 0
    )


def get_generation_summary(database: Database, session_id: str) -> dict[str, Any]:
    """Read one snapshot without hydrating plans, histories, takes or artifacts."""
    with database.snapshot_session() as db:
        require_current_session_access(db, session_id, ProjectAction.READ)
        source_artifact_id = GenerationPlanRevision.settings_json["_source_artifact_id"].as_string()
        header = db.execute(
            select(SessionRecord.id, GenerationPlanRevision.id, Artifact.role)
            .outerjoin(GenerationPlan, GenerationPlan.session_id == SessionRecord.id)
            .outerjoin(
                GenerationPlanRevision,
                and_(
                    GenerationPlanRevision.id == GenerationPlan.active_revision_id,
                    GenerationPlanRevision.plan_id == GenerationPlan.id,
                ),
            )
            .outerjoin(
                Artifact,
                and_(
                    Artifact.id == source_artifact_id,
                    Artifact.session_id == SessionRecord.id,
                    func.json_type(
                        GenerationPlanRevision.settings_json,
                        "$._source_artifact_id",
                    )
                    == "text",
                ),
            )
            .where(SessionRecord.id == session_id, SessionRecord.trashed_at.is_(None))
        ).one_or_none()
        if header is None:
            raise KeyError(session_id)
        plan_revision_id = header[1]
        plan_source_role = header[2]
        total, included_total = 0, 0
        if plan_revision_id is not None:
            total, included_total = plan_blocks.revision_block_counts(db, [plan_revision_id]).get(
                plan_revision_id, (0, 0)
            )
        run = db.execute(
            select(
                GenerationRun.id,
                GenerationRun.status,
                Job.progress,
                Job.progress_detail,
                Job.id,
                Job.result_json,
                Job.error_message,
            )
            .outerjoin(
                Job,
                and_(Job.id == GenerationRun.job_id, Job.session_id == session_id),
            )
            .where(
                GenerationRun.session_id == session_id,
                GenerationRun.status.in_(_ACTIVE_RUN_STATUSES),
            )
            .order_by(
                case(
                    {status: index for index, status in enumerate(_ACTIVE_RUN_STATUSES)},
                    value=GenerationRun.status,
                ),
                GenerationRun.sequence_number.desc(),
                GenerationRun.created_at.desc(),
                GenerationRun.id.desc(),
            )
            .limit(1)
        ).one_or_none()
        assembly = db.execute(
            select(OutputAssembly.id, OutputAssembly.status, Job.progress, Job.progress_detail)
            .outerjoin(
                Job,
                and_(Job.id == OutputAssembly.job_id, Job.session_id == session_id),
            )
            .where(OutputAssembly.session_id == session_id)
            .order_by(OutputAssembly.created_at.desc(), OutputAssembly.id.desc())
            .limit(1)
        ).one_or_none()
        active_run = None
        if run is not None:
            from .generation_failure_reads import receipt_failures, run_failure_fields

            active_run = _activity(
                *run[:4],
                job_id=run[4],
                usage=_generation_run_usage(db, session_id, run[0]),
            ).model_copy(
                update=run_failure_fields(
                    db,
                    receipt_failures(run[5]),
                    plan_revision_id=plan_revision_id,
                    run_status=run[1],
                    job_error_message=run[6],
                )
            )
        return GenerationSummary(
            session_id=session_id,
            plan_revision_id=plan_revision_id,
            plan_source_role=plan_source_role,
            total=total,
            included_total=included_total,
            changed_after_recording=_changed_after_recording(db, plan_revision_id),
            active_run=active_run,
            assembly=_activity(*assembly, completed=frozenset({"completed", "stale"}))
            if assembly is not None
            else None,
        ).model_dump()
