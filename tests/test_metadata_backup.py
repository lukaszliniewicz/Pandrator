"""The pre-upgrade backup keeps WAL data, and the migration waits for its lock."""

from __future__ import annotations

import logging
import os
import re
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from collections import namedtuple
from contextlib import closing
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config

from pandrator.runtime import DataPaths
from pandrator.web import database as database_module
from pandrator.web import legacy_migration
from pandrator.web.database import SCHEMA_HEAD, upgrade_database
from pandrator.web.legacy_migration import LibraryUpgradeRefusal, create_metadata_backup

_STAMPED = re.compile(r"^pre-web-\d{8}T\d{6,}Z$")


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
    command.downgrade(_alembic_config(path), "-1")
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


def _fresh_paths(tmp_path: Path) -> DataPaths:
    paths = DataPaths.from_value(tmp_path).ensure()
    legacy_migration.import_legacy_data(paths)
    return paths


def _stamped_backups(paths: DataPaths) -> list[Path]:
    return sorted(
        entry for entry in paths.backups.glob("pre-web-*") if _STAMPED.match(entry.name)
    )


def _behind_head(paths: DataPaths) -> None:
    command.downgrade(_alembic_config(paths.database), "-1")
    assert _schema_version(paths.database) != SCHEMA_HEAD


def _backup_with_revision(paths: DataPaths, name: str, revision: str) -> Path:
    folder = paths.backups / name
    folder.mkdir()
    with closing(sqlite3.connect(folder / paths.database.name)) as connection:
        connection.execute("CREATE TABLE alembic_version (version_num TEXT)")
        connection.execute("INSERT INTO alembic_version VALUES (?)", (revision,))
        connection.commit()
    return folder


def test_an_unknown_revision_is_refused_three_times_without_a_copy(
    tmp_path: Path,
) -> None:
    paths = _fresh_paths(tmp_path)
    with closing(sqlite3.connect(paths.database)) as connection:
        connection.execute(
            "UPDATE alembic_version SET version_num = ?",
            ("0101_from_a_newer_release",),
        )
        connection.commit()

    for _attempt in range(3):
        with pytest.raises(LibraryUpgradeRefusal) as raised:
            legacy_migration.import_legacy_data(paths)
        assert str(raised.value) == (
            "This library was last used by a newer Pandrator. "
            "Install the newest version."
        )
    assert list(paths.backups.iterdir()) == []


def test_the_newer_library_message_names_the_newest_copy(tmp_path: Path) -> None:
    paths = _fresh_paths(tmp_path)
    with closing(sqlite3.connect(paths.database)) as connection:
        connection.execute(
            "UPDATE alembic_version SET version_num = ?",
            ("0101_from_a_newer_release",),
        )
        connection.commit()
    older = _backup_with_revision(
        paths,
        "pre-web-20260101T000000000000Z",
        "0099_speech_plan_status_indexes",
    )
    newer = _backup_with_revision(
        paths,
        "pre-web-20260202T000000000000Z",
        "0100_job_quick",
    )

    with pytest.raises(LibraryUpgradeRefusal) as raised:
        legacy_migration.import_legacy_data(paths)

    assert str(raised.value) == (
        "This library was last used by a newer Pandrator. Install the newest "
        f"version, or restore the copy made before that upgrade: {newer}."
    )
    assert sorted(paths.backups.iterdir()) == sorted([older, newer])


def test_the_newer_library_message_names_a_copy_this_release_can_open(
    tmp_path: Path,
) -> None:
    paths = _fresh_paths(tmp_path)
    with closing(sqlite3.connect(paths.database)) as connection:
        connection.execute(
            "UPDATE alembic_version SET version_num = ?",
            ("0101_from_a_newer_release",),
        )
        connection.commit()
    _backup_with_revision(
        paths,
        "pre-web-20260303T000000000000Z",
        "0102_from_a_newer_release_again",
    )
    known = _backup_with_revision(
        paths,
        "pre-web-20260202T000000000000Z",
        "0100_job_quick",
    )
    _backup_with_revision(
        paths,
        "pre-web-20260101T000000000000Z",
        "0099_speech_plan_status_indexes",
    )
    _backup_with_revision(
        paths,
        "pre-web-utc-renamed-by-a-person",
        "0100_job_quick",
    )

    with pytest.raises(LibraryUpgradeRefusal) as raised:
        legacy_migration.import_legacy_data(paths)

    assert str(raised.value) == (
        "This library was last used by a newer Pandrator. Install the newest "
        f"version, or restore the copy made before that upgrade: {known}."
    )


