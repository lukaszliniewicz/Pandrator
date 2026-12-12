"""Store per-segment recast audio-version state in a normalized table.

Version-1 recast runs stored every target segment and before/after/generated/applied
take mapping inside ``generation_runs.audio_version_json``, causing every completed
take to deep-copy and rewrite the entire multi-megabyte JSON blob.

Version-2 recast runs keep only a compact header in ``generation_runs.audio_version_json``
and store one row per segment in ``generation_audio_version_segments``, allowing O(1)
indexed primary-key updates per take and pre-sorted partial-index applied-segment
scans for undo. Existing version-1 runs are untouched and continue to be supported
directly.

Only ``run_id`` is a foreign key (``ON DELETE CASCADE`` to ``generation_runs.id``).
``segment_id`` and the pinned ``*_take_id`` columns are immutable historical strings
so deleting a block or take never silently alters a pinned manifest or turns a
deleted baseline take into a NULL clear during undo safety checks.

Downgrade is strictly lossless: any version-2 recast run is re-materialized back
into version-1 ``audio_version_json`` before dropping the index and table, and
refuses to drop orphaned rows whose parent run lacks a valid version-2 header.

Revision ID: 0097_recast_audio_version_segments
Revises: 0096_generation_read_summary_columns
"""

from __future__ import annotations

from typing import Any

import sqlalchemy as sa
from alembic import op
from sqlalchemy.schema import SchemaItem

revision = "0097_recast_audio_version_segments"
down_revision = "0096_generation_read_summary_columns"
branch_labels = None
depends_on = None

_TABLE_NAME = "generation_audio_version_segments"
_INDEX_NAME = "ix_generation_audio_version_segments_run_applied"
_INDEX_COLUMNS = ["run_id", "segment_id"]
_INDEX_WHERE = "applied_take_id IS NOT NULL"
_CHUNK_SIZE = 500


def _normalize_sql_predicate(expr: Any) -> str | None:
    if expr is None:
        return None
    normalized = " ".join(str(expr).strip().split())
    while normalized.startswith("(") and normalized.endswith(")"):
        depth = 0
        balanced_outer = True
        for idx, ch in enumerate(normalized):
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0 and idx < len(normalized) - 1:
                    balanced_outer = False
                    break
        if not balanced_outer or depth != 0:
            break
        normalized = normalized[1:-1].strip()
    return normalized.lower() if normalized else None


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
            or tuple(inspector.get_pk_constraint(name)["constrained_columns"])
            != tuple(expected.primary_key.columns.keys())
        ):
            raise RuntimeError(f"Existing {name} constraints do not match the migration schema.")
        return
    op.create_table(name, *items)


def _index(
    name: str, table: str, columns: list[str], *, sqlite_where: str | None = None
) -> None:
    indexes = sa.inspect(op.get_bind()).get_indexes(table)
    existing = next((index for index in indexes if index["name"] == name), None)
    if existing is not None:
        actual_where = _normalize_sql_predicate(
            (existing.get("dialect_options") or {}).get("sqlite_where")
        )
        expected_where = _normalize_sql_predicate(sqlite_where)
        if (
            existing["column_names"] != columns
            or existing["unique"]
            or actual_where != expected_where
        ):
            raise RuntimeError(f"Existing {name} index does not match the migration schema.")
        return
    op.create_index(
        name,
        table,
        columns,
        sqlite_where=sa.text(sqlite_where) if sqlite_where is not None else None,
    )


