"""Creation and loading of generation-plan block rows.

This module owns how block rows are created and how a block is loaded by its
ID: the persisted, user-visible values a block carries into a new revision,
the rows one revision needs, and the two ways of asking for a block by ID.
It also owns the plain-row view of a block (:data:`STATE_FIELDS`) that stored
hashes and the project copy are defined over, so neither depends on how the
fields are laid out in tables, and the layout primitives a revision uses to
write successors of the blocks it shares: which blocks are shared, which
blocks two revisions both list, their content rows, the successors' own rows and
list entries, the list entries of the blocks a revision keeps, the parent links
of the blocks it creates, and the revision through which a block is returned
when only its ID is known.
A new revision is described as a sequence of :data:`RevisionItem` values, so
the code that writes it is told which blocks it carries over untouched and
which it creates.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from functools import cache
from typing import Any, Iterable, Mapping, Sequence, cast

from sqlalchemy import (
    Column,
    and_,
    bindparam,
    case,
    func,
    insert,
    literal,
    select,
    update,
)
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session

from .block_content import CONTENT_FIELDS
from .block_content import block_content_hash as block_content_hash
from .models import (
    GenerationPlan,
    GenerationPlanRevision,
    GenerationSegment,
    generation_block_parents_table,
    generation_blocks_table,
    generation_revision_blocks_table,
)

# Node kinds that carry a chapter or heading boundary and must stay separate
# from surrounding prose in every topology edit.
HEADING_NODE_KINDS = frozenset({"chapter_marker", "heading"})
HEADING_MERGE_REASON = "A heading stays a passage of its own, so it cannot be merged."
HEADING_RESEGMENT_REASON = "Resegment prose within a chapter; keep headings separate."


def content_hash_of_row(row: Mapping[str, Any]) -> dict[str, str]:
    """The content hash of a plain row, as the column value to insert.

    Empty for a row that does not carry the content fields: such a row keeps
    whatever the column holds, as a block without one is hashed when read.
    """

    if not all(field in row for field in CONTENT_FIELDS):
        return {}
    return {"content_hash": block_content_hash(row)}


@dataclass(frozen=True)
class KeptBlock:
    """A block of an existing revision that a new revision carries over untouched."""

    source: GenerationSegment


@dataclass(frozen=True, slots=True)
class ListedRow:
    """A block as one revision lists it, with what an edit of a neighbour reads."""

    id: str
    ordinal: int
    alignment_group: str | None
    removed: bool
    status: str
    source_segment_ids: tuple[Any, ...]


@dataclass(frozen=True)
class ListedBlock:
    """A block a new revision lists under its own ID, as the source lists it.

    Nothing of the block is written: the revision gets a list entry and the
    block stays shared with every revision that lists it. A row read by
    :func:`listed_rows` carries all a writer needs.
    """

    row: ListedRow


@dataclass(frozen=True)
class NewBlock:
    """A block that a new revision creates."""

    values: dict[str, Any]
    block_id: str | None = None   # an ID already handed to a caller


RevisionItem = KeptBlock | ListedBlock | NewBlock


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


def list_blocks(
    session: Session,
    revision_id: str,
    rows: Sequence[tuple[str, int, str | None, bool]],
) -> None:
    """List existing blocks in this revision: block ID, ordinal, group, removed.

    Nothing is written to the blocks themselves: a revision that keeps a block
    shares it with every other revision that lists it. One driver-level
    executemany writes the whole list: a split of a long book lists thousands
    of rows, and the statement costs one round trip whatever its length.
    """

    if not rows:
        return
    statement = _listing_insert_statement()
    session.connection().exec_driver_sql(
        statement,
        [
            (revision_id, block_id, ordinal, alignment_group, removed)
            for block_id, ordinal, alignment_group, removed in rows
        ],
    )


# The columns list_blocks writes, in the order its own rows give them. The
# statement is built from the table rather than spelled out, so a column that
# moves or is renamed takes the insert with it.
_LISTING_INSERT_COLUMNS = (
    "revision_id",
    "block_id",
    "ordinal",
    "alignment_group",
    "removed",
)


def _listing_insert_statement() -> str:
    """The INSERT list_blocks sends to the driver, one placeholder per column."""

    listing = generation_revision_blocks_table
    columns = ", ".join(
        f'"{listing.c[name].name}"' for name in _LISTING_INSERT_COLUMNS
    )
    values = ", ".join("?" for _name in _LISTING_INSERT_COLUMNS)
    return f'INSERT INTO "{listing.name}" ({columns}) VALUES ({values})'


def listed_rows(session: Session, revision_id: str) -> list[ListedRow]:
    """Return the blocks this revision lists, in ordinal order, removed included.

    One Core select of the list joined to the block table, carrying what an
    edit of a neighbouring block reads: the status the takes reuse turns on,
    and the source cues the alignment groups are computed from.
    """

    listing = generation_revision_blocks_table
    blocks = generation_blocks_table
    return [
        ListedRow(
            id=block_id,
            ordinal=int(ordinal),
            alignment_group=alignment_group,
            removed=bool(removed),
            status=status,
            source_segment_ids=tuple(source_segment_ids_json or []),
        )
        for (
            block_id,
            ordinal,
            alignment_group,
            removed,
            status,
            source_segment_ids_json,
        ) in session.execute(
            select(
                listing.c.block_id,
                listing.c.ordinal,
                listing.c.alignment_group,
                listing.c.removed,
                blocks.c.status,
                blocks.c.source_segment_ids_json,
            )
            .select_from(listing.join(blocks, blocks.c.id == listing.c.block_id))
            .where(listing.c.revision_id == revision_id)
            .order_by(listing.c.ordinal)
        )
    ]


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
    prepared plan and a project copy. A row carrying the content fields gets
    the hash of its own content, since the block class never sees these rows.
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
            {
                **{key: row[key] for key in block_keys},
                "plan_id": plans[row["plan_revision_id"]],
                **content_hash_of_row(row),
            }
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


def listing_revisions(
    session: Session, block_ids: Iterable[str]
) -> dict[str, str]:
    """For each block, the revision through which :func:`block_by_id` returns it."""

    ids = list(dict.fromkeys(str(value) for value in block_ids if str(value)))
    found: dict[str, str] = {}
    listing = generation_revision_blocks_table
    for start in range(0, len(ids), _ROW_CHUNK):
        for block_id, revision_id in session.execute(
            select(listing.c.block_id, listing.c.revision_id)
            .join(
                generation_blocks_table,
                generation_blocks_table.c.id == listing.c.block_id,
            )
            .join(GenerationPlan, GenerationPlan.id == generation_blocks_table.c.plan_id)
            .where(
                listing.c.block_id.in_(ids[start : start + _ROW_CHUNK]),
                listing.c.revision_id == GenerationPlan.active_revision_id,
            )
        ):
            found[block_id] = revision_id
    rest = [block_id for block_id in ids if block_id not in found]
    for start in range(0, len(rest), _ROW_CHUNK):
        for block_id, revision_id in session.execute(
            select(listing.c.block_id, listing.c.revision_id)
            .join(
                GenerationPlanRevision,
                GenerationPlanRevision.id == listing.c.revision_id,
            )
            .where(listing.c.block_id.in_(rest[start : start + _ROW_CHUNK]))
            .order_by(
                listing.c.block_id,
                GenerationPlanRevision.revision_number.desc(),
            )
        ):
            found.setdefault(block_id, revision_id)
    return found


def first_revisions(session: Session, block_ids: Iterable[str]) -> dict[str, str]:
    """For each block, the revision that created it: the oldest that lists it.

    A revision lists only blocks it creates or blocks an earlier revision
    listed, so the oldest listing is the creating one. What was recorded about
    a block when it arrived, such as the provenance of copied audio, names
    this revision, however many later revisions have kept the block since.
    """

    ids = list(dict.fromkeys(str(value) for value in block_ids if str(value)))
    found: dict[str, str] = {}
    listing = generation_revision_blocks_table
    for start in range(0, len(ids), _ROW_CHUNK):
        chunk = ids[start : start + _ROW_CHUNK]
        oldest = (
            select(
                listing.c.block_id,
                func.min(GenerationPlanRevision.revision_number).label("number"),
            )
            .join(GenerationPlanRevision, GenerationPlanRevision.id == listing.c.revision_id)
            .where(listing.c.block_id.in_(chunk))
            .group_by(listing.c.block_id)
            .subquery()
        )
        for block_id, revision_id in session.execute(
            select(listing.c.block_id, listing.c.revision_id)
            .join(GenerationPlanRevision, GenerationPlanRevision.id == listing.c.revision_id)
            .join(
                oldest,
                and_(
                    oldest.c.block_id == listing.c.block_id,
                    oldest.c.number == GenerationPlanRevision.revision_number,
                ),
            )
            .where(listing.c.block_id.in_(chunk))
        ):
            found[block_id] = revision_id
    return found


def newest_listing_numbers(session: Session, block_ids: Iterable[str]) -> dict[str, int]:
    """For each block, the number of the newest revision that lists it."""

    ids = list(dict.fromkeys(str(value) for value in block_ids if str(value)))
    found: dict[str, int] = {}
    listing = generation_revision_blocks_table
    for start in range(0, len(ids), _ROW_CHUNK):
        for block_id, number in session.execute(
            select(listing.c.block_id, func.max(GenerationPlanRevision.revision_number))
            .join(GenerationPlanRevision, GenerationPlanRevision.id == listing.c.revision_id)
            .where(listing.c.block_id.in_(ids[start : start + _ROW_CHUNK]))
            .group_by(listing.c.block_id)
        ):
            found[block_id] = int(number)
    return found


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
    # The active revision's listings first, one object per block at most.
    for start in range(0, len(ids), _ROW_CHUNK):
        rows = session.scalars(
            select(GenerationSegment)
            .join(GenerationPlan, GenerationPlan.id == GenerationSegment.plan_id)
            .where(
                GenerationSegment.id.in_(ids[start : start + _ROW_CHUNK]),
                GenerationSegment.plan_revision_id
                == GenerationPlan.active_revision_id,
            )
        )
        for row in rows:
            found.setdefault(row.id, row)
    missing = [block_id for block_id in ids if block_id not in found]
    if missing:
        by_revision: dict[str, list[str]] = {}
        for block_id, revision_id in listing_revisions(session, missing).items():
            by_revision.setdefault(revision_id, []).append(block_id)
        for revision_id, listed in by_revision.items():
            found.update(blocks_in_revision(session, revision_id, listed))
    return found


# The layout of a block as each revision lists it: which blocks a revision
# holds, the rows one revision needs when it writes successors, and the
# revision through which a block is asked for when only its ID is known.


def shared_blocks(session: Session, block_ids: Iterable[str]) -> set[str]:
    """Return those of the given blocks that more than one revision lists."""

    ids = list(dict.fromkeys(str(value) for value in block_ids if str(value)))
    if not ids:
        return set()
    listing = generation_revision_blocks_table
    shared: set[str] = set()
    with session.no_autoflush:
        for start in range(0, len(ids), _ROW_CHUNK):
            shared.update(
                session.scalars(
                    select(listing.c.block_id)
                    .where(listing.c.block_id.in_(ids[start : start + _ROW_CHUNK]))
                    .group_by(listing.c.block_id)
                    .having(func.count() > 1)
                )
            )
    return shared


def revisions_listing(session: Session, block_ids: Iterable[str]) -> dict[str, list[str]]:
    """For each revision that lists any of the given blocks, those blocks, in the order given."""

    ids = list(dict.fromkeys(str(value) for value in block_ids if str(value)))
    order = {block_id: index for index, block_id in enumerate(ids)}
    listing = generation_revision_blocks_table
    found: dict[str, list[str]] = {}
    with session.no_autoflush:
        for start in range(0, len(ids), _ROW_CHUNK):
            for revision_id, block_id in session.execute(
                select(listing.c.revision_id, listing.c.block_id).where(
                    listing.c.block_id.in_(ids[start : start + _ROW_CHUNK])
                )
            ):
                found.setdefault(revision_id, []).append(block_id)
    return {
        revision_id: sorted(listed, key=order.__getitem__)
        for revision_id, listed in sorted(found.items())
    }


def kept_blocks(
    session: Session, source_revision_id: str, revision_id: str
) -> set[str]:
    """Return the blocks both revisions list, by ID.

    These are the blocks the second revision kept rather than created. A
    staged revision owns its blocks, so it keeps none of an earlier revision's
    and the result is empty.
    """

    listing = generation_revision_blocks_table
    source = listing.alias("source_listing")
    target = listing.alias("target_listing")
    return set(
        session.scalars(
            select(target.c.block_id)
            .select_from(target.join(source, source.c.block_id == target.c.block_id))
            .where(
                source.c.revision_id == source_revision_id,
                target.c.revision_id == revision_id,
            )
        )
    )


def content_rows(
    session: Session, block_ids: Iterable[str]
) -> list[dict[str, Any]]:
    """Return the given blocks' rows of the content table, in the order given."""

    ids = list(dict.fromkeys(str(value) for value in block_ids if str(value)))
    rows: dict[str, dict[str, Any]] = {}
    for start in range(0, len(ids), _ROW_CHUNK):
        for row in session.execute(
            select(generation_blocks_table).where(
                generation_blocks_table.c.id.in_(ids[start : start + _ROW_CHUNK])
            )
        ).mappings():
            rows[row["id"]] = dict(row)
    return [rows[block_id] for block_id in ids if block_id in rows]


