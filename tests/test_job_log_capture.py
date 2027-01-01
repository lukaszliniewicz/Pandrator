"""Bounded, attributed worker diagnostics never compete with handler writers."""

from __future__ import annotations

import io
import logging
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from pandrator.runtime.service_logging import (
    configure_service_logging,
    current_log_job,
    for_this_job,
)
from pandrator.web.db.database import Database
from pandrator.web.db.models import Job, utcnow
from pandrator.web.jobs import job_log_capture, jobs
from pandrator.web.jobs.job_log_capture import JobLogHandler, capture_job_logs
from pandrator.web.jobs.jobs import JobQueue, Worker
from tests.web_test_support import prepare_web_test_data_root


@pytest.fixture
def runtime(tmp_path):
    paths = prepare_web_test_data_root(tmp_path)
    database = Database(paths.database)
    try:
        yield database, JobQueue(database)
    finally:
        database.dispose()


@pytest.fixture(autouse=True)
def no_job_left_over():
    token = current_log_job.set("")
    yield
    current_log_job.reset(token)


def _logs(queue, job_id):
    return [
        event.payload_json for event in queue.events_for(job_id) if event.event_type == "job.log"
    ]


def test_concurrent_workers_capture_only_own_thread_and_keep_info_until_last_exit(runtime):
    _database, queue = runtime
    first = queue.enqueue("capture", {"marker": "first-worker"})
    second = queue.enqueue("capture", {"marker": "second-worker"})
    ready = threading.Barrier(3)
    emit = threading.Event()
    first_done = threading.Event()
    first_ready = threading.Event()

    def handler(payload, _progress, _cancel):
        if payload["marker"] == "first-worker":
            first_ready.set()
        ready.wait(timeout=5)
        assert emit.wait(30)
        marker = payload["marker"]
        logging.info("own-info %s", marker)
        logging.warning("own-warning %s", marker)
        child = threading.Thread(target=lambda: logging.warning("unattributed-child %s", marker))
        child.start()
        child.join(timeout=30)
        assert not child.is_alive()
        if marker == "second-worker":
            assert first_done.wait(30)
            logging.info("late-info second-worker")
        return {}

    workers = [Worker(queue, name, {"capture": handler}) for name in ("first", "second")]
    root = logging.getLogger()
    original = root.level
    root.setLevel(logging.WARNING)

    def run_first():
        try:
            return workers[0].run_once()
        finally:
            first_done.set()

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            first_future = executor.submit(run_first)
            assert first_ready.wait(30)
            second_future = executor.submit(workers[1].run_once)
            ready.wait(timeout=5)
            logging.warning("unrelated-request-marker")
            emit.set()
            assert first_future.result(timeout=30)
            assert second_future.result(timeout=30)
        assert root.level == logging.WARNING
    finally:
        emit.set()
        first_done.set()
        root.setLevel(original)

    for job, marker, foreign in (
        (first, "first-worker", "second-worker"),
        (second, "second-worker", "first-worker"),
    ):
        assert queue.get(job.id).status == "succeeded"
        messages = [record["message"] for record in _logs(queue, job.id)]
        assert f"own-info {marker}" in messages
        assert f"own-warning {marker}" in messages
        assert not any(foreign in message for message in messages)
        assert not any(
            "unrelated-request" in message or "unattributed-child" in message
            for message in messages
        )
    assert "late-info second-worker" in [record["message"] for record in _logs(queue, second.id)]


def _capture(queue, kind="capture"):
    job = queue.enqueue(kind, max_attempts=2)
    claimed = queue.claim("owner")
    assert claimed is not None and claimed.id == job.id
    # What follows is logged for this job, as it is inside its run.
    current_log_job.set(job.id)
    return claimed, JobLogHandler(queue, job.id, "owner", claimed.lease_generation)


def _record(message, *, exc_info=None):
    return logging.LogRecord("job-fixture", logging.WARNING, __file__, 1, message, (), exc_info)


def test_warning_inside_actual_handler_writer_is_prompt_and_heartbeat_recovers(
    runtime, monkeypatch
):
    database, queue = runtime
    job = queue.enqueue("writer")
    renewed = threading.Event()
    heartbeat_resources = queue.heartbeat_resources

    def renewal(*args, **kwargs):
        result = heartbeat_resources(*args, **kwargs)
        renewed.set()
        return result

    monkeypatch.setattr(queue, "heartbeat_resources", renewal)
    elapsed = []

    def handler(_payload, _progress, cancel):
        with database.immediate_session():
            start = time.monotonic()
            logging.warning("inside-own-writer-marker")
            elapsed.append(time.monotonic() - start)
            assert elapsed[-1] < 1
            assert not cancel.wait(0.6)
        assert renewed.wait(30)
        assert not cancel.is_set()
        return {"writer_released": True}

    assert Worker(queue, "owner", {"writer": handler}).run_once()
    assert elapsed and elapsed[0] < 1
    assert queue.get(job.id).status == "succeeded"
    assert any(row["message"] == "inside-own-writer-marker" for row in _logs(queue, job.id))


