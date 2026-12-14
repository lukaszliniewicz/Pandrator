"""A lost migration marker must not set a healthy web database aside."""

from __future__ import annotations

import json
import logging
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import select

from pandrator.runtime import DataPaths
from pandrator.web import legacy_migration
from pandrator.web.database import SCHEMA_HEAD, Database, upgrade_database
from pandrator.web.models import SessionRecord
from pandrator.web.projects.identity import create_session_project


def previous_schema_revision() -> str:
    """Return a revision Alembic upgrades from to reach the current head."""
    config = Config()
    config.set_main_option(
        "script_location", str(Path(legacy_migration.__file__).parent / "migrations")
    )
    revision = ScriptDirectory.from_config(config).get_revision(SCHEMA_HEAD)
    assert revision is not None
    previous = revision.down_revision
    return previous if isinstance(previous, str) else previous[0]


def store_session(paths: DataPaths, name: str) -> None:
    """Add one recognisable row through the application's own database layer."""
    database = Database(paths.database)
    try:
        with database.session() as session:
            create_session_project(session, SessionRecord(name=name))
    finally:
        database.dispose()


def stored_session_names(paths: DataPaths) -> list[str]:
    database = Database(paths.database)
    try:
        with database.session() as session:
            return list(session.scalars(select(SessionRecord.name)).all())
    finally:
        database.dispose()


def imported_first_start(paths: DataPaths, name: str) -> None:
    legacy_migration.import_legacy_data(paths)
    store_session(paths, name)


def set_aside(paths: DataPaths) -> list[Path]:
    return list(paths.root.glob(f"{paths.database.name}.incomplete-*"))


def test_lost_marker_keeps_database(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    paths = DataPaths.from_value(tmp_path)
    imported_first_start(paths, "Recovered session")
    paths.migration_marker.unlink()

    with caplog.at_level(logging.WARNING, logger=legacy_migration.__name__):
        result = legacy_migration.import_legacy_data(paths)

    assert stored_session_names(paths) == ["Recovered session"]
    assert set_aside(paths) == []
    marker = json.loads(paths.migration_marker.read_text(encoding="utf-8"))
    assert marker["status"] == "complete"
    assert marker["recovered_at"]
    assert result["status"] == "complete"
    warnings = [
        record
        for record in caplog.records
        if record.name == legacy_migration.__name__ and record.levelno == logging.WARNING
    ]
    assert len(warnings) == 1
    assert warnings[0].getMessage() == (
        f"The migration marker was missing; kept the existing database (schema {SCHEMA_HEAD})."
    )


def test_database_moved_alone_into_fresh_root_is_kept(tmp_path: Path) -> None:
    source = DataPaths.from_value(tmp_path / "source")
    imported_first_start(source, "Moved session")

    fresh = DataPaths.from_value(tmp_path / "moved")
    fresh.root.mkdir(parents=True)
    fresh.database.write_bytes(source.database.read_bytes())

    legacy_migration.import_legacy_data(fresh)

    assert stored_session_names(fresh) == ["Moved session"]
    assert set_aside(fresh) == []
    marker = json.loads(fresh.migration_marker.read_text(encoding="utf-8"))
    assert marker["status"] == "complete"
    assert marker["recovered_at"]


def test_database_behind_head_is_backed_up_then_upgraded(tmp_path: Path) -> None:
    paths = DataPaths.from_value(tmp_path)
    imported_first_start(paths, "Behind head")
    paths.migration_marker.unlink()
    with closing(sqlite3.connect(paths.database)) as connection:
        connection.execute(
            "UPDATE alembic_version SET version_num = ?", (previous_schema_revision(),)
        )
        connection.commit()

    order: list[str] = []

    def backup(paths: DataPaths) -> None:
        order.append("backup")

    def upgrade(path: Path) -> None:
        order.append("upgrade")

    with (
        patch.object(legacy_migration, "create_metadata_backup", side_effect=backup),
        patch.object(legacy_migration, "upgrade_database", side_effect=upgrade),
    ):
        legacy_migration.import_legacy_data(paths)

    assert order == ["backup", "upgrade"]
    assert set_aside(paths) == []


def test_interrupted_import_is_redone(tmp_path: Path) -> None:
    paths = DataPaths.from_value(tmp_path).ensure()
    paths.migration_in_progress.write_text('{"status": "importing"}', encoding="utf-8")
    upgrade_database(paths.database)

    legacy_migration.import_legacy_data(paths)

    assert len(set_aside(paths)) == 1
    marker = json.loads(paths.migration_marker.read_text(encoding="utf-8"))
    assert marker["status"] == "complete"
    assert not paths.migration_in_progress.exists()


def test_file_that_is_not_a_web_database_is_set_aside(tmp_path: Path) -> None:
    paths = DataPaths.from_value(tmp_path).ensure()
    original = b"definitely not a sqlite database\n" * 4
    paths.database.write_bytes(original)

    legacy_migration.import_legacy_data(paths)

    incomplete = set_aside(paths)
    assert len(incomplete) == 1
    assert incomplete[0].read_bytes() == original
    with closing(sqlite3.connect(paths.database)) as connection:
        row = connection.execute("SELECT version_num FROM alembic_version").fetchone()
    assert row == (SCHEMA_HEAD,)
    marker = json.loads(paths.migration_marker.read_text(encoding="utf-8"))
    assert marker["status"] == "complete"
    assert not paths.migration_in_progress.exists()


def test_failed_import_leaves_no_flag(tmp_path: Path) -> None:
    paths = DataPaths.from_value(tmp_path).ensure()
    observed: list[bool] = []

    def failing_settings(settings_paths: DataPaths) -> dict[str, Any]:
        observed.append(settings_paths.migration_in_progress.is_file())
        raise RuntimeError("legacy settings unavailable")

    with patch.object(legacy_migration, "_legacy_settings", side_effect=failing_settings):
        with pytest.raises(RuntimeError, match="legacy settings unavailable"):
            legacy_migration.import_legacy_data(paths)

    assert observed == [True]
    assert not paths.migration_in_progress.exists()
    assert not paths.database.exists()
    assert not paths.migration_marker.exists()


def test_normal_first_start_leaves_no_flag(tmp_path: Path) -> None:
    paths = DataPaths.from_value(tmp_path)

    result = legacy_migration.import_legacy_data(paths)

    assert result["status"] == "complete"
    assert paths.migration_marker.is_file()
    assert not paths.migration_in_progress.exists()
