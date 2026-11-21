"""How long a SQLite write transaction waits for the lock and holds it."""

from __future__ import annotations

import logging
import threading
import time

import pytest
from sqlalchemy import text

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
