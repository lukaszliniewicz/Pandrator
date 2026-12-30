"""Recast admission and undo inside short caller-owned write transactions."""

from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import Table, case, func, insert, select, update
from sqlalchemy.orm import Session

from ..access.contracts import ProjectAction
from ..access.generation_resource_policy import require_generation_resource_access
from ..artifacts.output_assembly_lifecycle import mark_output_assemblies_stale
from ..cast import plan_blocks
from ..db.batches import in_batches, rows_by_id
from ..db.models import (
    Artifact,
    AudioTake,
    GenerationPlan,
    GenerationRun,
    GenerationSegmentRevision,
    utcnow,
)
from ..jobs.generation_scheduling import generation_resource_keys
from ..plans.generation_edit_audio import capture_selection_guards
from ..plans.speech_plan_audio_reuse import take_words_match
from ..settings.settings_policy import RevisionConflict, stable_hash
from .generation_audio_versions import (
    audio_version_undo_updates,
    initialize_audio_version,
    mark_audio_version_undone,
    take_is_available,
)
from .generation_segment_edits import segment_history_values
from .generation_selection import collect_row_state
from .generation_start_preparation import snapshot_guard

if TYPE_CHECKING:
    from .generation_service import GenerationService


def start_recast_in_session(
    generation: GenerationService,
    session: Session,
    session_id: str,
    prepared: dict[str, Any],
    expected_selection_hash: str,
) -> dict[str, Any]:
    """Publish one previewed standalone run without compiling under the writer lock."""
    require_generation_resource_access(session, "session", session_id, ProjectAction.RUN)
    preview = prepared["preview"]
    from .generation_recast import collect_recast_job_guard

    if preview["selection_hash"] != expected_selection_hash:
        raise RevisionConflict("The cast or audio changed. Review a fresh recast preview.")
    if preview.get("blocked_reason"):
        raise ValueError(preview["blocked_reason"])
    targets = list(prepared["target_segment_ids"])
    if not targets:
        raise ValueError("There are no selected recordings to regenerate.")
    revision_id = preview["speech_plan_revision_id"]
    plan = session.scalar(select(GenerationPlan).where(GenerationPlan.session_id == session_id))
    fresh_settings, _ = generation.settings.resolve(session_id)
    if (
        plan is None
        or plan.active_revision_id != revision_id
        or stable_hash(fresh_settings) != prepared["resolved_settings_hash"]
        or snapshot_guard(session, session_id, revision_id) != prepared["snapshot_guard"]
        or collect_recast_job_guard(session, session_id, revision_id)
        != prepared["active_job_guard"]
        or collect_row_state(session, revision_id) != prepared["row_state"]
    ):
        raise RevisionConflict(
            "The plan, cast, settings or audio changed. Review a fresh recast preview."
        )
    snapshot = deepcopy(prepared["frozen_snapshot"])
    snapshot["generation_request_segment_ids"] = targets
    snapshot["generation_selection_guards"] = capture_selection_guards(session, revision_id)
    snapshot["generation_recast_controls_revision"] = preview["controls_revision"]
    sequence = (
        int(
            session.scalar(
                select(func.max(GenerationRun.sequence_number)).where(
                    GenerationRun.session_id == session_id
                )
            )
            or 0
        )
        + 1
    )
    run = GenerationRun(
        session_id=session_id,
        plan_revision_id=revision_id,
        sequence_number=sequence,
        operation="regenerate",
        status="queued",
        settings_snapshot_json=snapshot,
        settings_hash=stable_hash(snapshot),
    )
    session.add(run)
    session.flush()
    initialize_audio_version(
        session, run, prepared["baseline_take_ids"], targets, prepared["selector_records"]
    )
    job = generation.jobs.enqueue_in_session(
        session,
        "generation.run",
        {
            "generation_run_id": run.id,
            "speech_plan_revision_id": revision_id,
            "segment_ids": targets,
            "operation": "regenerate",
        },
        session_id=session_id,
        resource_keys=generation_resource_keys(session_id, snapshot),
    )
    run.job_id = job.id
    run.updated_at = utcnow()
    session.flush()
    result = generation._run_payload(session, run)
    assert result is not None
    return result