def list_successors(
    session: Session,
    revision_id: str,
    rows: Sequence[Mapping[str, Any]],
    parents: Mapping[str, str],
) -> None:
    """Insert these blocks and list each in this revision in place of its parent.

    ``parents`` maps a new block's ID to the ID of the block it succeeds.
    """

    if not rows:
        return
    keys = set(rows[0])
    if any(set(row) != keys for row in rows):
        raise ValueError("Block rows inserted together must carry the same fields.")
    for start in range(0, len(rows), _ROW_CHUNK):
        session.execute(
            insert(generation_blocks_table),
            [
                # The successor carries its predecessor's content, sometimes
                # with markup remapped onto its new ID, so its hash is its own.
                {**row, **content_hash_of_row(row)}
                for row in rows[start : start + _ROW_CHUNK]
            ],
        )
    listing = generation_revision_blocks_table
    re_points = [
        {"b_revision_id": revision_id, "b_old_id": old_id, "b_new_id": new_id}
        for new_id, old_id in parents.items()
    ]
    re_pointed = 0
    for start in range(0, len(re_points), _ROW_CHUNK):
        re_pointed += int(
            cast(
                CursorResult[Any],
                session.execute(
                    update(listing)
                    .where(
                        listing.c.revision_id == bindparam("b_revision_id"),
                        listing.c.block_id == bindparam("b_old_id"),
                    )
                    .values(block_id=bindparam("b_new_id")),
                    re_points[start : start + _ROW_CHUNK],
                ),
            ).rowcount
            or 0
        )
    if re_pointed != len(parents):
        raise RuntimeError("A block to succeed is not listed by this revision.")
    for start in range(0, len(re_points), _ROW_CHUNK):
        session.execute(
            insert(generation_block_parents_table),
            [
                {"block_id": point["b_new_id"], "parent_id": point["b_old_id"]}
                for point in re_points[start : start + _ROW_CHUNK]
            ],
        )


