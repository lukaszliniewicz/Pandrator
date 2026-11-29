"""Let a run list the takes it keeps instead of owning copies of them.

A stale-only or missing-only start keeps the audio of the blocks it does not
render. It used to copy each preserved take into the new run; now it lists the
take here, and the resolver, coverage, finalisation and the comparison exports
read a run's audio as what it produced plus what it lists.

Nothing is backfilled: a run that cloned keeps its clones, which are its takes.
Downgrade refuses a database whose runs list takes, as ``0090`` and ``0093``
refuse: the rows are the only record of which takes a run kept.

The upgrade is restart-safe: an existing table with the expected columns is
accepted and the index is created only if it is missing, so an upgrade
interrupted after the table and restarted completes.

Revision ID: 0094_generation_run_takes
Revises: 0093_performance_plan_entries
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.schema import SchemaItem

revision = "0094_generation_run_takes"
down_revision = "0093_performance_plan_entries"
branch_labels = None
depends_on = None


def _create(name: str, *items: SchemaItem) -> None:
    # 0001 bootstraps current metadata. An existing table is acceptable only if
    # it is structurally identical to this migration's independent definition.
    inspector = sa.inspect(op.get_bind())
    if inspector.has_table(name):
        expected = sa.Table(name, sa.MetaData(), *items)
        columns = inspector.get_columns(name)
        if {column["name"] for column in columns} != set(expected.columns.keys()) or any(
            column["nullable"] != expected.c[column["name"]].nullable
            or str(column["type"]) != str(expected.c[column["name"]].type)
            for column in columns
        ):
            raise RuntimeError(f"Existing {name} table does not match the migration schema.")
        expected_checks = {
            str(item.sqltext)
            for item in expected.constraints
            if isinstance(item, sa.CheckConstraint)
        }
        actual_checks = {item["sqltext"] for item in inspector.get_check_constraints(name)}
        expected_unique = {
            tuple(item.columns.keys())
            for item in expected.constraints
            if isinstance(item, sa.UniqueConstraint)
        }
        actual_unique = {
            tuple(item["column_names"]) for item in inspector.get_unique_constraints(name)
        }
        expected_fks = {
            (
                tuple(item.column_keys),
                tuple(element.target_fullname for element in item.elements),
                item.ondelete,
            )
            for item in expected.foreign_key_constraints
        }
        actual_fks = {
            (
                tuple(item["constrained_columns"]),
                tuple(f"{item['referred_table']}.{column}" for column in item["referred_columns"]),
                item.get("options", {}).get("ondelete"),
            )
            for item in inspector.get_foreign_keys(name)
        }
        if (
            expected_checks != actual_checks
            or expected_unique != actual_unique
            or expected_fks != actual_fks
            or set(inspector.get_pk_constraint(name)["constrained_columns"])
            != set(expected.primary_key.columns.keys())
        ):
            raise RuntimeError(f"Existing {name} constraints do not match the migration schema.")
        return
    op.create_table(name, *items)


def _index(name: str, table: str, column: str) -> None:
    indexes = sa.inspect(op.get_bind()).get_indexes(table)
    existing = next((index for index in indexes if index["name"] == name), None)
    if existing is not None:
        if existing["column_names"] != [column] or existing["unique"]:
            raise RuntimeError(f"Existing {name} index does not match the migration schema.")
        return
    op.create_index(name, table, [column])


def upgrade() -> None:
    _create(
        "generation_run_takes",
        sa.Column("run_id", sa.String(length=36), primary_key=True),
        sa.Column("block_id", sa.String(length=36), primary_key=True),
        sa.Column("take_id", sa.String(length=36), nullable=False),
        sa.ForeignKeyConstraint(
            ["run_id"], ["generation_runs.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["block_id"], ["generation_segments.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["take_id"], ["audio_takes.id"], ondelete="CASCADE"
        ),
    )
    _index("ix_generation_run_takes_take_id", "generation_run_takes", "take_id")


def downgrade() -> None:
    if (
        op.get_bind()
        .execute(sa.text("SELECT 1 FROM generation_run_takes LIMIT 1"))
        .first()
    ):
        raise RuntimeError("Cannot discard the takes a run lists.")
    op.drop_index("ix_generation_run_takes_take_id", table_name="generation_run_takes")
    op.drop_table("generation_run_takes")
