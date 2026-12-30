"""A current generation cannot revive a job after its durable lease expires."""

from __future__ import annotations

import hashlib
import json
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import psutil
import pytest
from sqlalchemy import delete, event, func, select

import pandrator.web.jobs.jobs as jobs
from pandrator.web.db.database import Database
from pandrator.web.db.model_base import as_utc
from pandrator.web.db.models import Job, JobEvent, ResourceClaim, utcnow
from pandrator.web.db.storage_admission import (
    StorageAdmission,
    StorageJobLease,
    StoragePressure,
    StorageRequirement,
)
from pandrator.web.jobs.jobs import (
    DEAD_WORKER_SECONDS,
    WORKER_LEASE_SECONDS,
    JobQueue,
    Worker,
)
from pandrator.web.jobs.process_guard import WorkerLiveness, worker_liveness_dir
from tests.web_test_support import prepare_web_test_data_root


def give_last_beat_ago(database: Database, job_id: str, owner: str, seconds_ago: float) -> None:
    """Set a running job's lease as a worker that last beat seconds ago left it."""
    with database.immediate_session() as session:
        job = session.get(Job, job_id)
        assert job is not None
        job.status = "running"
        job.lease_owner = owner
        job.lease_expires_at = utcnow() + timedelta(seconds=WORKER_LEASE_SECONDS - seconds_ago)


def write_liveness_record(database: Database, worker_id: str, **fields: Any) -> Path:
    directory = worker_liveness_dir(database.path)
    directory.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(worker_id.encode("utf-8")).hexdigest()[:32]
    payload = {
        "worker_id": worker_id,
        "host": socket.gethostname(),
        "pid": 1_000_000_000,
        **fields,
    }
    path = directory / f"{digest}-{payload['pid']}.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def job_state(database: Database, job_id: str) -> tuple[str, str | None, str | None]:
    with database.session() as session:
        job = session.get(Job, job_id)
        assert job is not None
        return job.status, job.error_code, job.lease_owner


def exercise_accessor(queue: JobQueue, accessor: str, job_id: str) -> None:
    if accessor == "reconcile":
        queue.reconcile()
    elif accessor == "list":
        assert [item.id for item in queue.list()] == [job_id]
    elif accessor == "get":
        queue.get(job_id)
    elif accessor == "claim":
        assert queue.claim("another-worker") is None
    else:  # pragma: no cover - the parameter list is exhaustive
        raise AssertionError(accessor)


def call_promptly(function: Callable[[], Any], timeout: float) -> tuple[bool, Any]:
    """Run one call in its own thread and report whether it finished in time."""
    done = threading.Event()
    outcome: dict[str, Any] = {}

    def run() -> None:
        try:
            outcome["value"] = function()
        except BaseException as error:  # pragma: no cover - re-raised below
            outcome["error"] = error
        finally:
            done.set()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    if not done.wait(timeout):
        return False, None
    if "error" in outcome:
        raise outcome["error"]
    return True, outcome["value"]


@pytest.mark.parametrize("expiry", ["revoked", "missing"])
def test_revoked_or_missing_lease_cannot_renew_job_progress_or_resource_claims(tmp_path, expiry):
    database = Database(prepare_web_test_data_root(tmp_path).database)
    try:
        queue = JobQueue(database)
        job = queue.enqueue("noop", resource_keys=["synthetic:lease-expiry"])
        claimed = queue.claim("expiry-worker")
        assert claimed and claimed.id == job.id
        generation = claimed.lease_generation
        assert queue.acquire_resources(
            job.id, "expiry-worker", ["synthetic:lease-expiry"], lease_generation=generation
        )
        with database.immediate_session() as session:
            stored = session.get(Job, job.id)
            assert stored is not None
            if expiry == "revoked":
                stored.lease_generation += 1
                stored.lease_owner = "successor"
            else:
                stored.lease_expires_at = None
        with database.snapshot_session() as session:
            stored = session.get(Job, job.id)
            claim = session.get(ResourceClaim, "synthetic:lease-expiry")
            assert stored and claim
            original = (
                stored.lease_expires_at,
                stored.progress,
                stored.progress_detail,
                claim.expires_at,
            )
            events_before = session.scalar(select(func.count()).select_from(JobEvent))
        assert (
            queue.heartbeat(
                job.id,
                "expiry-worker",
                lease_generation=generation,
                progress=0.9,
                detail="must not publish progress",
            )
            is False
        )
        assert (
            queue.heartbeat_resources(job.id, "expiry-worker", lease_generation=generation) is False
        )
        with database.snapshot_session() as session:
            stored = session.get(Job, job.id)
            claim = session.get(ResourceClaim, "synthetic:lease-expiry")
            assert stored and claim
            assert (
                stored.lease_expires_at,
                stored.progress,
                stored.progress_detail,
                claim.expires_at,
            ) == original
            assert session.scalar(select(func.count()).select_from(JobEvent)) == events_before
    finally:
        database.dispose()


