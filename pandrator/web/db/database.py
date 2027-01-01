"""Database engine, sessions, and Alembic bootstrap helpers."""

from __future__ import annotations

import errno
import logging
import math
import os
import random
import sqlite3
import sys
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import TypeVar

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from alembic.util.exc import CommandError
from sqlalchemy import Engine, create_engine, event
from sqlalchemy.engine import Connection
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from pandrator.runtime import startup_status

from .maintenance_threads import MaintenanceThread
from .model_base import new_ordered_id
from .text_search import casefold_text

logger = logging.getLogger(__name__)

SCHEMA_HEAD = "0105_review_link_material"
MIGRATIONS = Path(__file__).parents[1] / "migrations"
_WriteResult = TypeVar("_WriteResult")
# How long a connection waits for SQLite's single write lock before the write fails.
WRITE_WAIT_MS = 30_000
# After a complete checkpoint the next commit restarts the log and syncs its header
# while it holds the write lock, so checkpointing more often than this costs writers.
BACKGROUND_CHECKPOINT_SECONDS = 5.0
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
# Each waiting thread keeps its connection, so a long lock must not use the pool up
# and fail threads that only want to read. Connections beyond SQLAlchemy's five are
# opened when needed and closed when returned.
POOL_OVERFLOW = 40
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
current_write_scope: ContextVar[str | None] = ContextVar("current_write_scope", default=None)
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


# After a failed sync, how long a commit waits for readers that keep its changes
# from being stored in the database file.
STORE_WAIT_SECONDS = 5.0
NOT_ON_DISK_YET = "disk I/O error: earlier changes are not on disk yet"


class _LogSync:
    """Put committed transactions on disk after the write lock is free.

    With ``synchronous=FULL`` SQLite syncs the log inside the commit and keeps
    the write lock until the disk answers: on a busy disk one small commit stopped
    every other writer for up to a minute and a half. The engine's connections
    commit in ``NORMAL`` mode, which releases the lock first, and the committing
    thread syncs the log here before ``commit()`` returns. A returned commit
    therefore still survives a power cut, and only its own caller waits for that.

    A sync covers every commit made before it began, so threads that wait for
    the same disk share one. Checkpoints keep their own order: SQLite syncs the
    log before it copies pages out of it, and the database before it reuses it.

    A sync that fails is not repeated: Linux may report the next one as done
    although the data never arrived. The changes are written afresh instead,
    into the database (``_store``). If that fails as well, further changes are
    refused until it works (``require_working_disk``).
    """

    def __init__(self) -> None:
        # The file as SQLite names it: a linked database has its log beside the
        # target. Set by the connection that opens it.
        self.database = ""
        self._count_lock = threading.Lock()
        self._sync_lock = threading.Lock()
        self._committed = 0
        self._synced = 0
        self._failed = False

    def require_working_disk(self) -> None:
        """Refuse a change that is not committed yet while an earlier one is not stored.

        The caller holds the write lock, so this never waits: not for readers,
        and not for a commit that does.
        """
        if not self._failed:
            return
        if not self._sync_lock.acquire(blocking=False):
            raise sqlite3.OperationalError(NOT_ON_DISK_YET)
        try:
            if self._failed:
                self._put_on_disk()
        finally:
            self._sync_lock.release()

    def __call__(self) -> None:
        with self._count_lock:
            self._committed += 1
            own_commit = self._committed
        with self._sync_lock:
            if self._synced >= own_commit:
                return
            with self._count_lock:
                covered = self._committed
            try:
                self._put_on_disk()
            except sqlite3.Error:
                # The transaction is committed and others can see it, so an error
                # here would have callers undo files that belong to it. The next
                # change gets the error, before it is committed.
                logger.exception("A commit could not be stored on disk")
            else:
                self._synced = covered

    def _put_on_disk(self) -> None:
        # Only the commit that met the error waits for readers. Those behind it,
        # and a change that still holds the write lock, try once.
        wait = 0.0
        if not self._failed:
            try:
                self._sync()
                return
            except OSError:
                self._failed = True
                wait = STORE_WAIT_SECONDS
                logger.warning(
                    "The database log could not be synced; storing the changes in the database",
                    exc_info=True,
                )
        self._store(wait)
        self._failed = False

    def _store(self, wait: float) -> None:
        """Copy every committed change into the database file and sync that."""
        deadline = time.monotonic() + wait
        with closing(sqlite3.connect(self.database, timeout=0, isolation_level=None)) as connection:
            while True:
                busy, in_log, copied = connection.execute(
                    "PRAGMA wal_checkpoint(PASSIVE)"
                ).fetchone()
                if not busy and copied == in_log:
                    return
                # A longer read or another checkpoint is in the way.
                if time.monotonic() >= deadline:
                    raise sqlite3.OperationalError(NOT_ON_DISK_YET)
                time.sleep(0.05)

    def _sync(self) -> None:
        try:
            descriptor = os.open(f"{self.database}-wal", os.O_RDWR | getattr(os, "O_BINARY", 0))
        except FileNotFoundError:
            # The last connection to close moved the log into the database.
            return
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


