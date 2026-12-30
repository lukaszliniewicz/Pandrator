"""Non-blocking application-start maintenance."""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select, update

from pandrator.runtime import DataPaths

from .database import Database
from .maintenance import apply_retention, forget_deleted_text
from .maintenance_threads import MaintenanceThread
from .models import AppSetting, Artifact, DispatchBatch, DispatchRun, utcnow
from .session_purge import SessionPurgeService
from .source_management import cleanup_reset_files
from .uploads import ChunkUploadService


@dataclass(slots=True)
class StartupMaintenance:
    database: Database
    paths: DataPaths
    uploads: ChunkUploadService
    logger: logging.Logger = field(default_factory=lambda: logging.getLogger(__name__))
    _thread: MaintenanceThread | None = field(default=None, init=False, repr=False)
    _completed: threading.Event = field(default_factory=threading.Event, init=False, repr=False)
    _run_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    _stop: threading.Event = field(default_factory=threading.Event, init=False, repr=False)
    _periodic_thread: MaintenanceThread | None = field(default=None, init=False, repr=False)

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = MaintenanceThread(
            target=self.run,
            name="pandrator-startup-maintenance",
            daemon=True,
        )
        self._thread.start()
        self._periodic_thread = MaintenanceThread(
            target=self._periodic_purge,
            name="pandrator-session-purge-maintenance",
            daemon=True,
        )
        self._periodic_thread.start()

    def _periodic_purge(self) -> None:
        # Wait for the startup pass, then sweep hourly until shutdown.
        self._completed.wait()
        while not self._stop.wait(3600):
            try:
                SessionPurgeService(self.database, self.paths).sweep()
            except Exception:
                self.logger.exception("Periodic session purge maintenance failed")
            try:
                self.uploads.cleanup_expired()
            except Exception:
                self.logger.exception("Periodic upload maintenance failed")
            self._forget_deleted_text()

    def _retention_days(self) -> int:
        value: dict[str, Any] = {}
        try:
            with self.database.session() as session:
                record = session.get(AppSetting, "web.preferences")
                value = (
                    record.value_json
                    if record and isinstance(record.value_json, dict)
                    else {}
                )
        except Exception:
            self.logger.exception("Background maintenance could not read preferences")
        try:
            return int(value.get("retention_days", 30))
        except (TypeError, ValueError):
            return 30

    def _forget_deleted_text(self) -> dict[str, int]:
        try:
            return forget_deleted_text(self.database, self.paths, self._retention_days())
        except Exception:
            self.logger.exception("Removing the texts of deleted projects failed")
            return {}

    def stop(self, *, timeout: float | None = 2) -> bool:
        """Stop maintenance work within one budget; cancel work that has not begun."""

        self._stop.set()
        threads = tuple(
            thread for thread in (self._thread, self._periodic_thread) if thread is not None
        )
        if not threads:
            return True
        current = threading.current_thread()
        if any(thread is current for thread in threads):
            return False
        deadline = None if timeout is None else time.monotonic() + timeout
        complete = True
        for thread in threads:
            remaining = None if deadline is None else max(0, deadline - time.monotonic())
            finished = thread.finish(timeout=remaining)
            if finished and thread is self._thread:
                self._completed.set()
            complete = finished and complete
        return complete

    def run(self) -> dict[str, Any]:
        with self._run_lock:
            if self._completed.is_set():
                return {}
            try:
                retention_days = self._retention_days()
                result: dict[str, Any] = {}
                try:
                    result["retention"] = apply_retention(
                        self.database,
                        self.paths,
                        retention_days,
                    )
                except Exception:
                    self.logger.exception("Background retention maintenance failed")
                try:
                    result["expired_uploads"] = self.uploads.cleanup_expired()
                except Exception:
                    self.logger.exception("Background upload maintenance failed")
                try:
                    with self.database.session() as session:
                        pending = [
                            session_id
                            for session_id in session.scalars(
                                select(Artifact.session_id)
                                .where(
                                    Artifact.state == "deleted",
                                    Artifact.metadata_json[
                                        "source_reset_cleanup_pending"
                                    ]
                                    .as_boolean()
                                    .is_(True),
                                )
                                .distinct()
                            )
                            if session_id
                        ]
                    result["source_reset_cleanup"] = {
                        session_id: cleanup_reset_files(self, session_id)
                        for session_id in pending
                    }
                except Exception:
                    self.logger.exception("Background source reset cleanup failed")
                try:
                    with self.database.immediate_session() as session:
                        cancelled = 0
                        for run in session.scalars(
                            select(DispatchRun).where(
                                DispatchRun.status.in_(("ready", "running", "finalizing"))
                            )
                        ):
                            settings = run.settings_json or {}
                            if all(
                                key in settings
                                for key in (
                                    "_logical_passages_version",
                                    "glossary_deltas",
                                    "subtitle_finalization",
                                )
                            ):
                                continue
                            run.status = "cancelled"
                            run.error_code = "run_incompatible"
                            run.error_message = (
                                "This unfinished dispatch run was created by an older "
                                "version of Pandrator and cannot continue. Start it again."
                            )
                            run.updated_at = utcnow()
                            # A lease that still ran would go on as if it counted.
                            session.execute(
                                update(DispatchBatch)
                                .where(
                                    DispatchBatch.dispatch_run_id == run.id,
                                    DispatchBatch.status != "completed",
                                )
                                .values(
                                    status="cancelled",
                                    lease_token=None,
                                    lease_expires_at=None,
                                    updated_at=utcnow(),
                                )
                            )
                            cancelled += 1
                    result["unfinished_dispatch_runs"] = cancelled
                except Exception:
                    self.logger.exception("Background dispatch run cleanup failed")
                try:
                    SessionPurgeService(self.database, self.paths).sweep()
                except Exception:
                    self.logger.exception("Background session purge maintenance failed")
                result["deleted_text"] = self._forget_deleted_text()
                return dict(result)
            finally:
                self._completed.set()

    def wait(self, timeout: float | None = None) -> bool:
        return self._completed.wait(timeout)

    @property
    def completed(self) -> bool:
        return self._completed.is_set()
