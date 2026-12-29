"""Bytes a command or its descendants write, for telling progress from a hang."""

from __future__ import annotations

import psutil

# The first start of some services installs their own packages. Past its time
# limit such a start goes on if it has written files and still does: it ends
# after this long with less than INSTALLING_BYTES written, or after
# STARTUP_LIMIT_FACTOR times its limit.
INSTALLING_STALL_SECONDS = 600.0
INSTALLING_BYTES = 1024 * 1024
WRITTEN_SAMPLE_SECONDS = 10.0


class WrittenBytes:
    """What a process and its descendants write, to tell an installation from a hang."""

    def __init__(
        self,
        process: psutil.Process,
        now: float,
        *,
        sample_seconds: float | None = None,
    ) -> None:
        self._process = process
        self._sample_seconds = (
            WRITTEN_SAMPLE_SECONDS if sample_seconds is None else sample_seconds
        )
        self._seen: dict[tuple[int, float], int] = {}
        self._pending = 0
        self.total = 0
        self._sampled = now
        self._grew_at: float | None = None

    def sample(self, now: float, *, process: psutil.Process | None = None) -> bool:
        """Look again if it is time to; True when it was.

        ``process`` lets a caller follow a replacement process after a restart.
        """

        if process is not None:
            self._process = process
        if now - self._sampled < self._sample_seconds:
            return False
        self._sampled = now
        try:
            family = [self._process, *self._process.children(recursive=True)]
        except (psutil.Error, OSError):
            return False
        for member in family:
            try:
                key = (member.pid, member.create_time())
                written = int(member.io_counters().write_bytes)
            except (psutil.Error, OSError, AttributeError, NotImplementedError):
                continue
            added = max(0, written - self._seen.get(key, 0))
            self._pending += added
            self.total += added
            self._seen[key] = written
        if self._pending >= INSTALLING_BYTES:
            self._pending = 0
            self._grew_at = now
        return True

    def going_on(self, now: float) -> bool:
        """Whether it has written enough lately to be an installation."""

        return self._grew_at is not None and now - self._grew_at < INSTALLING_STALL_SECONDS