class _TimedConnection(sqlite3.Connection):
    """A driver connection that times its write transactions.

    The measurement ends after the driver's own commit or rollback returns,
    so the hold includes the work of the commit, which SQLAlchemy's commit
    event (fired before the driver call) would leave out. The pool rolls a
    connection back when it is returned, which also ends a measurement that
    nothing else closed. The commit then waits for the disk (``_LogSync``).
    """

    write_measurement: _WriteMeasurement | None = None
    log_sync: _LogSync | None = None
    # Off for a transaction whose loss in a power cut would mean nothing.
    durable: bool = True
    _synced_changes: int = 0

    def commit(self) -> None:
        changes = self.total_changes
        log_sync = self.log_sync if self.durable and changes != self._synced_changes else None
        if log_sync is not None:
            log_sync.require_working_disk()
        super().commit()
        _close_write_measurement(self, "commit")
        self._synced_changes = changes
        if log_sync is not None:
            started = time.perf_counter()
            log_sync()
            _log_slow_disk((time.perf_counter() - started) * 1000.0)

    def rollback(self) -> None:
        try:
            super().rollback()
            # The counter keeps undone changes, and there is nothing to store.
            self._synced_changes = self.total_changes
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


def _log_slow_disk(waited_ms: float) -> None:
    threshold = slow_write_threshold_ms()
    if threshold <= 0 or waited_ms < threshold:
        return
    logger.warning(
        "Slow disk: a commit waited %.0f ms to be stored, without the write lock, %s",
        waited_ms,
        current_write_scope.get() or "unlabelled",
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


@dataclass(frozen=True, slots=True)
class DatabaseProblem:
    """One database failure as a person should read it."""

    code: str
    message: str
    status: int


DATABASE_ERROR_CODE = "database_error"
DATABASE_ERROR_MESSAGE = (
    "Pandrator could not complete the database operation. Your work so far is kept. "
    "Try again; if it still fails, check the logs."
)
DATABASE_DISK_FULL_CODE = "database_disk_full"
DATABASE_DISK_FULL_MESSAGE = (
    "The disk with your Pandrator data is full. Free some space and run it again; "
    "what was saved is kept."
)
DATABASE_READ_ONLY_CODE = "database_read_only"
DATABASE_READ_ONLY_MESSAGE = (
    "The Pandrator database is read-only. Check that its folder is writable and "
    "run it again; what was saved is kept."
)
DATABASE_DAMAGED_CODE = "database_damaged"
DATABASE_DAMAGED_MESSAGE = (
    "The Pandrator database is damaged. Restore a backup of your data folder before "
    "trying again; what was saved is kept."
)
_DATABASE_ERROR = DatabaseProblem(DATABASE_ERROR_CODE, DATABASE_ERROR_MESSAGE, 500)
_DATABASE_DISK_FULL = DatabaseProblem(DATABASE_DISK_FULL_CODE, DATABASE_DISK_FULL_MESSAGE, 507)
_DATABASE_READ_ONLY = DatabaseProblem(DATABASE_READ_ONLY_CODE, DATABASE_READ_ONLY_MESSAGE, 503)
_DATABASE_DAMAGED = DatabaseProblem(DATABASE_DAMAGED_CODE, DATABASE_DAMAGED_MESSAGE, 503)

_SQLITE_FULL = getattr(sqlite3, "SQLITE_FULL", 13)
_SQLITE_READONLY = getattr(sqlite3, "SQLITE_READONLY", 8)
_SQLITE_CORRUPT = getattr(sqlite3, "SQLITE_CORRUPT", 11)
_SQLITE_NOTADB = getattr(sqlite3, "SQLITE_NOTADB", 26)


def _error_chain(error: BaseException) -> list[BaseException]:
    seen: set[int] = set()
    pending = [error]
    chain: list[BaseException] = []
    while pending:
        candidate = pending.pop()
        if id(candidate) in seen:
            continue
        seen.add(id(candidate))
        chain.append(candidate)
        for attribute in ("orig", "__cause__", "__context__"):
            nested = getattr(candidate, attribute, None)
            if isinstance(nested, BaseException) and id(nested) not in seen:
                pending.append(nested)
    return chain


def database_problem(error: BaseException) -> DatabaseProblem | None:
    """Map a database error to our own code and plain words, without its SQL."""
    if not isinstance(error, (SQLAlchemyError, OSError)):
        return None
    # A plain file error speaks for itself, whatever was handled before it.
    chain = _error_chain(error) if isinstance(error, SQLAlchemyError) else [error]
    if any(isinstance(item, OSError) and item.errno == errno.ENOSPC for item in chain):
        return _DATABASE_DISK_FULL
    if not isinstance(error, SQLAlchemyError):
        return None
    sqlite_error = next((item for item in chain if isinstance(item, sqlite3.Error)), None)
    if sqlite_error is not None:
        code = getattr(sqlite_error, "sqlite_errorcode", None)
        base = code & 0xFF if isinstance(code, int) else None
        message = str(sqlite_error).lower()
        if (
            base == _SQLITE_FULL
            or "database or disk is full" in message
            or "disk is full" in message
        ):
            return _DATABASE_DISK_FULL
        if base == _SQLITE_READONLY or "readonly" in message or "read-only" in message:
            return _DATABASE_READ_ONLY
        if (
            base in {_SQLITE_CORRUPT, _SQLITE_NOTADB}
            or "database disk image is malformed" in message
            or "file is not a database" in message
        ):
            return _DATABASE_DAMAGED
    return _DATABASE_ERROR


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


def create_database_engine(
    path: Path,
    *,
    autocheckpoint_pages: int | None = None,
    write_wait_ms: int = WRITE_WAIT_MS,
) -> Engine:
    path.parent.mkdir(parents=True, exist_ok=True)
    log_sync = _LogSync()
    engine = create_engine(
        sqlite_url(path),
        future=True,
        hide_parameters=True,
        connect_args={
            "check_same_thread": False,
            "timeout": write_wait_ms / 1000,
            "factory": _TimedConnection,
        },
        pool_pre_ping=True,
        max_overflow=POOL_OVERFLOW,
    )

    @event.listens_for(engine, "connect")
    def _configure_sqlite(dbapi_connection, _connection_record):
        try:
            cursor = dbapi_connection.cursor()
            try:
                # For rows copied inside the database (INSERT ... SELECT).
                dbapi_connection.create_function("new_ordered_id", 0, new_ordered_id)
                # Name searches compare the folded text of both sides (text_search.py).
                dbapi_connection.create_function(
                    "casefold_text", 1, casefold_text, deterministic=True
                )
                cursor.execute("PRAGMA foreign_keys = ON")
                journal_mode = cursor.execute("PRAGMA journal_mode = WAL").fetchone()[0]
                if str(journal_mode).lower() == "wal":
                    # Only with a log: a rollback journal needs the default, FULL.
                    cursor.execute("PRAGMA synchronous = NORMAL")
                    log_sync.database = cursor.execute("PRAGMA database_list").fetchone()[2]
                    dbapi_connection.log_sync = log_sync
                cursor.execute(f"PRAGMA journal_size_limit = {int(WAL_SIZE_LIMIT_BYTES)}")
                cursor.execute(f"PRAGMA busy_timeout = {int(write_wait_ms)}")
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
    def _open_write_measurement(_conn, cursor, statement, parameters, context, executemany):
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
    def _measure_lock_wait(_conn, cursor, statement, parameters, context, executemany):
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
    def __init__(
        self,
        path: Path,
        *,
        checkpoint_interval: float | None = None,
        write_wait_ms: int = WRITE_WAIT_MS,
    ):
        """Open the database; optionally checkpoint the WAL on a background thread.

        By default SQLite checkpoints inside whichever commit takes the WAL past
        1000 pages. On a slow disk that commit takes seconds while the request
        that made it, and any request waiting on that write, stands still. With
        ``checkpoint_interval`` a background thread checkpoints at that interval
        instead, and commits only fall back to it if the WAL grows far larger.

        ``write_wait_ms`` is how long a write waits for the lock when its caller
        sets no limit of its own.
        """
        self.path = path
        self.write_wait_ms = write_wait_ms
        self.engine = create_database_engine(
            path,
            autocheckpoint_pages=(
                None if checkpoint_interval is None else BACKGROUND_AUTOCHECKPOINT_PAGES
            ),
            write_wait_ms=write_wait_ms,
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
            if connection is not None
            else self._factory()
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
    def immediate_session(
        self, *, busy_timeout_ms: int | None = None, durable: bool = True
    ) -> Iterator[Session]:
        """Begin a short SQLite write transaction before reading mutable state.

        ``durable=False`` does not wait until the commit is on disk. It is for
        bookkeeping that means nothing after a power cut: "last seen" times,
        lease renewals, progress.
        """
        connection = self.engine.connect()
        driver_connection = connection.connection.driver_connection
        session: Session | None = None
        try:
            if isinstance(driver_connection, _TimedConnection):
                driver_connection.durable = durable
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
            if isinstance(driver_connection, _TimedConnection):
                driver_connection.durable = True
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
                if not is_sqlite_busy(error) or attempt + 1 >= max_attempts or remaining <= 0:
                    raise
                delay = random.uniform(0.0, min(0.025 * 2**attempt, 0.2, remaining))
                time.sleep(delay)
        raise AssertionError("SQLite retry loop exhausted without a result.")


def revision_known(revision: str) -> bool:
    """Whether this release's migration tree knows a stored revision."""

    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS).replace("%", "%%"))
    try:
        found = ScriptDirectory.from_config(config).get_revisions(revision)
    except CommandError:
        return False
    return any(item.revision == revision for item in found)