def test_live_matching_lease_still_renews_without_an_additional_read(tmp_path):
    database = Database(prepare_web_test_data_root(tmp_path).database)
    try:
        queue = JobQueue(database)
        job = queue.enqueue("noop")
        claimed = queue.claim("live-worker")
        assert claimed and claimed.id == job.id
        reads = []

        def record_read(_connection, _cursor, statement, _parameters, _context, _many):
            if statement.lstrip().lower().startswith("select"):
                reads.append(statement)

        event.listen(database.engine, "before_cursor_execute", record_read)
        try:
            assert queue.heartbeat(
                job.id,
                "live-worker",
                lease_generation=claimed.lease_generation,
                progress=0.5,
                detail="Halfway",
            )
        finally:
            event.remove(database.engine, "before_cursor_execute", record_read)
        assert len(reads) == 1
        with database.snapshot_session() as session:
            stored = session.get(Job, job.id)
            assert stored and stored.progress == 0.5 and stored.progress_detail == "Halfway"
    finally:
        database.dispose()


@pytest.mark.parametrize("expiry", ["revoked", "missing"])
def test_revoked_owner_cannot_acquire_new_resource_claims(tmp_path, expiry):
    database = Database(prepare_web_test_data_root(tmp_path).database)
    try:
        queue = JobQueue(database)
        job = queue.enqueue("noop", resource_keys=["synthetic:acquire"])
        claimed = queue.claim("worker")
        assert claimed is not None
        with database.immediate_session() as unit:
            stored = unit.get(Job, job.id)
            assert stored is not None
            if expiry == "revoked":
                stored.lease_generation += 1
                stored.lease_owner = "successor"
            else:
                stored.lease_expires_at = None
        assert not queue.acquire_resources(
            job.id,
            "worker",
            ["synthetic:acquire"],
            lease_generation=claimed.lease_generation,
        )
        with database.snapshot_session() as unit:
            assert unit.scalar(select(func.count()).select_from(ResourceClaim)) == 0
    finally:
        database.dispose()


def test_resource_renewal_checks_all_keys_and_normalizes_legacy_aliases(tmp_path):
    database = Database(prepare_web_test_data_root(tmp_path).database)
    try:
        queue = JobQueue(database)
        required = ["gpu:0", "service:tts:xtts"]
        job = queue.enqueue("noop", resource_keys=required)
        claimed = queue.claim("worker")
        assert claimed is not None
        generation = claimed.lease_generation
        assert queue.acquire_resources(job.id, "worker", required, lease_generation=generation)
        with database.immediate_session() as unit:
            resource = unit.get(ResourceClaim, "service:tts:xtts")
            assert resource is not None
            resource.resource_key = "service:tts:XTTS"
        assert queue.heartbeat_resources(
            job.id,
            "worker",
            lease_generation=generation,
            expected_keys=required,
        )
        with database.immediate_session() as unit:
            unit.execute(delete(ResourceClaim).where(ResourceClaim.resource_key == "gpu:0"))
        assert not queue.heartbeat_resources(
            job.id,
            "worker",
            lease_generation=generation,
            expected_keys=required,
        )
    finally:
        database.dispose()


def test_worker_stops_after_resource_authority_is_lost(tmp_path):
    database = Database(prepare_web_test_data_root(tmp_path).database)
    try:
        queue = JobQueue(database)
        job = queue.enqueue("noop", resource_keys=["synthetic:required"])

        def handler(_payload, _progress, cancel_event):
            # Lease renewal belongs to the monitor, not to a progress report.
            worker.heartbeat.renew()
            assert cancel_event.is_set()
            return {"must_not_succeed": True}

        worker = Worker(queue, "worker", {"noop": handler})
        with (
            patch("pandrator.web.jobs.jobs.threading.Thread"),
            patch.object(
                queue,
                "heartbeat_resources",
                return_value=False,
            ),
        ):
            assert worker.run_once()
        stored = queue.get(job.id)
        assert (stored.status, stored.error_code) == ("failed", "worker_lease_lost")
        with database.snapshot_session() as unit:
            assert unit.scalar(select(func.count()).select_from(ResourceClaim)) == 0
    finally:
        database.dispose()


