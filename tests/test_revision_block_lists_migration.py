"""Migration 0090 on a genuine 0089 database: blocks become content plus list rows."""

from __future__ import annotations

import gzip
import hashlib
import json
import sqlite3
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy.engine import URL

from pandrator.web.cast import plan_blocks
from pandrator.web.db.database import Database, upgrade_database

ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS = ROOT / "pandrator/web/migrations"
FIXTURE = ROOT / "tests/fixtures/schema-0089-cast-book.sql.gz"
PREVIOUS = "0089_job_progress_state"
TARGET = "0090_revision_block_lists"
HEAD = "0094_generation_run_takes"
HEAD_REVISED_TO = "0093_performance_plan_entries"
# Adds the parent table; a downgrade from head stops at 0093 once speaker
# plans hold entries, so the parent table is tested from here.
PARENTS = "0091_block_parents"

# A block as one revision lists it, in the old table's column order.
FIELDS = (*plan_blocks.STATE_FIELDS, *plan_blocks.TIMESTAMP_FIELDS)
LISTING = {
    "plan_revision_id": "l.revision_id",
    "ordinal": "l.ordinal",
    "alignment_group": "l.alignment_group",
    "removed": "l.removed",
}
OLD_ROWS = f"SELECT {', '.join(FIELDS)} FROM generation_segments ORDER BY plan_revision_id, ordinal"
NEW_ROWS = (
    f"SELECT {', '.join(LISTING.get(name, 's.' + name) for name in FIELDS)} "
    "FROM generation_revision_blocks AS l JOIN generation_segments AS s ON s.id = l.block_id "
    "ORDER BY l.revision_id, l.ordinal"
)
TAKES = "SELECT id, generation_segment_id, is_active, status FROM audio_takes ORDER BY id"


def config(path: Path) -> Config:
    result = Config()
    result.set_main_option("script_location", str(MIGRATIONS).replace("%", "%%"))
    result.set_main_option(
        "sqlalchemy.url",
        str(URL.create("sqlite", database=str(path))).replace("%", "%%"),
    )
    return result


def restore(tmp_path: Path) -> Path:
    """Restore the fixture and give its placement fields some variety."""

    metadata = json.loads(FIXTURE.with_suffix(".json").read_text())
    dump = gzip.decompress(FIXTURE.read_bytes())
    assert hashlib.sha256(FIXTURE.read_bytes()).hexdigest() == metadata["gzip_sha256"]
    assert hashlib.sha256(dump).hexdigest() == metadata["sql_sha256"]
    path = tmp_path / "book-0089.sqlite3"
    with sqlite3.connect(path) as db:
        db.executescript(dump.decode("utf-8"))
        assert db.execute("SELECT version_num FROM alembic_version").fetchone() == (PREVIOUS,)
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        first, second, third = (
            row[0]
            for row in db.execute(
                "SELECT id FROM generation_segments ORDER BY plan_revision_id, ordinal LIMIT 3"
            )
        )
        db.execute("UPDATE generation_segments SET removed = 1 WHERE id = ?", (first,))
        db.execute(
            "UPDATE generation_segments SET alignment_group = 'group-a' WHERE id IN (?, ?)",
            (second, third),
        )
    return path


def rows(path: Path, statement: str) -> list[tuple]:
    with sqlite3.connect(path) as db:
        return db.execute(statement).fetchall()


def block_table_shape(path: Path) -> dict[str, list]:
    with sqlite3.connect(path) as db:
        indexes = []
        for _seq, name, unique, *_rest in db.execute("PRAGMA index_list(generation_segments)"):
            columns = tuple(row[2] for row in db.execute(f"PRAGMA index_info({name})"))
            indexes.append(("" if name.startswith("sqlite_autoindex") else name, unique, columns))
        return {
            "columns": [
                (name, kind, notnull, primary)
                for _cid, name, kind, notnull, _default, primary in db.execute(
                    "PRAGMA table_info(generation_segments)"
                )
            ],
            "foreign_keys": sorted(
                (row[2], row[3], row[4], row[6])
                for row in db.execute("PRAGMA foreign_key_list(generation_segments)")
            ),
            "indexes": sorted(indexes),
            "list_table": db.execute(
                "SELECT name FROM sqlite_master WHERE name = 'generation_revision_blocks'"
            ).fetchall(),
        }


