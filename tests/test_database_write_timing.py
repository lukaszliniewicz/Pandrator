"""How long a SQLite write transaction waits for the lock and holds it."""

from __future__ import annotations

import contextlib
import logging
import os
import sqlite3
import threading
import time

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from pandrator.web import database as database_module
from pandrator.web.api import create_app
from pandrator.web.auth import BootstrapTokenStore
from pandrator.web.database import Database, WriteTiming, write_scope


@pytest.fixture
def database(tmp_path):
    instance = Database(tmp_path / "timing.sqlite3")
    with instance.session() as session:
        session.execute(
            text("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT NOT NULL)")
        )
    try:
        yield instance
    finally:
        instance.dispose()


@pytest.fixture
def timings(monkeypatch):
    collected: list[WriteTiming] = []
    monkeypatch.setattr(database_module, "write_observers", [collected.append])
    return collected


def insert(session, body: str) -> None:
    session.execute(text("INSERT INTO notes (body) VALUES (:body)"), {"body": body})


def test_immediate_session_records_lock_wait_and_hold(database, timings):
    with database.immediate_session() as session:
        insert(session, "first")
        time.sleep(0.03)
    assert len(timings) == 1
    timing = timings[0]
    assert timing.outcome == "commit"
    assert timing.waited_ms is not None
    assert timing.held_ms >= 30
    assert timing.statements >= 2


def test_plain_session_hold_starts_at_the_first_write(database, timings):
    with database.session() as session:
        insert(session, "second")
        time.sleep(0.03)
    assert len(timings) == 1
    timing = timings[0]
    assert timing.outcome == "commit"
    assert timing.waited_ms is None
    assert timing.statements >= 1
    assert timing.held_ms >= 30


def test_a_read_only_session_records_nothing(database, timings):
    with database.session() as session:
        assert session.execute(text("SELECT count(*) FROM notes")).scalar_one() == 0
    assert timings == []


def test_a_rolled_back_write_is_reported_once(database, timings):
    with pytest.raises(RuntimeError):
        with database.session() as session:
            insert(session, "doomed")
            raise RuntimeError("abandon the write")
    assert [timing.outcome for timing in timings] == ["rollback"]

    with database.session() as session:
        assert session.execute(text("SELECT count(*) FROM notes")).scalar_one() == 0
    assert len(timings) == 1


def test_write_scope_labels_the_transaction(database, timings):
    with write_scope("tests:labelled"):
        with database.session() as session:
            insert(session, "labelled")
    with database.session() as session:
        insert(session, "unlabelled")
    assert [timing.scope for timing in timings] == ["tests:labelled", "unlabelled"]


def test_only_a_slow_hold_logs_a_warning(database, timings, monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger=database_module.__name__)

    monkeypatch.setenv("PANDRATOR_SLOW_WRITE_MS", "10")
    with write_scope("tests:slow"):
        with database.session() as session:
            insert(session, "slow")
            time.sleep(0.03)
    warnings = [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING
        and "Slow database write" in record.getMessage()
    ]
    assert len(warnings) == 1
    assert "tests:slow" in warnings[0].getMessage()

    caplog.clear()
    monkeypatch.setenv("PANDRATOR_SLOW_WRITE_MS", "100000")
    with write_scope("tests:fast"):
        with database.session() as session:
            insert(session, "fast")
            time.sleep(0.03)
    assert not [
        record
        for record in caplog.records
        if "Slow database write" in record.getMessage()
    ]


def test_a_raising_observer_does_not_stop_the_commit(database, monkeypatch):
    def explode(_timing: WriteTiming) -> None:
        raise RuntimeError("observer failed")

    monkeypatch.setattr(database_module, "write_observers", [explode])
    with database.session() as session:
        insert(session, "committed")
    with database.session() as session:
        assert session.execute(text("SELECT body FROM notes")).scalars().all() == [
            "committed"
        ]