def test_revoked_resource_cannot_be_revived_by_a_live_job(tmp_path):
    database = Database(prepare_web_test_data_root(tmp_path).database)
    try:
        queue = JobQueue(database)
        key = "synthetic:revoked-resource"
        job = queue.enqueue("noop", resource_keys=[key])
        claimed = queue.claim("worker")
        assert claimed is not None
        assert queue.acquire_resources(
            job.id, "worker", [key], lease_generation=claimed.lease_generation
        )
        with database.immediate_session() as unit:
            claim = unit.get(ResourceClaim, key)
            assert claim is not None
            claim.lease_owner = "successor"
            claim.lease_generation = claimed.lease_generation + 1
            expired_at = claim.expires_at
        assert not queue.heartbeat_resources(
            job.id,
            "worker",
            lease_generation=claimed.lease_generation,
            expected_keys=[key],
        )
        with database.snapshot_session() as unit:
            claim = unit.get(ResourceClaim, key)
            assert claim is not None
            assert claim.expires_at.replace(tzinfo=None) == expired_at.replace(tzinfo=None)
    finally:
        database.dispose()


def test_a_passed_lease_and_claim_still_renew_for_their_owner(tmp_path):
    """Sleeping past the clock does not revoke a live owner's claim."""

    database = Database(prepare_web_test_data_root(tmp_path).database)
    try:
        queue = JobQueue(database)
        key = "synthetic:sleep-resource"
        job = queue.enqueue("noop", resource_keys=[key])
        claimed = queue.claim("worker")
        assert claimed is not None
        assert queue.acquire_resources(
            job.id, "worker", [key], lease_generation=claimed.lease_generation
        )
        with database.immediate_session() as unit:
            stored = unit.get(Job, job.id)
            assert stored is not None
            stored.lease_expires_at = utcnow() - timedelta(seconds=600)
            claim = unit.get(ResourceClaim, key)
            assert claim is not None
            claim.expires_at = utcnow() - timedelta(seconds=600)
        assert queue.heartbeat(
            job.id,
            "worker",
            lease_generation=claimed.lease_generation,
            progress=0.7,
            detail="after waking",
        )
        assert queue.heartbeat_resources(
            job.id,
            "worker",
            lease_generation=claimed.lease_generation,
            expected_keys=[key],
        )
        with database.snapshot_session() as unit:
            stored = unit.get(Job, job.id)
            claim = unit.get(ResourceClaim, key)
            assert stored is not None and claim is not None
            assert stored.progress == 0.7 and stored.progress_detail == "after waking"
            assert (
                stored.lease_expires_at is not None and as_utc(stored.lease_expires_at) > utcnow()
            )
            assert as_utc(claim.expires_at) > utcnow()
    finally:
        database.dispose()


@pytest.mark.parametrize("accessor", ["reconcile", "list", "get", "claim"])
def test_a_live_owner_keeps_its_quiet_job_running(tmp_path, accessor):
    """A worker that proves it runs is not judged by its last beat alone."""
    database = Database(prepare_web_test_data_root(tmp_path).database)
    try:
        queue = JobQueue(database)
        job = queue.enqueue("noop")
        assert queue.claim("live-worker") is not None
        with WorkerLiveness(worker_liveness_dir(database.path), "live-worker"):
            # Inside the dead-worker window, well before the lease passes.
            assert DEAD_WORKER_SECONDS < 40 < WORKER_LEASE_SECONDS
            give_last_beat_ago(database, job.id, "live-worker", 40)
            exercise_accessor(queue, accessor, job.id)
            assert job_state(database, job.id) == ("running", None, "live-worker")
    finally:
        database.dispose()


@pytest.mark.parametrize("owner_state", ["missing", "dead"])
@pytest.mark.parametrize("accessor", ["reconcile", "list", "get", "claim"])
def test_a_dead_owner_is_reaped_inside_the_long_lease(tmp_path, accessor, owner_state):
    """A missing or dead liveness record reaps as fast as the short lease did."""
    database = Database(prepare_web_test_data_root(tmp_path).database)
    try:
        queue = JobQueue(database)
        job = queue.enqueue("noop")
        assert queue.claim("gone-worker") is not None
        if owner_state == "dead":
            write_liveness_record(database, "gone-worker")
        give_last_beat_ago(database, job.id, "gone-worker", 40)
        exercise_accessor(queue, accessor, job.id)
        assert job_state(database, job.id) == (
            "failed",
            "worker_lease_expired",
            None,
        )
    finally:
        database.dispose()


