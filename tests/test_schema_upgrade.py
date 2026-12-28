"""The database of the last release, upgraded, is the same as a new one."""

from __future__ import annotations

import re
import sqlite3
from collections import defaultdict
from contextlib import closing
from pathlib import Path

import pytest

from pandrator.web.database import upgrade_database
from scripts.dump_schema import TARGET

pytestmark = pytest.mark.fresh_database


def _checks(sql: str) -> list[str]:
    """The conditions of a table's CHECK constraints, in any order."""
    found, position = [], 0
    while match := re.compile(r"\bCHECK\s*\(", re.IGNORECASE).search(sql, position):
        depth, end = 1, match.end()
        while depth:
            depth += {"(": 1, ")": -1}.get(sql[end], 0)
            end += 1
        found.append(" ".join(sql[match.end() : end - 1].split()))
        position = end
    return sorted(found)


def _schema(path: Path) -> dict[tuple[str, ...], object]:
    """Every object of the database, without the order of columns and the layout of the SQL."""
    objects: dict[tuple[str, ...], object] = {}
    with closing(sqlite3.connect(path)) as connection:
        rows = connection.execute(
            "SELECT type, name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"
        ).fetchall()
        for kind, name, sql in rows:
            if kind != "table":
                objects[kind, name] = " ".join((sql or "").replace('"', "").split())
                continue
            for _, column, affinity, *rest in connection.execute(f'PRAGMA table_info("{name}")'):
                objects["column", name, column] = (affinity.upper(), *rest)
            keys = defaultdict(list)
            for row in connection.execute(f'PRAGMA foreign_key_list("{name}")'):
                keys[row[0]].append((row[2], row[3], row[4], row[6]))
            objects["foreign keys", name] = sorted(tuple(key) for key in keys.values())
            objects["checks", name] = _checks(sql)
            objects["unique", name] = sorted(
                tuple(part[2] for part in connection.execute(f'PRAGMA index_info("{index[1]}")'))
                for index in connection.execute(f'PRAGMA index_list("{name}")')
                if index[3] in ("u", "pk")
            )
    return objects


def _differences(released: Path, new: Path) -> list[str]:
    upgraded, fresh = _schema(released), _schema(new)
    return [
        f"{' '.join(key)}: upgraded {upgraded.get(key)!r}, new {fresh.get(key)!r}"
        for key in sorted(upgraded.keys() | fresh.keys())
        if upgraded.get(key) != fresh.get(key)
    ]


@pytest.fixture
def databases(tmp_path: Path) -> tuple[Path, Path]:
    released, new = tmp_path / "released.db", tmp_path / "new.db"
    with closing(sqlite3.connect(released)) as connection:
        connection.executescript(TARGET.read_text(encoding="utf-8"))
    upgrade_database(released)
    upgrade_database(new)
    return released, new


def test_an_upgraded_database_has_what_a_new_one_has(databases: tuple[Path, Path]) -> None:
    """New databases are made from today's models, so only this test misses a migration.

    When it fails, write the migration. The file of the last release is renewed
    after a release (scripts/dump_schema.py), never to make this test pass.
    """
    assert _differences(*databases) == []


def test_a_forgotten_migration_is_found(databases: tuple[Path, Path]) -> None:
    released, new = databases
    with closing(sqlite3.connect(new)) as connection:
        connection.execute("ALTER TABLE artifacts ADD COLUMN forgotten TEXT")
        connection.execute("CREATE INDEX forgotten_index ON artifacts (forgotten)")
        connection.commit()
    differences = _differences(released, new)
    assert [line.split(":")[0] for line in differences] == [
        "column artifacts forgotten",
        "index forgotten_index",
    ]
