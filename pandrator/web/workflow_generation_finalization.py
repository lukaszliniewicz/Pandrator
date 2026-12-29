"""Generation run finalization with explicit database and verification dependencies."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any, TypeGuard

from sqlalchemy import func, insert, select, union

from . import plan_blocks
from .database import Database
from .generation_audio_versions import audio_version_summary
from .generation_run_selection import resolve_generation_run_take_ids
from .job_lease_fence import OWNED_JOB_STATUSES, job_lease_held, require_job_lease
from .models import (
    Artifact,
    AudioTake,
    GenerationRun,
    GenerationSegment,
    Job,
    generation_run_takes_table,
    utcnow,
)


def _standalone_regenerate(run: GenerationRun | None) -> TypeGuard[GenerationRun]:
    return (
        run is not None
        and run.operation == "regenerate"
        and run.output_generation_run_id is None
    )


def finalize_generation_run(
    database: Database,
    *,
    run_id: str,
    output_run_id: str,
    plan_revision_id: str,
    operation: str,
    repair_requested: bool,
    declined: int = 0,
    nothing_spoken: bool = False,
    keep_parent_completed: bool = False,
) -> tuple[str, int]:
    """Count remaining segments and settle the run in one write transaction.

    With ``nothing_spoken`` the run was refused every passage it asked for, and it
    has ``failed`` unless the book has recordings from before.

    ``declined`` segments make the run partial even when each kept an earlier
    take and so no longer counts as remaining.
    """
    with database.immediate_session() as session:
        require_job_lease(session)
        run = session.get(GenerationRun, run_id)
        if run is None:
            raise KeyError(run_id)
        version_summary = audio_version_summary(run)
        nothing_recorded = False
        if version_summary is not None:
            incomplete = int(version_summary["remaining_count"])
            repair_requested = False
        elif operation == "rvc":
            incomplete = int(
                session.scalar(
                    select(func.count())
                    .select_from(GenerationSegment)
                    .where(
                        GenerationSegment.plan_revision_id == plan_revision_id,
                        GenerationSegment.removed.is_(False),
                        GenerationSegment.status != "completed",
                    )
                )
                or 0
            )
        elif operation == "regenerate" and _standalone_regenerate(
            output_run := (
                run
                if output_run_id == run_id
                else session.get(GenerationRun, output_run_id)
            )
        ):
            # The output run is what a person assembles, so it is judged as its
            # own selection judges it, guards included, whichever run wrote last.
            selected_take_ids = resolve_generation_run_take_ids(session, output_run)
            segment_states = session.execute(
                select(GenerationSegment.id, GenerationSegment.status).where(
                    GenerationSegment.plan_revision_id == plan_revision_id,
                    GenerationSegment.removed.is_(False),
                )
            )
            incomplete = sum(
                1
                for segment_id, status in segment_states
                if status != "completed" or segment_id not in selected_take_ids
            )
        else:
            completed_terms = [
                select(AudioTake.generation_segment_id)
                .where(
                    AudioTake.generation_run_id == output_run_id,
                    AudioTake.status == "completed",
                    AudioTake.artifact_id.is_not(None),
                )
                .distinct(),
                # A listed take was completed when the run listed it, as
                # the copy was: a missing-only run that rendered five blocks
                # of five thousand must not finish partial.
                select(generation_run_takes_table.c.block_id).where(
                    generation_run_takes_table.c.run_id == output_run_id
                ),
            ]
            if bool((run.settings_snapshot_json or {}).get("missing_only")):
                # A missing-only continuation completes an interrupted whole
                # voiceover: takes recorded by other runs count as done too.
                completed_terms.append(
                    select(AudioTake.generation_segment_id).where(
                        AudioTake.generation_segment_id.in_(
                            select(GenerationSegment.id).where(
                                GenerationSegment.plan_revision_id == plan_revision_id,
                                GenerationSegment.removed.is_(False),
                            )
                        ),
                        AudioTake.is_active.is_(True),
                        AudioTake.status == "completed",
                        AudioTake.artifact_id.is_not(None),
                    )
                )
            completed_segments = union(*completed_terms)
            incomplete, recorded = session.execute(
                select(
                    func.count().filter(~GenerationSegment.id.in_(completed_segments)),
                    func.count().filter(GenerationSegment.id.in_(completed_segments)),
                )
                .select_from(GenerationSegment)
                .where(
                    GenerationSegment.plan_revision_id == plan_revision_id,
                    GenerationSegment.removed.is_(False),
                )
            ).one()
            nothing_recorded = nothing_spoken and not recorded
        final_status = (
            "failed" if nothing_recorded else "partial" if incomplete or declined else "completed"
        )
        if run.cancel_requested or run.status in {"cancel_requested", "canceled"}:
            final_status = run.status
            if version_summary is not None and final_status not in {"cancel_requested", "canceled"}:
                final_status = "canceled"
                run.status = final_status
                run.updated_at = utcnow()
        elif (version_summary is not None and run.status == "failed"
              and version_summary["generated_count"] == 0):
            final_status = "failed"
        elif run.pause_requested or run.status in {"pausing", "pause_requested", "paused"}:
            final_status = "paused"
            if run.status != "paused":
                run.status = "paused"
                run.updated_at = utcnow()
            if version_summary is not None:
                final_status = "paused"
        else:
            held_for_repair = repair_requested and final_status == "completed"
            run.status = "running" if held_for_repair else final_status
            run.updated_at = utcnow()
            if held_for_repair:
                _record_first_pass_status(session, run, final_status)
        if (
            (run.settings_snapshot_json or {}).get("missing_only")
            and final_status in {"completed", "partial"}
        ):
            _list_kept_takes(session, output_run_id, plan_revision_id)
        if output_run_id != run_id and final_status in {"completed", "partial"}:
            output_run = session.get(GenerationRun, output_run_id)
            if (
                output_run is not None
                and output_run.status in {"completed", "partial", "failed", "canceled"}
                and not (
                    keep_parent_completed
                    and final_status == "partial"
                    and output_run.status == "completed"
                    and output_run.operation in {"generate", "resume"}
                )
            ):
                output_run.status = final_status
                output_run.updated_at = utcnow()
    return final_status, incomplete


def _list_kept_takes(session: Any, run_id: str, plan_revision_id: str) -> None:
    """List the recordings a continuation counted as done and did not make.

    A run's audio is what it recorded and what it lists. A passage recorded on
    its own after the run stopped is neither, and assembly would miss it.
    """

    own = union(
        select(AudioTake.generation_segment_id).where(
            AudioTake.generation_run_id == run_id,
            AudioTake.status == "completed",
            AudioTake.artifact_id.is_not(None),
        ),
        select(generation_run_takes_table.c.block_id).where(
            generation_run_takes_table.c.run_id == run_id
        ),
    )
    listed = {
        block_id: {"run_id": run_id, "block_id": block_id, "take_id": take_id}
        for block_id, take_id in session.execute(
            select(AudioTake.generation_segment_id, AudioTake.id)
            .join(
                GenerationSegment,
                GenerationSegment.id == AudioTake.generation_segment_id,
            )
            .where(
                GenerationSegment.plan_revision_id == plan_revision_id,
                GenerationSegment.removed.is_(False),
                GenerationSegment.id.not_in(own),
                AudioTake.is_active.is_(True),
                AudioTake.status == "completed",
                AudioTake.artifact_id.is_not(None),
            )
            .order_by(AudioTake.created_at, AudioTake.id)
        )
    }
    if listed:
        session.execute(insert(generation_run_takes_table), list(listed.values()))


def _record_first_pass_status(
    session: Any, run: GenerationRun, final_status: str
) -> None:
    """Keep the finished first pass's status on the job that is still running.

    The optional pass runs inside the same job, after synthesis finished. If
    that job is lost (a dead worker, an expired lease) the queue projects it as
    a failure, which would report a finished voiceover as failed. The job's own
    result is replaced only on success, so the first pass's status survives a
    failure and the projection can use it instead.
    """

    job = session.get(Job, run.job_id) if run.job_id else None
    if job is None or job.kind not in {"generation.run", "workflow.continue"}:
        return
    result = job.result_json if isinstance(job.result_json, dict) else {}
    job.result_json = {
        **result,
        "first_pass_status": final_status,
        "first_pass_run_id": run.id,
    }
    job.updated_at = utcnow()


def restore_optional_pass_status(database: Database, run_id: str, final_status: str) -> str:
    """Restore the first-pass result or settle a durable stop request."""
    with database.immediate_session() as session:
        current = session.get(GenerationRun, run_id)
        if current is None:
            return final_status
        if not job_lease_held(session, statuses=OWNED_JOB_STATUSES):
            # The job was handed on (reaped, then perhaps resumed by a new
            # job): the run's status is no longer this worker's to restore.
            return current.status
        if current.cancel_requested or current.status in {"cancel_requested", "canceled"}:
            return current.status
        if current.pause_requested or current.status in {"pausing", "pause_requested", "paused"}:
            if current.status != "paused":
                current.status = "paused"
                current.updated_at = utcnow()
            return "paused"
        current.status = final_status
        return final_status


def finalize_run_audio_verification(
    database: Database,
    run_id: str,
    *,
    find_outliers: Callable[[Sequence[float | None]], dict[int, dict[str, float]]],
    add_warning: Callable[[dict[str, Any], dict[str, float]], dict[str, Any]],
) -> int:
    """Check the latest available take per segment within this output run."""
    warning_segment_ids: set[str] = set()
    newly_marked_segment_ids: set[str] = set()
    with database.immediate_session() as session:
        require_job_lease(session)
        # The takes name the run's blocks; a bare block ID would resolve to the
        # active revision's listing, which may be another revision's row.
        run_revision_id = session.scalar(
            select(GenerationRun.plan_revision_id).where(GenerationRun.id == run_id)
        )
        rows = list(
            session.execute(
                select(AudioTake, Artifact)
                .join(Artifact, AudioTake.artifact_id == Artifact.id)
                .where(
                    AudioTake.generation_run_id == run_id,
                    AudioTake.status == "completed",
                )
                .order_by(AudioTake.created_at.desc())
            ).all()
        )
        grouped: dict[tuple[str, str], list[tuple[AudioTake, Artifact, dict[str, Any]]]] = {}
        seen_segments: set[str] = set()
        for take, artifact in rows:
            if take.generation_segment_id in seen_segments:
                continue
            seen_segments.add(take.generation_segment_id)
            metadata = dict(artifact.metadata_json or {})
            verification = metadata.get("audio_verification")
            if not isinstance(verification, dict) or verification.get("mode") != "signal":
                continue
            if verification.get("status") != "passed":
                warning_segment_ids.add(take.generation_segment_id)
            key = (str(take.kind or ""), str(take.settings_hash or ""))
            grouped.setdefault(key, []).append((take, artifact, verification))

        for entries in grouped.values():
            values = [(entry[2].get("metrics") or {}).get("rms_dbfs") for entry in entries]
            for index, detail in find_outliers(values).items():
                take, artifact, verification = entries[index]
                had_outlier = any(
                    isinstance(issue, dict) and issue.get("code") == "run_rms_outlier"
                    for issue in verification.get("issues") or []
                )
                metadata = dict(artifact.metadata_json or {})
                metadata["audio_verification"] = add_warning(verification, detail)
                artifact.metadata_json = metadata
                artifact.updated_at = utcnow()
                warning_segment_ids.add(take.generation_segment_id)
                if not had_outlier:
                    newly_marked_segment_ids.add(take.generation_segment_id)

        for segment_id in newly_marked_segment_ids:
            segment = (
                plan_blocks.block_in_revision(session, run_revision_id, segment_id)
                if run_revision_id is not None
                else plan_blocks.block_by_id(session, segment_id)
            )
            if segment is not None:
                segment.marked = True
                segment.updated_at = utcnow()
    return len(warning_segment_ids)