def _apply_undo_selections(
    session: Session,
    session_id: str,
    revision_id: str,
    updates: list[tuple[str, str | None, int]],
) -> None:
    """Apply the previewed take selections with bounded statements.

    One access proof covers the whole run; takes, artifacts and blocks are read
    in batches, history is one insert and output assemblies are invalidated once.
    """
    segment_ids = [segment_id for segment_id, _, _ in updates]
    segments = plan_blocks.blocks_in_revision(session, revision_id, segment_ids)
    takes_by_segment: dict[str, list[AudioTake]] = defaultdict(list)
    for group in in_batches(segment_ids):
        for take in session.scalars(
            select(AudioTake).where(AudioTake.generation_segment_id.in_(group))
        ).all():
            takes_by_segment[take.generation_segment_id].append(take)
    selected_takes: dict[str, AudioTake] = rows_by_id(
        session, AudioTake, (take_id for _, take_id, _ in updates if take_id)
    )
    all_takes = (take for takes in takes_by_segment.values() for take in takes)
    artifacts: dict[str, Artifact] = rows_by_id(
        session,
        Artifact,
        (take.artifact_id for take in [*selected_takes.values(), *all_takes] if take.artifact_id),
    )
    now = utcnow()
    history: list[dict[str, Any]] = []
    for segment_id, take_id, expected_revision in updates:
        segment = segments.get(segment_id)
        take = selected_takes.get(take_id) if take_id else None
        if segment is None or (
            take_id is not None and (take is None or take.generation_segment_id != segment_id)
        ):
            raise KeyError(take_id)
        if segment.revision != expected_revision:
            raise RevisionConflict("The generation segment changed in another client.")
        artifact = artifacts.get(take.artifact_id or "") if take is not None else None
        if take is not None and not take_is_available(take, artifact):
            raise ValueError("Only an available audio take can be selected.")
        history.append({**segment_history_values(segment), "created_at": now})
        if take is None:
            segment.status = "ready"
        else:
            assert artifact is not None
            metadata = artifact.metadata_json or {}
            segment.status = (
                "stale" if take_words_match(metadata, segment) is False else "completed"
            )
        segment.revision += 1
        segment.updated_at = now
    active_ids = {take_id for _, take_id, _ in updates if take_id}
    for group in in_batches(segment_ids):
        session.execute(
            update(AudioTake)
            .where(AudioTake.generation_segment_id.in_(group))
            .values(
                is_active=case((AudioTake.id.in_(active_ids), True), else_=False),
                revision=AudioTake.revision + 1,
            )
            .execution_options(synchronize_session=False)
        )
    for takes in takes_by_segment.values():
        for take in takes:
            session.expire(take)
    if history:
        with session.no_autoflush:
            session.execute(insert(cast(Table, GenerationSegmentRevision.__table__)), history)
    session.flush()
    mark_output_assemblies_stale(session, session_id)


def undo_recast_in_session(
    generation: GenerationService,
    session: Session,
    run_id: str,
    expected_selection_hash: str,
) -> dict[str, Any]:
    """Restore affected audio choices atomically, keeping current casting intent."""
    session_id = require_generation_resource_access(session, "run", run_id, ProjectAction.EDIT)
    updates = audio_version_undo_updates(session, run_id, expected_selection_hash)
    run = session.get(GenerationRun, run_id)
    assert run is not None
    _apply_undo_selections(session, session_id, run.plan_revision_id, updates)
    mark_audio_version_undone(session, run_id)
    session.flush()
    result = generation._run_payload(session, run)
    assert result is not None
    return {"run": result, "restored_count": len(updates)}
