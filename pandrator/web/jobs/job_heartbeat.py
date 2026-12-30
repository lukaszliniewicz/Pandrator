"""What a worker does beside a running job: keep its claims alive and pass on what it reports."""

from __future__ import annotations

import logging
import re
import threading
import time
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from ..db.database import is_sqlite_busy
from .generation_progress import job_progress_state

# A handler may report a thousand times a second. Nobody reads faster than this.
REPORT_SECONDS = 0.5
_POLL_SECONDS = 0.2
_NUMBER = re.compile(r"\d+")


def _stage(detail: str | None) -> str | None:
    """The text of a report without its numbers, which say how far the same work is."""
    return None if detail is None else _NUMBER.sub("#", detail)


class _Leases(Protocol):
    """The part of the job queue that keeps a claimed job."""

    def should_cancel(self, job_id: str, worker_id: str, *, lease_generation: int) -> bool: ...

    def heartbeat(
        self,
        job_id: str,
        worker_id: str,
        *,
        lease_generation: int,
        lease_seconds: int,
        renew_lease: bool,
        progress: float | None = ...,
        detail: str | None = ...,
        progress_state: dict[str, Any] | None | object = ...,
        force_detail: bool = ...,
    ) -> bool: ...

    def heartbeat_resources(
        self,
        job_id: str,
        worker_id: str,
        *,
        lease_generation: int,
        lease_seconds: int,
        expected_keys: Sequence[str] | None,
    ) -> bool: ...


@dataclass(frozen=True, slots=True)
class _Report:
    value: float | None
    detail: str | None


class JobHeartbeat:
    """Renews the lease of one claimed job, notices its cancellation and writes its progress.

    The lease is renewed by a thread of its own and never by a report, so a busy
    handler costs nothing and a silent one keeps its job. A report is written at
    once when it says something new; one that only counts on waits up to
    ``REPORT_SECONDS``.
    """

    def __init__(
        self,
        queue: _Leases,
        worker_id: str,
        job_id: str,
        lease_generation: int,
        *,
        resource_keys: Collection[str],
        lease_seconds: int,
        safety_seconds: float,
        every_seconds: float,
        after_renewal: Callable[[], object],
        on_error: Callable[[str, BaseException], object],
    ):
        self.cancel = threading.Event()
        self.lost = threading.Event()
        self._queue = queue
        self._worker_id = worker_id
        self._job_id = job_id
        self._lease_generation = lease_generation
        self._resource_keys = sorted(resource_keys)
        self._lease_seconds = lease_seconds
        self._safety_seconds = safety_seconds
        self._every_seconds = every_seconds
        self._after_renewal = after_renewal
        self._on_error = on_error
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._watch, name=f"job-monitor-{job_id[:8]}", daemon=True
        )
        # One write at a time: it covers the collection of what is new, the write and
        # its acknowledgement, so nobody acknowledges what another has not stored yet.
        self._writing = threading.Lock()
        self._report = self._written = _Report(None, None)
        self._written_at = -float("inf")
        self._renewed_at = time.monotonic()

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread.ident is not None:
            self._thread.join(timeout=1.0)

    def progress(self, value: float | None, detail: str | None = None) -> None:
        """The function that a handler reports to."""
        state = job_progress_state(self._job_id)
        if state is not None:
            state.observe(detail, value)
        waiting = self._report
        if (
            waiting is not self._written
            and value is not None
            and waiting.value is not None
            and value < waiting.value
            and _stage(detail) == _stage(waiting.detail)
        ):
            # Of blocks made side by side a slower one reports late: the bar stays.
            value, detail = waiting.value, waiting.detail
        self._report = _Report(value, detail)
        if (
            (detail is not None and _stage(detail) != _stage(self._written.detail))
            or (state is not None and state.has_news())
            or time.monotonic() - self._written_at >= REPORT_SECONDS
        ):
            self._look_for_cancellation()
            self._write_report()

    def finish(self) -> None:
        """Write the last report, which may have waited."""
        try:
            if self._has_news():
                self._write_report()
        except Exception:
            # The work is done or has its own reason for failing.
            logging.exception("The last progress of job %s was not written", self._job_id)

    def renew(self) -> bool | None:
        """Prolong the lease and the claims of the job.

        ``False`` says that the job belongs to somebody else now, ``None`` that
        the database was busy and there is still time to try again.
        """
        try:
            if not self._write(renew=True):
                return False
            if (
                not self._queue.heartbeat_resources(
                    self._job_id,
                    self._worker_id,
                    lease_generation=self._lease_generation,
                    lease_seconds=self._lease_seconds,
                    expected_keys=self._resource_keys,
                )
                and self._resource_keys
            ):
                return self._give_up()
        except Exception as error:
            if not is_sqlite_busy(error):
                raise
            waited = time.monotonic() - self._renewed_at
            if waited < self._lease_seconds - self._safety_seconds:
                return None
            return self._give_up()
        # Only when both are prolonged does the time for trying again begin anew.
        self._renewed_at = time.monotonic()
        return True

    def _give_up(self) -> bool:
        self.lost.set()
        self.cancel.set()
        return False

    def _has_news(self) -> bool:
        state = job_progress_state(self._job_id)
        return self._report is not self._written or (state is not None and state.has_news())

    def _look_for_cancellation(self) -> None:
        # A slow handler still needs its lease and its GPU or TTS claim until it
        # has ended, so the renewals go on.
        if self._queue.should_cancel(
            self._job_id, self._worker_id, lease_generation=self._lease_generation
        ):
            self.cancel.set()

    def _write(self, *, renew: bool) -> bool:
        """Store what is new, and say whether the job is still this worker's."""
        state = job_progress_state(self._job_id)
        with self._writing:
            report = self._report
            news: dict[str, Any] = {}
            if report is not self._written:
                news.update(progress=report.value, detail=report.detail)
            if state is not None:
                # A retry that another thread recorded goes along with whatever comes next.
                changed, detail = state.desired_detail()
                if changed:
                    # Also ``None``, which takes away the note about an ended retry, and
                    # also beside a late value that leaves the bar where it is.
                    news.update(detail=detail, force_detail=True)
                changed, structured = state.consume_state()
                if changed:
                    news["progress_state"] = structured
            if not self._queue.heartbeat(
                self._job_id,
                self._worker_id,
                lease_generation=self._lease_generation,
                lease_seconds=self._lease_seconds,
                renew_lease=renew,
                **news,
            ):
                return self._give_up()
            self._written, self._written_at = report, time.monotonic()
            if state is not None:
                state.acknowledge()
        return True

    def _write_report(self) -> None:
        try:
            self._write(renew=False)
        except Exception as error:
            # What is new stays new, and the next write takes it along.
            if not is_sqlite_busy(error):
                raise

    def _watch(self) -> None:
        renew_at = 0.0
        try:
            while not self._stop.wait(_POLL_SECONDS):
                self._look_for_cancellation()
                now = time.monotonic()
                if now >= renew_at:
                    renewed = self.renew()
                    if renewed is False:
                        return
                    if renewed:
                        self._after_renewal()
                    renew_at = now + (_POLL_SECONDS if renewed is None else self._every_seconds)
                elif now - self._written_at >= REPORT_SECONDS and self._has_news():
                    self._write_report()
        except Exception as error:
            self._on_error(f"Worker monitor failed for job {self._job_id}", error)
            self._give_up()
