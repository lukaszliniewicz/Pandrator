"""Database engine, sessions, and Alembic bootstrap helpers."""

from __future__ import annotations

import logging
import math
import os
import random
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import TypeVar

from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, create_engine, event
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Session, sessionmaker

from .maintenance_threads import MaintenanceThread

logger = logging.getLogger(__name__)

SCHEMA_HEAD = "0093_performance_plan_entries"
_WriteResult = TypeVar("_WriteResult")
BACKGROUND_CHECKPOINT_SECONDS = 1.0
# With background checkpoints a commit still checkpoints inline once the WAL
# reaches this size, so a stopped checkpoint thread cannot let it grow unbounded.
BACKGROUND_AUTOCHECKPOINT_PAGES = 10_000
# About twice SQLite's default auto-checkpoint cycle (1,000 pages of 4 KiB). After a
# complete checkpoint, with no reader still using the log, the next write that
# restarts the log truncates it back to this size. Set on engine connections only;
# raw sqlite3 connections (migrations, maintenance) leave it to the next app write.
WAL_SIZE_LIMIT_BYTES = 8 * 1024 * 1024
DEFAULT_SLOW_WRITE_MS = 500.0
SLOW_WRITE_ENVIRONMENT_VARIABLE = "PANDRATOR_SLOW_WRITE_MS"
# Statements that take SQLite's single write lock. A transaction that only
# reads opens no measurement and reports nothing.
_WRITE_STATEMENT_PREFIXES = ("INSERT", "UPDATE", "DELETE", "REPLACE", "BEGIN IMMEDIATE")


@dataclass(frozen=True)
class WriteTiming:
    """One finished write transaction, measured by the engine listeners."""

    scope: str
    waited_ms: float | None
    held_ms: float
    statements: int
    outcome: str  # "commit" or "rollback"


# The label of the write currently in progress, so that callers far from the
# engine can say what a slow transaction was doing.
current_write_scope: ContextVar[str | None] = ContextVar(
    "current_write_scope", default=None
)
# Every finished write transaction is passed to each observer. Observers are a
# debugging hook, never part of a transaction: one that raises is only logged.
write_observers: list[Callable[[WriteTiming], None]] = []


@contextmanager
def write_scope(label: str) -> Iterator[None]:
    """Label the write transactions that this block performs."""
    token = current_write_scope.set(label)
    try:
        yield
    finally:
        current_write_scope.reset(token)


def slow_write_threshold_ms() -> float:
    """Return the hold from which a write is logged as slow.

    Read on every write so that an operator can change it without a restart.
    Zero or less turns the warning off; anything that is not a finite number
    keeps the default.
    """
    raw = os.environ.get(SLOW_WRITE_ENVIRONMENT_VARIABLE)
    if raw is None:
        return DEFAULT_SLOW_WRITE_MS
    try:
        threshold = float(raw)
    except ValueError:
        return DEFAULT_SLOW_WRITE_MS
    return threshold if math.isfinite(threshold) else DEFAULT_SLOW_WRITE_MS


@dataclass
class _WriteMeasurement:
    """What one engine connection is timing for the transaction in progress."""

    hold_start: float
    waited_ms: float | None = None
    statements: int = 0
    # Set only while the BEGIN IMMEDIATE that took the lock is still running.
    immediate_started_at: float | None = None


def _statement_head(statement: str) -> str:
    return statement.lstrip()[:16].upper()


class _TimedConnection(sqlite3.Connection):
    """A driver connection that times its write transactions.

    The measurement ends after the driver's own commit or rollback returns,
    so the hold includes the disk work of the commit, which SQLAlchemy's
    commit event (fired before the driver call) would leave out. The pool
    rolls a connection back when it is returned, which also ends a
    measurement that nothing else closed.
    """

    write_measurement: _WriteMeasurement | None = None

    def commit(self) -> None:
        super().commit()
        _close_write_measurement(self, "commit")

    def rollback(self) -> None:
        try:
            super().rollback()
        finally:
            _close_write_measurement(self, "rollback")


def _log_slow_write(timing: WriteTiming) -> None:
    threshold = slow_write_threshold_ms()
    if threshold <= 0 or timing.held_ms < threshold:
        return
    logger.warning(
        "Slow database write: held %.0f ms, waited %s ms, %d statements, %s (%s)",
        timing.held_ms,
        "no" if timing.waited_ms is None else f"{timing.waited_ms:.0f}",
        timing.statements,
        timing.scope,
        timing.outcome,
    )


def _close_write_measurement(connection: _TimedConnection, outcome: str) -> None:
    """Report the transaction that this connection just finished, if any."""
    measurement = connection.write_measurement
    if measurement is None:
        return
    connection.write_measurement = None
    held_ms = (time.perf_counter() - measurement.hold_start) * 1000.0
    timing = WriteTiming(
        scope=current_write_scope.get() or "unlabelled",
        waited_ms=measurement.waited_ms,
        held_ms=held_ms,
        statements=measurement.statements,
        outcome=outcome,
    )
    _log_slow_write(timing)
    for observer in list(write_observers):
        try:
            observer(timing)
        except Exception:
            logger.debug("Write timing observer failed", exc_info=True)