def test_a_passed_lease_of_a_live_owner_gets_the_reaping_grace(tmp_path, monkeypatch):
    """A sleeping worker's passed lease survives until its grace ends, then is reaped."""

    monkeypatch.setattr(jobs, "PASSED_LEASE_GRACE_HEARTBEATS", 0)
    database = Database(prepare_web_test_data_root(tmp_path).database)
    try:
        queue = JobQueue(database)
        job = queue.enqueue("noop")
        claimed = queue.claim("live-worker")
        assert claimed is not None
        with WorkerLiveness(worker_liveness_dir(database.path), "live-worker"):
            with database.immediate_session() as session:
                stored = session.get(Job, job.id)
                assert stored is not None
                stored.lease_expires_at = utcnow() - timedelta(seconds=1)
            assert queue.get(job.id).status == "failed"
            assert job_state(database, job.id) == (
                "failed",
                "worker_lease_expired",
                None,
            )
    finally:
        database.dispose()


def test_a_beat_during_the_grace_renews_a_passed_lease(tmp_path):
    """The monitor and the reaper cannot both go on: a beat renews, and the reaper spares it."""

    database = Database(prepare_web_test_data_root(tmp_path).database)
    try:
        queue = JobQueue(database)
        job = queue.enqueue("noop", max_attempts=2)
        claimed = queue.claim("live-worker")
        assert claimed is not None
        with WorkerLiveness(worker_liveness_dir(database.path), "live-worker"):
            with database.immediate_session() as session:
                stored = session.get(Job, job.id)
                assert stored is not None
                stored.lease_expires_at = utcnow() - timedelta(seconds=1)
            # The reaper sees the passed lease first but spares it for the grace.
            assert queue.get(job.id).status == "running"
            assert queue.claim("other-worker") is None
            # The owner's beat then renews without looking at the clock.
            assert queue.heartbeat(
                job.id,
                "live-worker",
                lease_generation=claimed.lease_generation,
            )
            assert queue.get(job.id).status == "running"
            assert job_state(database, job.id)[:2] == ("running", None)
    finally:
        database.dispose()


def test_the_quick_check_never_waits_for_the_writer(tmp_path):
    """A quiet but live worker must not put every reader behind the writer."""
    database = Database(prepare_web_test_data_root(tmp_path).database)
    try:
        queue = JobQueue(database)
        job = queue.enqueue("noop")
        assert queue.claim("live-worker") is not None
        with WorkerLiveness(worker_liveness_dir(database.path), "live-worker"):
            give_last_beat_ago(database, job.id, "live-worker", 40)
            with closing(sqlite3.connect(database.path, timeout=5)) as writer:
                writer.execute("BEGIN IMMEDIATE")
                try:
                    finished, listed = call_promptly(queue.list, timeout=5.0)
                    assert finished, "list waited for the writer's lock"
                finally:
                    writer.rollback()
            assert [item.id for item in listed] == [job.id]
            assert listed[0].status == "running"
    finally:
        database.dispose()


def test_a_busy_writer_does_not_reap_a_live_worker(tmp_path, monkeypatch):
    """The flow from the incident: the writer is held while a worker runs."""
    monkeypatch.setattr(jobs, "WORKER_LEASE_SECONDS", 8)
    monkeypatch.setattr(jobs, "WORKER_LEASE_SAFETY_SECONDS", 2)
    monkeypatch.setattr(jobs, "DEAD_WORKER_SECONDS", 1)
    monkeypatch.setattr(jobs, "WORKER_HEARTBEAT_SECONDS", 0.2)
    database = Database(prepare_web_test_data_root(tmp_path).database)
    started = threading.Event()
    release_handler = threading.Event()

    def handler(_payload, progress, _cancel_event):
        progress(0.05, "Handler started")
        started.set()
        assert release_handler.wait(30)
        return {"waited": True}

    try:
        queue = JobQueue(database)
        job = queue.enqueue("noop")
        worker = Worker(queue, "live-under-load", {"noop": handler})
        runner = threading.Thread(target=worker.run_forever, args=(0.05,), daemon=True)
        runner.start()
        try:
            assert started.wait(20)
            observer = JobQueue(database)
            with closing(sqlite3.connect(database.path, timeout=5)) as writer:
                writer.execute("BEGIN IMMEDIATE")
                try:
                    # The last beat is now older than DEAD_WORKER_SECONDS.
                    time.sleep(2.0)
                    finished, listed = call_promptly(observer.list, timeout=5.0)
                    assert finished, "a live worker's job made the reader wait"
                finally:
                    writer.rollback()
            assert [item.id for item in listed] == [job.id]
            assert listed[0].status == "running"
            release_handler.set()
            deadline = time.monotonic() + 20
            while queue.get(job.id).status == "running" and time.monotonic() < deadline:
                time.sleep(0.05)
            stored = queue.get(job.id)
            assert (stored.status, stored.result_json) == (
                "succeeded",
                {"waited": True},
            )
        finally:
            release_handler.set()
            worker.stop()
            runner.join(timeout=20)
    finally:
        database.dispose()


