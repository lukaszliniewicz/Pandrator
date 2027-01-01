"""What a job's own thread logs, kept with the job without holding up its work."""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Protocol

from sqlalchemy.orm import Session

from pandrator.runtime.service_logging import configure_service_logging

from ..credentials.credentials import SecretRedactor
from ..db.database import Database, is_sqlite_busy
from ..db.models import Job, JobEvent, utcnow


class JobEventLog(Protocol):
    """What the capture needs of the queue: a safe event in the job's own history."""

    database: Database
    secret_redactor: SecretRedactor

    def redact_diagnostic(self, value: Any) -> Any: ...

    def _event(
        self, session: Session, job_id: str, event_type: str, payload: dict[str, Any] | None = None
    ) -> JobEvent: ...


_JOB_LOG_CAPTURE_LOCK = threading.Lock()
_job_log_capture_count = 0
_job_log_previous_level = logging.NOTSET
_job_log_managed_level = False


@contextmanager
def capture_job_logs(handler: logging.Handler) -> Iterator[None]:
    """Share root INFO admission and restore it only after the last capture."""
    global _job_log_capture_count, _job_log_previous_level, _job_log_managed_level
    root = logging.getLogger()
    with _JOB_LOG_CAPTURE_LOCK:
        if _job_log_capture_count == 0:
            _job_log_previous_level = root.level
            configure_service_logging(min(root.level, logging.INFO))
            _job_log_managed_level = _job_log_previous_level > logging.INFO
            if _job_log_managed_level:
                root.setLevel(logging.INFO)
        _job_log_capture_count += 1
        root.addHandler(handler)
    try:
        yield
    finally:
        with _JOB_LOG_CAPTURE_LOCK:
            root.removeHandler(handler)
            _job_log_capture_count -= 1
            if _job_log_capture_count == 0:
                # Respect an external level change made during capture.
                if _job_log_managed_level and root.level == logging.INFO:
                    root.setLevel(_job_log_previous_level)
                _job_log_managed_level = False


@dataclass(frozen=True, slots=True)
class _PendingJobLog:
    level: str
    message: str
    logger: str
    trace: str
    emitted_at: str