def add_parents(session: Session, pairs: Iterable[tuple[str, str]]) -> None:
    """Record which block each new block was made from, ignoring known pairs.

    ``pairs`` are ``child, parent``. A block reached twice from the same parent
    keeps one link.
    """

    rows = [
        {"block_id": child, "parent_id": parent}
        for child, parent in dict.fromkeys(pairs)
        if child != parent
    ]
    for start in range(0, len(rows), _ROW_CHUNK):
        session.execute(
            sqlite_insert(generation_block_parents_table).on_conflict_do_nothing(),
            rows[start : start + _ROW_CHUNK],
        )


# How far :func:`listed_successors` follows parent links. A content edit gives
# a block one successor; a handful of steps covers a chain of edits.
_SUCCESSOR_STEPS = 8


def related_blocks(
    session: Session, block_id: str, revision_id: str, *, include_removed: bool = False
) -> list[str]:
    """The blocks a revision lists in this block's place, in its order.

    They are its descendants there. Without any, each block it was made from is
    asked in turn, so an edited one is found beside one that is still listed.
    When one of them has no place there, nobody can tell where this block begins
    and ends, and the result is empty. Removed blocks count as a place, but are
    only returned with ``include_removed``.
    """

    parents = generation_block_parents_table
    listing = generation_revision_blocks_table
    places: dict[str, tuple[int, bool]] = {}
    asked: set[str] = set()
    pending = [block_id]
    while pending:
        current = pending.pop()
        if current in asked:
            continue
        asked.add(current)
        reached = select(literal(current).label("id")).cte("descendants", recursive=True)
        reached = reached.union(
            select(parents.c.block_id).join(reached, parents.c.parent_id == reached.c.id)
        )
        here = session.execute(
            select(listing.c.block_id, listing.c.ordinal, listing.c.removed).where(
                listing.c.revision_id == revision_id,
                listing.c.block_id.in_(select(reached.c.id)),
            )
        ).all()
        if here:
            places.update({found: (ordinal, removed) for found, ordinal, removed in here})
            continue
        made_from = session.scalars(
            select(parents.c.parent_id).where(parents.c.block_id == current)
        ).all()
        if not made_from:
            return []
        pending.extend(made_from)
    return [
        found
        for found, (_ordinal, removed) in sorted(places.items(), key=lambda item: item[1][0])
        if include_removed or not removed
    ]


