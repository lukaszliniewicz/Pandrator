"""The entries of a speaker plan, stored as rows.

A plan holds one entry per block it plans: the unit the block was planned with
(the spoken text and four structure fields as columns, the rest as JSON) and the
annotation the plan has for that block, if it has one. ``performance_entries``
holds the entries and ``performance_plan_entries`` lists which entry a plan uses
for a block. Nothing else names either table.

An entry may be listed by more than one plan, which is how a plan derived from
another keeps what it does not change: :func:`share` lists the source plan's
entries for the blocks a carried plan keeps. The rule that follows from it is
that a writer never changes a row another plan lists. ``set_annotations``,
``set_units``, ``move`` and ``replace_entry`` find which of the entries they
touch another plan also lists (:func:`states` shows the carry the same rows):
an entry this plan alone lists is updated in place, a shared one is copied into
a new row and this plan's list row is pointed at the copy. ``drop`` and
``delete_plans`` remove a plan's list rows and then only those entries that no
list row names any more.

Every call returns new dictionaries, which the caller owns, and no row or table
is handed out. ``IN`` lists are chunked, as ``plan_blocks`` chunks them.
"""

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import (
    Select,
    and_,
    bindparam,
    case,
    delete,
    func,
    insert,
    literal,
    or_,
    select,
    true,
    update,
)
from sqlalchemy.orm import Session

from ..cast.speech_annotation_records import SPEECH_XML_KEY
from ..db import models as m

# How many IDs one statement names, as the block tables chunk them.
_ROW_CHUNK = 500

# The unit's keys that are stored as columns rather than in ``unit_json``.
_UNIT_JSON_KEYS = ("id", "ordinal", "spoken_text")
_STRUCTURE = ("speaker", "language", "node_kind", "section_id")


def _chunks(values: Sequence[Any]):
    for start in range(0, len(values), _ROW_CHUNK):
        yield values[start : start + _ROW_CHUNK]


def _record_columns(record: Mapping[str, Any] | None) -> dict[str, Any]:
    """The annotation column and the two values the table derives from it."""

    if record is None:
        return {"annotation_json": None, "decision": None, "locked": False}
    # ``record_annotation`` would only drop the markup key, and copy the whole
    # record to do it: both values are the record's own.
    return {
        "annotation_json": dict(record),
        "decision": record.get("decision"),
        "locked": bool(record.get("locked")),
    }


def _unit_columns(unit: Mapping[str, Any] | None) -> dict[str, Any]:
    """A unit's spoken text and structure columns, ``NULL`` for what it lacks."""

    if unit is None:
        return {"spoken_text": None, **{name: None for name in _STRUCTURE}}
    columns: dict[str, Any] = {"spoken_text": unit.get("spoken_text")}
    for name in _STRUCTURE:
        value = unit.get(name)
        columns[name] = value if isinstance(value, str) else None
    return columns


