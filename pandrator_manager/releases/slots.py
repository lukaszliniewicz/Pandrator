"""SQLite snapshot helpers for manager updates and rollback."""

from __future__ import annotations

import os
import secrets
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path


class ReleaseActivationError(RuntimeError):
    pass


def _sqlite_identity_connection(
    connection: sqlite3.Connection,
) -> tuple[int, str | None]:
    pages = int(connection.execute("PRAGMA page_count").fetchone()[0])
    try:
        row = connection.execute(
            "SELECT version_num FROM alembic_version LIMIT 1"
        ).fetchone()
    except sqlite3.DatabaseError:
        row = None
    return pages, (str(row[0]) if row else None)


def _sqlite_file_identity(path: Path) -> tuple[int, str | None]:
    with closing(
        sqlite3.connect(
            f"{path.resolve().as_uri()}?mode=ro&immutable=1",
            uri=True,
            timeout=5,
        )
    ) as connection:
        return _sqlite_identity_connection(connection)


def _unlink_sqlite_sidecars(path: Path) -> None:
    for suffix in ("-wal", "-shm"):
        try:
            Path(f"{path}{suffix}").unlink(missing_ok=True)
        except OSError:
            pass


def _readable_sqlite_connection(
    source: Path, *, timeout: float = 30
) -> sqlite3.Connection:
    """Open a database for reading, letting SQLite recover a hot journal."""

    uri = source.resolve().as_uri()
    modes = (
        ("rw", "ro")
        if source.with_name(f"{source.name}-journal").is_file()
        else ("ro",)
    )
    for mode in modes:
        try:
            return sqlite3.connect(f"{uri}?mode={mode}", uri=True, timeout=timeout)
        except sqlite3.OperationalError as error:
            code = getattr(error, "sqlite_errorcode", None)
            if mode == "rw" and isinstance(code, int) and (
                code & 0xFF
            ) in {sqlite3.SQLITE_READONLY, sqlite3.SQLITE_CANTOPEN}:
                continue
            raise
    raise AssertionError("unreachable")


def _snapshot_sqlite(source: Path, destination: Path) -> bool:
    if not source.is_file():
        return False
    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_name(f"{destination.name}.part")
    try:
        partial.unlink(missing_ok=True)
        with (
            closing(
                _readable_sqlite_connection(source, timeout=5)
            ) as incoming,
            closing(sqlite3.connect(partial)) as backup,
        ):
            original = _sqlite_identity_connection(incoming)
            incoming.backup(backup)
            copied = _sqlite_identity_connection(backup)
        _unlink_sqlite_sidecars(partial)
        if copied != original:
            raise ReleaseActivationError(
                "The database snapshot does not match the original."
            )
        os.replace(partial, destination)
    except BaseException:
        try:
            partial.unlink(missing_ok=True)
        except OSError:
            pass
        _unlink_sqlite_sidecars(partial)
        raise
    return True


def _restore_sqlite(snapshot: Path, destination: Path) -> None:
    if not snapshot.is_file():
        raise FileNotFoundError(snapshot)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(
        f".{destination.name}.restore-{secrets.token_hex(4)}.tmp"
    )
    try:
        shutil.copy2(snapshot, temporary)
        if temporary.stat().st_size != snapshot.stat().st_size:
            raise ReleaseActivationError("The restored database copy is incomplete.")
        if _sqlite_file_identity(temporary) != _sqlite_file_identity(snapshot):
            raise ReleaseActivationError(
                "The restored database copy does not match its snapshot."
            )
        for suffix in ("-wal", "-shm"):
            Path(f"{destination}{suffix}").unlink(missing_ok=True)
        os.replace(temporary, destination)
    except BaseException:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        _unlink_sqlite_sidecars(temporary)
        raise
    finally:
        _unlink_sqlite_sidecars(temporary)
