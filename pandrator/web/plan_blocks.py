"""Creation and loading of generation-plan block rows.

This module owns how block rows are created and how a block is loaded by its
ID: the persisted, user-visible values a block carries into a new revision,
the rows one revision needs, and the two ways of asking for a block by ID.
It also owns the plain-row view of a block (:data:`STATE_FIELDS`) that stored
hashes and the project copy are defined over, so neither depends on how the
fields are laid out in tables.
A new revision is described as a sequence of :data:`RevisionItem` values, so
the code that writes it is told which blocks it carries over untouched and
which it creates.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from functools import cache
from typing import Any, Iterable, Mapping, Sequence

from sqlalchemy import Column, case, func, insert, select
from sqlalchemy.orm import Session

from .models import (
    GenerationPlan,
    GenerationPlanRevision,
    GenerationSegment,
    generation_blocks_table,
    generation_revision_blocks_table,
)


@dataclass(frozen=True)
class KeptBlock:
    """A block of an existing revision that a new revision carries over untouched."""

    source: GenerationSegment


@dataclass(frozen=True)
class NewBlock:
    """A block that a new revision creates."""

    values: dict[str, Any]
    block_id: str | None = None   # an ID already handed to a caller


RevisionItem = KeptBlock | NewBlock


def block_values(segment: GenerationSegment) -> dict[str, Any]:
    """Return the persisted, user-visible fields for a new plan segment."""

    return {
        "ordinal": segment.ordinal,
        "source_segment_ids_json": list(segment.source_segment_ids_json or []),
        "speech_block_provenance_json": deepcopy(
            segment.speech_block_provenance_json or {}
        ),
        "alignment_group": segment.alignment_group,
        "node_kind": segment.node_kind,
        "paragraph_break_after": segment.paragraph_break_after,
        "speaker": segment.speaker,
        "text": segment.text,
        "optimized_text": segment.optimized_text,
        "speech_plan_json": deepcopy(segment.speech_plan_json or {}),
        "optimization_status": segment.optimization_status,
        "optimization_source_hash": segment.optimization_source_hash,
        "optimization_reviewed": segment.optimization_reviewed,
        "optimization_model": segment.optimization_model,
        "voice_id": segment.voice_id,
        "voice": segment.voice,
        "language": segment.language,
        "silence_after_ms": segment.silence_after_ms,
        "marked": segment.marked,
        "removed": segment.removed,
        "status": segment.status,
        "revision": 1,
    }


def add_blocks(
    session: Session,
    revision_id: str,
    rows: Sequence[tuple[dict[str, Any], str | None]],
) -> list[GenerationSegment]:
    """Add one block row per values and optional preset ID, in order.

    The caller flushes: one flush for the whole revision is what keeps a
    large edit cheap.
    """

    segments: list[GenerationSegment] = []
    if not rows:
        return segments
    plan_id = _plan_ids(session, [revision_id])[revision_id]
    for values, block_id in rows:
        segment = GenerationSegment(
            plan_id=plan_id, plan_revision_id=revision_id, **values
        )
        if block_id is not None:
            segment.id = block_id
        session.add(segment)
        segments.append(segment)
    return segments


# A block as one revision lists it, as a plain row. Guard hashes stored in the
# database and the rows a project copy carries are defined over exactly these
# names, in this order, so they must not follow a change of table layout.
STATE_FIELDS: tuple[str, ...] = (
    "id",
    "plan_revision_id",
    "ordinal",
    "source_segment_ids_json",
    "speech_block_provenance_json",
    "alignment_group",
    "node_kind",
    "paragraph_break_after",
    "speaker",
    "text",
    "optimized_text",
    "speech_plan_json",
    "optimization_status",
    "optimization_source_hash",
    "optimization_reviewed",
    "optimization_model",
    "voice_id",
    "voice",
    "language",
    "silence_after_ms",
    "marked",
    "removed",
    "status",
    "revision",
)
TIMESTAMP_FIELDS: tuple[str, ...] = ("created_at", "updated_at")

_ROW_CHUNK = 500


def state_columns() -> list[Any]:
    """Return one selectable column per state field, named after the field."""

    return [getattr(GenerationSegment, name).label(name) for name in STATE_FIELDS]


@cache
def state_column_definitions() -> Mapping[str, Column[Any]]:
    """Return the table column behind each state field (type, nullability)."""

    return {
        name: getattr(GenerationSegment, name).property.columns[0]
        for name in STATE_FIELDS
    }


def revision_block_rows(
    session: Session, revision_ids: Iterable[str]
) -> list[dict[str, Any]]:
    """Return every block of the given revisions as a row of state fields.

    Rows come ordered by revision and position.
    """

    ids = sorted(set(revision_ids))
    columns = state_columns()
    rows: list[dict[str, Any]] = []
    for start in range(0, len(ids), _ROW_CHUNK):
        rows.extend(
            dict(row)
            for row in session.execute(
                select(*columns)
                .where(
                    GenerationSegment.plan_revision_id.in_(
                        ids[start : start + _ROW_CHUNK]
                    )
                )
                .order_by(
                    GenerationSegment.plan_revision_id, GenerationSegment.ordinal
                )
            ).mappings()
        )
    return rows


def revision_block_counts(
    session: Session, revision_ids: Iterable[str]
) -> dict[str, tuple[int, int]]:
    """Return how many blocks each revision lists, and how many are not removed.

    Counting needs the list alone, so this does not touch the blocks. A
    revision that lists nothing is absent from the result.
    """

    listing = generation_revision_blocks_table
    ids = sorted(set(revision_ids))
    counts: dict[str, tuple[int, int]] = {}
    for start in range(0, len(ids), _ROW_CHUNK):
        for revision_id, total, included in session.execute(
            select(
                listing.c.revision_id,
                func.count(),
                func.coalesce(
                    func.sum(case((listing.c.removed.is_(False), 1), else_=0)), 0
                ),
            )
            .where(listing.c.revision_id.in_(ids[start : start + _ROW_CHUNK]))
            .group_by(listing.c.revision_id)
        ):
            counts[revision_id] = (int(total), int(included))
    return counts


def insert_block_rows(session: Session, rows: Sequence[Mapping[str, Any]]) -> None:
    """Insert many blocks in one statement, each a row with its ID and revision.

    For the writers that hold finished rows and need no objects back: a newly
    prepared plan and a project copy.
    """

    if not rows:
        return
    keys = set(rows[0])
    if any(set(row) != keys for row in rows):
        raise ValueError("Block rows inserted together must carry the same fields.")
    plans = _plan_ids(session, {row["plan_revision_id"] for row in rows})
    block_keys = keys.intersection(generation_blocks_table.c.keys())
    listing_keys = keys.intersection(("ordinal", "alignment_group", "removed"))
    session.execute(
        insert(generation_blocks_table),
        [
            {**{key: row[key] for key in block_keys}, "plan_id": plans[row["plan_revision_id"]]}
            for row in rows
        ],
    )
    session.execute(
        insert(generation_revision_blocks_table),
        [
            {
                **{key: row[key] for key in listing_keys},
                "revision_id": row["plan_revision_id"],
                "block_id": row["id"],
            }
            for row in rows
        ],
    )


def _plan_ids(session: Session, revision_ids: Iterable[str]) -> dict[str, str]:
    """Return the plan of each revision; a block belongs to its revision's plan."""

    ids = sorted(set(revision_ids))
    plans = {
        revision_id: plan_id
        for revision_id, plan_id in session.execute(
            select(GenerationPlanRevision.id, GenerationPlanRevision.plan_id).where(
                GenerationPlanRevision.id.in_(ids)
            )
        )
    }
    missing = [revision_id for revision_id in ids if revision_id not in plans]
    if missing:
        raise KeyError(missing[0])
    return plans