def upgrade_database(path: Path) -> None:
    current: str | None = None
    if path.is_file():
        try:
            with closing(sqlite3.connect(path)) as connection:
                row = connection.execute(
                    "SELECT version_num FROM alembic_version LIMIT 1"
                ).fetchone()
            if row and row[0] == SCHEMA_HEAD:
                return
            current = str(row[0]) if row else None
        except sqlite3.DatabaseError:
            pass
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS).replace("%", "%%"))
    # Alembic uses ConfigParser interpolation, but database paths may contain %.
    config.set_main_option("sqlalchemy.url", sqlite_url(path).replace("%", "%%"))
    steps = _pending_upgrade_steps(config, current)
    if steps:
        startup_status.report(startup_status.MIGRATING, step_count=len(steps))
    else:
        startup_status.report(startup_status.MIGRATING)
    bridge = _UpgradeLogBridge(steps)
    try:
        bridge.install()
        command.upgrade(config, "head")
    finally:
        bridge.remove()


def _pending_upgrade_steps(config: Config, current: str | None) -> list[tuple[str, str]]:
    """The revisions the upgrade will apply, in order, with their loggers.

    What cannot be listed is not reported, but never stops the upgrade: a
    broken or unknown migration tree must still fail with its own error.
    """

    try:
        script = ScriptDirectory.from_config(config)
        head = script.get_current_head() or "head"
        walk = script.iterate_revisions(head, current or "base")
        return [
            (str(revision.revision), str(revision.module.__name__))
            for revision in reversed(list(walk))
        ]
    except Exception as error:
        logger.debug("Could not list the migrations to apply: %s", error)
        return []