def upgrade() -> None:
    _create(
        _TABLE_NAME,
        sa.Column("run_id", sa.String(length=36), primary_key=True),
        sa.Column("segment_id", sa.String(length=36), primary_key=True),
        sa.Column("is_target", sa.Boolean(), nullable=False),
        sa.Column("target_ordinal", sa.Integer(), nullable=True),
        sa.Column("before_take_id", sa.String(length=36), nullable=True),
        sa.Column("generated_take_id", sa.String(length=36), nullable=True),
        sa.Column("applied_take_id", sa.String(length=36), nullable=True),
        sa.Column("applied_take_revision", sa.Integer(), nullable=True),
        sa.ForeignKeyConstraint(
            ["run_id"], ["generation_runs.id"], ondelete="CASCADE"
        ),
    )
    _index(_INDEX_NAME, _TABLE_NAME, _INDEX_COLUMNS, sqlite_where=_INDEX_WHERE)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if inspector.has_table(_TABLE_NAME):
        runs = sa.table(
            "generation_runs",
            sa.column("id", sa.String(length=36)),
            sa.column("audio_version_json", sa.JSON(none_as_null=True)),
            sa.column("has_audio_version", sa.Boolean()),
        )
        segments = sa.table(
            _TABLE_NAME,
            sa.column("run_id", sa.String(length=36)),
            sa.column("segment_id", sa.String(length=36)),
            sa.column("is_target", sa.Boolean()),
            sa.column("target_ordinal", sa.Integer()),
            sa.column("before_take_id", sa.String(length=36)),
            sa.column("generated_take_id", sa.String(length=36)),
            sa.column("applied_take_id", sa.String(length=36)),
            sa.column("applied_take_revision", sa.Integer()),
        )
        distinct_run_ids = [
            str(run_id)
            for run_id in bind.scalars(sa.select(segments.c.run_id).distinct()).all()
        ]
        # Also include any zero-row v2 recast runs without loading legacy v1 blobs.
        v2_header_run_ids = [
            str(run_id)
            for run_id in bind.scalars(
                sa.select(runs.c.id).where(
                    runs.c.audio_version_json.is_not(None),
                    sa.func.json_extract(runs.c.audio_version_json, "$.version") == 2,
                )
            ).all()
        ]
        segment_run_id_set = set(distinct_run_ids)
        candidate_ids = list(dict.fromkeys([*distinct_run_ids, *v2_header_run_ids]))

        headers_by_id: dict[str, Any] = {}
        for offset in range(0, len(candidate_ids), _CHUNK_SIZE):
            chunk = candidate_ids[offset : offset + _CHUNK_SIZE]
            for run_id, header in bind.execute(
                sa.select(runs.c.id, runs.c.audio_version_json).where(runs.c.id.in_(chunk))
            ).all():
                headers_by_id[str(run_id)] = header

        for run_id in candidate_ids:
            header = headers_by_id.get(run_id)
            if (
                not isinstance(header, dict)
                or type(header.get("version")) is not int
                or header.get("version") != 2
                or header.get("kind") != "recast"
            ):
                if run_id in segment_run_id_set:
                    raise RuntimeError(
                        f"Cannot downgrade {_TABLE_NAME}: run {run_id} lacks a valid version-2 header."
                    )
                continue
            rows = bind.execute(
                sa.select(
                    segments.c.segment_id,
                    segments.c.is_target,
                    segments.c.target_ordinal,
                    segments.c.before_take_id,
                    segments.c.generated_take_id,
                    segments.c.applied_take_id,
                    segments.c.applied_take_revision,
                ).where(segments.c.run_id == run_id)
            ).all()
            targets = sorted(
                (
                    (
                        int(target_ordinal) if target_ordinal is not None else (1 << 62),
                        str(segment_id),
                    )
                    for segment_id, is_target, target_ordinal, *_ in rows
                    if is_target
                ),
            )
            target_segment_ids = [segment_id for _, segment_id in targets]
            before_take_ids: dict[str, str] = {}
            after_take_ids: dict[str, str] = {}
            generated_take_ids: dict[str, str] = {}
            applied_take_ids: dict[str, str] = {}
            applied_take_revisions: dict[str, int] = {}
            for (
                segment_id,
                _is_target,
                _target_ordinal,
                before_take_id,
                generated_take_id,
                applied_take_id,
                applied_take_revision,
            ) in rows:
                seg = str(segment_id)
                if before_take_id is not None:
                    before_take_ids[seg] = str(before_take_id)
                if generated_take_id is not None:
                    generated_take_ids[seg] = str(generated_take_id)
                effective_after = (
                    str(generated_take_id)
                    if generated_take_id is not None
                    else (str(before_take_id) if before_take_id is not None else None)
                )
                if effective_after is not None:
                    after_take_ids[seg] = effective_after
                if applied_take_id is not None:
                    applied_take_ids[seg] = str(applied_take_id)
                    if applied_take_revision is not None:
                        applied_take_revisions[seg] = int(applied_take_revision)
            selectors = [
                {"key": item["key"], "label": item["label"]}
                for item in (header.get("selectors") or [])
                if isinstance(item, dict) and "key" in item and "label" in item
            ]
            v1_manifest: dict[str, Any] = {
                "version": 1,
                "kind": "recast",
                "selectors": selectors,
                "target_segment_ids": target_segment_ids,
                "before_take_ids": before_take_ids,
                "after_take_ids": after_take_ids,
                "generated_take_ids": generated_take_ids,
                "applied_take_ids": applied_take_ids,
                "applied_take_revisions": applied_take_revisions,
                "undone": bool(header.get("undone", False)),
            }
            bind.execute(
                sa.update(runs)
                .where(runs.c.id == run_id)
                .values(audio_version_json=v1_manifest, has_audio_version=True)
            )
        existing_indexes = {idx["name"] for idx in inspector.get_indexes(_TABLE_NAME)}
        if _INDEX_NAME in existing_indexes:
            op.drop_index(_INDEX_NAME, table_name=_TABLE_NAME)
        op.drop_table(_TABLE_NAME)