# Loads by ID. A block is shared by every revision that leaves it unchanged,
# so "the block with this ID" does not name one place in one revision. Callers
# therefore say which they mean: the block as one revision lists it, or the
# block when the ID is all they have.


def block_in_revision(
    session: Session, revision_id: str, block_id: str
) -> GenerationSegment | None:
    """Return the block as that revision lists it, or ``None`` if it does not."""

    return session.get(GenerationSegment, (revision_id, block_id))


def blocks_in_revision(
    session: Session, revision_id: str, block_ids: Iterable[str]
) -> dict[str, GenerationSegment]:
    """Return those of the given blocks that the revision lists, by ID."""

    ids = list(dict.fromkeys(block_ids))
    if not ids:
        return {}
    rows = session.scalars(
        select(GenerationSegment).where(
            GenerationSegment.plan_revision_id == revision_id,
            GenerationSegment.id.in_(ids),
        )
    )
    return {row.id: row for row in rows}


def block_by_id(session: Session, block_id: str) -> GenerationSegment | None:
    """Return the block when only its ID is known.

    Where several revisions list the block, this is the block as the plan's
    active revision lists it, and otherwise as the newest revision that does.
    Use :func:`block_in_revision` wherever a revision, run or snapshot is in
    scope. This is for callers addressed by a bare block ID, such as a route
    that receives nothing else.
    """

    return blocks_by_id(session, [block_id]).get(block_id)


def blocks_by_id(
    session: Session, block_ids: Iterable[str]
) -> dict[str, GenerationSegment]:
    """Return the given blocks by ID, each as :func:`block_by_id` would."""

    ids = list(dict.fromkeys(block_ids))
    found: dict[str, GenerationSegment] = {}
    for start in range(0, len(ids), _ROW_CHUNK):
        # Preferred listing first; the first row seen for a block wins.
        rows = session.scalars(
            select(GenerationSegment)
            .join(
                GenerationPlanRevision,
                GenerationPlanRevision.id == GenerationSegment.plan_revision_id,
            )
            .join(GenerationPlan, GenerationPlan.id == GenerationPlanRevision.plan_id)
            .where(GenerationSegment.id.in_(ids[start : start + _ROW_CHUNK]))
            .order_by(
                (GenerationPlan.active_revision_id == GenerationPlanRevision.id).desc(),
                GenerationPlanRevision.revision_number.desc(),
            )
        )
        for row in rows:
            found.setdefault(row.id, row)
    return found
