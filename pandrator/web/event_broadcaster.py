"""Shared SSE watermark broadcaster hub with immediate in-process commit wakeup."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager

from .database import Database
from .work import EventBounds, WorkService

logger = logging.getLogger(__name__)

DEFAULT_SSE_POLL_INTERVAL_SECONDS = 1.0


class EventBroadcaster:
    """Share one event_bounds poll loop across all connected SSE subscribers.

    Started lazily when the first subscriber connects, exits when the last
    subscriber disconnects, and stops cleanly when ApplicationServices closes.
    In-process JobEvent commits wake the hub immediately post-commit via
    ``notify()``; external worker commits are picked up by the single shared
    watermark poll loop.
    """

    def __init__(
        self,
        database: Database,
        work: WorkService,
        *,
        poll_interval: float = DEFAULT_SSE_POLL_INTERVAL_SECONDS,
    ) -> None:
        self._database = database
        self._work = work
        self.poll_interval = poll_interval
        self._lock = threading.Lock()
        self._condition = threading.Condition(self._lock)
        self._closed = False
        self._subscribers = 0
        self._version = 0
        self._bounds: EventBounds | None = None
        self._dirty = False
        self._thread: threading.Thread | None = None

    @property
    def running(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def notify(self) -> None:
        """Signal that an in-process JobEvent transaction has committed."""

        with self._lock:
            if self._closed or self._subscribers == 0:
                return
            self._dirty = True
            self._condition.notify_all()

    def snapshot(self) -> tuple[EventBounds, int, bool]:
        with self._lock:
            bounds = self._bounds or EventBounds(oldest=0, latest=0, retained_after=0)
            return bounds, self._version, self._closed

    def wait(self, seen_version: int, *, timeout: float) -> tuple[bool, bool]:
        """Wait until the watermark version advances, the hub closes, or timeout expires."""

        deadline = time.monotonic() + max(0.0, timeout)
        with self._lock:
            while not self._closed and self._version == seen_version:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._condition.wait(timeout=remaining)
            return self._version != seen_version, self._closed

    @contextmanager
    def subscribe(self, *, initial_bounds: EventBounds) -> Iterator[EventBroadcaster]:
        registered = False
        with self._lock:
            if self._bounds is None:
                self._bounds = initial_bounds
            elif (initial_bounds.latest, initial_bounds.oldest) > (
                self._bounds.latest,
                self._bounds.oldest,
            ):
                self._bounds = initial_bounds
                self._version += 1
                self._condition.notify_all()
            if not self._closed:
                self._subscribers += 1
                registered = True
                if self._thread is None or not self._thread.is_alive():
                    self._thread = threading.Thread(
                        target=self._poll_loop,
                        name="pandrator-sse-broadcaster",
                        daemon=True,
                    )
                    self._thread.start()
                self._condition.notify_all()
        try:
            yield self
        finally:
            if registered:
                with self._lock:
                    self._subscribers = max(0, self._subscribers - 1)
                    self._condition.notify_all()

    def close(self) -> None:
        """Wake all subscribers and stop the background watermark poller cleanly."""

        with self._lock:
            self._closed = True
            self._condition.notify_all()
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5.0)

    def _poll_loop(self) -> None:
        current = threading.current_thread()
        while True:
            with self._lock:
                if self._closed or self._subscribers == 0:
                    self._dirty = False
                    if self._thread is current:
                        self._thread = None
                    return
                if not self._dirty:
                    interval = max(0.01, float(self.poll_interval))
                    deadline = time.monotonic() + interval
                    while not self._closed and not self._dirty and self._subscribers > 0:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            break
                        self._condition.wait(timeout=remaining)
                if self._closed or self._subscribers == 0:
                    self._dirty = False
                    if self._thread is current:
                        self._thread = None
                    return
                self._dirty = False
            try:
                with self._database.snapshot_session() as db_session:
                    observed = self._work.event_bounds_in_session(db_session)
            except Exception:
                logger.debug("SSE event watermark poll failed", exc_info=True)
                continue
            with self._lock:
                if self._closed:
                    if self._thread is current:
                        self._thread = None
                    return
                if (
                    self._bounds is None
                    or observed.latest != self._bounds.latest
                    or observed.oldest != self._bounds.oldest
                ):
                    self._bounds = observed
                    self._version += 1
                    self._condition.notify_all()
