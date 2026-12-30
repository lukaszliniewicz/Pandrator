"""Carry audio through explicit editorial copies without replacing user edits.

Generation runs remain bound to their original immutable plan. A late result
may also become available in its active edit-copy descendant, but only an
unchanged speech input can make it a current take there.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import and_, exists, select
from sqlalchemy.orm import aliased

from ..db.models import (
    Artifact,
    AudioTake,
    GenerationPlan,
    GenerationPlanRevision,
    GenerationRun,
    GenerationSegment,
    utcnow,
)
from ..jobs.generation_scheduling import regeneration_baton_descendants
from ..voices.pronunciations import ReviewedPronunciationCache
from .speech_plan_audio_reuse import take_speaks_block_text

_BATCH = 500


def _load_by_id(session: Any, model: Any, identifiers: set[str]) -> dict[str, Any]:
    ids = sorted(identifiers)
    result: dict[str, Any] = {}
    for start in range(0, len(ids), _BATCH):
        for row in session.scalars(select(model).where(model.id.in_(ids[start : start + _BATCH]))):
            result[row.id] = row
    return result


def edit_copy_ancestors(session: Any, revision: GenerationPlanRevision) -> list[str]:
    """Stop at any actual split, merge, restore, or unrelated plan boundary."""
    result: list[str] = []
    seen = {revision.id}
    for _ in range(256):
        operation = revision.operation_json or {}
        parent_id = revision.parent_revision_id
        if (
            operation.get("reason") != "edit_copy"
            or operation.get("action") != "restore"
            or not parent_id
            or parent_id in seen
            or operation.get("target_revision_id") != parent_id
        ):
            break
        parent = session.get(GenerationPlanRevision, parent_id)
        if parent is None or parent.plan_id != revision.plan_id:
            break
        result.append(parent.id)
        seen.add(parent.id)
        revision = parent
    return result


def running_edit_ancestor(session: Any, revision_id: str) -> GenerationRun | None:
    """Find the active full run behind an editorial copy, never an unrelated run."""
    revision = session.get(GenerationPlanRevision, revision_id)
    if revision is None:
        return None
    ancestors = edit_copy_ancestors(session, revision)
    if not ancestors:
        return None
    plan = session.get(GenerationPlan, revision.plan_id)
    if plan is None or plan.active_revision_id != revision_id:
        return None
    candidates = list(
        session.scalars(
            select(GenerationRun)
            .where(
                GenerationRun.session_id == plan.session_id,
                GenerationRun.plan_revision_id.in_(ancestors),
                GenerationRun.operation == "generate",
                GenerationRun.output_generation_run_id.is_(None),
                GenerationRun.status.in_(("running", "queued", "pausing", "paused")),
            )
            .order_by(GenerationRun.sequence_number.desc())
        )
    )

    for candidate in candidates:
        if candidate.cancel_requested:
            continue
        if candidate.status in {"paused", "pausing"} and not (
            regeneration_baton_descendants(session, candidate.id, candidate.session_id)
        ):
            continue  # An explicit user pause must remain an explicit pause.
        return candidate
    return None


def _same_input(source: GenerationSegment, target: GenerationSegment) -> bool:
    from .speech_plan_context import SIGNATURE_FIELDS

    return all(
        getattr(source, field) == getattr(target, field)
        for field in SIGNATURE_FIELDS
        if field != "ordinal"
    )


def selection_guard(take: AudioTake | None) -> dict[str, Any]:
    return {
        "artifact_id": take.artifact_id if take else None,
        "revision": take.revision if take else None,
    }


def selection_is_unchanged(take: AudioTake | None, expected: dict[str, Any] | None) -> bool:
    if expected is None or selection_guard(take) == expected:
        return True
    # A worker may have filled an empty edit-copy row while this replacement
    # waited. A cloned take with revision 1 has not been explicitly selected.
    return bool(
        expected.get("artifact_id") is None
        and take is not None
        and take.parent_take_id
        and take.revision == 1
    )


def capture_selection_guards(session: Any, revision_id: str) -> dict[str, Any]:
    segment_ids = list(
        session.scalars(
            select(GenerationSegment.id).where(GenerationSegment.plan_revision_id == revision_id)
        )
    )
    guards = {segment_id: selection_guard(None) for segment_id in segment_ids}
    for start in range(0, len(segment_ids), _BATCH):
        batch = segment_ids[start : start + _BATCH]
        # Filter active rows after the segment-ID lookup so SQLite uses the
        # segment index rather than scanning the global active-take index.
        for segment_id, artifact_id, revision, is_active in session.execute(
            select(
                AudioTake.generation_segment_id,
                AudioTake.artifact_id,
                AudioTake.revision,
                AudioTake.is_active,
            ).where(
                AudioTake.generation_segment_id.in_(batch),
            )
        ):
            if is_active:
                guards[segment_id] = {"artifact_id": artifact_id, "revision": revision}
    return guards


def _latest_full_run(session: Any, revision: GenerationPlanRevision) -> GenerationRun | None:
    """The last full run of this plan or the copies it came from, finished or not.

    Its settings say how that audio was made when no run is going on any more.
    """
    return session.scalar(
        select(GenerationRun)
        .where(
            GenerationRun.plan_revision_id.in_(
                [revision.id, *edit_copy_ancestors(session, revision)]
            ),
            GenerationRun.operation == "generate",
            GenerationRun.output_generation_run_id.is_(None),
        )
        .order_by(GenerationRun.sequence_number.desc())
        .limit(1)
    )


def _take_reuse_context(session: Any, revision_id: str):
    """Snapshot and one reviewed-entry cache for a whole copy pass."""
    revision = session.get(GenerationPlanRevision, revision_id)
    plan = session.get(GenerationPlan, revision.plan_id) if revision else None
    if plan is None:
        return "", {}, None
    ancestor = running_edit_ancestor(session, revision_id) or _latest_full_run(session, revision)
    snapshot = (
        ancestor.settings_snapshot_json
        if ancestor is not None and isinstance(ancestor.settings_snapshot_json, dict)
        else {}
    )
    cache = ReviewedPronunciationCache(session, session_id=plan.session_id)
    return plan.session_id, snapshot, cache


def _copy_take(
    session: Any,
    source: GenerationSegment,
    target: GenerationSegment,
    take: AudioTake,
    artifact: Artifact,
    existing: list[AudioTake],
    expected_selection: dict[str, Any] | None = None,
    *,
    allow_activation: bool = True,
    reuse_context: tuple[str, dict[str, Any], Any] | None = None,
) -> bool:
    if target.removed or source.source_segment_ids_json != target.source_segment_ids_json:
        return False
    if any(item.artifact_id == take.artifact_id for item in existing):
        return False
    metadata = artifact.metadata_json or {}
    matches = take.status == "completed" and _same_input(source, target)
    if matches:
        _session_id, snapshot, cache = (
            reuse_context
            if reuse_context is not None
            else _take_reuse_context(session, target.plan_revision_id)
        )
        matches = take_speaks_block_text(
            metadata if isinstance(metadata, dict) else {},
            target,
            snapshot=snapshot,
            cache=cache,
        )
    # An already selected, current take is an editorial choice, not an invitation
    # for a later ancestor result to overwrite it.
    current = next((item for item in existing if item.is_active), None)
    replace_current = (
        selection_is_unchanged(current, expected_selection)
        if expected_selection is not None
        else current is not None and current.status != "completed"
    )
    activate = allow_activation and (current is None or (matches and replace_current))
    if activate:
        for item in existing:
            item.is_active = False
    clone = AudioTake(
        generation_segment_id=target.id,
        generation_run_id=None,
        artifact_id=take.artifact_id,
        parent_take_id=take.id,
        kind=take.kind,
        status="completed" if matches else "stale",
        settings_hash=take.settings_hash,
        duration_ms=take.duration_ms,
        is_active=activate,
        revision=take.revision,
    )
    session.add(clone)
    existing.append(clone)
    if activate:
        target.status = "completed" if matches else "stale"
        target.updated_at = utcnow()
    return True


def inherit_edit_copy_audio(session: Any, revision_id: str) -> int:
    """Reconcile older late arrivals at an explicit edit/generation mutation.

    This does not run from GET handlers. It repairs pre-fix edit copies as well
    as protecting a subsequent edit from dropping audio completed meanwhile.
    """
    revision = session.get(GenerationPlanRevision, revision_id)
    if revision is None:
        return 0
    ancestors = edit_copy_ancestors(session, revision)
    if not ancestors:
        return 0
    # Find the takes still to copy in SQL: in a long plan almost every ancestor
    # take is already on its target, so hydrating each segment and take to find
    # that out held the writer for most of a second.
    target = aliased(GenerationSegment)
    held = aliased(AudioTake)
    candidates = session.execute(
        select(GenerationSegment.id, AudioTake.id, target.id)
        .join(AudioTake, AudioTake.generation_segment_id == GenerationSegment.id)
        .join(Artifact, Artifact.id == AudioTake.artifact_id)
        .join(
            target,
            and_(
                target.plan_revision_id == revision_id, target.ordinal == GenerationSegment.ordinal
            ),
        )
        .where(
            GenerationSegment.plan_revision_id.in_(ancestors),
            # Concatenating keeps the planner on the revision's segments: the
            # status index would scan every take of every project.
            (AudioTake.status + "").in_(("completed", "stale")),
            target.removed.is_(False),
            ~exists().where(
                held.generation_segment_id == target.id, held.artifact_id == AudioTake.artifact_id
            ),
        )
        .order_by(AudioTake.created_at.desc(), AudioTake.id)
    ).all()
    if not candidates:
        return 0
    sources = _load_by_id(session, GenerationSegment, {source for source, _, _ in candidates})
    takes = _load_by_id(session, AudioTake, {take for _, take, _ in candidates})
    targets = _load_by_id(session, GenerationSegment, {target for _, _, target in candidates})
    artifacts = _load_by_id(session, Artifact, {value.artifact_id for value in takes.values()})
    existing_by_id: dict[str, list[AudioTake]] = {}
    target_ids = list(targets)
    for start in range(0, len(target_ids), _BATCH):
        # Ordered, so which take counts as a target's current one never depends on row order.
        for value in session.scalars(
            select(AudioTake)
            .where(AudioTake.generation_segment_id.in_(target_ids[start : start + _BATCH]))
            .order_by(AudioTake.created_at, AudioTake.id)
        ):
            existing_by_id.setdefault(value.generation_segment_id, []).append(value)
    reuse_context = _take_reuse_context(session, revision_id)
    changed = 0
    for source_id, take_id, target_id in candidates:
        if source_id == target_id:
            # A block both revisions share already holds this take.
            continue
        take = takes[take_id]
        changed += _copy_take(
            session,
            sources[source_id],
            targets[target_id],
            take,
            artifacts[take.artifact_id],
            existing_by_id.setdefault(target_id, []),
            reuse_context=reuse_context,
        )
    if changed:
        session.flush()
    return changed


def publish_to_edit_copy(
    session: Any,
    source: GenerationSegment,
    take: AudioTake,
    artifact: Artifact,
    expected_selection: dict[str, Any] | None = None,
    *,
    allow_activation: bool = True,
) -> bool:
    """Expose one successfully committed take to the active editorial descendant."""
    revision = session.get(GenerationPlanRevision, source.plan_revision_id)
    plan = session.get(GenerationPlan, revision.plan_id) if revision else None
    if plan is None or plan.active_revision_id == source.plan_revision_id:
        return False
    active = session.get(GenerationPlanRevision, plan.active_revision_id)
    if active is None or source.plan_revision_id not in edit_copy_ancestors(session, active):
        return False
    target = session.scalar(
        select(GenerationSegment).where(
            GenerationSegment.plan_revision_id == active.id,
            GenerationSegment.ordinal == source.ordinal,
        )
    )
    if target is None or target.id == source.id:
        # A shared block holds the take already; only a copy needs it carried.
        return False
    existing = list(
        session.scalars(select(AudioTake).where(AudioTake.generation_segment_id == target.id))
    )
    return _copy_take(
        session,
        source,
        target,
        take,
        artifact,
        existing,
        expected_selection,
        allow_activation=allow_activation,
        reuse_context=_take_reuse_context(session, active.id),
    )