def test_a_contending_writer_waits_for_the_lock(database, timings):
    # Two idle connections keep the second writer from having to open one while
    # the first holds the lock, which would inflate its measured wait.
    idle = [database.engine.connect() for _ in range(2)]
    for connection in idle:
        connection.close()

    holding = threading.Event()
    waiter_ready = threading.Event()
    failures: list[BaseException] = []

    def hold() -> None:
        try:
            with database.immediate_session() as session:
                insert(session, "holder")
                holding.set()
                waiter_ready.wait(10)
                time.sleep(0.03)
        except BaseException as error:  # noqa: BLE001 - re-raised by the assertions
            failures.append(error)

    def contend() -> None:
        try:
            holding.wait(10)
            waiter_ready.set()
            with database.immediate_session() as session:
                insert(session, "waiter")
        except BaseException as error:  # noqa: BLE001 - re-raised by the assertions
            failures.append(error)

    holder = threading.Thread(target=hold, name="write-timing-holder")
    waiter = threading.Thread(target=contend, name="write-timing-waiter")
    holder.start()
    waiter.start()
    holder.join(20)
    waiter.join(20)

    assert not failures
    waited = [timing.waited_ms for timing in timings if timing.waited_ms is not None]
    assert waited, timings
    assert max(waited) >= 20


def test_an_api_request_labels_its_writes(monkeypatch, tmp_path):
    collected: list[WriteTiming] = []
    monkeypatch.setattr(database_module, "write_observers", [collected.append])
    bootstrap = BootstrapTokenStore()
    token = bootstrap.issue()
    app = create_app(data_root=tmp_path, testing=True, bootstrap_tokens=bootstrap)
    try:
        client = app.test_client()
        csrf_token = client.post(
            "/api/v1/auth/bootstrap", json={"token": token}
        ).get_json()["csrf_token"]
        collected.clear()
        created = client.post(
            "/api/v1/sessions",
            json={"name": "Write timing", "workflow_kind": "audiobook"},
            headers={"X-CSRF-Token": csrf_token},
        )
        assert created.status_code == 201, created.get_json()
        assert any(timing.scope.startswith("POST ") for timing in collected), collected
    finally:
        app.extensions["pandrator"]["database"].dispose()


@pytest.fixture
def disk(database, monkeypatch):
    """The syncs the commits ask for; ``during`` runs while the disk is busy."""

    class Disk:
        syncs = 0
        during = staticmethod(lambda: None)

    real_sync = os.fsync

    def sync(descriptor):
        disk.syncs += 1
        disk.during()
        real_sync(descriptor)

    disk = Disk()
    monkeypatch.setattr(database_module.os, "fsync", sync)
    return disk


def log_sync(database):
    with database.engine.connect() as connection:
        return connection.connection.driver_connection.log_sync


def wait_for_commits(sync, count: int) -> bool:
    """Until this many commits have joined the queue for the disk."""
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if sync._committed >= count:
            return True
        time.sleep(0.01)
    return False


def rows(database) -> int:
    with contextlib.closing(sqlite3.connect(database.path)) as reader:
        return reader.execute("SELECT count(*) FROM notes").fetchone()[0]


def wait_for_rows(database, count: int) -> bool:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if rows(database) == count:
            return True
        time.sleep(0.01)
    return False


def test_another_writer_gets_the_lock_while_a_commit_waits_for_the_disk(database, disk):
    seen = []

    def write_beside_it():
        with database.immediate_session(busy_timeout_ms=0) as session:
            insert(session, "second")

    def busy_disk():
        disk.during = lambda: None
        # The first commit is visible and unlocked, and has not returned yet.
        assert rows(database) == 1
        other = threading.Thread(target=write_beside_it)
        other.start()
        seen.append((other, wait_for_rows(database, 2)))

    disk.during = busy_disk
    with database.immediate_session() as session:
        insert(session, "first")
    ((other, committed_beside_it),) = seen
    other.join(30)
    assert committed_beside_it and not other.is_alive()


def test_a_commit_returns_only_after_its_data_is_on_disk(database, disk):
    with database.immediate_session() as session:
        insert(session, "immediate")
    assert disk.syncs == 1
    with database.session() as session:
        insert(session, "plain")
    assert disk.syncs == 2
    database.run_immediate(lambda session: insert(session, "retried"))
    assert disk.syncs == 3