def test_busy_flush_retains_records_and_original_emitted_time(runtime):
    database, queue = runtime
    job, capture = _capture(queue)
    record = _record("retry-after-busy")
    capture.emit(record)
    assert not _logs(queue, job.id)
    start = time.monotonic()
    with database.immediate_session():
        assert capture.flush_pending() == 0
        assert len(capture._pending) == 1
    assert time.monotonic() - start < 1
    assert capture.flush_pending() == 1
    assert not capture._pending
    rows = _logs(queue, job.id)
    assert len(rows) == 1
    assert rows[0]["message"] == "retry-after-busy"
    assert datetime.fromisoformat(rows[0]["emitted_at"]) == datetime.fromtimestamp(
        record.created, timezone.utc
    )


def test_buffered_logs_cannot_follow_a_new_claim_generation(runtime):
    database, queue = runtime
    job, capture = _capture(queue)
    capture.emit(_record("old-generation-marker"))
    with database.immediate_session() as unit:
        unit.get_one(Job, job.id).lease_expires_at = utcnow() - timedelta(seconds=1)
    current = queue.claim("owner")
    assert current is not None and current.lease_generation == job.lease_generation + 1
    assert capture.flush_pending() == 0
    assert not _logs(queue, job.id)
    assert len(capture._pending) == 1


def test_unexpected_persistence_error_is_retained_and_reported_without_recursion(
    runtime, monkeypatch
):
    database, queue = runtime
    job, capture = _capture(queue)
    capture.emit(_record("recover-from-persistence-error"))
    writer = database.immediate_session
    fail = Mock(side_effect=RuntimeError("api_key=private-error-value"))
    monkeypatch.setattr(database, "immediate_session", fail)
    capture.handleError = Mock(side_effect=AssertionError("recursive logging error path"))
    assert capture.flush_pending() == 0
    assert len(capture._pending) == 1
    monkeypatch.setattr(database, "immediate_session", writer)
    assert capture.flush_pending() == 2
    messages = [row["message"] for row in _logs(queue, job.id)]
    assert "recover-from-persistence-error" in messages
    assert any("recovered after 1 error(s) (RuntimeError)" in message for message in messages)
    assert not any("private-error-value" in message for message in messages)
    capture.handleError.assert_not_called()


def test_redaction_precedes_bounded_buffering_for_messages_and_trace(runtime):
    _database, queue = runtime
    job, capture = _capture(queue)
    secret = "known-fixture-credential"
    try:
        raise ValueError(f"api_key={secret}")
    except ValueError:
        import sys

        record = _record(
            f"credential {secret}; Bearer abcdefghijklmnop; " + "界" * 9000, exc_info=sys.exc_info()
        )
    capture.emit(_record("safe-first-record"))
    with queue.secret_redactor.scoped_values([secret]):
        capture.emit(record)
    pending = capture._pending[-1]
    assert secret not in pending.message and secret not in pending.trace
    assert "abcdefghijklmnop" not in pending.message
    assert len(pending.message.encode("utf-8")) <= 8192
    assert len(pending.trace.encode("utf-8")) <= 8192
    assert capture.flush_pending() == 2
    rows = _logs(queue, job.id)
    assert secret not in str(rows)
    assert rows[1]["trace"] == pending.trace
    for row in rows:
        assert row["job_kind"] == "capture" and row["status"] == "running"
        assert "changed_entities" in row and "progress" in row


def test_overflow_is_bounded_and_has_one_durable_drop_summary(runtime):
    _database, queue = runtime
    job, capture = _capture(queue)
    for number in range(300):
        capture.emit(_record(f"bounded-record-{number}"))
    assert len(capture._pending) == 256 and capture._dropped == 44
    total = 0
    while count := capture.flush_pending():
        assert count <= 20
        total += count
    rows = _logs(queue, job.id)
    assert total == len(rows) == 257
    summaries = [row for row in rows if "capture dropped" in row["message"]]
    assert len(summaries) == 1 and "44 record(s)" in summaries[0]["message"]
    assert not capture._pending and capture._dropped == 0