def test_a_dead_owners_retryable_job_is_reclaimed_inside_the_long_lease(tmp_path):
    """Attempts left: a gone owner's job is retried at once, not after the lease."""
    database = Database(prepare_web_test_data_root(tmp_path).database)
    try:
        queue = JobQueue(database)
        job = queue.enqueue("noop", max_attempts=2)
        assert queue.claim("gone-worker") is not None
        give_last_beat_ago(database, job.id, "gone-worker", 40)

        reclaimed = queue.claim("next-worker")

        assert reclaimed is not None and reclaimed.id == job.id
        assert job_state(database, job.id) == ("running", None, "next-worker")
        with database.session() as session:
            types = list(
                session.scalars(select(JobEvent.event_type).where(JobEvent.job_id == job.id))
            )
        assert "job.reclaimed" in types
    finally:
        database.dispose()


def expire_lease(database: Database, job_id: str, seconds_ago: float = 1.0) -> None:
    with database.immediate_session() as session:
        job = session.get(Job, job_id)
        assert job is not None
        job.lease_expires_at = utcnow() - timedelta(seconds=seconds_ago)


def test_a_renewal_seen_only_elsewhere_still_earns_a_new_grace(tmp_path, monkeypatch):
    """The server's queue does not hear the worker's beats, only their result."""

    monkeypatch.setattr(jobs, "PASSED_LEASE_GRACE_HEARTBEATS", 3)
    monkeypatch.setattr(jobs, "WORKER_HEARTBEAT_SECONDS", 0.2)
    database = Database(prepare_web_test_data_root(tmp_path).database)
    try:
        server, working = JobQueue(database), JobQueue(database)
        job = server.enqueue("noop")
        claimed = working.claim("live-worker")
        assert claimed is not None
        with WorkerLiveness(worker_liveness_dir(database.path), "live-worker"):
            expire_lease(database, job.id)
            assert server.get(job.id).status == "running"
            assert working.heartbeat(
                job.id,
                "live-worker",
                lease_generation=claimed.lease_generation,
            )
            time.sleep(0.7)
            expire_lease(database, job.id, seconds_ago=0.5)
            assert server.get(job.id).status == "running"
    finally:
        database.dispose()


@pytest.mark.parametrize("status", ["running", "cancel_requested"])
def test_a_claim_does_not_take_over_a_late_or_cancelled_job(tmp_path, status):
    """Queued work behind a spared job is taken; the spared job stays its owner's."""

    database = Database(prepare_web_test_data_root(tmp_path).database)
    try:
        queue = JobQueue(database)
        late = queue.enqueue("noop", max_attempts=2)
        claimed = queue.claim("live-worker")
        assert claimed is not None
        with WorkerLiveness(worker_liveness_dir(database.path), "live-worker"):
            if status == "cancel_requested":
                queue.request_cancel(late.id)
            expire_lease(database, late.id)
            waiting = queue.enqueue("noop")

            taken = queue.claim("other-worker")

            assert taken is not None and taken.id == waiting.id
            assert job_state(database, late.id) == (status, None, "live-worker")
            assert queue.claim("third-worker") is None
            assert job_state(database, late.id) == (status, None, "live-worker")
            assert queue.should_cancel(
                late.id,
                "live-worker",
                lease_generation=claimed.lease_generation,
            ) is (status == "cancel_requested")
    finally:
        database.dispose()


def test_a_restarted_worker_frees_what_its_predecessor_held(tmp_path):
    """The same worker id in a new process holds nothing it did not claim."""
    database = Database(prepare_web_test_data_root(tmp_path).database)
    try:
        queue = JobQueue(database)
        held = queue.enqueue("noop", max_attempts=2, resource_keys=["service:tts:xtts"])
        waiting = queue.enqueue("noop", resource_keys=["service:tts:xtts"])
        claimed = queue.claim("pandrator.worker")
        assert claimed is not None and claimed.id == held.id
        assert queue.acquire_resources(
            held.id,
            "pandrator.worker",
            ["service:tts:xtts"],
            lease_generation=claimed.lease_generation,
        )
        # The process is killed mid-job; its successor starts under the same id
        # and its liveness record now vouches for that id.
        give_last_beat_ago(database, held.id, "pandrator.worker", 40)
        with WorkerLiveness(worker_liveness_dir(database.path), "pandrator.worker"):
            assert queue.end_leases_held_by("pandrator.worker") == 1
            first = queue.claim("pandrator.worker")
            assert first is not None and first.id == held.id
            assert job_state(database, held.id) == ("running", None, "pandrator.worker")
            with database.session() as session:
                claims = list(
                    session.scalars(select(ResourceClaim).where(ResourceClaim.job_id == held.id))
                )
            assert claims and all(
                claim.expires_at.replace(tzinfo=None) <= utcnow().replace(tzinfo=None)
                for claim in claims
            )
            # The service the dead process held is free for the next job.
            other = queue.claim("other-worker")
            assert other is not None and other.id == waiting.id
    finally:
        database.dispose()