def test_a_linked_database_syncs_the_log_beside_its_target(tmp_path, monkeypatch):
    target = tmp_path / "elsewhere" / "real.sqlite3"
    target.parent.mkdir()
    link = tmp_path / "pandrator.sqlite3"
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("this account may not create links")
    synced = []
    monkeypatch.setattr(
        database_module.os, "fsync", lambda descriptor: synced.append(os.fstat(descriptor))
    )
    linked = Database(link)
    try:
        with linked.session() as session:
            session.execute(text("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT)"))
        with linked.immediate_session() as session:
            insert(session, "kept")
        log = max((link, target), key=lambda file: os.path.exists(f"{file}-wal"))
        assert synced and os.path.samestat(synced[-1], os.stat(f"{log}-wal"))
    finally:
        linked.dispose()


def broken_disk():
    raise OSError("the disk is gone")


def stored_rows(database) -> int:
    """What the database file holds on its own, without the log."""
    uri = f"{database.path.as_uri()}?immutable=1"
    with contextlib.closing(sqlite3.connect(uri, uri=True)) as reader:
        return reader.execute("SELECT count(*) FROM notes").fetchone()[0]


def test_a_failed_sync_stores_the_change_in_the_database(database, disk, caplog):
    disk.during = broken_disk
    with database.immediate_session() as session:
        insert(session, "committed")
    # Another sync could claim success for data that never arrived.
    assert disk.syncs == 1
    assert stored_rows(database) == 1
    assert "could not be stored on disk" not in caplog.text
    # The log is trusted again afterwards.
    disk.during = lambda: None
    with database.immediate_session() as session:
        insert(session, "next")
    assert (disk.syncs, rows(database)) == (2, 2)


def test_a_change_waits_for_a_reader_before_it_counts_as_not_stored(database, disk, caplog):
    reader = sqlite3.connect(database.path, isolation_level=None, check_same_thread=False)
    reader.execute("BEGIN")
    reader.execute("SELECT count(*) FROM notes").fetchone()
    done = threading.Timer(0.3, reader.rollback)

    def fail_beside_a_reader():
        done.start()
        broken_disk()

    disk.during = fail_beside_a_reader
    try:
        with database.immediate_session() as session:
            insert(session, "committed")
        assert stored_rows(database) == 1
        assert "could not be stored on disk" not in caplog.text
    finally:
        done.join(30)
        reader.close()


def test_only_the_commit_that_met_the_error_waits_for_a_reader(
    database, disk, monkeypatch, caplog
):
    monkeypatch.setattr(database_module, "STORE_WAIT_SECONDS", 1.0)
    reader = sqlite3.connect(database.path, isolation_level=None)
    reader.execute("BEGIN")
    reader.execute("SELECT count(*) FROM notes").fetchone()
    disk.during = broken_disk
    try:
        with database.immediate_session() as session:
            insert(session, "waited a second")
        assert "could not be stored on disk" in caplog.text
        started = time.monotonic()
        for body in ("refused", "refused as well"):
            with pytest.raises(OperationalError, match="not on disk yet"):
                with database.immediate_session() as session:
                    insert(session, body)
        # They hold the write lock while they try, so others would wait too.
        assert time.monotonic() - started < 0.8
    finally:
        reader.close()
    with database.immediate_session() as session:
        insert(session, "after the reader")
    assert rows(database) == 2


def test_a_change_does_not_wait_for_a_commit_that_waits_for_a_reader(
    database, disk, monkeypatch
):
    sync = log_sync(database)
    waiting, reader_is_gone = threading.Event(), threading.Event()

    def wait_for_the_reader(_wait):
        waiting.set()
        assert reader_is_gone.wait(20)

    def write(body):
        with database.immediate_session() as session:
            insert(session, body)

    disk.during = broken_disk
    monkeypatch.setattr(sync, "_store", wait_for_the_reader)
    first = threading.Thread(target=write, args=("first",))
    first.start()
    try:
        assert waiting.wait(10)
        # It has the write lock, so waiting here would hold up everyone.
        with pytest.raises(OperationalError, match="not on disk yet"):
            write("second")
    finally:
        reader_is_gone.set()
        first.join(20)
    assert not first.is_alive()
    write("third")
    assert rows(database) == 2