def _upgrade_step(message: str, steps: Sequence[str]) -> str | None:
    """The revision of an Alembic "Running upgrade A -> B, ..." line."""

    _prefix, arrow, rest = message.partition(" -> ")
    if not arrow:
        return None
    step = rest.split(",", 1)[0].strip()
    return step if step in steps else None


# The upgrade is the only logging before the server configures logging, so its
# bridge prints in the form the Manager's service log expects.
_UPGRADE_LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
_ALEMBIC_MIGRATION_LOGGER = "alembic.runtime.migration"
_MIGRATION_PACKAGE_LOGGER = "pandrator.web.migrations"


class _UpgradeLogBridge(logging.Handler):
    """Show the running upgrade in the service log and in the startup record.

    Installed only for the length of the upgrade, on the loggers the upgrade
    writes to, whose levels it raises to INFO and restores afterwards. The
    root logger and every other logger keep their configuration, and no
    record is stored anywhere but in the two places below.
    """

    def __init__(self, steps: Sequence[tuple[str, str]]) -> None:
        super().__init__(logging.INFO)
        self._step_ids = [step for step, _logger_name in steps]
        # Alembic loads a migration as a loose module named after its file, so
        # its own progress lines come from a logger outside the migrations
        # package; both are taken from the same walk the upgrade follows.
        self._logger_names = [_ALEMBIC_MIGRATION_LOGGER, _MIGRATION_PACKAGE_LOGGER]
        for _step, logger_name in steps:
            if logger_name not in self._logger_names:
                self._logger_names.append(logger_name)
        self._levels: list[tuple[logging.Logger, int]] = []

    def install(self) -> None:
        self.setFormatter(logging.Formatter(_UPGRADE_LOG_FORMAT))
        for name in self._logger_names:
            upgrade_logger = logging.getLogger(name)
            self._levels.append((upgrade_logger, upgrade_logger.level))
            upgrade_logger.setLevel(logging.INFO)
            upgrade_logger.addHandler(self)

    def remove(self) -> None:
        for upgrade_logger, level in self._levels:
            upgrade_logger.removeHandler(self)
            upgrade_logger.setLevel(level)
        self._levels.clear()

    def emit(self, record: logging.LogRecord) -> None:
        # A failure here must never fail the upgrade or lose the transaction.
        try:
            sys.stderr.write(self.format(record) + "\n")
            sys.stderr.flush()
            self._record_progress(record)
        except Exception:  # pragma: no cover - the log is not worth a failed start
            self.handleError(record)

    def _record_progress(self, record: logging.LogRecord) -> None:
        message = record.getMessage()
        if record.name == _ALEMBIC_MIGRATION_LOGGER:
            step = _upgrade_step(message, self._step_ids)
            if step is not None:
                startup_status.report(
                    startup_status.MIGRATING,
                    step=step,
                    step_index=self._step_ids.index(step) + 1,
                )
        else:
            # A migration's own progress line; the step it belongs to stands.
            startup_status.report(startup_status.MIGRATING, detail=message)