def test_a_job_the_worker_could_not_close_is_freed_at_its_next_claim(tmp_path):
    """A job given up without its outcome recorded is not kept for the lease."""
    database = Database(prepare_web_test_data_root(tmp_path).database)
    try:
        queue = JobQueue(database)
        abandoned = queue.enqueue("broken")

        def broken(_payload, _progress, _cancel):
            raise RuntimeError("handler failed")

        worker = Worker(queue, "busy-worker", {"broken": broken, "noop": lambda *_: {}})
        with WorkerLiveness(worker_liveness_dir(database.path), "busy-worker"):
            # The database is too busy to record the failure, every way the
            # worker tries.
            with (
                patch.object(queue, "fail", side_effect=RuntimeError("database is locked")),
                patch.object(
                    Worker, "_run_claimed", side_effect=RuntimeError("database is locked")
                ),
            ):
                assert worker.run_once() is True
            assert job_state(database, abandoned.id) == ("running", None, "busy-worker")

            worker.run_once()
            queue.reconcile()
        assert job_state(database, abandoned.id)[:2] == ("failed", "worker_lease_expired")
    finally:
        database.dispose()


def test_a_starting_worker_leaves_a_live_namesakes_jobs_alone(tmp_path):
    """Two live processes under one id: the second ends none of the first's leases."""
    database = Database(prepare_web_test_data_root(tmp_path).database)
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        queue = JobQueue(database)
        held = queue.enqueue("noop")
        assert queue.claim("shared-worker") is not None
        write_liveness_record(
            database,
            "shared-worker",
            pid=other.pid,
            process_create_time=psutil.Process(other.pid).create_time(),
        )
        worker = Worker(queue, "shared-worker", {"noop": lambda *_: {}})
        with worker.serving():
            queue.reconcile()
            assert job_state(database, held.id) == ("running", None, "shared-worker")
        other.kill()
        other.wait()
        # Its namesake is gone now: a new start frees the job.
        with worker.serving():
            queue.reconcile()
        assert job_state(database, held.id)[:2] == ("failed", "worker_lease_expired")
    finally:
        if other.poll() is None:
            other.kill()
            other.wait()
        database.dispose()


def test_a_job_whose_storage_wait_could_not_be_recorded_is_freed(tmp_path):
    """A failed deferral leaves the job in this worker's name; its next claim ends it."""
    database = Database(prepare_web_test_data_root(tmp_path).database)
    try:
        queue = JobQueue(database)
        waiting = queue.enqueue("needs.space")

        def needs_space(_payload, _progress, _cancel):
            raise StoragePressure(
                label="output",
                estimated_bytes=10,
                free_bytes=0,
                reserved_bytes=0,
                headroom_bytes=0,
            )

        worker = Worker(queue, "space-worker", {"needs.space": needs_space, "noop": lambda *_: {}})
        with WorkerLiveness(worker_liveness_dir(database.path), "space-worker"):
            with patch.object(
                queue, "defer_for_storage", side_effect=RuntimeError("database is locked")
            ):
                assert worker.run_once() is True
            assert job_state(database, waiting.id) == ("running", None, "space-worker")

            worker.run_once()
            queue.reconcile()
        assert job_state(database, waiting.id)[:2] == ("failed", "worker_lease_expired")
    finally:
        database.dispose()


def test_a_cancellation_during_a_storage_wait_is_not_kept_for_the_lease(tmp_path):
    """A stop that commits between the check and the deferral ends the job at once."""
    database = Database(prepare_web_test_data_root(tmp_path).database)
    try:
        queue = JobQueue(database)
        waiting = queue.enqueue("needs.space")

        def needs_space(_payload, _progress, _cancel):
            raise StoragePressure(
                label="output",
                estimated_bytes=10,
                free_bytes=0,
                reserved_bytes=0,
                headroom_bytes=0,
            )

        def cancelled_after_the_check(job_id, *_args, **_kwargs):
            queue.request_cancel(job_id)
            return False

        worker = Worker(queue, "space-worker", {"needs.space": needs_space, "noop": lambda *_: {}})
        with WorkerLiveness(worker_liveness_dir(database.path), "space-worker"):
            with patch.object(queue, "should_cancel", side_effect=cancelled_after_the_check):
                assert worker.run_once() is True
            assert job_state(database, waiting.id) == ("cancel_requested", None, "space-worker")

            worker.run_once()
            queue.reconcile()
            assert job_state(database, waiting.id)[0] == "canceled"
    finally:
        database.dispose()


