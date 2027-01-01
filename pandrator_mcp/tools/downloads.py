"""Transfers of files that outlive the tool call which started them.

A large file takes longer than a host waits for one tool answer. The transfer
runs in a daemon thread of this MCP server; each call for the same destination,
or for the same import, joins it for a bounded time, then collects its result or
reports its progress.
"""

from __future__ import annotations

import contextvars
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..errors import PandratorMcpError

MAXIMUM_RUNNING_TRANSFERS = 4


def _stamp(path: Path) -> tuple[int, int] | None:
    """Size and modification time of a file, to see whether it was changed."""

    if not path.is_file():
        return None
    status = path.stat()
    return status.st_size, status.st_mtime_ns


class _Transfer:
    def __init__(
        self,
        identity: tuple[object, ...],
        run: Callable[[], dict[str, Any]],
        progress: dict[str, Any],
    ) -> None:
        self.identity = identity
        self.progress = progress
        self.finished_stamp: tuple[int, int] | None = None
        self.result: dict[str, Any] | None = None
        self.error: Exception | None = None
        context = contextvars.copy_context()
        self.thread = threading.Thread(target=context.run, args=(self._run, run), daemon=True)

    def _run(self, run: Callable[[], dict[str, Any]]) -> None:
        try:
            result = run()
            if "path" in result:
                self.finished_stamp = _stamp(Path(result["path"]))
            self.result = result
        except Exception as error:  # handed to the next call that asks
            self.error = error

    def out_of_date(self) -> bool:
        """Whether the file a finished download left was removed or changed since."""

        if self.result is None or "path" not in self.result:
            return False
        stamp = _stamp(Path(self.result["path"]))
        return stamp is None or stamp != self.finished_stamp


class Transfers:
    """One transfer per destination or import; finished ones are collected once."""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._by_destination: dict[str, _Transfer] = {}

    def wait(
        self,
        destination: Path | str,
        identity: tuple[object, ...],
        run: Callable[[], dict[str, Any]],
        wait_seconds: float,
        *,
        progress: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Start or join a transfer; None while it is still running.

        ``identity`` names the content wanted, so a finished transfer of other
        content to the same file name is never reported as this one. ``progress``
        is what ``run`` writes to, see ``progress_of``.
        """
        key = str(destination)
        with self._guard:
            transfer = self._by_destination.get(key)
            if transfer is not None and transfer.identity != identity:
                if transfer.thread.is_alive():
                    raise PandratorMcpError(
                        "state_conflict",
                        "Another download is already writing this local output path.",
                        retryable=True,
                    )
                transfer = None
            # A saved result holds only while its file is as it was left. A
            # removed or changed file is run again, which checks size and
            # SHA-256 and refuses other content.
            if transfer is not None and transfer.out_of_date():
                transfer = None
            if transfer is None:
                running = sum(t.thread.is_alive() for t in self._by_destination.values())
                if running >= MAXIMUM_RUNNING_TRANSFERS:
                    raise PandratorMcpError(
                        "rate_limited",
                        "Four transfers are already running. Call again when one has finished.",
                        retryable=True,
                    )
                transfer = _Transfer(identity, run, {} if progress is None else progress)
                self._by_destination[key] = transfer
                transfer.thread.start()
        transfer.thread.join(wait_seconds)
        if transfer.thread.is_alive():
            return None
        with self._guard:
            if self._by_destination.get(key) is transfer:
                del self._by_destination[key]
        if transfer.error is not None:
            raise transfer.error
        return transfer.result

    def progress_of(self, destination: Path | str) -> dict[str, Any]:
        """What the running transfer, whoever started it, has written down so far."""

        with self._guard:
            transfer = self._by_destination.get(str(destination))
            return dict(transfer.progress) if transfer is not None else {}
