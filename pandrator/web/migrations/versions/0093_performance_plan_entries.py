"""Store a speaker plan's units and annotations as entries, not two documents.

A plan used to keep every block's unit in ``units_json`` and every annotation
in ``manual_annotations_json`` (plus a copy in each completed batch's
``annotations_json``), so one entry cost a rewrite of the whole plan. Each
entry becomes a row of ``performance_entries`` now, and
``performance_plan_entries`` lists which entry a plan uses for a block.

The upgrade moves the data one plan at a time, so no more than one plan's JSON
is in memory, and then drops the two columns. A unit's position is not stored:
it is the block's place in the plan's revision. A unit whose block no longer
exists, and a record whose block no longer exists, cannot be written and are
counted instead. A unit whose block the revision does not list is stored, and
no longer returned when the plan is read.

Downgrade refuses a database whose plans hold entries, as ``0090`` refuses
shared blocks: the rows are the only copy of a plan's content.

Revision ID: 0093_performance_plan_entries
Revises: 0092_block_content_hash
"""

import logging
import uuid
from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import op

revision = "0093_performance_plan_entries"
down_revision = "0092_block_content_hash"
branch_labels = None
depends_on = None

# One page of plans at a time, and one statement's worth of rows.
_PLANS = 20
_ROWS = 500
# A unit's keys that become columns rather than part of ``unit_json``.
_UNIT_COLUMNS = ("id", "ordinal", "spoken_text")
_STRUCTURE = ("speaker", "language", "node_kind", "section_id")

_log = logging.getLogger(__name__)


def _plans() -> sa.TableClause:
    return sa.table(
        "performance_plans",
        sa.column("id", sa.String(length=36)),
        sa.column("session_id", sa.String(length=36)),
        sa.column("plan_revision_id", sa.String(length=36)),
        sa.column("units_json", sa.JSON()),
        sa.column("manual_annotations_json", sa.JSON()),
    )


def _batches() -> sa.TableClause:
    return sa.table(
        "performance_batches",
        sa.column("performance_plan_id", sa.String(length=36)),
        sa.column("ordinal", sa.Integer()),
        sa.column("status", sa.String(length=32)),
        sa.column("annotations_json", sa.JSON()),
    )


def _entries() -> sa.TableClause:
    return sa.table(
        "performance_entries",
        sa.column("id", sa.String(length=36)),
        sa.column("session_id", sa.String(length=36)),
        sa.column("block_id", sa.String(length=36)),
        sa.column("spoken_text", sa.Text()),
        *(sa.column(name, sa.Text()) for name in _STRUCTURE),
        sa.column("unit_json", sa.JSON(none_as_null=True)),
        sa.column("annotation_json", sa.JSON(none_as_null=True)),
        sa.column("manual", sa.Boolean()),
        sa.column("decision", sa.String(length=32)),
        sa.column("locked", sa.Boolean()),
        sa.column("created_at", sa.DateTime(timezone=True)),
    )


def _lists() -> sa.TableClause:
    return sa.table(
        "performance_plan_entries",
        sa.column("plan_id", sa.String(length=36)),
        sa.column("block_id", sa.String(length=36)),
        sa.column("entry_id", sa.String(length=36)),
    )


def _chunks(values):
    for start in range(0, len(values), _ROWS):
        yield values[start : start + _ROWS]


def _merge(bind, plan_id: str, manual: dict) -> tuple[dict, set[str]]:
    """A plan's records and the blocks whose record a person wrote.

    A completed batch's records come first, in batch order, and the plan's
    manual records on top, as ``plan_annotations`` merged them before the
    upgrade.
    """

    batches = _batches()
    records: dict = {}
    for accepted in bind.execute(
        sa.select(batches.c.annotations_json)
        .where(
            batches.c.performance_plan_id == plan_id,
            batches.c.status == "completed",
        )
        .order_by(batches.c.ordinal)
    ).scalars():
        if isinstance(accepted, dict):
            records.update(accepted)
    records.update(manual)
    return records, {str(key) for key in manual}