def test_terminal_drain_can_flush_full_buffer_before_success(runtime, monkeypatch):
    _database, queue = runtime
    job = queue.enqueue("burst")
    # Exercise full-buffer admission independently of workstation disk speed.
    clocks = SimpleNamespace(monotonic=lambda: 1000.0)
    monkeypatch.setattr(jobs, "time", clocks)
    monkeypatch.setattr(job_log_capture, "time", clocks)
    renewed = threading.Event()
    heartbeat_resources = queue.heartbeat_resources

    def renewal(*args, **kwargs):
        result = heartbeat_resources(*args, **kwargs)
        renewed.set()
        return result

    monkeypatch.setattr(queue, "heartbeat_resources", renewal)

    def handler(_payload, _progress, _cancel):
        assert renewed.wait(30)
        # With the job's start and end lines this fills the buffer exactly.
        for number in range(254):
            logging.info("terminal-burst-%s", number)
        return {}

    assert Worker(queue, "owner", {"burst": handler}).run_once()
    assert queue.get(job.id).status == "succeeded"
    # Only this handler's records: a loaded runner can add its own warning
    # (a slow database write) while the job's logs are captured.
    burst = [
        record
        for record in _logs(queue, job.id)
        if str(record.get("message", "")).startswith("terminal-burst-")
    ]
    assert len(burst) == 254


def test_terminal_drain_waits_for_a_briefly_held_writer(runtime, monkeypatch):
    # A finished job's last logs must survive another connection's short write,
    # including the job's own heartbeat, instead of being dropped at the fence.
    database, queue = runtime
    job = queue.enqueue("capture")
    held = threading.Event()
    draining = threading.Event()
    flush = JobLogHandler.flush_pending

    def observed_flush(capture, max_records=20, *, deadline=None):
        if deadline is not None:
            draining.set()
        return flush(capture, max_records, deadline=deadline)

    monkeypatch.setattr(JobLogHandler, "flush_pending", observed_flush)

    def hold_writer():
        with database.immediate_session():
            held.set()
            # Released shortly after the terminal drain starts, so its first
            # write meets a busy writer; the fallback keeps the fence reachable.
            if draining.wait(3):
                time.sleep(0.05)

    def handler(_payload, _progress, _cancel):
        holder.start()
        assert held.wait(30)
        logging.warning("tail-after-writer-held")
        return {}

    holder = threading.Thread(target=hold_writer)
    assert Worker(queue, "owner", {"capture": handler}).run_once()
    holder.join(timeout=30)
    assert not holder.is_alive()
    assert queue.get(job.id).status == "succeeded"
    assert "tail-after-writer-held" in [row["message"] for row in _logs(queue, job.id)]


def test_capture_preserves_external_root_level_change():
    root = logging.getLogger()
    original = root.level
    handlers = (logging.NullHandler(), logging.NullHandler())
    root.setLevel(logging.WARNING)
    try:
        with capture_job_logs(handlers[0]):
            with capture_job_logs(handlers[1]):
                assert root.level == logging.INFO
                root.setLevel(logging.ERROR)
            assert root.level == logging.ERROR
        assert root.level == logging.ERROR
    finally:
        root.setLevel(original)


def test_quick_transcription_does_not_persist_speech_diagnostics(runtime):
    _database, queue = runtime
    job = queue.enqueue("transcription.quick")

    def handler(_payload, _progress, _cancel):
        logging.info("recognized-private-speech")
        logging.warning("recognized-private-speech-warning")
        return {}

    assert Worker(queue, "owner", {"transcription.quick": handler}).run_once()
    assert queue.get(job.id).status == "succeeded"
    assert not _logs(queue, job.id)


def test_log_persistence_errors_do_not_fail_an_actual_worker(runtime, monkeypatch):
    _database, queue = runtime
    job = queue.enqueue("capture")
    event = queue._event

    def fail_only_log_events(session, job_id, event_type, payload=None):
        if event_type == "job.log":
            raise RuntimeError("synthetic diagnostic persistence failure")
        return event(session, job_id, event_type, payload)

    monkeypatch.setattr(queue, "_event", fail_only_log_events)

    def handler(_payload, _progress, _cancel):
        logging.warning("diagnostic-cannot-persist")
        return {"domain_work_completed": True}

    assert Worker(queue, "owner", {"capture": handler}).run_once()
    current = queue.get(job.id)
    assert current.status == "succeeded" and current.error_code is None
    assert not _logs(queue, job.id)


