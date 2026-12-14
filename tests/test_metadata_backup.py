"""The pre-upgrade backup keeps WAL data, and the migration waits for its lock."""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config

from pandrator.runtime import DataPaths
from pandrator.web import database as database_module
from pandrator.web.database import SCHEMA_HEAD, upgrade_database
from pandrator.web.legacy_migration import create_metadata_backup


def _backups(paths: DataPaths) -> list[Path]:
    return sorted(paths.backups.glob("pre-web-*"))


def test_uncheckpointed_commits_are_in_the_backup(tmp_path: Path) -> None:
    paths = DataPaths.from_value(tmp_path).ensure()
    connection = sqlite3.connect(paths.database)
    try:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA wal_autocheckpoint=0")
        connection.execute("CREATE TABLE kept (value TEXT)")
        connection.executemany(
            "INSERT INTO kept (value) VALUES (?)",
            [(f"row {index}",) for index in range(5)],
        )
        connection.commit()
        wal = paths.database.with_name(f"{paths.database.name}-wal")
        assert wal.is_file()
        assert wal.stat().st_size > 0

        backup = create_metadata_backup(paths)
    finally:
        connection.close()

    copied = backup / paths.database.name
    assert not copied.with_name(f"{copied.name}-wal").exists()
    with closing(sqlite3.connect(copied)) as copied_connection:
        rows = copied_connection.execute("SELECT value FROM kept ORDER BY value").fetchall()
    assert rows == [(f"row {index}",) for index in range(5)]


def test_a_file_that_is_not_a_database_is_still_copied(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    paths = DataPaths.from_value(tmp_path).ensure()
    content = b"this is not a SQLite database, but it is still worth keeping\n"
    paths.database.write_bytes(content)

    with caplog.at_level(logging.WARNING):
        backup = create_metadata_backup(paths)

    assert (backup / paths.database.name).read_bytes() == content
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert paths.database.name in warnings[0].getMessage()


def test_json_files_are_still_copied_byte_for_byte(tmp_path: Path) -> None:
    paths = DataPaths.from_value(tmp_path).ensure()
    settings = paths.root / "global_settings.json"
    content = '{"settings": {"llm": {"default_model": "fixture/model"}}}\n'
    settings.write_text(content, encoding="utf-8")

    backup = create_metadata_backup(paths)

    assert (backup / settings.name).read_bytes() == settings.read_bytes()


def _alembic_config(database_path: Path) -> Config:
    """Point Alembic at one database the same way ``upgrade_database`` does."""
    config = Config()
    migrations = Path(database_module.__file__).with_name("migrations")
    config.set_main_option("script_location", str(migrations).replace("%", "%%"))
    config.set_main_option(
        "sqlalchemy.url", database_module.sqlite_url(database_path).replace("%", "%%")
    )
    return config


def _schema_version(database_path: Path) -> str | None:
    with closing(sqlite3.connect(database_path)) as connection:
        row = connection.execute("SELECT version_num FROM alembic_version").fetchone()
    return str(row[0]) if row else None


def test_migration_waits_for_a_concurrent_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "pandrator.sqlite3"
    upgrade_database(path)
    command.downgrade(_alembic_config(path), "0094_generation_run_takes")
    assert _schema_version(path) != SCHEMA_HEAD

    locked = threading.Event()

    def hold_write_lock() -> None:
        with closing(sqlite3.connect(path, timeout=30)) as connection:
            connection.execute("BEGIN IMMEDIATE")
            locked.set()
            time.sleep(0.5)
            connection.commit()

    holder = threading.Thread(target=hold_write_lock)
    holder.start()
    try:
        assert locked.wait(10)
        # The driver's default wait is five seconds, so shorten it: the
        # migration must wait for the pragma, not for the default.
        sqlite_url = database_module.sqlite_url
        monkeypatch.setattr(
            database_module,
            "sqlite_url",
            lambda target: f"{sqlite_url(target)}?timeout=0.05",
        )
        upgrade_database(path)
    finally:
        holder.join(30)

    assert not holder.is_alive()
    assert _schema_version(path) == SCHEMA_HEAD
