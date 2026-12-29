"""A failed Alembic upgrade rolls back every step and the old release still opens."""

from __future__ import annotations

import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from sqlalchemy import select

from pandrator.runtime import DataPaths
from pandrator.web import database as database_module
from pandrator.web import legacy_migration
from pandrator.web.database import SCHEMA_HEAD, Database, upgrade_database
from pandrator.web.models import SessionRecord
from pandrator.web.projects.identity import create_session_project

_FIRST = f'''
"""First of two pending upgrades."""

from alembic import op
import sqlalchemy as sa

revision = "0101_first_step"
down_revision = "{SCHEMA_HEAD}"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("first_upgrade_step", sa.Column("id", sa.Integer, primary_key=True))
    op.add_column("jobs", sa.Column("first_step_column", sa.String, nullable=True))


def downgrade():
    pass
'''

_SECOND = '''
"""The last pending upgrade fails at its last step."""

from alembic import op
import sqlalchemy as sa

revision = "0102_failing_step"
down_revision = "0101_first_step"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("second_upgrade_step", sa.Column("id", sa.Integer, primary_key=True))
    op.add_column("jobs", sa.Column("second_step_column", sa.String, nullable=True))
    raise RuntimeError("the last step failed")


def downgrade():
    pass
'''


def _table_names(path: Path) -> set[str]:
    with closing(sqlite3.connect(path)) as connection:
        return {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }


def _job_columns(path: Path) -> set[str]:
    with closing(sqlite3.connect(path)) as connection:
        return {str(row[1]) for row in connection.execute("PRAGMA table_info(jobs)")}


def test_a_failed_migration_leaves_the_old_revision_and_the_old_release_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = DataPaths.from_value(tmp_path / "data").ensure()
    legacy_migration.import_legacy_data(paths)
    database = Database(paths.database)
    try:
        with database.session() as session:
            create_session_project(session, SessionRecord(name="Kept after the failed upgrade"))
    finally:
        database.dispose()
    real_migrations = Path(database_module.__file__).with_name("migrations")
    with monkeypatch.context() as patch:
        package_root = tmp_path / "fake-package" / "web"
        migrations = package_root / "migrations"
        shutil.copytree(real_migrations, migrations)
        (migrations / "versions" / "0101_first_step.py").write_text(
            _FIRST, encoding="utf-8"
        )
        (migrations / "versions" / "0102_failing_step.py").write_text(
            _SECOND, encoding="utf-8"
        )
        fake_module = package_root / "database.py"
        fake_module.write_text("", encoding="utf-8")
        patch.setattr(database_module, "__file__", str(fake_module))
        patch.setattr(database_module, "SCHEMA_HEAD", "0102_failing_step")
        with pytest.raises(RuntimeError, match="the last step failed"):
            upgrade_database(paths.database)

    with closing(sqlite3.connect(paths.database)) as connection:
        revision = connection.execute(
            "SELECT version_num FROM alembic_version"
        ).fetchone()
    assert revision == (SCHEMA_HEAD,)
    tables = _table_names(paths.database)
    assert "first_upgrade_step" not in tables
    assert "second_upgrade_step" not in tables
    columns = _job_columns(paths.database)
    assert "first_step_column" not in columns
    assert "second_step_column" not in columns

    # The previous release knows only SCHEMA_HEAD and starts on the library.
    result = legacy_migration.import_legacy_data(paths)
    assert result["status"] == "complete"
    database = Database(paths.database)
    try:
        with database.session() as session:
            names = list(session.scalars(select(SessionRecord.name)).all())
    finally:
        database.dispose()
    assert names == ["Kept after the failed upgrade"]
