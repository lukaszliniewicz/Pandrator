"""A database that stays locked delays work; it does not lose or misreport it."""

from __future__ import annotations

import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import timedelta
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import event, func, select, text, update

from pandrator.web import application_services, cli
from pandrator.web.accounts.auth import BootstrapTokenStore
from pandrator.web.accounts.auth_models import BrowserAuthSession
from pandrator.web.api import create_app
from pandrator.web.db import storage_admission
from pandrator.web.db.database import Database
from pandrator.web.db.job_execution import current_job_lease
from pandrator.web.db.model_base import as_utc
from pandrator.web.db.models import (
    AgentRun,
    GenerationPlan,
    GenerationPlanRevision,
    GenerationRun,
    Job,
    StorageReservation,
    utcnow,
)
from pandrator.web.generation.workflow_generation_finalization import finalize_generation_run
from pandrator.web.jobs import jobs
from pandrator.web.jobs.job_lease_fence import JobLeaseLost
from pandrator.web.jobs.jobs import JobQueue, Worker
from pandrator.web.jobs.output_storage import reserve_output_space
from pandrator.web.sessions.sessions import SessionService
from tests.web_test_support import prepare_web_test_data_root

# Longer than a test's lock is held, or shorter where the wait has to run out.
SHORT_WAIT_MS = 200


@contextmanager
def held_lock(path: Path) -> Iterator[sqlite3.Connection]:
    """Another connection's write transaction; what it writes is committed at the end."""
    blocker = sqlite3.connect(path, isolation_level=None, check_same_thread=False, timeout=5)
    blocker.execute("BEGIN IMMEDIATE")
    try:
        yield blocker
        if blocker.in_transaction:
            blocker.execute("COMMIT")
    finally:
        blocker.close()


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    paths = prepare_web_test_data_root(tmp_path)
    value = Database(paths.database, write_wait_ms=SHORT_WAIT_MS)
    try:
        yield value
    finally:
        value.dispose()


def run_job(
    database: Database, handler: jobs.JobHandler, *, kind: str = "busy.test"
) -> tuple[Worker, Job]:
    queue = JobQueue(database)
    session_id = SessionService(database).create("Busy database").id
    job = queue.enqueue(kind, session_id=session_id, max_attempts=1)
    worker = Worker(queue, handlers={kind: handler}, worker_id="owner")
    assert worker.run_once()
    return worker, stored_job(database, job.id)


def stored_job(database: Database, job_id: str) -> Job:
    with database.session() as session:
        return session.get_one(Job, job_id)


def lock_from_here(
    database: Database, seconds: float, meanwhile: Callable[[sqlite3.Connection], object]
) -> threading.Thread:
    """Hold the lock from now on, beside the caller, and change the job before letting go."""
    locked = threading.Event()

    def hold() -> None:
        with held_lock(database.path) as blocker:
            locked.set()
            time.sleep(seconds)
            meanwhile(blocker)

    thread = threading.Thread(target=hold)
    thread.start()
    assert locked.wait(30)
    return thread


EXPIRE = "UPDATE jobs SET lease_expires_at = '2020-01-01 00:00:00.000000'"


def test_a_finished_job_is_recorded_once_the_lock_is_free(database):
    holders = []

    def finish_into_a_lock(_payload, _progress, _cancel):
        # Held for several of the worker's waits, and past the end of its lease.
        holders.append(lock_from_here(database, 0.9, lambda blocker: blocker.execute(EXPIRE)))
        return {"artifact_id": "made"}

    _worker, job = run_job(database, finish_into_a_lock)
    holders[0].join(30)
    assert (job.status, job.error_code) == ("succeeded", None)
    assert job.result_json == {"artifact_id": "made"}


