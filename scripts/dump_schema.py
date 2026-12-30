"""Write the database of this version as SQL, for the test that upgrades it later.

Run it right after a release (RELEASING.md). tests/test_schema_upgrade.py then
upgrades that database with the current migrations and compares the result with
a new one, which finds a column or table that nobody wrote a migration for.
"""

from __future__ import annotations

import sqlite3
import tempfile
import tomllib
from contextlib import closing
from pathlib import Path

from pandrator.web.db.database import SCHEMA_HEAD, upgrade_database

REPO_ROOT = Path(__file__).resolve().parents[1]
TARGET = REPO_ROOT / "tests" / "fixtures" / "schema" / "last-release.sql"


def dump(path: Path) -> str:
    project = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    version = project["project"]["version"]
    with closing(sqlite3.connect(path)) as connection:
        statements = "\n".join(connection.iterdump())
    return f"-- Pandrator {version}, schema {SCHEMA_HEAD}\n{statements}\n"


def main() -> None:
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "pandrator.db"
        upgrade_database(path)
        TARGET.parent.mkdir(parents=True, exist_ok=True)
        TARGET.write_text(dump(path), encoding="utf-8", newline="\n")
    print(TARGET, TARGET.stat().st_size, "bytes")


if __name__ == "__main__":
    main()