def is_sqlite_busy(error: BaseException) -> bool:
    """Recognize SQLite writer contention without hiding other SQL errors."""
    original = getattr(error, "orig", error)
    code = getattr(original, "sqlite_errorcode", None)
    return (
        isinstance(original, sqlite3.Error)
        and isinstance(code, int)
        and (code & 0xFF) == sqlite3.SQLITE_BUSY
    )


@contextmanager
def _scoped_busy_timeout(connection: Connection, busy_timeout_ms: int | None) -> Iterator[None]:
    if busy_timeout_ms is None:
        yield
        return
    if busy_timeout_ms < 0:
        raise ValueError("busy_timeout_ms must be nonnegative")
    previous = int(connection.exec_driver_sql("PRAGMA busy_timeout").scalar_one())
    connection.exec_driver_sql(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
    try:
        yield
    finally:
        connection.exec_driver_sql(f"PRAGMA busy_timeout = {previous}")


def sqlite_url(path: Path) -> str:
    return f"sqlite:///{path.as_posix()}"


def create_database_engine(path: Path, *, autocheckpoint_pages: int | None = None) -> Engine:
    path.parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(
        sqlite_url(path),
        future=True,
        connect_args={
            "check_same_thread": False,
            "timeout": 30,
            "factory": _TimedConnection,
        },
        pool_pre_ping=True,
    )

    @event.listens_for(engine, "connect")
    def _configure_sqlite(dbapi_connection, _connection_record):
        try:
            cursor = dbapi_connection.cursor()
            try:
                cursor.execute("PRAGMA foreign_keys = ON")
                cursor.execute("PRAGMA journal_mode = WAL")
                cursor.execute(f"PRAGMA journal_size_limit = {int(WAL_SIZE_LIMIT_BYTES)}")
                cursor.execute("PRAGMA busy_timeout = 30000")
                if autocheckpoint_pages is not None:
                    cursor.execute(f"PRAGMA wal_autocheckpoint = {int(autocheckpoint_pages)}")
            finally:
                cursor.close()
        except BaseException:
            dbapi_connection.close()
            raise

    # Write timing: these two listeners see the statements, _TimedConnection
    # sees the end of the transaction.
    @event.listens_for(engine, "before_cursor_execute")
    def _open_write_measurement(conn, cursor, statement, parameters, context, executemany):
        connection = getattr(cursor, "connection", None)
        if not isinstance(connection, _TimedConnection):
            return
        measurement = connection.write_measurement
        if measurement is None:
            head = _statement_head(statement)
            if not head.startswith(_WRITE_STATEMENT_PREFIXES):
                return
            now = time.perf_counter()
            measurement = _WriteMeasurement(hold_start=now)
            if head.startswith("BEGIN IMMEDIATE"):
                # The hold starts once this statement returns, so its own
                # duration is the wait for the lock, not part of the hold.
                measurement.immediate_started_at = now
            connection.write_measurement = measurement
        measurement.statements += 1

    @event.listens_for(engine, "after_cursor_execute")
    def _measure_lock_wait(conn, cursor, statement, parameters, context, executemany):
        connection = getattr(cursor, "connection", None)
        if not isinstance(connection, _TimedConnection):
            return
        measurement = connection.write_measurement
        if measurement is None or measurement.immediate_started_at is None:
            return
        now = time.perf_counter()
        measurement.waited_ms = (now - measurement.immediate_started_at) * 1000.0
        measurement.hold_start = now
        measurement.immediate_started_at = None

    return engine


class Database:
    def __init__(self, path: Path, *, checkpoint_interval: float | None = None):
        """Open the database; optionally checkpoint the WAL on a background thread.

        By default SQLite checkpoints inside whichever commit takes the WAL past
        1000 pages. On a slow disk that commit takes seconds while the request
        that made it, and any request waiting on that write, stands still. With
        ``checkpoint_interval`` a background thread checkpoints at that interval
        instead, and commits only fall back to it if the WAL grows far larger.
        """
        self.path = path
        self.engine = create_database_engine(
            path,
            autocheckpoint_pages=(
                None if checkpoint_interval is None else BACKGROUND_AUTOCHECKPOINT_PAGES
            ),
        )
        self._factory = sessionmaker(bind=self.engine, expire_on_commit=False, future=True)
        self._checkpoint_stop = threading.Event()
        self._checkpointer: MaintenanceThread | None = None
        if checkpoint_interval is not None:
            self._checkpointer = MaintenanceThread(
                target=partial(self._checkpoint_wal, checkpoint_interval),
                name="pandrator-wal-checkpoint",
                daemon=True,
            )
            self._checkpointer.start()

    def _checkpoint_wal(self, interval: float) -> None:
        """Copy committed WAL pages into the database file away from requests.

        A passive checkpoint never waits for readers or writers, and costs almost
        nothing when the WAL has nothing new.
        """
        connection: sqlite3.Connection | None = None
        failing = False
        try:
            while not self._checkpoint_stop.wait(interval):
                if connection is None and not self.path.exists():
                    continue
                try:
                    if connection is None:
                        connection = sqlite3.connect(self.path, timeout=0, isolation_level=None)
                    connection.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
                except sqlite3.Error:
                    logger.log(
                        logging.DEBUG if failing else logging.WARNING,
                        "Background WAL checkpoint failed",
                        exc_info=True,
                    )
                    failing = True
                else:
                    failing = False
        finally:
            if connection is not None:
                connection.close()

    @contextmanager
    def session(self, *, busy_timeout_ms: int | None = None) -> Iterator[Session]:
        # Keep explicitly timed connections open through commit and timeout
        # restoration. A Session-owned connection closes at commit.
        connection = self.engine.connect() if busy_timeout_ms is not None else None
        session = (
            self._factory(bind=connection, join_transaction_mode="control_fully")
            if connection is not None else self._factory()
        )
        try:
            if connection is None:
                yield session
                session.commit()
            else:
                with _scoped_busy_timeout(connection, busy_timeout_ms):
                    yield session
                    session.flush()
                    session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()
            if connection is not None:
                connection.close()

    @contextmanager
    def snapshot_session(self) -> Iterator[Session]:
        """Read one SQLite snapshot; finish it before opening a queue writer.

        SQLite's legacy transaction mode does not issue BEGIN for SELECTs.
        Explicit BEGIN keeps all reads on the first observed database version,
        while WAL still lets concurrent writers commit. Never write here.
        """
        connection = self.engine.connect()
        session: Session | None = None
        try:
            connection.exec_driver_sql("BEGIN")
            session = Session(bind=connection, expire_on_commit=False, future=True)
            yield session
        finally:
            if session is not None:
                session.close()
            connection.rollback()
            connection.close()

    @contextmanager
    def immediate_session(self, *, busy_timeout_ms: int | None = None) -> Iterator[Session]:
        """Begin a short SQLite write transaction before reading mutable state."""
        connection = self.engine.connect()
        session: Session | None = None
        try:
            with _scoped_busy_timeout(connection, busy_timeout_ms):
                connection.exec_driver_sql("BEGIN IMMEDIATE")
                session = Session(bind=connection, expire_on_commit=False, future=True)
                yield session
                session.flush()
                connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            if session is not None:
                session.close()
            connection.close()

    def dispose(self) -> None:
        self._checkpoint_stop.set()
        if self._checkpointer is not None:
            # A checkpoint in progress is bounded by disk I/O; it never waits on locks.
            self._checkpointer.finish(timeout=None)
        self.engine.dispose()

    def run_immediate(
        self,
        operation: Callable[[Session], _WriteResult],
        *,
        timeout_seconds: float = 2.0,
        busy_timeout_ms: int = 100,
        max_attempts: int = 8,
    ) -> _WriteResult:
        """Retry an explicitly rollback-safe SQL unit in fresh transactions.

        The callback must contain only transactional database effects: never
        provider requests, file writes, publication, sleeps or caller responses.
        A BUSY_SNAPSHOT also needs a fresh snapshot; LOCKED is a connection or
        shared-cache conflict and must be diagnosed instead of blindly retried.
        Each failed attempt is fully rolled back before bounded jittered backoff.
        This deadline bounds contention waits, not arbitrary callback CPU time.
        """
        if timeout_seconds <= 0 or busy_timeout_ms < 0 or max_attempts < 1:
            raise ValueError("Invalid SQLite write retry budget.")
        deadline = time.monotonic() + timeout_seconds
        for attempt in range(max_attempts):
            remaining = max(0.0, deadline - time.monotonic())
            wait_ms = min(busy_timeout_ms, int(remaining * 1000))
            try:
                with self.immediate_session(busy_timeout_ms=wait_ms) as session:
                    result = operation(session)
                return result
            except Exception as error:
                remaining = deadline - time.monotonic()
                if (
                    not is_sqlite_busy(error)
                    or attempt + 1 >= max_attempts
                    or remaining <= 0
                ):
                    raise
                delay = random.uniform(0.0, min(0.025 * 2**attempt, 0.2, remaining))
                time.sleep(delay)
        raise AssertionError("SQLite retry loop exhausted without a result.")


def upgrade_database(path: Path) -> None:
    if path.is_file():
        try:
            with closing(sqlite3.connect(path)) as connection:
                row = connection.execute(
                    "SELECT version_num FROM alembic_version LIMIT 1"
                ).fetchone()
            if row and row[0] == SCHEMA_HEAD:
                return
        except sqlite3.DatabaseError:
            pass
    migrations = Path(__file__).with_name("migrations")
    config = Config()
    config.set_main_option("script_location", str(migrations).replace("%", "%%"))
    # Alembic uses ConfigParser interpolation, but database paths may contain %.
    config.set_main_option("sqlalchemy.url", sqlite_url(path).replace("%", "%%"))
    command.upgrade(config, "head")