def test_upgrade_keeps_every_block_as_each_revision_listed_it(tmp_path: Path) -> None:
    path = restore(tmp_path)
    before = rows(path, OLD_ROWS)
    takes = rows(path, TAKES)
    plans = dict(rows(path, "SELECT id, plan_id FROM generation_plan_revisions"))
    assert len(before) == 98 and len({row[1] for row in before}) == 4 and takes

    command.upgrade(config(path), TARGET)

    assert rows(path, NEW_ROWS) == before
    assert rows(path, TAKES) == takes
    assert not rows(path, "PRAGMA foreign_key_check")
    owners = rows(
        path,
        "SELECT s.plan_id, l.revision_id FROM generation_segments AS s "
        "JOIN generation_revision_blocks AS l ON l.block_id = s.id",
    )
    assert len(owners) == len(before)
    assert all(plan_id == plans[revision_id] for plan_id, revision_id in owners)
    # One to one: no block is shared by the upgrade itself.
    assert rows(path, "SELECT COUNT(*) FROM generation_segments") == [(len(before),)]
    columns = {row[1] for row in rows(path, "PRAGMA table_info(generation_segments)")}
    assert columns.isdisjoint({"plan_revision_id", "ordinal", "alignment_group", "removed"})


def test_upgraded_book_reads_back_through_the_application(tmp_path: Path) -> None:
    path = restore(tmp_path)
    json_fields = {name for name in plan_blocks.STATE_FIELDS if name.endswith("_json")}
    with sqlite3.connect(path) as db:
        db.row_factory = sqlite3.Row
        before = [
            {
                name: json.loads(row[name]) if name in json_fields else row[name]
                for name in plan_blocks.STATE_FIELDS
            }
            for row in db.execute(OLD_ROWS)
        ]
    revisions = sorted({row["plan_revision_id"] for row in before})

    upgrade_database(path)  # to the current schema, as the application does at start
    database = Database(path)
    try:
        with database.session() as session:
            after = plan_blocks.revision_block_rows(session, revisions)
            assert after == before
            sample = before[len(before) // 2]
            block = plan_blocks.block_in_revision(session, sample["plan_revision_id"], sample["id"])
            assert block is not None and block.text == sample["text"]
            assert plan_blocks.block_by_id(session, sample["id"]) is block
    finally:
        database.dispose()


def test_downgrade_restores_the_single_block_table(tmp_path: Path) -> None:
    path = restore(tmp_path)
    before = rows(path, OLD_ROWS)
    takes = rows(path, TAKES)
    shape = block_table_shape(path)

    command.upgrade(config(path), TARGET)
    command.downgrade(config(path), PREVIOUS)

    assert block_table_shape(path) == shape
    assert rows(path, OLD_ROWS) == before
    assert rows(path, TAKES) == takes
    assert not rows(path, "PRAGMA foreign_key_check")

    # A database created today passes through the same single table.
    fresh = tmp_path / "fresh.sqlite3"
    command.upgrade(config(fresh), PREVIOUS)
    assert block_table_shape(fresh) == shape
    command.upgrade(config(fresh), TARGET)
    command.downgrade(config(fresh), PREVIOUS)
    assert block_table_shape(fresh) == shape


def test_downgrade_refuses_once_revisions_share_a_block(tmp_path: Path) -> None:
    path = restore(tmp_path)
    command.upgrade(config(path), TARGET)
    with sqlite3.connect(path) as db:
        (first, second) = (
            row[0]
            for row in db.execute(
                "SELECT id FROM generation_plan_revisions ORDER BY revision_number LIMIT 2"
            )
        )
        (block,) = db.execute(
            "SELECT block_id FROM generation_revision_blocks WHERE revision_id = ? LIMIT 1",
            (first,),
        ).fetchone()
        db.execute(
            "INSERT INTO generation_revision_blocks (revision_id, block_id, ordinal, removed) "
            "VALUES (?, ?, 10000, 0)",
            (second, block),
        )
    after = rows(path, NEW_ROWS)

    with pytest.raises(RuntimeError, match="its own blocks"):
        command.downgrade(config(path), PREVIOUS)

    assert rows(path, "SELECT version_num FROM alembic_version") == [(TARGET,)]
    assert rows(path, NEW_ROWS) == after


def test_upgrade_refuses_a_block_without_its_revision(tmp_path: Path) -> None:
    path = restore(tmp_path)
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA foreign_keys = OFF")
        db.execute(
            "UPDATE generation_segments SET plan_revision_id = 'missing', ordinal = 0 "
            "WHERE id = (SELECT id FROM generation_segments ORDER BY id LIMIT 1)"
        )
    before = rows(path, OLD_ROWS)

    with pytest.raises(RuntimeError, match="belong to no plan revision"):
        command.upgrade(config(path), TARGET)

    assert rows(path, "SELECT version_num FROM alembic_version") == [(PREVIOUS,)]
    assert rows(path, OLD_ROWS) == before


def test_0091_adds_the_block_parent_table_and_0090_downgrade_removes_it(
    tmp_path: Path,
) -> None:
    path = restore(tmp_path)

    command.upgrade(config(path), PARENTS)

    assert rows(
        path,
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'generation_block_parents'",
    ) == [("generation_block_parents",)]
    assert rows(path, "SELECT COUNT(*) FROM generation_block_parents") == [(0,)]
    assert {
        (row[2], row[3], row[4])
        for row in rows(path, "PRAGMA foreign_key_list(generation_block_parents)")
    } == {
        ("generation_segments", "block_id", "id"),
        ("generation_segments", "parent_id", "id"),
    }
    assert sorted(row[1] for row in rows(path, "PRAGMA table_info(generation_block_parents)")) == [
        "block_id",
        "parent_id",
    ]
    indexes = {
        row[1]: [info[2] for info in rows(path, f"PRAGMA index_info({row[1]})")]
        for row in rows(path, "PRAGMA index_list(generation_block_parents)")
        if not row[1].startswith("sqlite_autoindex")
    }
    assert indexes == {"ix_generation_block_parents_parent_id": ["parent_id"]}

    command.downgrade(config(path), TARGET)

    assert (
        rows(
            path,
            "SELECT name FROM sqlite_master WHERE name = 'generation_block_parents'",
        )
        == []
    )
    assert rows(path, "SELECT version_num FROM alembic_version") == [(TARGET,)]


def test_0094_adds_the_run_take_list_restartably_and_never_drops_a_used_one(
    tmp_path: Path,
) -> None:
    path = tmp_path / "run-takes.sqlite3"
    command.upgrade(config(path), HEAD_REVISED_TO)

    command.upgrade(config(path), HEAD)

    assert rows(path, "SELECT name FROM sqlite_master WHERE name = 'generation_run_takes'") == [
        ("generation_run_takes",)
    ]
    assert {
        (row[2], row[3], row[4], row[6])
        for row in rows(path, "PRAGMA foreign_key_list(generation_run_takes)")
    } == {
        ("generation_runs", "run_id", "id", "CASCADE"),
        ("generation_segments", "block_id", "id", "CASCADE"),
        ("audio_takes", "take_id", "id", "CASCADE"),
    }
    assert sorted(row[1] for row in rows(path, "PRAGMA table_info(generation_run_takes)")) == [
        "block_id",
        "run_id",
        "take_id",
    ]

    # An upgrade interrupted after the table and the index were written, and
    # after the table alone, completes on the next run.
    command.stamp(config(path), HEAD_REVISED_TO)
    command.upgrade(config(path), HEAD)
    assert rows(path, "SELECT version_num FROM alembic_version") == [(HEAD,)]
    with sqlite3.connect(path) as db:
        db.execute("DROP INDEX ix_generation_run_takes_take_id")
    command.stamp(config(path), HEAD_REVISED_TO)
    command.upgrade(config(path), HEAD)
    indexes = {
        row[1]: [info[2] for info in rows(path, f"PRAGMA index_info({row[1]})")]
        for row in rows(path, "PRAGMA index_list(generation_run_takes)")
        if not row[1].startswith("sqlite_autoindex")
    }
    assert indexes == {"ix_generation_run_takes_take_id": ["take_id"]}

    # The guard reads the rows, not their parents: a row is the only record of
    # which take a run kept, so the table cannot be dropped while one exists.
    with sqlite3.connect(path) as db:
        db.execute(
            "INSERT INTO generation_run_takes (run_id, block_id, take_id) "
            "VALUES ('run-kept', 'block-kept', 'take-kept')"
        )
    with pytest.raises(RuntimeError, match="takes a run lists"):
        command.downgrade(config(path), HEAD_REVISED_TO)
    assert rows(path, "SELECT version_num FROM alembic_version") == [(HEAD,)]
    assert rows(path, "SELECT COUNT(*) FROM generation_run_takes") == [(1,)]

    with sqlite3.connect(path) as db:
        db.execute("DELETE FROM generation_run_takes")
    command.downgrade(config(path), HEAD_REVISED_TO)
    assert rows(path, "SELECT name FROM sqlite_master WHERE name = 'generation_run_takes'") == []
    assert rows(path, "SELECT version_num FROM alembic_version") == [(HEAD_REVISED_TO,)]
