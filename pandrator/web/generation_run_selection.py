"""Resolve the audio take selected by a generation run for each segment."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy import CompoundSelect, Subquery, func, literal, select, tuple_, union_all
from sqlalchemy.orm import Session

from .models import (
    AudioTake,
    GenerationRun,
    GenerationSegment,
    generation_run_takes_table,
)

_AVAILABLE_TAKE_STATUSES = ("completed", "stale")
_GUARDED_SELECTION_BATCH_SIZE = 250


def run_take_candidates(
    session_id: str, plan_revision_id: str, max_sequence: int
) -> Subquery:
    """Every take the runs of this session and revision used up to ``max_sequence``.

    A run owns what it produced (``AudioTake.generation_run_id``) and lists what
    it kept without making it. Both are candidates here, carrying the run they
    belong to and whether the take is listed, so one ranking answers for the
    resolver, the coverage counts and the comparison exports.
    """
    produced = (
        select(
            AudioTake.id.label("take_id"),
            AudioTake.generation_segment_id.label("segment_id"),
            GenerationRun.id.label("run_id"),
            GenerationRun.sequence_number.label("run_sequence"),
            literal(0).label("listed"),
            AudioTake.created_at.label("created_at"),
        )
        .join(GenerationRun, GenerationRun.id == AudioTake.generation_run_id)
        .where(
            GenerationRun.session_id == session_id,
            GenerationRun.plan_revision_id == plan_revision_id,
            GenerationRun.sequence_number <= max_sequence,
            AudioTake.status.in_(_AVAILABLE_TAKE_STATUSES),
        )
    )
    listed = (
        select(
            AudioTake.id.label("take_id"),
            AudioTake.generation_segment_id.label("segment_id"),
            GenerationRun.id.label("run_id"),
            GenerationRun.sequence_number.label("run_sequence"),
            literal(1).label("listed"),
            AudioTake.created_at.label("created_at"),
        )
        .select_from(generation_run_takes_table)
        .join(AudioTake, AudioTake.id == generation_run_takes_table.c.take_id)
        .join(GenerationRun, GenerationRun.id == generation_run_takes_table.c.run_id)
        .where(
            GenerationRun.session_id == session_id,
            GenerationRun.plan_revision_id == plan_revision_id,
            GenerationRun.sequence_number <= max_sequence,
            AudioTake.status.in_(_AVAILABLE_TAKE_STATUSES),
        )
    )
    return union_all(produced, listed).subquery("run_take_candidates")


def candidate_order(candidates: Subquery) -> tuple[Any, ...]:
    """Rank candidates per block: newest run first, then the newest take.

    Within one run a take it produced wins over a take it lists. That is the
    order the copies had: a clone was written at the start, before anything the
    run produced, so the run's own take came first.
    """
    return (
        candidates.c.run_sequence.desc(),
        candidates.c.listed,
        candidates.c.created_at.desc(),
        candidates.c.take_id.desc(),
    )


def listed_take_ids(session: Session, run_id: str) -> set[str]:
    """The takes one run lists."""
    return set(
        session.scalars(
            select(generation_run_takes_table.c.take_id).where(
                generation_run_takes_table.c.run_id == run_id
            )
        )
    )


def run_take_ids(run_id: str) -> CompoundSelect[tuple[str]]:
    """The take IDs a run produced or lists, for readers of "the run's takes"."""
    produced = select(AudioTake.id).where(AudioTake.generation_run_id == run_id)
    listed = select(generation_run_takes_table.c.take_id).where(
        generation_run_takes_table.c.run_id == run_id
    )
    return produced.union(listed)


def answering_run(session: Session, run: GenerationRun) -> GenerationRun:
    """The run whose audio ``run`` answers for: its output run, if it has one.

    A regenerate of some blocks writes its takes into its source run, so the
    two have one selection, the output run's, with that run's own guards when
    it is a standalone regenerate. A link to another session or plan is not
    followed.
    """
    if run.output_generation_run_id is None:
        return run
    output = session.get(GenerationRun, run.output_generation_run_id)
    if (
        output is None
        or output.session_id != run.session_id
        or output.plan_revision_id != run.plan_revision_id
    ):
        return run
    return output


def resolve_generation_run_take_ids(
    session: Session,
    run: GenerationRun,
    *,
    segment_ids: Sequence[str] | None = None,
) -> dict[str, str]:
    """Return the selected take per current segment in ``run``'s plan.

    Normal selection is cumulative within the same session and plan, ending at
    the selected run's sequence, over the takes those runs produced and the
    takes they list. Standalone partial regenerations can also retain untouched
    edit-copy audio through the artifact identities captured in that run's
    immutable settings snapshot. A run that wrote into another answers as that
    run (``answering_run``).
    """
    run = answering_run(session, run)
    scoped_ids = list(dict.fromkeys(segment_ids)) if segment_ids is not None else None
    if scoped_ids == []:
        return {}

    # Uncorrelated: the query it filters reads the same table, and SQLAlchemy
    # 2.1 refuses a subquery that auto-correlation leaves without a FROM.
    eligible_segments = select(GenerationSegment.id).where(
        GenerationSegment.plan_revision_id == run.plan_revision_id,
        GenerationSegment.removed.is_(False),
    ).correlate(None)
    if scoped_ids is not None:
        eligible_segments = eligible_segments.where(
            GenerationSegment.id.in_(scoped_ids)
        )

    candidates = run_take_candidates(
        run.session_id, run.plan_revision_id, run.sequence_number
    )
    ranked_takes = (
        select(
            candidates.c.take_id,
            candidates.c.segment_id,
            func.row_number()
            .over(
                partition_by=candidates.c.segment_id,
                order_by=candidate_order(candidates),
            )
            .label("take_rank"),
        )
        .select_from(candidates)
        .join(GenerationSegment, GenerationSegment.id == candidates.c.segment_id)
        .where(
            GenerationSegment.plan_revision_id == run.plan_revision_id,
            GenerationSegment.removed.is_(False),
            GenerationSegment.id.in_(eligible_segments),
        )
        .subquery()
    )
    selected = {
        segment_id: take_id
        for segment_id, take_id in session.execute(
            select(ranked_takes.c.segment_id, ranked_takes.c.take_id).where(
                ranked_takes.c.take_rank == 1
            )
        )
    }

    snapshot = run.settings_snapshot_json
    if not (
        run.operation == "regenerate"
        and run.output_generation_run_id is None
        and isinstance(snapshot, Mapping)
    ):
        return selected

    requested_ids = snapshot.get("generation_request_segment_ids")
    selection_guards = snapshot.get("generation_selection_guards")
    if (
        not isinstance(requested_ids, list)
        or not requested_ids
        or any(not isinstance(item, str) or not item for item in requested_ids)
        or not isinstance(selection_guards, Mapping)
    ):
        return selected

    requested = set(requested_ids)
    in_scope = set(scoped_ids) if scoped_ids is not None else None
    guarded_pairs: list[tuple[str, str]] = []
    for segment_id, guard in selection_guards.items():
        if not isinstance(segment_id, str):
            continue
        if in_scope is not None and segment_id not in in_scope:
            continue
        if segment_id in requested or segment_id in selected:
            continue
        if not isinstance(guard, Mapping):
            continue
        artifact_id = guard.get("artifact_id")
        if isinstance(artifact_id, str) and artifact_id:
            guarded_pairs.append((segment_id, artifact_id))

    for start in range(0, len(guarded_pairs), _GUARDED_SELECTION_BATCH_SIZE):
        pairs = guarded_pairs[start : start + _GUARDED_SELECTION_BATCH_SIZE]
        guarded_rank = (
            select(
                AudioTake.id.label("take_id"),
                AudioTake.generation_segment_id.label("segment_id"),
                func.row_number()
                .over(
                    partition_by=AudioTake.generation_segment_id,
                    order_by=(AudioTake.created_at.desc(), AudioTake.id.desc()),
                )
                .label("take_rank"),
            )
            .join(
                GenerationSegment,
                GenerationSegment.id == AudioTake.generation_segment_id,
            )
            .where(
                tuple_(AudioTake.generation_segment_id, AudioTake.artifact_id).in_(
                    pairs
                ),
                GenerationSegment.plan_revision_id == run.plan_revision_id,
                GenerationSegment.removed.is_(False),
                AudioTake.status.in_(_AVAILABLE_TAKE_STATUSES),
                AudioTake.created_at <= run.created_at,
            )
            .subquery()
        )
        for segment_id, take_id in session.execute(
            select(guarded_rank.c.segment_id, guarded_rank.c.take_id).where(
                guarded_rank.c.take_rank == 1
            )
        ):
            selected.setdefault(segment_id, take_id)

    return selected