@pytest.mark.parametrize("resources", ["busy", "unreachable"])
def test_a_cancellation_during_a_resource_wait_is_not_kept_for_the_lease(tmp_path, resources):
    """A job cancelled before its deferral is ended, not left for the lease."""
    database = Database(prepare_web_test_data_root(tmp_path).database)
    try:
        queue = JobQueue(database)
        waiting = queue.enqueue("noop", resource_keys=["service:tts:xtts"])

        def cancelled_while_acquiring(job_id, *_args, **_kwargs):
            queue.request_cancel(job_id)
            if resources == "unreachable":
                raise RuntimeError("database is locked")
            return False

        worker = Worker(queue, "tts-worker", {"noop": lambda *_: {}})
        with WorkerLiveness(worker_liveness_dir(database.path), "tts-worker"):
            with patch.object(queue, "acquire_resources", side_effect=cancelled_while_acquiring):
                worker.run_once()
            assert job_state(database, waiting.id) == ("cancel_requested", None, "tts-worker")

            worker.run_once()
            queue.reconcile()
            assert job_state(database, waiting.id)[0] == "canceled"
    finally:
        database.dispose()


def test_a_worker_claims_nothing_until_its_predecessors_leases_end(tmp_path):
    """Its own record would keep a stopped predecessor's job for the whole lease."""
    database = Database(prepare_web_test_data_root(tmp_path).database)
    try:
        queue = JobQueue(database)
        held = queue.enqueue("noop")
        assert queue.claim("pandrator.worker") is not None
        give_last_beat_ago(database, held.id, "pandrator.worker", 40)
        waiting = queue.enqueue("noop")
        end_leases = queue.end_leases_held_by
        unreachable = iter([True, True])

        def busy_then_free(worker_id):
            if next(unreachable, False):
                raise RuntimeError("database is locked")
            return end_leases(worker_id)

        worker = Worker(queue, "pandrator.worker", {"noop": lambda *_: {}})
        with patch.object(queue, "end_leases_held_by", side_effect=busy_then_free):
            with worker.serving():
                # The start and the first retry cannot reach the writer.
                assert worker.run_once() is False
                assert job_state(database, waiting.id) == ("queued", None, None)
                assert job_state(database, held.id) == ("running", None, "pandrator.worker")
                # The next retry ends the predecessor's lease before claiming.
                assert worker.run_once() is True
        assert job_state(database, held.id)[:2] == ("failed", "worker_lease_expired")
    finally:
        database.dispose()


@pytest.mark.parametrize("minutes", [4, 6, 60])
def test_a_job_survives_a_long_sleep_with_a_take_being_written(tmp_path, monkeypatch, minutes):
    """The clock passing the lease while a handler runs changes no owner."""

    real_utcnow = jobs.utcnow
    database = Database(prepare_web_test_data_root(tmp_path).database)
    try:
        queue = JobQueue(database)
        job = queue.enqueue("test.sleep", resource_keys=["synthetic:sleep-gpu"])
        seen: dict[str, Any] = {}

        def handler(payload, progress, cancel):
            progress(0.5, "half way")
            monkeypatch.setattr(jobs, "utcnow", lambda: real_utcnow() + timedelta(minutes=minutes))
            # On waking the handler writes a take under a storage lease and
            # asks the reaper whether its job is still its own.
            lease = StorageJobLease(payload["_job_id"], "sleeper", payload["_lease_generation"])
            StorageAdmission(database).reserve(lease, [StorageRequirement(tmp_path, 1024)])
            progress(0.9, "wrote a take")
            seen["reaper"] = queue.get(job.id).status
            seen["told_to_stop"] = cancel.wait(0.2)
            return {"ok": True}

        worker = Worker(queue, "sleeper", {"test.sleep": handler})
        with worker.serving():
            worker.run_once()
        done = queue.get(job.id)
        assert seen == {"reaper": "running", "told_to_stop": False}
        assert (done.status, done.error_code, done.result_json) == (
            "succeeded",
            None,
            {"ok": True},
        )
        assert done.progress == 1.0 and done.progress_detail == "wrote a take"
    finally:
        database.dispose()


