"""One backup or restore at a time, beside the requests of the server.

It is no job of the queue: there it would hold up an export for an hour, and stand as unfinished
work in its own copy.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from typing import Any

from pandrator.runtime import DataPaths

from ..db.database import Database
from ..db.maintenance_threads import MaintenanceThread
from ..db.models import AppSetting
from .backup import LAST_BACKUP, back_up_library
from .contents import LibraryCopyError, Report, Stopped
from .restore import (
    delete_replaced,
    give_up_restore,
    prepare_restore,
    replaced_libraries,
    size_of,
    waiting_restore,
)

logger = logging.getLogger(__name__)


class LibraryTasks:
    def __init__(self, database: Database, paths: DataPaths):
        self._database, self._paths = database, paths
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: MaintenanceThread | None = None
        self._running: dict[str, Any] | None = None
        self._error: str | None = None
        self._closed = False
        # Counting the files of a large library takes a second, and the page asks every other one.
        self._sizes: dict[str, int] = {}

    def back_up(self, folder: str, *, work_only: bool, keys: bool) -> None:
        self._start(
            "backup",
            lambda report, stop: back_up_library(
                self._database,
                self._paths,
                folder,
                work_only=work_only,
                keys=keys,
                report=report,
                stop=stop,
            ),
        )

    def restore(self, folder: str) -> None:
        self._start(
            "restore",
            lambda report, stop: prepare_restore(self._paths, folder, report=report, stop=stop),
        )

    def delete_replaced(self, name: str) -> None:
        if name not in replaced_libraries(self._paths):
            raise KeyError(name)
        self._start("delete", lambda _report, _stop: delete_replaced(self._paths, name))

    def _start(self, kind: str, work: Callable[[Report, threading.Event], object]) -> None:
        with self._lock:
            if self._running is not None:
                raise LibraryCopyError("Wait until the present backup or restore has ended.")
            if self._closed:
                raise LibraryCopyError("Pandrator is stopping.")
            self._stop = stop = threading.Event()
            self._error = None
            running = self._running = {
                "kind": kind,
                "stage": "counting",
                "done_bytes": 0,
                "total_bytes": 0,
            }

            def report(stage: str, done: int, total: int) -> None:
                running.update(stage=stage, done_bytes=done, total_bytes=total)

            def run() -> None:
                error = None
                try:
                    work(report, stop)
                except Stopped:
                    pass
                except LibraryCopyError as problem:
                    error = str(problem)
                except Exception as problem:
                    logger.exception("The %s of the library failed", kind)
                    error = f"{type(problem).__name__}: {problem}"
                finally:
                    with self._lock:
                        self._error, self._running = error, None

            self._thread = MaintenanceThread(target=run, name=f"pandrator-library-{kind}")
            self._thread.start()

    def stop(self) -> None:
        """Stop what is running, or give up a restore that waits for the next start."""
        with self._lock:
            if self._running is None:
                give_up_restore(self._paths)
                self._error = None
            else:
                self._stop.set()

    def close(self, *, timeout: float | None) -> bool:
        with self._lock:
            self._closed = True
            self._stop.set()
        return self._thread is None or self._thread.finish(timeout=timeout)

    def running(self) -> dict[str, Any] | None:
        with self._lock:
            return dict(self._running) if self._running else None

    def state(self) -> dict[str, Any]:
        with self._lock:
            running, error = dict(self._running) if self._running else None, self._error
        with self._database.snapshot_session() as session:
            last = session.get(AppSetting, LAST_BACKUP)
            last_backup = dict(last.value_json) if last else None
        return {
            "running": running,
            "error": error,
            "last_backup": last_backup,
            "waiting_restore": waiting_restore(self._paths),
            "replaced": [
                {"name": name, "bytes": self._size(name)}
                for name in replaced_libraries(self._paths)
            ],
        }

    def _size(self, name: str) -> int:
        if name not in self._sizes:
            self._sizes[name] = size_of(self._paths.root / name)
        return self._sizes[name]