def test_terminal_drain_waits_within_deadline_for_an_active_monitor_flush(runtime, monkeypatch):
    _database, queue = runtime
    job, capture = _capture(queue)
    capture.emit(_record("first-batch-record"))
    active = threading.Event()
    release = threading.Event()
    event = queue._event

    def held_event(session, job_id, event_type, payload=None):
        if event_type == "job.log" and payload["message"] == "first-batch-record":
            active.set()
            assert release.wait(120)
        return event(session, job_id, event_type, payload)

    monkeypatch.setattr(queue, "_event", held_event)
    with ThreadPoolExecutor(max_workers=1) as executor:
        flushing = executor.submit(capture.flush_pending)
        try:
            assert active.wait(30)
            # Emission stays independent of the active SQLite writer/flush lock.
            capture.emit(_record("terminal-tail-record"))
            timer = threading.Timer(0.02, release.set)
            timer.start()
            try:
                assert capture.flush_pending(deadline=time.monotonic() + 0.5) == 1
            finally:
                timer.join(timeout=30)
            assert flushing.result(timeout=30) == 1
        finally:
            release.set()
    assert [row["message"] for row in _logs(queue, job.id)] == [
        "first-batch-record",
        "terminal-tail-record",
    ]


def test_terminal_flush_lock_wait_respects_remaining_budget(runtime):
    _database, queue = runtime
    _job, capture = _capture(queue)
    capture.emit(_record("deadline-retained-record"))
    with capture._flush_lock:
        start = time.monotonic()
        assert capture.flush_pending(deadline=start + 0.03) == 0
        assert time.monotonic() - start < 0.3
    assert len(capture._pending) == 1
    assert capture.flush_pending() == 1


def test_terminal_budget_expiry_retains_tail_without_failing_job(runtime, monkeypatch):
    _database, queue = runtime
    job = queue.enqueue("burst")
    clock = [1000.0]
    clocks = SimpleNamespace(monotonic=lambda: clock[0])
    monkeypatch.setattr(jobs, "time", clocks)
    monkeypatch.setattr(job_log_capture, "time", clocks)
    flush = JobLogHandler.flush_pending
    captures = []

    def advance_after_batch(capture, max_records=20, *, deadline=None):
        result = flush(capture, max_records, deadline=deadline)
        if deadline is not None:
            captures.append(capture)
            clock[0] += 1.0
        return result

    monkeypatch.setattr(JobLogHandler, "flush_pending", advance_after_batch)

    def handler(_payload, _progress, _cancel):
        for number in range(100):
            logging.info("budget-expiry-record-%s", number)
        return {}

    assert Worker(queue, "owner", {"burst": handler}).run_once()
    assert queue.get(job.id).status == "succeeded"
    assert len(captures) == 1
    # On a slow computer the worker's regular flush may have written a batch before.
    ours = "budget-expiry-record-"
    pending = [row.message for row in captures[0]._pending if row.message.startswith(ours)]
    logged = [row["message"] for row in _logs(queue, job.id) if row["message"].startswith(ours)]
    assert pending and logged
    assert [*logged, *pending] == [f"{ours}{number}" for number in range(100)]


def test_each_job_has_a_start_and_an_end_and_its_own_lines_from_its_pools(runtime, monkeypatch):
    """Two lanes at once, each with a pool: no line lands in the other job."""
    _database, queue = runtime
    root = logging.getLogger()
    monkeypatch.setattr(root, "handlers", [])
    monkeypatch.setattr(root, "level", logging.WARNING)
    written = io.StringIO()
    monkeypatch.setattr(sys, "stderr", written)
    configure_service_logging()
    both = threading.Barrier(2)

    def handler(payload, _progress, _cancel):
        both.wait(timeout=30)
        with ThreadPoolExecutor(max_workers=1) as pool:
            warn = for_this_job(logging.warning)
            pool.submit(warn, "retrying for %s", payload["marker"]).result(timeout=30)
        if payload["marker"] == "second":
            raise RuntimeError("the provider refused")
        return {}

    enqueued = {name: queue.enqueue("capture", {"marker": name}) for name in ("first", "second")}
    with ThreadPoolExecutor(max_workers=2) as executor:
        runs = [
            executor.submit(Worker(queue, name, {"capture": handler}).run_once) for name in enqueued
        ]
        assert all(run.result(timeout=60) for run in runs)

    lines = written.getvalue().splitlines()
    for name, job in enqueued.items():
        other = "second" if name == "first" else "first"
        kept = [entry["message"] for entry in _logs(queue, job.id)]
        assert f"retrying for {name}" in kept
        assert f"retrying for {other}" not in kept
        assert f"Job {job.id} started: kind=capture project=-" in kept
        result = "succeeded" if name == "first" else "failed"
        ended = f"Job {job.id} ended: kind=capture project=- result={result} seconds="
        assert any(message.startswith(ended) for message in kept)
        tagged = [line for line in lines if f"[job {job.id}] " in line]
        assert any(line.endswith(f"retrying for {name}") for line in tagged)
        assert any(ended in line for line in tagged)
        assert not any(line.endswith(f"retrying for {other}") for line in tagged)