def test_a_live_worker_that_stops_beating_is_replaced_after_grace(tmp_path, monkeypatch):
    """Grace protects a sleeping worker, not one whose process hangs."""

    monkeypatch.setattr(jobs, "PASSED_LEASE_GRACE_HEARTBEATS", 3)
    monkeypatch.setattr(jobs, "WORKER_HEARTBEAT_SECONDS", 0.02)
    database = Database(prepare_web_test_data_root(tmp_path).database)
    try:
        queue = JobQueue(database)
        job = queue.enqueue("noop")
        assert queue.claim("quiet-worker") is not None
        with WorkerLiveness(worker_liveness_dir(database.path), "quiet-worker"):
            with database.immediate_session() as session:
                stored = session.get(Job, job.id)
                assert stored is not None
                stored.lease_expires_at = utcnow() - timedelta(seconds=1)
            assert queue.get(job.id).status == "running"
            time.sleep(0.12)
            assert queue.get(job.id).status == "failed"
            assert job_state(database, job.id) == ("failed", "worker_lease_expired", None)
    finally:
        database.dispose()


def test_two_workers_never_own_one_job(tmp_path):
    """Once the reaper takes over, the generation fences every old write."""

    database = Database(prepare_web_test_data_root(tmp_path).database)
    try:
        queue = JobQueue(database)
        key = "synthetic:two-owners"
        job = queue.enqueue("noop", resource_keys=[key], max_attempts=2)
        old = queue.claim("old-worker")
        assert old is not None
        assert queue.acquire_resources(
            job.id, "old-worker", [key], lease_generation=old.lease_generation
        )
        give_last_beat_ago(database, job.id, "old-worker", 40)
        new = queue.claim("new-worker")
        assert new is not None and new.lease_generation == old.lease_generation + 1
        assert not queue.heartbeat(job.id, "old-worker", lease_generation=old.lease_generation)
        assert not queue.heartbeat_resources(
            job.id, "old-worker", lease_generation=old.lease_generation, expected_keys=[key]
        )
        assert not queue.defer_for_storage(
            job.id, "old-worker", lease_generation=old.lease_generation, detail="late"
        )
        assert not queue.defer_for_resources(
            job.id, "old-worker", lease_generation=old.lease_generation
        )
        assert queue.heartbeat(job.id, "new-worker", lease_generation=new.lease_generation)
        assert queue.acquire_resources(
            job.id, "new-worker", [key], lease_generation=new.lease_generation
        )
        assert job_state(database, job.id) == ("running", None, "new-worker")
    finally:
        database.dispose()


def test_cancel_during_a_step_longer_than_the_lease_keeps_the_gpu_claim(tmp_path, monkeypatch):
    """A slow handler that ignores cancellation keeps its claim until it ends."""

    monkeypatch.setattr(jobs, "WORKER_LEASE_SECONDS", 3)
    monkeypatch.setattr(jobs, "WORKER_HEARTBEAT_SECONDS", 0.1)
    database = Database(prepare_web_test_data_root(tmp_path).database)
    try:
        queue = JobQueue(database)
        job = queue.enqueue("slow", resource_keys=["gpu:default"])
        started = threading.Event()
        release_handler = threading.Event()

        def slow(_payload, progress, _cancel):
            progress(0.1, "started")
            started.set()
            assert release_handler.wait(20)
            return {"finished": True}

        worker = Worker(queue, "gpu-worker", {"slow": slow, "noop": lambda *_: {}})
        runner = threading.Thread(target=worker.run_forever, args=(0.05,), daemon=True)
        runner.start()
        try:
            assert started.wait(10)
            queue.request_cancel(job.id)
            # Longer than the original lease: only the renewed claim keeps it.
            assert not threading.Event().wait(4.0)
            with database.snapshot_session() as session:
                claim = session.get(ResourceClaim, "gpu:default")
                assert claim is not None and as_utc(claim.expires_at) > utcnow()
            assert job_state(database, job.id) == ("cancel_requested", None, "gpu-worker")
            assert queue.claim("other-worker") is None
            release_handler.set()
            deadline = time.monotonic() + 10
            while queue.get(job.id).status == "cancel_requested" and time.monotonic() < deadline:
                time.sleep(0.05)
            worker.stop()
            runner.join(timeout=10)
            assert job_state(database, job.id)[0] == "canceled"
            other = queue.enqueue("noop", resource_keys=["gpu:default"])
            assert queue.claim("other-worker").id == other.id
        finally:
            release_handler.set()
            worker.stop()
            runner.join(timeout=10)
    finally:
        database.dispose()