def _existing_blocks(bind, block_ids: list[str]) -> set[str]:
    if not block_ids:
        return set()
    blocks = sa.table("generation_segments", sa.column("id", sa.String(length=36)))
    found: set[str] = set()
    for chunk in _chunks(block_ids):
        found.update(bind.execute(sa.select(blocks.c.id).where(blocks.c.id.in_(chunk))).scalars())
    return found


def _listed_blocks(bind, revision_id: str, block_ids: list[str]) -> set[str]:
    if not block_ids:
        return set()
    listing = sa.table(
        "generation_revision_blocks",
        sa.column("revision_id", sa.String(length=36)),
        sa.column("block_id", sa.String(length=36)),
    )
    found: set[str] = set()
    for chunk in _chunks(block_ids):
        found.update(
            bind.execute(
                sa.select(listing.c.block_id).where(
                    listing.c.revision_id == revision_id,
                    listing.c.block_id.in_(chunk),
                )
            ).scalars()
        )
    return found


def _unit_values(unit: dict) -> dict:
    """The columns a unit fills, and the JSON beside them, as the app writes them."""

    columns = {"spoken_text": unit.get("spoken_text")}
    for name in _STRUCTURE:
        value = unit.get(name)
        columns[name] = value if isinstance(value, str) else None
    columns["unit_json"] = {
        key: value for key, value in unit.items() if key not in _UNIT_COLUMNS
    }
    return columns


def _record_values(record) -> dict:
    if not isinstance(record, dict):
        return {"annotation_json": None, "decision": None, "locked": False}
    return {
        "annotation_json": record,
        # ``record_annotation`` strips the markup key and nothing else, so the
        # two values are the record's own.
        "decision": record.get("decision"),
        "locked": bool(record.get("locked")),
    }


def _move_plan(bind, plan, created_at: datetime) -> dict[str, int]:
    """Write one plan's entries and list rows; return what it counted."""

    raw_units = plan.units_json if isinstance(plan.units_json, list) else []
    manual = plan.manual_annotations_json if isinstance(plan.manual_annotations_json, dict) else {}
    records, manual_ids = _merge(bind, plan.id, manual)
    units: dict[str, dict] = {}
    for unit in raw_units:
        if isinstance(unit, dict) and unit.get("id") is not None:
            units[str(unit["id"])] = unit
    wanted = list(dict.fromkeys([*units, *(str(key) for key in records)]))
    existing = _existing_blocks(bind, wanted)
    listed = _listed_blocks(bind, plan.plan_revision_id, wanted)
    skipped = sum(1 for block_id in wanted if block_id not in existing)
    unlisted = sum(1 for block_id in units if block_id in existing and block_id not in listed)

    entries: list[dict] = []
    lists: list[dict] = []
    for block_id in wanted:
        if block_id not in existing:
            continue
        unit = units.get(block_id)
        record = records.get(block_id)
        columns = _unit_values(unit) if unit is not None else {
            "spoken_text": None,
            **{name: None for name in _STRUCTURE},
            "unit_json": None,
        }
        entry_id = str(uuid.uuid4())
        entries.append(
            {
                "id": entry_id,
                "session_id": plan.session_id,
                "block_id": block_id,
                **columns,
                **_record_values(record),
                "manual": block_id in manual_ids and record is not None,
                "created_at": created_at,
            }
        )
        lists.append(
            {"plan_id": plan.id, "block_id": block_id, "entry_id": entry_id}
        )
    for chunk in _chunks(entries):
        bind.execute(_entries().insert(), chunk)
    for chunk in _chunks(lists):
        bind.execute(_lists().insert(), chunk)
    return {
        "units": len(units),
        "records": len(records),
        "skipped": skipped,
        "unlisted": unlisted,
    }