def test_the_newer_library_message_omits_copies_this_release_cannot_open(
    tmp_path: Path,
) -> None:
    paths = _fresh_paths(tmp_path)
    with closing(sqlite3.connect(paths.database)) as connection:
        connection.execute(
            "UPDATE alembic_version SET version_num = ?",
            ("0101_from_a_newer_release",),
        )
        connection.commit()
    _backup_with_revision(
        paths,
        "pre-web-20260202T000000000000Z",
        "0102_from_a_newer_release_again",
    )
    _backup_with_revision(
        paths,
        "pre-web-20260101T000000000000Z",
        "0101_from_a_newer_release",
    )

    with pytest.raises(LibraryUpgradeRefusal) as raised:
        legacy_migration.import_legacy_data(paths)

    assert str(raised.value) == (
        "This library was last used by a newer Pandrator. "
        "Install the newest version."
    )


def test_not_enough_free_space_refuses_before_copying(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _fresh_paths(tmp_path)
    _behind_head(paths)
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(
        legacy_migration.shutil,
        "disk_usage",
        lambda _path: usage(100, 50, 1024),
    )

    with pytest.raises(LibraryUpgradeRefusal) as raised:
        legacy_migration.import_legacy_data(paths)

    needed = legacy_migration._format_size(
        legacy_migration._upgrade_space_needed(paths)
    )
    message = str(raised.value)
    assert "not enough free disk space" in message
    assert f"about {needed} is needed and 1 KB is free" in message
    assert list(paths.backups.iterdir()) == []
    assert _schema_version(paths.database) != SCHEMA_HEAD


class _BackupConnection:
    """A real connection whose backup fails with the chosen error."""

    def __init__(self, connection: sqlite3.Connection, error: sqlite3.DatabaseError) -> None:
        self._connection = connection
        self._error = error

    def execute(self, *args, **kwargs):
        return self._connection.execute(*args, **kwargs)

    def backup(self, _target) -> None:
        raise self._error

    def close(self) -> None:
        self._connection.close()


def _patch_backup_error(
    monkeypatch: pytest.MonkeyPatch,
    paths: DataPaths,
    error: sqlite3.DatabaseError,
) -> None:
    real_connect = legacy_migration.sqlite3.connect

    database_uri = paths.database.resolve().as_uri()

    def connect(path, *args, **kwargs):
        connection = real_connect(path, *args, **kwargs)
        if str(path) == database_uri or str(path).startswith(f"{database_uri}?"):
            return _BackupConnection(connection, error)
        return connection

    monkeypatch.setattr(legacy_migration.sqlite3, "connect", connect)


def test_an_operational_error_is_not_taken_for_damage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = DataPaths.from_value(tmp_path).ensure()
    with closing(sqlite3.connect(paths.database)) as connection:
        connection.execute("CREATE TABLE kept (value TEXT)")
        connection.commit()
    _patch_backup_error(
        monkeypatch, paths, sqlite3.OperationalError("disk I/O error")
    )
    copies: list[tuple] = []
    monkeypatch.setattr(
        legacy_migration.shutil, "copy2", lambda *args, **kwargs: copies.append(args)
    )

    with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
        create_metadata_backup(paths)

    assert copies == []
    assert list(paths.backups.iterdir()) == []


def test_a_damaged_file_is_copied_byte_for_byte_with_its_wal(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    paths = DataPaths.from_value(tmp_path).ensure()
    content = b"this is not a SQLite database, but it is still worth keeping\n"
    paths.database.write_bytes(content)
    wal = paths.database.with_name(f"{paths.database.name}-wal")
    wal.write_bytes(b"write-ahead log bytes")

    with caplog.at_level(logging.WARNING):
        backup = create_metadata_backup(paths)

    assert backup is not None
    assert (backup / paths.database.name).read_bytes() == content
    assert (backup / wal.name).read_bytes() == b"write-ahead log bytes"


def test_a_corrupt_database_is_copied_byte_for_byte_with_its_wal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = DataPaths.from_value(tmp_path).ensure()
    with closing(sqlite3.connect(paths.database)) as connection:
        connection.execute("CREATE TABLE kept (value TEXT)")
        connection.commit()
    corrupt = sqlite3.DatabaseError("database disk image is malformed")
    corrupt.sqlite_errorcode = sqlite3.SQLITE_CORRUPT
    _patch_backup_error(monkeypatch, paths, corrupt)
    wal = paths.database.with_name(f"{paths.database.name}-wal")
    wal.write_bytes(b"write-ahead log bytes")

    backup = create_metadata_backup(paths)

    assert backup is not None
    assert (backup / paths.database.name).read_bytes() == paths.database.read_bytes()
    assert (backup / wal.name).read_bytes() == b"write-ahead log bytes"


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="killing a child process in a transaction is POSIX",
)
def test_a_hot_rollback_journal_is_recovered_before_backup(tmp_path: Path) -> None:
    paths = DataPaths.from_value(tmp_path).ensure()
    with closing(sqlite3.connect(paths.database)) as connection:
        connection.execute("CREATE TABLE kept (value TEXT)")
        connection.executemany(
            "INSERT INTO kept VALUES (?)",
            [(f"row {index}",) for index in range(100)],
        )
        connection.commit()
    marker = tmp_path / "pages-written"
    script = (
        "import pathlib, sqlite3, sys, time\n"
        "connection = sqlite3.connect(sys.argv[1])\n"
        "connection.execute('PRAGMA cache_size=1')\n"
        "connection.execute('BEGIN IMMEDIATE')\n"
        "connection.executemany(\n"
        "    'INSERT INTO kept VALUES (?)',\n"
        "    [(f'uncommitted {index}',) for index in range(3000)],\n"
        ")\n"
        "pathlib.Path(sys.argv[2]).write_text('ready')\n"
        "time.sleep(60)\n"
    )
    child = subprocess.Popen(
        [sys.executable, "-c", script, str(paths.database), str(marker)]
    )
    try:
        deadline = time.monotonic() + 10
        while not marker.exists():
            assert time.monotonic() < deadline, "the writer did not begin"
            time.sleep(0.02)
        journal = paths.database.with_name(f"{paths.database.name}-journal")
        assert journal.is_file() and journal.stat().st_size > 0
        os.kill(child.pid, signal.SIGKILL)
        child.wait(timeout=10)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=10)

    target = tmp_path / "copied" / paths.database.name
    target.parent.mkdir(parents=True, exist_ok=True)
    legacy_migration._copy_sqlite_database(paths.database, target)
    with closing(sqlite3.connect(target)) as copied:
        rows = copied.execute("SELECT COUNT(*) FROM kept").fetchone()[0]
    assert rows == 100


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="file size limits are POSIX",
)
def test_a_failed_copy_leaves_no_partial_folder(tmp_path: Path) -> None:
    import resource

    paths = _fresh_paths(tmp_path)
    with closing(sqlite3.connect(paths.database)) as connection:
        connection.execute("PRAGMA wal_autocheckpoint=0")
        connection.execute("CREATE TABLE ballast (value BLOB)")
        connection.execute("INSERT INTO ballast VALUES (randomblob(?))", (8 * 1024 * 1024,))
        connection.commit()
    _behind_head(paths)
    old_revision = _schema_version(paths.database)
    previous_signal = signal.getsignal(signal.SIGXFSZ)
    previous_limit = resource.getrlimit(resource.RLIMIT_FSIZE)
    signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
    resource.setrlimit(resource.RLIMIT_FSIZE, (4 * 1024 * 1024, previous_limit[1]))
    try:
        with pytest.raises((sqlite3.DatabaseError, OSError)):
            legacy_migration.import_legacy_data(paths)
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, previous_limit)
        signal.signal(signal.SIGXFSZ, previous_signal)

    assert list(paths.backups.iterdir()) == []
    assert _schema_version(paths.database) == old_revision


def test_three_upgrades_keep_the_two_newest_copies(tmp_path: Path) -> None:
    paths = _fresh_paths(tmp_path)
    assert list(paths.backups.iterdir()) == []
    renamed = paths.backups / "pre-web-kept-by-a-person"
    renamed.mkdir()
    (renamed / "note.txt").write_text("mine", encoding="utf-8")
    (paths.backups / "pre-web-20000101T000000000000Z").mkdir()
    made: list[Path] = []
    for _round in range(3):
        _behind_head(paths)
        legacy_migration.import_legacy_data(paths)
        made.append(
            max(
                (entry for entry in paths.backups.iterdir() if _STAMPED.match(entry.name)
                 and entry not in made),
                key=lambda entry: entry.name,
            )
        )
    kept = _stamped_backups(paths)
    assert len(kept) == 2
    assert kept == sorted(made[-2:])
    assert renamed.is_dir() and (renamed / "note.txt").read_text(encoding="utf-8") == "mine"