def _unit_json(unit: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """A unit as the JSON column stores it: without ID, position, spoken text."""

    if unit is None:
        return None
    return {key: value for key, value in dict(unit).items() if key not in _UNIT_JSON_KEYS}


def _entry_row(
    plan: m.PerformancePlan,
    block_id: str,
    unit: Mapping[str, Any] | None,
    record: Mapping[str, Any] | None,
    manual: bool,
) -> dict[str, Any]:
    """One new entry row for this plan's block."""

    return {
        "id": m.new_id(),
        "session_id": plan.session_id,
        "block_id": block_id,
        "unit_json": _unit_json(unit),
        **_unit_columns(unit),
        **_record_columns(record),
        # The flag says where a record came from, so an entry without one is
        # not manual: a batch may still fill it.
        "manual": manual and record is not None,
        "created_at": m.utcnow(),
    }


def _rows(
    session: Session,
    plan: m.PerformancePlan,
    block_ids: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    """The plan's entries, each with its place in the plan's revision.

    An entry whose block the plan's revision does not list has no place, and
    comes last. Rows are ordered by block ID within a place.
    """

    listings = m.generation_revision_blocks_table
    plans = m.performance_plan_entries_table
    entries = m.performance_entries_table
    statement = (
        select(
            plans.c.block_id,
            listings.c.ordinal,
            entries.c.id.label("entry_id"),
            entries.c.unit_json,
            entries.c.spoken_text,
            entries.c.annotation_json,
            entries.c.manual,
        )
        .select_from(
            plans.join(entries, entries.c.id == plans.c.entry_id).outerjoin(
                listings,
                and_(
                    listings.c.revision_id == plan.plan_revision_id,
                    listings.c.block_id == plans.c.block_id,
                ),
            )
        )
        .where(plans.c.plan_id == plan.id)
    )
    ids = None if block_ids is None else list(dict.fromkeys(str(v) for v in block_ids))
    if ids is not None and not ids:
        return []
    found: list[dict[str, Any]] = []
    for chunk in [None] if ids is None else list(_chunks(ids)):
        query = statement if chunk is None else statement.where(plans.c.block_id.in_(chunk))
        found.extend(dict(row) for row in session.execute(query).mappings())
    found.sort(
        key=lambda row: (
            row["ordinal"] is None,
            row["ordinal"] if row["ordinal"] is not None else 0,
            row["block_id"],
        )
    )
    return found


def _unit_statement(plan: m.PerformancePlan):
    """The joined statement a unit is read from, and the tables it joins."""

    listings = m.generation_revision_blocks_table
    plans = m.performance_plan_entries_table
    entries = m.performance_entries_table
    joined = plans.join(entries, entries.c.id == plans.c.entry_id).join(
        listings,
        and_(
            listings.c.revision_id == plan.plan_revision_id,
            listings.c.block_id == plans.c.block_id,
        ),
    )
    statement = select(
        plans.c.block_id,
        listings.c.ordinal,
        entries.c.unit_json,
        entries.c.spoken_text,
    ).select_from(joined)
    return joined, statement


def _unit_filter(filter: str) -> Any:
    """The condition a named filter puts on a unit's entry."""

    entries = m.performance_entries_table
    if filter == "all":
        return true()
    if filter == "directed":
        return entries.c.decision == "steer"
    if filter == "unreviewed":
        return entries.c.annotation_json.is_(None)
    if filter == "locked":
        return entries.c.locked.is_(True)
    raise ValueError("filter must be one of all, directed, unreviewed, locked.")


def _unit_row(row: Any) -> dict[str, Any]:
    """One unit, shaped as :func:`units` shapes it."""

    return {
        **row["unit_json"],
        "id": row["block_id"],
        "ordinal": int(row["ordinal"]),
        "spoken_text": row["spoken_text"],
    }


def _write_new_entries(
    session: Session, plan: m.PerformancePlan, rows: Sequence[dict[str, Any]]
) -> None:
    """Insert these entry rows and list each of them for the plan."""

    for chunk in _chunks(list(rows)):
        session.execute(insert(m.performance_entries_table), chunk)
        session.execute(
            insert(m.performance_plan_entries_table),
            [
                {
                    "plan_id": plan.id,
                    "block_id": row["block_id"],
                    "entry_id": row["id"],
                }
                for row in chunk
            ],
        )


def _shared_entries(
    session: Session, plan: m.PerformancePlan, entry_ids: Iterable[str]
) -> set[str]:
    """Which of these entries another plan also lists."""

    listings = m.performance_plan_entries_table
    ids = list(dict.fromkeys(str(value) for value in entry_ids))
    shared: set[str] = set()
    for chunk in _chunks(ids):
        shared.update(
            session.scalars(
                select(listings.c.entry_id).where(
                    listings.c.entry_id.in_(chunk),
                    listings.c.plan_id != plan.id,
                )
            )
        )
    return shared


def _detach(
    session: Session,
    plan: m.PerformancePlan,
    wanted: Sequence[tuple[str, str, Mapping[str, Any], str | None]],
) -> None:
    """Copy shared entries into new rows and point this plan's list at them.

    ``wanted`` are ``(entry ID, the block this plan lists it under, the column
    changes, the block the copy moves to or ``None``)``. Every column the change
    does not name is the old row's; the copy takes a new ID and timestamp, and
    the old row is left as it is.
    """

    if not wanted:
        return
    entries = m.performance_entries_table
    listings = m.performance_plan_entries_table
    old: dict[str, dict[str, Any]] = {}
    ids = list(dict.fromkeys(item[0] for item in wanted))
    for chunk in _chunks(ids):
        for row in session.execute(select(entries).where(entries.c.id.in_(chunk))).mappings():
            old[row["id"]] = dict(row)
    rows: list[dict[str, Any]] = []
    points: list[dict[str, Any]] = []
    for entry_id, block_id, changes, moves_to in wanted:
        held = old.get(entry_id)
        if held is None:
            continue
        created = m.new_id()
        rows.append(
            {
                **held,
                **changes,
                "id": created,
                "block_id": moves_to or held["block_id"],
                "created_at": m.utcnow(),
            }
        )
        points.append(
            {
                "b_plan": plan.id,
                "b_block": block_id,
                "b_new_entry": created,
                "b_new_block": moves_to or held["block_id"],
            }
        )
    for chunk in _chunks(rows):
        session.execute(insert(entries), chunk)
    statement = (
        update(listings)
        .where(
            listings.c.plan_id == bindparam("b_plan"),
            listings.c.block_id == bindparam("b_block"),
        )
        .values(entry_id=bindparam("b_new_entry"), block_id=bindparam("b_new_block"))
    )
    for chunk in _chunks(points):
        session.execute(statement, chunk)


def _apply(
    session: Session,
    plan: m.PerformancePlan,
    changes: Sequence[tuple[str, str, dict[str, Any]]],
) -> None:
    """Apply one change per entry, copying the rows another plan also lists.

    ``changes`` are ``(entry ID, block ID, columns)``; the block ID is the one
    this plan's list row names. An entry only this plan lists is updated in
    place, in one statement per chunk.
    """

    if not changes:
        return
    shared = _shared_entries(session, plan, [item[0] for item in changes])
    _detach(
        session,
        plan,
        [
            (entry_id, block_id, values, None)
            for entry_id, block_id, values in changes
            if entry_id in shared
        ],
    )
    in_place = [item for item in changes if item[0] not in shared]
    if not in_place:
        return
    entries = m.performance_entries_table
    columns = list(in_place[0][2])
    statement = (
        update(entries)
        .where(entries.c.id == bindparam("b_entry_id"))
        .values({column: bindparam(f"b_{column}") for column in columns})
    )
    rows = [
        {
            "b_entry_id": entry_id,
            **{f"b_{column}": values[column] for column in columns},
        }
        for entry_id, _block_id, values in in_place
    ]
    for chunk in _chunks(rows):
        session.execute(statement, chunk)


def share(
    session: Session,
    plan: m.PerformancePlan,
    source: m.PerformancePlan,
    block_ids: Iterable[str],
) -> set[str]:
    """List the source plan's entries for these blocks in ``plan`` too.

    One ``INSERT ... SELECT`` per chunk. Returns the block IDs that got a list
    row, which are those the source had an entry for; a block it holds nothing
    for is left to the caller.
    """

    ids = list(dict.fromkeys(str(value) for value in block_ids))
    listings = m.performance_plan_entries_table
    listed: set[str] = set()
    for chunk in _chunks(ids):
        rows = session.execute(
            insert(listings)
            .from_select(
                ["plan_id", "block_id", "entry_id"],
                select(literal(plan.id), listings.c.block_id, listings.c.entry_id).where(
                    listings.c.plan_id == source.id,
                    listings.c.block_id.in_(chunk),
                ),
            )
            .returning(listings.c.block_id)
        ).scalars()
        listed.update(rows)
    return listed


def _kept_entries(
    columns: Sequence[Any],
    source: m.PerformancePlan,
    source_revision_id: str,
    revision_id: str,
) -> Any:
    """This plan's entries for the blocks two revisions both list, units only.

    One select of the source plan's list and the two revisions' lists, narrowed
    to entries that hold a unit: a block without one is not carried at all.
    Both ways round :func:`share_kept` read their blocks from here, so the long
    way cannot list what the short one leaves out.
    """

    listings = m.performance_plan_entries_table
    entries = m.performance_entries_table
    blocks = m.generation_revision_blocks_table
    before = blocks.alias("source_listing")
    after = blocks.alias("target_listing")
    return (
        select(*columns)
        .select_from(
            listings.join(entries, entries.c.id == listings.c.entry_id)
            .join(before, before.c.block_id == listings.c.block_id)
            .join(after, after.c.block_id == listings.c.block_id)
        )
        .where(
            listings.c.plan_id == source.id,
            before.c.revision_id == source_revision_id,
            after.c.revision_id == revision_id,
            entries.c.unit_json.is_not(None),
        )
    )


def share_kept(
    session: Session,
    plan: m.PerformancePlan,
    source: m.PerformancePlan,
    source_revision_id: str,
    revision_id: str,
    exclude: Iterable[str],
) -> set[str]:
    """List the source plan's entries for the blocks both revisions keep.

    One ``INSERT ... SELECT ... RETURNING``, over the two revisions' lists
    instead of an ID per block: a carry of a long book lists thousands of
    entries and names none of them. Only a block whose entry holds a unit is
    listed, since a block without one is not carried at all, and the blocks in
    ``exclude``, which the edit rewrote, are left out.

    A statement can name only so many exclusions, so a large ``exclude`` asks
    the source's own entries which blocks it holds a unit for, takes the
    excluded ones out and lists the rest with :func:`share`.
    """

    listings = m.performance_plan_entries_table
    excluded = {str(value) for value in exclude}
    if len(excluded) > _ROW_CHUNK:
        held = set(
            session.scalars(
                _kept_entries(
                    (listings.c.block_id,),
                    source,
                    source_revision_id,
                    revision_id,
                )
            )
        )
        return share(session, plan, source, sorted(held - excluded))
    query = _kept_entries(
        (literal(plan.id), listings.c.block_id, listings.c.entry_id),
        source,
        source_revision_id,
        revision_id,
    )
    if excluded:
        query = query.where(listings.c.block_id.not_in(sorted(excluded)))
    return set(
        session.execute(
            insert(listings)
            .from_select(["plan_id", "block_id", "entry_id"], query)
            .returning(listings.c.block_id)
        ).scalars()
    )


def _own_root(xml: Any, block_id: Any) -> Any:
    """Whether a markup value is NULL or starts with ``<segment id="{block}"``."""

    # The closing quote too: a root whose ID only begins with this one names
    # another block.
    prefix = literal('<segment id="') + block_id + literal('"')
    return or_(xml.is_(None), func.substr(xml, 1, func.length(prefix)) == prefix)


@dataclass(frozen=True, slots=True)
class EntryState:
    """What one of a plan's entries holds, as SQL can see it.

    ``canonical`` is true when every markup the entry holds starts with its own
    block's root: such markup needs no remap when the entry is carried, which
    is the test ``generation_cast_runtime.moved_markup`` makes. ``has_structure`` is
    true when the unit holds all four structure fields: a unit made before they
    were recorded cannot show that its block's speaker, language, node kind or
    section is unchanged (``performance_validity.judge_block``).
    ``unit_markup_is_record`` is true when the unit's markup and the record's
    are both present and equal: such a unit is what a copy of the entry would
    build, while a unit an edit left behind holds its block's earlier markup.
    """

    has_unit: bool
    has_record: bool
    source_hash: str | None
    canonical: bool
    has_structure: bool
    unit_markup_is_record: bool


@dataclass(frozen=True, slots=True)
class KeptState:
    """What one of a plan's entries holds for a block two revisions both list.

    The five values :class:`EntryState` gives that a carry decides on; whether
    the entry's markup and its record agree is not one of them, since a
    carried plan lists the entry rather than copying it.
    """

    has_unit: bool
    has_record: bool
    source_hash: str | None
    canonical: bool
    has_structure: bool


def _state_expressions(listings: Any, entries: Any) -> list[Any]:
    """The five state values, read from any listing of a plan's entries.

    Both readers of an entry's state build them here, so a carry that decides
    whether to list an entry and a read that shows one ask the same question of
    the same columns.
    """

    unit_xml = func.json_extract(entries.c.unit_json, "$.speech_xml")
    record_xml = func.json_extract(entries.c.annotation_json, f"$.{SPEECH_XML_KEY}")
    return [
        entries.c.unit_json.is_not(None),
        entries.c.annotation_json.is_not(None),
        func.json_extract(entries.c.unit_json, "$.source_hash"),
        and_(
            _own_root(unit_xml, listings.c.block_id),
            _own_root(record_xml, listings.c.block_id),
        ),
        # Present, as ``judge_block`` asks: ``json_type`` is NULL only for a
        # missing key, and a block without a node kind stores JSON null.
        and_(
            *(func.json_type(entries.c.unit_json, f"$.{name}").is_not(None) for name in _STRUCTURE)
        ),
    ]


def kept_states(
    session: Session,
    plan: m.PerformancePlan,
    source_revision_id: str,
    revision_id: str,
) -> dict[str, KeptState]:
    """For each block both revisions list that the plan has an entry for, its state.

    One select over the plan's list and the two revisions' lists, all in SQL,
    and no ID chunks: a carry asks about every block it keeps, and the answer
    is already in the two lists.
    """

    listings = m.performance_plan_entries_table
    entries = m.performance_entries_table
    blocks = m.generation_revision_blocks_table
    before = blocks.alias("source_listing")
    after = blocks.alias("target_listing")
    statement: Select[*tuple[Any, ...]] = (
        select(listings.c.block_id, *_state_expressions(listings, entries))
        .select_from(
            listings.join(entries, entries.c.id == listings.c.entry_id)
            .join(before, before.c.block_id == listings.c.block_id)
            .join(after, after.c.block_id == listings.c.block_id)
        )
        .where(
            listings.c.plan_id == plan.id,
            before.c.revision_id == source_revision_id,
            after.c.revision_id == revision_id,
        )
    )
    found: dict[str, KeptState] = {}
    for (
        block_id,
        has_unit,
        has_record,
        source_hash,
        canonical,
        has_structure,
    ) in session.execute(statement):
        found[block_id] = KeptState(
            has_unit=bool(has_unit),
            has_record=bool(has_record),
            source_hash=source_hash,
            canonical=bool(canonical),
            has_structure=bool(has_structure),
        )
    return found


def states(
    session: Session,
    plan: m.PerformancePlan,
    block_ids: Iterable[str] | None = None,
) -> dict[str, EntryState]:
    """For each of these blocks the plan has an entry for, what it holds.

    One select per chunk, all in SQL: no JSON is decoded in Python. Without
    ``block_ids`` every entry the plan lists is read in one select.
    """

    listings = m.performance_plan_entries_table
    entries = m.performance_entries_table
    unit_xml = func.json_extract(entries.c.unit_json, "$.speech_xml")
    record_xml = func.json_extract(entries.c.annotation_json, f"$.{SPEECH_XML_KEY}")
    statement: Select[*tuple[Any, ...]] = (
        select(
            listings.c.block_id,
            *_state_expressions(listings, entries),
            # Both present and equal: NULL on either side is not equality.
            and_(
                unit_xml.is_not(None),
                record_xml.is_not(None),
                unit_xml == record_xml,
            ),
        )
        .select_from(listings.join(entries, entries.c.id == listings.c.entry_id))
        .where(listings.c.plan_id == plan.id)
    )
    ids = None if block_ids is None else list(dict.fromkeys(str(value) for value in block_ids))
    if ids is not None and not ids:
        return {}
    found: dict[str, EntryState] = {}
    for chunk in [None] if ids is None else list(_chunks(ids)):
        query = statement if chunk is None else statement.where(listings.c.block_id.in_(chunk))
        for (
            block_id,
            has_unit,
            has_record,
            source_hash,
            canonical,
            has_structure,
            unit_markup_is_record,
        ) in session.execute(query):
            found[block_id] = EntryState(
                has_unit=bool(has_unit),
                has_record=bool(has_record),
                source_hash=source_hash,
                canonical=bool(canonical),
                has_structure=bool(has_structure),
                unit_markup_is_record=bool(unit_markup_is_record),
            )
    return found


@dataclass(frozen=True, slots=True)
class UnitScalars:
    """What a plan unit holds, as SQL can read it without decoding the JSON.

    ``structure`` holds a field only when the unit stores it (a unit made
    before the fields were recorded stores none of them), with the value
    ``json_extract`` reads. A JSON null, as a block without a node kind
    stores, reads as ``None``, which is what the decoded unit holds too.
    """

    has_record: bool
    text_hash: Any
    structure: Mapping[str, Any]

    def minimal_unit(self) -> dict[str, Any]:
        """The unit as ``judge_block`` reads it before it fits new text."""

        return {"text_hash": self.text_hash, **self.structure}


def unit_scalars(session: Session, plan: m.PerformancePlan) -> dict[str, UnitScalars]:
    """For each block :func:`unit_map` returns, its unit as scalar values.

    One select, with no JSON decoded in Python: whether the entry holds a
    record, the unit's ``text_hash``, and each structure field's presence and
    value. ``performance_validity.plan_validity`` settles from these the blocks
    it can and reads the whole unit only for the blocks whose text changed.
    The keys are in the order :func:`units` returns them.
    """

    listings = m.generation_revision_blocks_table
    plans = m.performance_plan_entries_table
    entries = m.performance_entries_table
    statement: Select[*tuple[Any, ...]] = (
        select(
            plans.c.block_id,
            entries.c.annotation_json.is_not(None),
            func.json_extract(entries.c.unit_json, "$.text_hash"),
            # Present, as ``judge_block`` asks and ``states`` reads it:
            # ``json_type`` is NULL only for a missing key.
            *(func.json_type(entries.c.unit_json, f"$.{name}").is_not(None) for name in _STRUCTURE),
            *(func.json_extract(entries.c.unit_json, f"$.{name}") for name in _STRUCTURE),
        )
        .select_from(
            plans.join(entries, entries.c.id == plans.c.entry_id).join(
                listings,
                and_(
                    listings.c.revision_id == plan.plan_revision_id,
                    listings.c.block_id == plans.c.block_id,
                ),
            )
        )
        .where(plans.c.plan_id == plan.id, entries.c.unit_json.is_not(None))
        .order_by(listings.c.ordinal, plans.c.block_id)
    )
    found: dict[str, UnitScalars] = {}
    for row in session.execute(statement):
        block_id, has_record, text_hash = row[0], row[1], row[2]
        present = row[3 : 3 + len(_STRUCTURE)]
        values = row[3 + len(_STRUCTURE) :]
        found[str(block_id)] = UnitScalars(
            has_record=bool(has_record),
            text_hash=text_hash,
            structure={
                name: value
                for name, here, value in zip(_STRUCTURE, present, values, strict=True)
                if here
            },
        )
    return found


def units(
    session: Session,
    plan: m.PerformancePlan,
    block_ids: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    """The plan's units in the order of the plan's revision.

    All of them, or those of the given blocks. A block the plan's revision does
    not list is not returned, whatever the plan holds for it.
    """

    result = []
    for row in _rows(session, plan, block_ids):
        if row["unit_json"] is None or row["ordinal"] is None:
            continue
        result.append(
            {
                **row["unit_json"],
                "id": row["block_id"],
                "ordinal": int(row["ordinal"]),
                "spoken_text": row["spoken_text"],
            }
        )
    return result


def unit_map(
    session: Session,
    plan: m.PerformancePlan,
    block_ids: Iterable[str] | None = None,
) -> dict[str, dict[str, Any]]:
    """The same units, by block ID."""

    return {str(unit["id"]): unit for unit in units(session, plan, block_ids)}


def unit(session: Session, plan: m.PerformancePlan, block_id: str) -> dict[str, Any] | None:
    """The plan's unit for one block, whether or not the revision lists it.

    ``rename_blocks`` needs this: it runs after a successor has taken the
    block's place in the revision, so :func:`units` no longer returns the
    entry whose markup it has to move. ``ordinal`` is ``None`` when the
    revision lists no block with this ID.
    """

    rows = _rows(session, plan, [block_id])
    row = rows[0] if rows else None
    if row is None or row["unit_json"] is None:
        return None
    return {
        **row["unit_json"],
        "id": row["block_id"],
        "ordinal": None if row["ordinal"] is None else int(row["ordinal"]),
        "spoken_text": row["spoken_text"],
    }


def unit_page(
    session: Session,
    plan: m.PerformancePlan,
    *,
    filter: str = "all",
    block_ids: Iterable[str] | None = None,
    offset: int = 0,
    limit: int | None = None,
) -> tuple[int, list[dict[str, Any]]]:
    """How many units match a filter, and one page of them.

    The units are those :func:`units` would return, in its order, restricted to
    ``block_ids`` when given and to the filter: every unit, one whose record
    steers, one without a record, or one whose record is locked. ``limit``
    ``None`` reads no page, for a caller that needs only the count.

    One count and one page select, in SQL: no record is decoded to count a
    decision, because the entry's ``decision`` and ``locked`` columns are the
    record's own values.
    """

    plans = m.performance_plan_entries_table
    entries = m.performance_entries_table
    listings = m.generation_revision_blocks_table
    joined, statement = _unit_statement(plan)
    conditions = [
        plans.c.plan_id == plan.id,
        entries.c.unit_json.is_not(None),
        _unit_filter(filter),
    ]
    ids = None if block_ids is None else list(dict.fromkeys(str(value) for value in block_ids))
    if ids is not None:
        if not ids:
            return 0, []
        conditions.append(plans.c.block_id.in_(ids))
    total = int(session.scalar(select(func.count()).select_from(joined).where(*conditions)) or 0)
    if limit is None:
        return total, []
    rows = session.execute(
        statement.where(*conditions)
        .order_by(listings.c.ordinal, plans.c.block_id)
        .offset(offset)
        .limit(limit)
    ).mappings()
    return total, [_unit_row(row) for row in rows]


def neighbour_units(
    session: Session,
    plan: m.PerformancePlan,
    block_ids: Iterable[str],
    before: int,
    after: int,
) -> list[dict[str, Any]]:
    """These units and the units a context window reads around them.

    The neighbours are the plan's own units, in the order :func:`units` returns
    them: a block the plan holds no unit for is not one, so the unit before a
    target is the nearest one before it, not the block before it. The window
    over this list is the window over the plan's whole list (see
    ``speech_plan_context.semantic_context_window``).

    One select for the targets and one indexed ``ORDER BY ... LIMIT`` select
    per side per target: the ordinal is unique within the plan's revision, so
    the nearest units are the ones nearest by ordinal.
    """

    plans = m.performance_plan_entries_table
    entries = m.performance_entries_table
    listings = m.generation_revision_blocks_table
    _, statement = _unit_statement(plan)
    ids = list(dict.fromkeys(str(value) for value in block_ids))
    if not ids:
        return []

    def read(*conditions, order=None, count=None) -> list[Any]:
        query = statement.where(
            plans.c.plan_id == plan.id,
            entries.c.unit_json.is_not(None),
            *conditions,
        )
        if order is not None:
            query = query.order_by(order).limit(count)
        return [dict(row) for row in session.execute(query).mappings()]

    found: dict[str, dict[str, Any]] = {}
    targets = read(plans.c.block_id.in_(ids))
    for target in targets:
        found[target["block_id"]] = target
        ordinal = target["ordinal"]
        if before > 0:
            for row in read(
                listings.c.ordinal < ordinal,
                order=listings.c.ordinal.desc(),
                count=before,
            ):
                found.setdefault(row["block_id"], row)
        if after > 0:
            for row in read(listings.c.ordinal > ordinal, order=listings.c.ordinal, count=after):
                found.setdefault(row["block_id"], row)
    return [
        _unit_row(row)
        for row in sorted(found.values(), key=lambda row: (row["ordinal"], row["block_id"]))
    ]


def unit_count(session: Session, plan: m.PerformancePlan) -> int:
    """How many units :func:`units` would return."""

    listings = m.generation_revision_blocks_table
    plans = m.performance_plan_entries_table
    entries = m.performance_entries_table
    return int(
        session.scalar(
            select(func.count())
            .select_from(
                plans.join(entries, entries.c.id == plans.c.entry_id).join(
                    listings,
                    and_(
                        listings.c.revision_id == plan.plan_revision_id,
                        listings.c.block_id == plans.c.block_id,
                    ),
                )
            )
            .where(plans.c.plan_id == plan.id, entries.c.unit_json.is_not(None))
        )
        or 0
    )


@dataclass(frozen=True, slots=True)
class RecordCounts:
    """How many of a plan's entries hold a record, steer, or are locked."""

    records: int
    steered: int
    locked: int


def plan_counts(session: Session, plan_ids: Collection[str]) -> dict[str, tuple[int, RecordCounts]]:
    """Each plan's :func:`unit_count` and its :class:`RecordCounts`, in one select.

    The records are counted over every entry a plan lists, as
    :func:`annotations` reads them: the ones holding a record, the ones whose
    record steers, and the ones whose record is locked. The ``decision`` and
    ``locked`` columns are the record's own values, so none is decoded.
    """

    listings = m.generation_revision_blocks_table
    plans = m.performance_plan_entries_table
    entries = m.performance_entries_table
    held = entries.c.annotation_json.is_not(None)
    listed_unit = and_(entries.c.unit_json.is_not(None), listings.c.block_id.is_not(None))
    result = {plan_id: (0, RecordCounts(0, 0, 0)) for plan_id in plan_ids}
    for row in session.execute(
        select(
            plans.c.plan_id,
            func.sum(case((listed_unit, 1), else_=0)),
            func.sum(case((held, 1), else_=0)),
            func.sum(case((and_(held, entries.c.decision == "steer"), 1), else_=0)),
            func.sum(case((and_(held, entries.c.locked.is_(True)), 1), else_=0)),
        )
        .select_from(
            plans.join(entries, entries.c.id == plans.c.entry_id)
            .join(m.PerformancePlan.__table__, m.PerformancePlan.__table__.c.id == plans.c.plan_id)
            .outerjoin(
                listings,
                and_(
                    listings.c.revision_id == m.PerformancePlan.__table__.c.plan_revision_id,
                    listings.c.block_id == plans.c.block_id,
                ),
            )
        )
        .where(plans.c.plan_id.in_(plan_ids))
        .group_by(plans.c.plan_id)
    ):
        result[row[0]] = (
            int(row[1] or 0),
            RecordCounts(int(row[2] or 0), int(row[3] or 0), int(row[4] or 0)),
        )
    return result


def annotations(
    session: Session,
    plan: m.PerformancePlan,
    block_ids: Iterable[str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Block ID to record, for every entry of these blocks that has one."""

    return {
        row["block_id"]: row["annotation_json"]
        for row in _rows(session, plan, block_ids)
        if row["annotation_json"] is not None
    }


def unannotated(session: Session, plan: m.PerformancePlan) -> list[str]:
    """Block IDs of units without a record, in the order of the revision."""

    return [
        row["block_id"]
        for row in _rows(session, plan)
        if row["unit_json"] is not None
        and row["ordinal"] is not None
        and row["annotation_json"] is None
    ]


def write_plan(
    session: Session,
    plan: m.PerformancePlan,
    units: Sequence[Mapping[str, Any]],
    annotations: Mapping[str, Mapping[str, Any]],
    *,
    manual: bool = True,
) -> None:
    """Store the whole content of a plan that has none yet.

    One entry per unit, plus one per annotation whose block has no unit. Both
    are written in bulk.
    """

    records = {str(key): value for key, value in annotations.items()}
    rows: list[dict[str, Any]] = []
    held: set[str] = set()
    for unit in units:
        block_id = str(unit["id"])
        held.add(block_id)
        rows.append(_entry_row(plan, block_id, unit, records.get(block_id), manual))
    for block_id, record in records.items():
        if block_id not in held:
            rows.append(_entry_row(plan, block_id, None, record, manual))
    _write_new_entries(session, plan, rows)


def set_annotations(
    session: Session,
    plan: m.PerformancePlan,
    records: Mapping[str, Mapping[str, Any]],
    *,
    manual: bool,
) -> None:
    """Write records on the plan's entries for these blocks.

    An entry is made for a block that has none. With ``manual=False`` an entry
    whose ``manual`` is true is left as it is: a batch never replaces what a
    person wrote.
    """

    values = {str(key): value for key, value in records.items()}
    if not values:
        return
    existing = {row["block_id"]: row for row in _rows(session, plan, values)}
    new: list[dict[str, Any]] = []
    changed: list[tuple[str, str, dict[str, Any]]] = []
    for block_id, record in values.items():
        row = existing.get(block_id)
        if row is None:
            new.append(_entry_row(plan, block_id, None, record, manual))
            continue
        if not manual and row["manual"]:
            continue
        changed.append(
            (
                row["entry_id"],
                block_id,
                {**_record_columns(record), "manual": manual},
            )
        )
    _write_new_entries(session, plan, new)
    _apply(session, plan, changed)


def set_units(
    session: Session,
    plan: m.PerformancePlan,
    units: Sequence[Mapping[str, Any]],
) -> None:
    """Replace the units of these blocks."""

    values = [dict(unit) for unit in units]
    if not values:
        return
    existing = {
        row["block_id"]: row for row in _rows(session, plan, [str(u["id"]) for u in values])
    }
    new: list[dict[str, Any]] = []
    changed: list[tuple[str, str, dict[str, Any]]] = []
    for unit in values:
        block_id = str(unit["id"])
        row = existing.get(block_id)
        if row is None:
            new.append(_entry_row(plan, block_id, unit, None, False))
            continue
        changed.append(
            (
                row["entry_id"],
                block_id,
                {"unit_json": _unit_json(unit), **_unit_columns(unit)},
            )
        )
    _write_new_entries(session, plan, new)
    _apply(session, plan, changed)


def move(
    session: Session,
    plan: m.PerformancePlan,
    old_id: str,
    new_id: str,
    unit: Mapping[str, Any] | None,
    record: Mapping[str, Any] | None,
) -> None:
    """Move the plan's entry for ``old_id`` to ``new_id``.

    The entry takes this unit and this record, either of which may be ``None``.
    The caller has already rewritten their markup onto the new ID.
    """

    old, new = str(old_id), str(new_id)
    rows = {row["block_id"]: row for row in _rows(session, plan, [old])}
    row = rows.get(old)
    if row is None:
        return
    _write_entry(
        session,
        plan,
        row,
        {
            "block_id": new,
            "unit_json": _unit_json(unit),
            **_unit_columns(unit),
            **_record_columns(record),
            "manual": bool(row["manual"]) and record is not None,
        },
        new_id=new,
    )


def replace_entry(
    session: Session,
    plan: m.PerformancePlan,
    block_id: str,
    unit: Mapping[str, Any] | None,
    record: Mapping[str, Any] | None,
) -> None:
    """Write this unit and this record on the plan's entry for ``block_id``.

    The entry keeps its ``manual`` flag: a block's own words changing is not a
    batch replacing what a person wrote.
    """

    key = str(block_id)
    rows = {row["block_id"]: row for row in _rows(session, plan, [key])}
    row = rows.get(key)
    if row is None:
        return
    _write_entry(
        session,
        plan,
        row,
        {
            "unit_json": _unit_json(unit),
            **_unit_columns(unit),
            **_record_columns(record),
            "manual": bool(row["manual"]),
        },
        new_id=key,
    )


def _write_entry(
    session: Session,
    plan: m.PerformancePlan,
    row: Mapping[str, Any],
    changes: dict[str, Any],
    *,
    new_id: str,
) -> None:
    """Write these columns on one entry and list it for ``new_id``.

    An entry another plan also lists is copied first, so the other plans keep
    their own.
    """

    entry_id, old_id = row["entry_id"], row["block_id"]
    if _shared_entries(session, plan, [entry_id]):
        _detach(session, plan, [(entry_id, old_id, changes, new_id)])
        return
    entries = m.performance_entries_table
    session.execute(update(entries).where(entries.c.id == entry_id).values(**changes))
    if new_id != old_id:
        listings = m.performance_plan_entries_table
        session.execute(
            update(listings)
            .where(listings.c.plan_id == plan.id, listings.c.block_id == old_id)
            .values(block_id=new_id)
        )


def drop(session: Session, plan: m.PerformancePlan, block_ids: Iterable[str]) -> None:
    """Remove the plan's entries for these blocks.

    An entry another plan still lists stays; only its list row in this plan goes.
    """

    ids = list(dict.fromkeys(str(value) for value in block_ids))
    if not ids:
        return
    entry_ids = [row["entry_id"] for row in _rows(session, plan, ids)]
    plans = m.performance_plan_entries_table
    entries = m.performance_entries_table
    for chunk in _chunks(ids):
        session.execute(
            delete(plans).where(plans.c.plan_id == plan.id, plans.c.block_id.in_(chunk))
        )
    for chunk in _chunks(entry_ids):
        session.execute(
            delete(entries).where(
                entries.c.id.in_(chunk),
                ~select(plans.c.entry_id).where(plans.c.entry_id == entries.c.id).exists(),
            )
        )


def delete_plans(session: Session, plan_ids: Iterable[str]) -> None:
    """Remove every list row and unlisted entry of these plans."""

    ids = list(dict.fromkeys(str(value) for value in plan_ids))
    if not ids:
        return
    plans = m.performance_plan_entries_table
    entries = m.performance_entries_table
    entry_ids: list[str] = []
    for chunk in _chunks(ids):
        entry_ids.extend(
            session.scalars(select(plans.c.entry_id).where(plans.c.plan_id.in_(chunk)))
        )
    for chunk in _chunks(ids):
        session.execute(delete(plans).where(plans.c.plan_id.in_(chunk)))
    for chunk in _chunks(entry_ids):
        session.execute(
            delete(entries).where(
                entries.c.id.in_(chunk),
                ~select(plans.c.entry_id).where(plans.c.entry_id == entries.c.id).exists(),
            )
        )
