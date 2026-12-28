"""The database of the last release, upgraded, is the same as a new one."""

from __future__ import annotations

import re
import sqlite3
from collections import defaultdict
from contextlib import closing
from pathlib import Path

import pytest
from sqlalchemy import create_engine

from pandrator.web import sound_project_models  # noqa: F401  (describes two more tables)
from pandrator.web.database import upgrade_database
from pandrator.web.models import Base
from scripts.dump_schema import TARGET

pytestmark = pytest.mark.fresh_database


_LITERAL = re.compile(r"'(?:[^']|'')*'")


def _layout(sql: str) -> str:
    """One line without double quotes; what stands in single quotes stays as it is."""
    literals = _LITERAL.findall(sql)
    parts = [" ".join(part.replace('"', "").split()) for part in _LITERAL.split(sql)]
    return "".join(
        part + literal for part, literal in zip(parts, [*literals, ""], strict=True)
    )


def _in_brackets(keyword: str, sql: str) -> list[str]:
    """What the brackets after a keyword hold, in any order."""
    masked = _LITERAL.sub(lambda match: "x" * len(match.group()), sql)
    found, position = [], 0
    while match := re.compile(rf"\b{keyword}\s*\(", re.IGNORECASE).search(masked, position):
        depth, end = 1, match.end()
        while depth:
            depth += {"(": 1, ")": -1}.get(masked[end], 0)
            end += 1
        found.append(_layout(sql[match.end() : end - 1]))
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
                objects[kind, name] = _layout(sql or "")
                continue
            for _, column, affinity, *rest in connection.execute(f'PRAGMA table_xinfo("{name}")'):
                objects["column", name, column] = (affinity.upper(), *rest)
            keys = defaultdict(list)
            for row in connection.execute(f'PRAGMA foreign_key_list("{name}")'):
                keys[row[0]].append((row[2], row[3], row[4], row[5], row[6]))
            objects["foreign keys", name] = sorted(tuple(key) for key in keys.values())
            objects["checks", name] = _in_brackets("CHECK", sql)
            objects["generated columns", name] = _in_brackets("AS", sql)
            objects["collations", name] = sorted(re.findall(r"\bCOLLATE\s+(\w+)", _layout(sql)))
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
    """Some migrations read today's models, so the two can differ.

    When it fails, write the migration. The file of the last release is renewed
    after a release (scripts/dump_schema.py), never to make this test pass.
    """
    assert _differences(*databases) == []


def test_the_migrations_make_what_the_models_describe(
    databases: tuple[Path, Path], tmp_path: Path
) -> None:
    """A column that only the models have would be missing from both databases above."""
    modelled = tmp_path / "models.db"
    engine = create_engine(f"sqlite:///{modelled}")
    Base.metadata.create_all(engine)
    engine.dispose()
    upgraded, described = _schema(databases[0]), _schema(modelled)

    def without_default(key: tuple[str, ...], value: object) -> object:
        # Only the migrations give some columns a default. The models set these values.
        if key[0] == "column" and isinstance(value, tuple):
            return (*value[:2], *value[3:])
        return value

    assert len(described) > 500
    assert [
        " ".join(key)
        for key, value in described.items()
        if without_default(key, upgraded.get(key)) != without_default(key, value)
    ] == []


@pytest.mark.parametrize(
    ("one", "other"),
    [
        ("a INTEGER", "a INTEGER, b INTEGER GENERATED ALWAYS AS (a + 1)"),
        (
            "a INTEGER, b INTEGER GENERATED ALWAYS AS (a + 1)",
            "a INTEGER, b INTEGER GENERATED ALWAYS AS (a + 2)",
        ),
        ("a TEXT UNIQUE", "a TEXT COLLATE NOCASE UNIQUE"),
        ("a TEXT CHECK(a <> ')a')", "a TEXT CHECK(a <> ')b')"),
        ("a TEXT CHECK(a <> 'x  y')", "a TEXT CHECK(a <> 'x y')"),
        ("a INTEGER REFERENCES p(id)", "a INTEGER REFERENCES p(id) ON UPDATE CASCADE"),
    ],
)
def test_the_comparison_sees_small_differences(one: str, other: str, tmp_path: Path) -> None:
    for name, columns in (("one", one), ("other", other)):
        with closing(sqlite3.connect(tmp_path / name)) as connection:
            connection.execute("CREATE TABLE p (id INTEGER PRIMARY KEY)")
            connection.execute(f"CREATE TABLE t ({columns})")
            connection.commit()
    assert _differences(tmp_path / "one", tmp_path / "one") == []
    assert _differences(tmp_path / "one", tmp_path / "other") != []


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