class JobLogHandler(logging.Handler):
    """Buffer only this handler thread's logs; emitting never writes to SQLite.

    Child-thread diagnostics require explicit attribution in their own logging
    port. Thread attribution is deliberately not inherited from a parent worker.
    """

    MAX_RECORDS = 256
    MAX_TEXT_BYTES = 8192

    def __init__(
        self,
        queue: JobEventLog,
        job_id: str,
        worker_id: str,
        lease_generation: int,
    ):
        super().__init__(level=logging.INFO)
        self.queue = queue
        self.job_id = job_id
        self.worker_id = worker_id
        self.lease_generation = lease_generation
        self.owner_thread_id = threading.get_ident()
        self._pending: deque[_PendingJobLog] = deque()
        self._pending_lock = threading.Lock()
        self._flush_lock = threading.Lock()
        self._dropped = 0
        self._dropped_at = ""
        self._persistence_errors = 0
        self._last_error_type = ""

    def _bounded_text(self, value: object) -> str:
        safe = self.queue.secret_redactor.redact(value)
        return safe.encode("utf-8")[: self.MAX_TEXT_BYTES].decode("utf-8", errors="ignore")

    def emit(self, record: logging.LogRecord) -> None:
        if record.thread != self.owner_thread_id:
            return
        try:
            trace = logging.Formatter().formatException(record.exc_info) if record.exc_info else ""
            pending = _PendingJobLog(
                self._bounded_text(record.levelname),
                self._bounded_text(getattr(record, "job_message", None) or record.getMessage()),
                self._bounded_text(record.name),
                self._bounded_text(trace),
                datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
            )
            with self._pending_lock:
                if len(self._pending) < self.MAX_RECORDS:
                    self._pending.append(pending)
                else:
                    self._dropped += 1
                    self._dropped_at = self._dropped_at or pending.emitted_at
        except Exception as error:
            # Never retain unsanitized text or invoke logging/handleError here.
            # The loss remains observable through the next durable summary.
            with self._pending_lock:
                self._dropped += 1
                self._dropped_at = self._dropped_at or utcnow().isoformat()
                self._persistence_errors += 1
                self._last_error_type = type(error).__name__[:100]

    def flush_pending(self, max_records: int = 20, *, deadline: float | None = None) -> int:
        """Persist one fenced batch; retain it on failure.

        Monitor flushing (no deadline) never waits, neither on another flusher
        nor on the SQLite writer: a busy writer only defers its batch. Terminal
        draining waits for both within its existing deadline. The fence after
        it waits for the same writer anyway, and a drain that gave up at the
        first busy writer lost the job's last logs whenever another write
        overlapped it, the job's own heartbeat included.
        """
        if max_records <= 0:
            return 0
        wait = max(0.0, deadline - time.monotonic()) if deadline is not None else 0.0
        if not self._flush_lock.acquire(timeout=wait):
            return 0
        try:
            if deadline is not None and time.monotonic() >= deadline:
                return 0
            limit = min(int(max_records), 20)
            with self._pending_lock:
                dropped, errors = self._dropped, self._persistence_errors
                batch: list[_PendingJobLog] = []
                if dropped:
                    batch.append(
                        _PendingJobLog(
                            "WARNING",
                            f"Job log capture dropped {dropped} record(s).",
                            __name__,
                            "",
                            self._dropped_at,
                        )
                    )
                if errors and len(batch) < limit:
                    batch.append(
                        _PendingJobLog(
                            "WARNING",
                            f"Job log capture recovered after {errors} error(s) ({self._last_error_type}).",
                            __name__,
                            "",
                            utcnow().isoformat(),
                        )
                    )
                else:
                    errors = 0
                records = list(self._pending)[: max(0, limit - len(batch))]
                batch.extend(records)
            if not batch:
                return 0
            # Taken after the lock wait, which may have used part of the budget.
            busy_timeout_ms = (
                0 if deadline is None else max(0, int((deadline - time.monotonic()) * 1000))
            )
            try:
                with self.queue.database.immediate_session(
                    busy_timeout_ms=busy_timeout_ms
                ) as session:
                    job = session.get(Job, self.job_id)
                    if (
                        job is None
                        or job.lease_owner != self.worker_id
                        or job.lease_generation != self.lease_generation
                    ):
                        return 0
                    common: dict[str, Any] | None = None
                    log_fields = {"level", "message", "logger", "trace", "emitted_at"}
                    for pending in batch:
                        payload = {
                            "level": pending.level,
                            "message": pending.message,
                            "logger": pending.logger,
                            "emitted_at": pending.emitted_at,
                            **({"trace": pending.trace} if pending.trace else {}),
                        }
                        if common is None:
                            event = self.queue._event(session, self.job_id, "job.log", payload)
                            # Job context is invariant within this fenced writer.
                            # Redact it once per batch; keep each record's fields
                            # independently redacted against current credentials.
                            common = {
                                key: value
                                for key, value in event.payload_json.items()
                                if key not in log_fields
                            }
                        else:
                            session.add(
                                JobEvent(
                                    job_id=self.job_id,
                                    event_type="job.log",
                                    payload_json={
                                        **common,
                                        **self.queue.redact_diagnostic(payload),
                                    },
                                )
                            )
            except Exception as error:
                if not is_sqlite_busy(error):
                    # Bound the diagnostic and report recovery durably; never
                    # recursively log a storage failure or fail the job for it.
                    with self._pending_lock:
                        self._persistence_errors += 1
                        self._last_error_type = type(error).__name__[:100]
                return 0
            with self._pending_lock:
                for _ in records:
                    self._pending.popleft()
                self._dropped -= dropped
                self._persistence_errors -= errors
                if not self._dropped:
                    self._dropped_at = ""
            return len(batch)
        finally:
            self._flush_lock.release()
