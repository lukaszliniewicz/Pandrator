"""Database errors say what happened without showing a book's text."""

from __future__ import annotations

import errno
import logging
import sqlite3

from sqlalchemy import event, text
from sqlalchemy.exc import OperationalError

from pandrator.web.api import create_app
from pandrator.web.auth import BootstrapTokenStore
from pandrator.web.database import (
    DATABASE_DISK_FULL_CODE,
    DATABASE_DISK_FULL_MESSAGE,
    DATABASE_ERROR_CODE,
    Database,
    database_problem,
)
from pandrator.web.jobs import JobQueue, Worker
from tests.web_test_support import prepare_web_test_data_root

PRIVATE = "Chapter one. My private diary entry. " * 200
BIG_TEXT = "Chapter one. My private diary entry. " * 4000


def test_a_full_disk_in_a_job_says_so_and_hides_the_books_text(tmp_path, caplog):
    paths = prepare_web_test_data_root(tmp_path)
    database = Database(paths.database)
    queue = JobQueue(database)
    try:
        def handler(_payload, _progress, _cancel):
            with database.immediate_session() as session:
                pages = session.execute(text("PRAGMA page_count")).scalar()
                session.execute(text(f"PRAGMA max_page_count = {pages + 2}"))
                session.execute(text("CREATE TABLE IF NOT EXISTS t (x TEXT)"))
                session.execute(text("INSERT INTO t (x) VALUES (:x)"), {"x": BIG_TEXT})
            return {}

        job = queue.enqueue("demo", {})
        with caplog.at_level(logging.DEBUG):
            Worker(queue, "full-disk-worker", {"demo": handler}).run_once()
        stored = queue.get(job.id)
        assert stored.status == "failed"
        assert stored.error_code == DATABASE_DISK_FULL_CODE
        assert stored.error_message == DATABASE_DISK_FULL_MESSAGE
        assert "Chapter one." not in stored.error_message
        assert "Chapter one." not in "\n".join(
            record.getMessage() for record in caplog.records
        )
        logged = [
            str(event.payload_json)
            for event in queue.events_for(job.id)
            if event.event_type == "job.log"
        ]
        assert not any("Chapter one." in item for item in logged)
    finally:
        database.dispose()


def test_a_full_disk_is_named_when_the_failure_itself_could_not_be_kept(tmp_path, monkeypatch):
    database = Database(prepare_web_test_data_root(tmp_path).database)
    queue = JobQueue(database)
    full = OperationalError(
        "INSERT INTO job_events", {}, sqlite3.OperationalError("database or disk is full")
    )
    try:
        def handler(_payload, _progress, _cancel):
            raise RuntimeError("The service stopped.")

        def cannot_be_kept(*_args, **_kwargs):
            raise full

        monkeypatch.setattr(Worker, "_record_failure", cannot_be_kept)
        job = queue.enqueue("demo", {})
        Worker(queue, "full-disk-worker", {"demo": handler}).run_once()
        stored = queue.get(job.id)
        assert (stored.status, stored.error_code) == ("failed", DATABASE_DISK_FULL_CODE)
        assert stored.error_message == DATABASE_DISK_FULL_MESSAGE
    finally:
        database.dispose()


def test_a_full_disk_in_a_request_returns_507_and_hides_the_books_text(
    tmp_path, caplog
):
    prepare_web_test_data_root(tmp_path)
    bootstrap = BootstrapTokenStore()
    token = bootstrap.issue()
    app = create_app(data_root=tmp_path, testing=True, bootstrap_tokens=bootstrap)
    client = app.test_client()
    csrf = client.post("/api/v1/auth/bootstrap", json={"token": token}).get_json()[
        "csrf_token"
    ]
    headers = {"X-CSRF-Token": csrf}
    created = client.post(
        "/api/v1/sessions",
        json={"name": "Full disk", "workflow_kind": "audiobook"},
        headers=headers,
    )
    assert created.status_code == 201, created.get_json()
    session_id = created.get_json()["id"]
    services = app.extensions["pandrator"]
    database = services["database"]
    settings = client.get(
        f"/api/v1/sessions/{session_id}/settings/output", headers=headers
    ).get_json()
    with database.session() as session:
        pages = session.execute(text("PRAGMA page_count")).scalar()
    database.engine.dispose()

    @event.listens_for(database.engine, "connect")
    def _limit_pages(dbapi_connection, _connection_record):
        dbapi_connection.execute(f"PRAGMA max_page_count = {pages}")

    try:
        with caplog.at_level(logging.DEBUG):
            response = client.put(
                f"/api/v1/sessions/{session_id}/settings/output",
                json={"value": {"title": PRIVATE * 50}},
                headers={
                    **headers,
                    "If-Match": f'"{settings["revision"]}"',
                    "Idempotency-Key": "full-disk-1",
                },
            )
        assert response.status_code == 507, response.get_json()
        error = response.get_json()["error"]
        assert error["code"] == DATABASE_DISK_FULL_CODE
        assert error["message"] == DATABASE_DISK_FULL_MESSAGE
        body = str(response.get_json())
        assert "Chapter one." not in body
        assert "Chapter one." not in "\n".join(
            record.getMessage() for record in caplog.records
        )
    finally:
        database.engine.dispose()
        database.dispose()


def test_a_missing_file_is_not_called_a_database_error():
    try:
        try:
            raise sqlite3.OperationalError("database is locked")
        except sqlite3.OperationalError:
            raise FileNotFoundError("chapter.wav") from None
    except FileNotFoundError as error:
        assert database_problem(error) is None
    other = OperationalError("SELECT 1", {}, sqlite3.OperationalError("no such table: x"))
    problem = database_problem(other)
    assert problem is not None
    assert (problem.code, problem.status) == (DATABASE_ERROR_CODE, 500)


def test_a_missing_file_after_a_full_disk_is_a_missing_file():
    try:
        try:
            raise OSError(errno.ENOSPC, "No space left on device")
        except OSError:
            raise FileNotFoundError(errno.ENOENT, "No such file")  # noqa: B904
    except OSError as error:
        assert isinstance(error.__context__, OSError)
        assert database_problem(error) is None