def listed_successors(
    session: Session, revision_id: str, block_ids: Iterable[str]
) -> dict[str, str]:
    """For each given block the revision does not list, the descendant it lists.

    A content edit inside a revision gives one of its blocks a successor that
    no lineage map records; the links in ``generation_block_parents`` do.
    Blocks the revision lists are not in the result, and neither is a block
    that has no descendant the revision lists.
    """

    ids = list(dict.fromkeys(str(value) for value in block_ids if str(value)))
    if not ids:
        return {}
    listing = generation_revision_blocks_table
    # One query answers which of the given blocks this revision lists: IDs
    # only, and the revision's whole list when a whole plan is asked about,
    # which is how annotation copying calls this for every revision of a chain.
    listed_ids = select(listing.c.block_id).where(listing.c.revision_id == revision_id)
    if len(ids) <= _ROW_CHUNK:
        listed_ids = listed_ids.where(listing.c.block_id.in_(ids))
    listed_here = set(session.scalars(listed_ids))
    pending: dict[str, str] = {
        block_id: block_id for block_id in ids if block_id not in listed_here
    }
    result: dict[str, str] = {}
    if not pending:
        return result
    parents = generation_block_parents_table
    for _step in range(_SUCCESSOR_STEPS):
        if not pending:
            break
        children: dict[str, list[tuple[str, bool]]] = {}
        asked = sorted(pending)
        for start in range(0, len(asked), _ROW_CHUNK):
            for parent_id, child_id, listed in session.execute(
                select(parents.c.parent_id, parents.c.block_id, listing.c.revision_id)
                .outerjoin(
                    listing,
                    and_(
                        listing.c.block_id == parents.c.block_id,
                        listing.c.revision_id == revision_id,
                    ),
                )
                .where(parents.c.parent_id.in_(asked[start : start + _ROW_CHUNK]))
                .order_by(parents.c.parent_id, parents.c.block_id)
            ):
                children.setdefault(parent_id, []).append((child_id, listed is not None))
        following: dict[str, str] = {}
        for intermediate, origin in pending.items():
            for child_id, listed in children.get(intermediate, []):
                if listed:
                    result[origin] = child_id
                    break
                following.setdefault(child_id, origin)
        pending = {
            intermediate: origin
            for intermediate, origin in following.items()
            if origin not in result
        }
    return result