@pytest.mark.parametrize(
    ("change", "status"),
    [
        ("UPDATE jobs SET lease_owner = 'successor', lease_generation = 9", "running"),
        ("UPDATE jobs SET status = 'cancel_requested'", "canceled"),
        (
            "UPDATE jobs SET status = 'failed', lease_owner = NULL, lease_expires_at = NULL",
            "failed",
        ),
    ],
    ids=["taken over", "cancelled", "reaped"],
)
def test_a_job_that_changed_hands_during_the_wait_is_not_completed(database, change, status):
    holders = []

    def finish_into_a_lock(_payload, _progress, _cancel):
        holders.append(lock_from_here(database, 0.5, lambda blocker: blocker.execute(change)))
        return {"artifact_id": "made"}

    _worker, job = run_job(database, finish_into_a_lock)
    holders[0].join(30)
    assert job.status == status
    assert not job.result_json


def test_a_handler_stopped_by_a_lost_lease_is_not_a_finished_one(database):
    def stop_when_told(_payload, _progress, cancel):
        with database.immediate_session() as session:
            session.execute(update(Job).values(lease_expires_at=utcnow() - timedelta(seconds=1)))
        assert cancel.wait(10)
        return {}

    _worker, job = run_job(database, stop_when_told)
    assert job.status != "succeeded"


def test_a_job_that_failed_in_time_keeps_its_reason(database):
    holders = []

    def fail_into_a_lock(_payload, _progress, _cancel):
        holders.append(lock_from_here(database, 0.9, lambda blocker: blocker.execute(EXPIRE)))
        raise ValueError("The text has no words.")

    _worker, job = run_job(database, fail_into_a_lock)
    holders[0].join(30)
    assert (job.status, job.error_code) == ("failed", "ValueError")
    assert job.error_message == "The text has no words."


def test_a_failure_keeps_its_reason_while_its_reserved_space_is_released(database, disk):
    holders = []

    def fail_with_space_reserved(_payload, _progress, _cancel):
        reserve_output_space(database, database.path.parent, 1 << 20)
        holders.append(lock_from_here(database, 0.9, lambda blocker: blocker.execute(EXPIRE)))
        raise ValueError("The text has no words.")

    _worker, job = run_job(database, fail_with_space_reserved)
    holders[0].join(30)
    assert (job.status, job.error_code) == ("failed", "ValueError")


@pytest.mark.parametrize(
    ("before", "meanwhile"),
    [("", ""), ("", EXPIRE), (EXPIRE, "")],
    ids=["in time", "lease ends before it is recorded", "lease ends before it fails"],
)
def test_a_write_that_never_gets_the_lock_fails_the_job_in_plain_words(database, before, meanwhile):
    holders = []

    def write_into_a_lock(payload, _progress, _cancel):
        with database.immediate_session() as session:
            job = session.get_one(Job, payload["_job_id"])
            session.add(
                AgentRun(
                    kind="translation",
                    session_id=job.session_id,
                    job_id=job.id,
                    status="running",
                )
            )
        if before:
            with database.immediate_session() as session:
                session.execute(text(before))
        holders.append(lock_from_here(database, 1.0, lambda blocker: blocker.execute(meanwhile)))
        with database.immediate_session():
            pytest.fail("The lock is taken")

    _worker, job = run_job(database, write_into_a_lock)
    holders[0].join(30)
    assert (job.status, job.error_code) == ("failed", "database_busy")
    assert job.error_message == jobs.DATABASE_BUSY_MESSAGE
    with database.session() as session:
        assert session.query(AgentRun).one().status == "failed"


def test_a_worker_asked_to_stop_does_not_wait_for_the_lock(database):
    queue = JobQueue(database)
    worker = Worker(queue, handlers={}, worker_id="owner")
    worker.stop_event.set()
    attempts = []

    def record():
        attempts.append(1)
        with database.immediate_session():
            pytest.fail("The lock is taken")

    with held_lock(database.path), pytest.raises(Exception, match="database is locked"):
        worker._record_outcome(record)
    assert len(attempts) == 1


