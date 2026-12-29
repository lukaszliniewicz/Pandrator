"""Monotonic, named step progress for long-running export jobs."""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager

Progress = Callable[[float, str | None], None]


class StepProgress:
    """Forward step names to a job without ever moving the bar backwards."""

    def __init__(
        self, progress: Progress, *, value: float = 0.0, step: float = 0.0005
    ) -> None:
        self._progress = progress
        self._value = max(0.0, min(1.0, float(value)))
        self._step = step
        self._detail: str | None = None
        self._lock = threading.Lock()

    def __call__(self, value: float | None = None, detail: str | None = None) -> None:
        with self._lock:
            if value is not None:
                self._value = max(self._value, min(1.0, float(value)))
            elif detail is not None:
                self._value = min(1.0, self._value + self._step)
            if detail is not None:
                self._detail = detail
            report = (self._value, self._detail)
        self._progress(*report)

    def beat(self, detail: str | None = None, *, ceiling: float = 1.0) -> None:
        """Show that the current step still runs, without passing its ceiling."""

        with self._lock:
            self._value = max(self._value, min(ceiling, self._value + self._step))
            if detail is not None:
                self._detail = detail
            report = (self._value, self._detail)
        self._progress(*report)


@contextmanager
def heartbeat_progress(
    step: StepProgress,
    detail: str,
    *,
    ceiling: float = 0.99,
    interval: float = 2.0,
) -> Iterator[None]:
    """Report a long-running step every few seconds until it finishes."""

    stop = threading.Event()

    def beat() -> None:
        while not stop.wait(interval):
            step.beat(detail, ceiling=ceiling)

    thread = threading.Thread(target=beat, name="export-step-progress", daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(timeout=5)