def _move_plans(bind) -> None:
    """Move every plan's documents to rows, one page of plans at a time."""

    plans = _plans()
    created_at = datetime.now(UTC)
    last = ""
    counted = 0
    totals: dict[str, int] = {"units": 0, "records": 0, "skipped": 0, "unlisted": 0}
    while True:
        # A page of IDs, then each plan's documents on their own: a long
        # book's plan is megabytes of JSON.
        page = list(
            bind.execute(
                sa.select(plans.c.id)
                .where(plans.c.id > last)
                .order_by(plans.c.id)
                .limit(_PLANS)
            ).scalars()
        )
        if not page:
            break
        for plan_id in page:
            plan = bind.execute(sa.select(plans).where(plans.c.id == plan_id)).one()
            moved = _move_plan(bind, plan, created_at)
            for key in totals:
                totals[key] += moved[key]
            _log.debug(
                "Performance plan %s: %d units, %d records, %d skipped, "
                "%d units the revision does not list.",
                plan_id,
                moved["units"],
                moved["records"],
                moved["skipped"],
                moved["unlisted"],
            )
        last = page[-1]
        counted += len(page)
        _log.info("Moved the entries of %d performance plans.", counted)
    _log.info(
        "Moved %d units and %d records; skipped %d whose block is gone; "
        "%d units their revision does not list.",
        totals["units"],
        totals["records"],
        totals["skipped"],
        totals["unlisted"],
    )


def upgrade() -> None:
    op.create_table(
        "performance_entries",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("session_id", sa.String(length=36), nullable=False),
        sa.Column("block_id", sa.String(length=36), nullable=False),
        sa.Column("spoken_text", sa.Text(), nullable=True),
        sa.Column("speaker", sa.Text(), nullable=True),
        sa.Column("language", sa.Text(), nullable=True),
        sa.Column("node_kind", sa.Text(), nullable=True),
        sa.Column("section_id", sa.Text(), nullable=True),
        # SQL NULL for an entry with no unit or no record; JSON ``null`` would
        # read back as a unit.
        sa.Column("unit_json", sa.JSON(none_as_null=True), nullable=True),
        sa.Column("annotation_json", sa.JSON(none_as_null=True), nullable=True),
        sa.Column("manual", sa.Boolean(), nullable=False),
        sa.Column("decision", sa.String(length=32), nullable=True),
        sa.Column("locked", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["session_id"], ["sessions.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["block_id"], ["generation_segments.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_performance_entries_session_id", "performance_entries", ["session_id"]
    )
    op.create_index(
        "ix_performance_entries_block_id", "performance_entries", ["block_id"]
    )
    op.create_table(
        "performance_plan_entries",
        sa.Column("plan_id", sa.String(length=36), nullable=False),
        sa.Column("block_id", sa.String(length=36), nullable=False),
        sa.Column("entry_id", sa.String(length=36), nullable=False),
        sa.ForeignKeyConstraint(
            ["plan_id"], ["performance_plans.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["block_id"], ["generation_segments.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["entry_id"], ["performance_entries.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("plan_id", "block_id"),
    )
    op.create_index(
        "ix_performance_plan_entries_entry_id", "performance_plan_entries", ["entry_id"]
    )

    bind = op.get_bind()
    columns = {
        column["name"] for column in sa.inspect(bind).get_columns("performance_plans")
    }
    if {"units_json", "manual_annotations_json"} <= columns:
        _move_plans(bind)
        op.drop_column("performance_plans", "units_json")
        op.drop_column("performance_plans", "manual_annotations_json")
    else:
        # A database bootstrapped from today's models never held the two
        # documents, so there is nothing to move.
        _log.info("Performance plans already keep their entries as rows.")


def downgrade() -> None:
    """Restore the two columns on a database whose plans hold no entries.

    The rows are the only copy of a plan's content, so a database with entries
    is refused rather than left with plans that silently lost their units and
    annotations, as ``0090`` refuses shared blocks.
    """

    bind = op.get_bind()
    if bind.execute(sa.text("SELECT 1 FROM performance_entries LIMIT 1")).first():
        raise RuntimeError(
            "Cannot put the speaker plans' entries back into two documents."
        )
    op.add_column(
        "performance_plans",
        sa.Column("units_json", sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
    )
    op.add_column(
        "performance_plans",
        sa.Column(
            "manual_annotations_json",
            sa.JSON(),
            nullable=False,
            server_default=sa.text("'{}'"),
        ),
    )
    op.drop_table("performance_plan_entries")
    op.drop_table("performance_entries")
