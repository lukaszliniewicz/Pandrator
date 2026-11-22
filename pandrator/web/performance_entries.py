"""The entries of a speaker plan, stored as rows.

A plan holds one entry per block it plans: the unit the block was planned with
(the spoken text and four structure fields as columns, the rest as JSON) and the
annotation the plan has for that block, if it has one. ``performance_entries``
holds the entries and ``performance_plan_entries`` lists which entry a plan uses
for a block. Nothing else names either table.

In this packet every entry is listed by exactly one plan, so ``set_annotations``,
``set_units``, ``move``, ``drop`` and ``delete_plans`` update and delete entry
rows in place. The next packet shares an entry between a plan derived from
another and the plan it was derived from, and changes that rule: a row that more
than one plan lists will be copied rather than edited, and removed only with the
last list that names it.

Every call returns new dictionaries, which the caller owns, and no row or table
is handed out. ``IN`` lists are chunked, as ``plan_blocks`` chunks them.
"""

from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from sqlalchemy import and_, bindparam, delete, func, insert, select, update
from sqlalchemy.orm import Session

from . import models as m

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
    return {
        key: value for key, value in dict(unit).items() if key not in _UNIT_JSON_KEYS
    }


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
        query = statement if chunk is None else statement.where(
            plans.c.block_id.in_(chunk)
        )
        found.extend(dict(row) for row in session.execute(query).mappings())
    found.sort(
        key=lambda row: (
            row["ordinal"] is None,
            row["ordinal"] if row["ordinal"] is not None else 0,
            row["block_id"],
        )
    )
    return found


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


def unit(
    session: Session, plan: m.PerformancePlan, block_id: str
) -> dict[str, Any] | None:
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
    changed: list[dict[str, Any]] = []
    for block_id, record in values.items():
        row = existing.get(block_id)
        if row is None:
            new.append(_entry_row(plan, block_id, None, record, manual))
            continue
        if not manual and row["manual"]:
            continue
        columns = _record_columns(record)
        changed.append(
            {
                "b_entry_id": row["entry_id"],
                "b_annotation": columns["annotation_json"],
                "b_decision": columns["decision"],
                "b_locked": columns["locked"],
                "b_manual": manual,
            }
        )
    _write_new_entries(session, plan, new)
    entries = m.performance_entries_table
    statement = (
        update(entries)
        .where(entries.c.id == bindparam("b_entry_id"))
        .values(
            annotation_json=bindparam("b_annotation"),
            decision=bindparam("b_decision"),
            locked=bindparam("b_locked"),
            manual=bindparam("b_manual"),
        )
    )
    for chunk in _chunks(changed):
        session.execute(statement, chunk)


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
    changed: list[dict[str, Any]] = []
    for unit in values:
        block_id = str(unit["id"])
        row = existing.get(block_id)
        if row is None:
            new.append(_entry_row(plan, block_id, unit, None, False))
            continue
        columns = _unit_columns(unit)
        changed.append(
            {
                "b_entry_id": row["entry_id"],
                "b_unit_json": _unit_json(unit),
                "b_spoken_text": columns["spoken_text"],
                "b_speaker": columns["speaker"],
                "b_language": columns["language"],
                "b_node_kind": columns["node_kind"],
                "b_section_id": columns["section_id"],
            }
        )
    _write_new_entries(session, plan, new)
    entries = m.performance_entries_table
    statement = (
        update(entries)
        .where(entries.c.id == bindparam("b_entry_id"))
        .values(
            unit_json=bindparam("b_unit_json"),
            spoken_text=bindparam("b_spoken_text"),
            speaker=bindparam("b_speaker"),
            language=bindparam("b_language"),
            node_kind=bindparam("b_node_kind"),
            section_id=bindparam("b_section_id"),
        )
    )
    for chunk in _chunks(changed):
        session.execute(statement, chunk)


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
    entries = m.performance_entries_table
    session.execute(
        update(entries)
        .where(entries.c.id == row["entry_id"])
        .values(
            block_id=new,
            unit_json=_unit_json(unit),
            **_unit_columns(unit),
            **_record_columns(record),
            manual=bool(row["manual"]) and record is not None,
        )
    )
    plans = m.performance_plan_entries_table
    session.execute(
        update(plans)
        .where(plans.c.plan_id == plan.id, plans.c.block_id == old)
        .values(block_id=new)
    )


def drop(session: Session, plan: m.PerformancePlan, block_ids: Iterable[str]) -> None:
    """Remove the plan's entries for these blocks."""

    ids = list(dict.fromkeys(str(value) for value in block_ids))
    if not ids:
        return
    entry_ids = [row["entry_id"] for row in _rows(session, plan, ids)]
    plans = m.performance_plan_entries_table
    entries = m.performance_entries_table
    for chunk in _chunks(ids):
        session.execute(
            delete(plans).where(
                plans.c.plan_id == plan.id, plans.c.block_id.in_(chunk)
            )
        )
    for chunk in _chunks(entry_ids):
        session.execute(delete(entries).where(entries.c.id.in_(chunk)))


def delete_plans(session: Session, plan_ids: Iterable[str]) -> None:
    """Remove every list row and entry of these plans."""

    ids = list(dict.fromkeys(str(value) for value in plan_ids))
    if not ids:
        return
    plans = m.performance_plan_entries_table
    entries = m.performance_entries_table
    entry_ids: list[str] = []
    for chunk in _chunks(ids):
        entry_ids.extend(
            session.scalars(
                select(plans.c.entry_id).where(plans.c.plan_id.in_(chunk))
            )
        )
    for chunk in _chunks(ids):
        session.execute(delete(plans).where(plans.c.plan_id.in_(chunk)))
    for chunk in _chunks(entry_ids):
        session.execute(delete(entries).where(entries.c.id.in_(chunk)))