def test_the_worker_waits_longer_than_a_request(monkeypatch, tmp_path):
    opened = {}

    class Opened(Exception):
        pass

    def opening(_args, **options):
        opened.update(options)
        raise Opened

    monkeypatch.setattr(cli, "_database", opening)
    with pytest.raises(Opened):
        cli.main(["--data-dir", str(tmp_path), "worker", "--once"])
    assert opened["write_wait_ms"] == jobs.JOB_WRITE_WAIT_MS
    # A failed wait and the wait to record that failure have to fit into one lease.
    assert 2 * jobs.JOB_WRITE_WAIT_MS / 1000 < (
        jobs.WORKER_LEASE_SECONDS - jobs.WORKER_LEASE_SAFETY_SECONDS
    )


# --- Writes that arrive late ------------------------------------------------


def test_a_run_is_not_settled_by_a_worker_that_lost_it(database):
    session_id = SessionService(database).create("Late settlement").id
    job = JobQueue(database).enqueue("generation.run", session_id=session_id)
    with database.immediate_session() as session:
        plan = GenerationPlan(session_id=session_id)
        session.add(plan)
        session.flush()
        revision = GenerationPlanRevision(plan_id=plan.id, revision_number=1, content_hash="one")
        session.add(revision)
        session.flush()
        revision_id = revision.id
        run = GenerationRun(
            session_id=session_id,
            job_id=job.id,
            plan_revision_id=revision_id,
            status="running",
            operation="missing_only",
        )
        session.add(run)
        session.execute(
            update(Job).values(
                status="running",
                lease_owner="successor",
                lease_generation=2,
                lease_expires_at=utcnow() + timedelta(minutes=5),
            )
        )
        session.flush()
        run_id = run.id
    lease = current_job_lease.set({"job_id": job.id, "owner_id": "late", "lease_generation": 1})
    try:
        with pytest.raises(JobLeaseLost):
            finalize_generation_run(
                database,
                run_id=run_id,
                output_run_id=run_id,
                plan_revision_id=revision_id,
                operation="missing_only",
                repair_requested=True,
            )
    finally:
        current_job_lease.reset(lease)
    with database.session() as session:
        assert session.get_one(GenerationRun, run_id).status == "running"


# --- Space reservations -----------------------------------------------------


FULL_DISK = 1024


@pytest.fixture
def disk(monkeypatch):
    class Disk:
        free = 1 << 40
        full_after_the_next_look = False

        def __init__(self):
            self.found_full = threading.Event()

        def disk_usage(self, _path):
            found = SimpleNamespace(free=self.free)
            if found.free == FULL_DISK:
                self.found_full.set()
            elif self.full_after_the_next_look:
                self.free = FULL_DISK
            return found

    disk = Disk()
    monkeypatch.setattr(storage_admission, "shutil", disk)
    monkeypatch.setattr(storage_admission, "_LOCK_TRY_MS", 50)
    return disk


def reserving(
    database: Database, meanwhile: Callable[[sqlite3.Connection], object], holders: list
) -> jobs.JobHandler:
    def handler(_payload, _progress, _cancel):
        holders.append(lock_from_here(database, 0.4, meanwhile))
        reserve_output_space(database, database.path.parent, 1 << 20)
        with database.session() as session:
            return {"reserved": session.query(StorageReservation).count()}

    return handler


def test_a_reservation_waits_for_the_lock(database, disk):
    database.write_wait_ms = 10_000
    holders = []
    _worker, job = run_job(database, reserving(database, lambda _blocker: None, holders))
    holders[0].join(30)
    assert (job.status, job.error_code) == ("succeeded", None)
    assert job.result_json["reserved"] >= 1


def test_a_reservation_measures_the_disk_again_after_a_wait(database, disk):
    database.write_wait_ms = 10_000
    holders = []
    disk.full_after_the_next_look = True
    # The lock is held until the wait has looked at the disk a second time.
    _worker, job = run_job(
        database, reserving(database, lambda _blocker: disk.found_full.wait(8), holders)
    )
    holders[0].join(30)
    # Held until there is space, not started on the figure from before the wait.
    assert (job.status, job.error_code) == ("queued", "storage_pressure")