def test_a_failing_disk_refuses_the_next_change(database, disk, monkeypatch, caplog):
    def fail(_wait):
        raise sqlite3.OperationalError("disk I/O error")

    disk.during = broken_disk
    with monkeypatch.context() as failing:
        failing.setattr(log_sync(database), "_store", fail)
        # Already committed and visible: an error now would look like an undo.
        with database.immediate_session() as session:
            insert(session, "committed")
        assert "could not be stored on disk" in caplog.text
        for transaction in (database.immediate_session, database.session):
            with pytest.raises(OperationalError, match="disk I/O error"):
                with transaction() as session:
                    insert(session, "refused")
        assert rows(database) == 1
        # Reading still works.
        with database.session() as session:
            assert session.scalar(text("SELECT count(*) FROM notes")) == 1
    disk.during = lambda: None
    with database.immediate_session() as session:
        insert(session, "after the repair")
    assert rows(database) == 2


def test_a_commit_that_waited_behind_a_failed_sync_does_not_trust_its_own(
    database, disk, monkeypatch, caplog
):
    sync = log_sync(database)
    before = sync._committed

    def fail(_wait):
        raise sqlite3.OperationalError("disk I/O error")

    def write(body):
        with database.immediate_session() as session:
            insert(session, body)

    second = threading.Thread(target=write, args=("second",))

    def fail_once_both_wait():
        disk.during = lambda: None
        second.start()
        assert wait_for_commits(sync, before + 2)
        broken_disk()

    disk.during = fail_once_both_wait
    monkeypatch.setattr(sync, "_store", fail)
    write("first")
    second.join(20)
    assert not second.is_alive()
    assert disk.syncs == 1
    assert caplog.text.count("A commit could not be stored on disk") == 2


def test_only_a_durable_change_waits_for_the_disk(database, disk):
    with database.immediate_session():
        pass
    with database.session() as session:
        session.execute(text("SELECT count(*) FROM notes"))
    with pytest.raises(LookupError), database.immediate_session() as session:
        insert(session, "rolled back")
        raise LookupError
    with database.immediate_session(durable=False) as session:
        insert(session, "last seen")
    assert disk.syncs == 0
    # The same pooled connection is durable again for its next user.
    with database.immediate_session() as session:
        insert(session, "kept")
    assert disk.syncs == 1


def test_commits_that_wait_together_share_one_sync(database, disk):
    first_sync, disk_is_free = threading.Event(), threading.Event()
    sync = log_sync(database)
    before = sync._committed

    def busy_disk():
        first_sync.set()
        disk_is_free.wait(120)

    disk.during = busy_disk

    def write(index):
        with database.immediate_session() as session:
            insert(session, f"writer {index}")

    leader = threading.Thread(target=write, args=(-1,))
    leader.start()
    followers = [threading.Thread(target=write, args=(index,)) for index in range(6)]
    try:
        assert first_sync.wait(30)
        for thread in followers:
            thread.start()
        # All six wait for the disk while it still works on the first.
        assert wait_for_commits(sync, before + 7)
    finally:
        disk_is_free.set()
    for thread in (leader, *followers):
        thread.join(30)
        assert not thread.is_alive()
    assert disk.syncs == 2


def test_a_slow_disk_is_logged_apart_from_the_lock(database, disk, monkeypatch, caplog):
    monkeypatch.setenv(database_module.SLOW_WRITE_ENVIRONMENT_VARIABLE, "20")
    disk.during = lambda: time.sleep(0.05)
    with caplog.at_level(logging.WARNING, logger=database_module.logger.name):
        with write_scope("job export.variant"), database.immediate_session() as session:
            insert(session, "slow")
    assert [record.getMessage().split(":")[0] for record in caplog.records] == ["Slow disk"]
    assert "job export.variant" in caplog.text


def test_a_database_can_wait_longer_for_the_lock(tmp_path):
    patient = Database(tmp_path / "patient.sqlite3", write_wait_ms=120_000)
    try:
        with patient.session() as session:
            assert session.scalar(text("PRAGMA busy_timeout")) == 120_000
            # NORMAL: the commit itself does not wait for the disk.
            assert session.scalar(text("PRAGMA synchronous")) == 1
    finally:
        patient.dispose()