def test_a_reservation_measures_again_when_one_long_wait_gets_the_lock(database, disk, monkeypatch):
    monkeypatch.setattr(storage_admission, "_LOCK_TRY_MS", 10_000)
    monkeypatch.setattr(storage_admission, "_MEASUREMENT_MAX_AGE_SECONDS", 0.1)
    database.write_wait_ms = 10_000
    holders = []
    _worker, job = run_job(
        database,
        reserving(database, lambda _blocker: setattr(disk, "free", FULL_DISK), holders),
    )
    holders[0].join(30)
    assert (job.status, job.error_code) == ("queued", "storage_pressure")


def test_a_job_cancelled_while_it_waits_for_space_stops(database, disk):
    database.write_wait_ms = 10_000
    holders = []
    cancel = "UPDATE jobs SET status = 'cancel_requested'"
    _worker, job = run_job(
        database, reserving(database, lambda blocker: blocker.execute(cancel), holders)
    )
    holders[0].join(30)
    assert job.status == "canceled"


# --- Requests ---------------------------------------------------------------


@pytest.fixture
def browser(monkeypatch, tmp_path):
    monkeypatch.setattr(
        application_services, "Database", partial(Database, write_wait_ms=SHORT_WAIT_MS)
    )
    bootstrap = BootstrapTokenStore()
    token = bootstrap.issue()
    app = create_app(data_root=tmp_path / "root", testing=True, bootstrap_tokens=bootstrap)
    client = app.test_client()
    signed_in = client.post("/api/v1/auth/bootstrap", json={"token": token})
    client.environ_base["HTTP_X_CSRF_TOKEN"] = signed_in.get_json()["csrf_token"]
    return client


def test_opening_a_page_does_not_wait_for_the_lock(browser):
    database = browser.application.extensions["pandrator"]["database"]
    with database.immediate_session() as session:
        session.execute(
            update(BrowserAuthSession).values(last_seen_at=utcnow() - timedelta(minutes=5))
        )
    waits = []

    def wait_like_a_server(connection, *_):
        connection.execute("PRAGMA busy_timeout = 20000")

    event.listen(database.engine, "checkout", wait_like_a_server)
    try:
        with held_lock(database.path):
            for path in ("/api/v1/sessions", "/api/v1/jobs", "/api/v1/auth/status"):
                started = time.monotonic()
                response = browser.get(path)
                waits.append(time.monotonic() - started)
                assert response.status_code == 200, (path, response.get_json())
    finally:
        event.remove(database.engine, "checkout", wait_like_a_server)
    assert max(waits) < 5
    # Free again: the next page records the visit.
    assert browser.get("/api/v1/jobs").status_code == 200
    with database.session() as session:
        seen = session.scalar(select(func.max(BrowserAuthSession.last_seen_at)))
        assert as_utc(seen) > utcnow() - timedelta(minutes=1)


def test_reading_a_job_does_not_wait_for_the_lock(database):
    patient = Database(database.path, write_wait_ms=20_000)
    queue = JobQueue(patient)
    session_id = SessionService(database).create("Busy database").id
    job = queue.enqueue("busy.test", session_id=session_id, max_attempts=1)
    with database.immediate_session() as session:
        session.execute(
            update(Job).values(
                status="running",
                lease_owner="gone",
                lease_generation=1,
                attempts=1,
                lease_expires_at=utcnow() - timedelta(minutes=5),
            )
        )
    # Whoever reads an abandoned job ends it, but not at the price of waiting.
    with held_lock(database.path):
        started = time.monotonic()
        assert queue.get(job.id).status == "running"
        assert time.monotonic() - started < 5
    assert queue.get(job.id).status == "failed"
    patient.dispose()


def test_a_change_that_cannot_be_saved_says_that_the_database_is_busy(browser):
    database = browser.application.extensions["pandrator"]["database"]
    with held_lock(database.path):
        response = browser.post("/api/v1/sessions", json={"name": "Not now"})
    assert response.status_code == 503, response.get_json()
    assert response.get_json()["error"]["code"] == "database_busy"
    assert response.headers["Retry-After"]
    assert browser.post("/api/v1/sessions", json={"name": "Now"}).status_code in {200, 201}
