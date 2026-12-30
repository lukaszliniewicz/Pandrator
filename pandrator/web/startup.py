"""Tidying in the background: when the program starts, every hour and once a day."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from sqlalchemy import select, update

from pandrator.logic.audio_cpp_assets import remove_unfinished_downloads
from pandrator.runtime import DataPaths

from .accounts.automation_enrollment import AutomationEnrollmentService
from .accounts.ended_access import forget_ended_access
from .artifacts.artifacts import ArtifactService
from .artifacts.uploads import ChunkUploadService
from .artifacts.working_files import remove_unused_working_files
from .db.database import Database
from .db.maintenance import apply_retention, forget_deleted_text, remove_abandoned_work
from .db.maintenance_threads import MaintenanceThread
from .db.models import AppSetting, Artifact, DispatchBatch, DispatchRun, utcnow
from .db.packing import pack_old_rows
from .plans.finished_units import forget_old_units
from .repair.rejected_attempts import clear_rejected_attempts
from .sessions.session_purge import SessionPurgeService
from .sessions.source_deletion import SourceDeletion
from .sounds.discarded_sounds import remove_discarded_sounds
from .sources.source_management import cleanup_reset_files
from .transcription.working_sound import remove_old_working_sound
from .voices.voice_library import remove_files_without_a_voice, remove_uploaded_recordings
from .workflow.old_plans import forget_old_plans

_HOUR = 3600.0
# Long enough to try a recording again that could not be prepared.
_ONE_DAY = timedelta(days=1)


@dataclass(slots=True)
class StartupMaintenance:
    database: Database
    paths: DataPaths
    uploads: ChunkUploadService
    enrollment: AutomationEnrollmentService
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
        # Wait for the startup pass, then go on until shutdown.
        self._completed.wait()
        hours = 0
        while not self._stop.wait(_HOUR):
            self._hourly({})
            hours += 1
            if hours % 24 == 0:
                self._daily({})
                self._pack({})

    def _step(
        self, result: dict[str, Any], name: str, work: Callable[..., Any], *arguments: Any
    ) -> None:
        """One piece of the work: if it fails, the others are still done."""
        try:
            result[name] = work(*arguments)
        except Exception:
            self.logger.exception("Background maintenance failed: %s", name.replace("_", " "))

    def _hourly(self, result: dict[str, Any]) -> None:
        library = self.database, self.paths
        self._step(result, "expired_uploads", self.uploads.cleanup_expired)
        self._step(result, "deleted_projects", SessionPurgeService(*library).sweep)
        self._step(result, "deleted_sources", SourceDeletion(ArtifactService(*library)).sweep)
        self._step(result, "deleted_text", forget_deleted_text, *library, self._retention_days())
        self._step(result, "discarded_sounds", remove_discarded_sounds, *library)

    def _daily(self, result: dict[str, Any]) -> None:
        library = self.database, self.paths
        self._step(result, "retention", apply_retention, *library, self._retention_days())
        self._step(result, "source_reset_cleanup", self._remove_reset_sources)
        self._step(result, "expired_enrollments", self.enrollment.cleanup)
        self._step(result, "ended_access", forget_ended_access, self.database)
        self._step(result, "old_plans", forget_old_plans, self.database, self._retention_days())
        self._step(result, "abandoned_work", remove_abandoned_work, *library)
        self._step(result, "transcription_sound", remove_old_working_sound, *library)
        self._step(
            result,
            "working_files",
            remove_unused_working_files,
            *library,
            self._retention_days(),
            self._stop,
        )
        self._step(result, "unfinished_speech_plans", forget_old_units, self.paths)
        self._step(result, "unfinished_downloads", remove_unfinished_downloads)
        self._step(result, "deleted_voices", remove_files_without_a_voice, *library)
        self._step(
            result,
            "rejected_repairs",
            clear_rejected_attempts,
            *library,
            self._retention_days(),
            self._stop,
        )
        self._step(
            result, "raw_recordings", remove_uploaded_recordings, *library, utcnow() - _ONE_DAY
        )

    def _pack(self, result: dict[str, Any]) -> None:
        # Last, since the first passes over a large library take minutes.
        self._step(result, "packed_bytes", pack_old_rows, self.database, self._stop)

    def _retention_days(self) -> int:
        value: dict[str, Any] = {}
        try:
            with self.database.session() as session:
                record = session.get(AppSetting, "web.preferences")
                value = record.value_json if record and isinstance(record.value_json, dict) else {}
        except Exception:
            self.logger.exception("Background maintenance could not read preferences")
        try:
            return int(value.get("retention_days", 30))
        except (TypeError, ValueError):
            return 30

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
                result: dict[str, Any] = {}
                self._step(result, "unfinished_dispatch_runs", self._cancel_old_dispatch_runs)
                self._daily(result)
                self._hourly(result)
                self._pack(result)
                return result
            finally:
                self._completed.set()

    def _remove_reset_sources(self) -> dict[str, Any]:
        with self.database.session() as session:
            pending = [
                session_id
                for session_id in session.scalars(
                    select(Artifact.session_id)
                    .where(
                        Artifact.state == "deleted",
                        Artifact.metadata_json["source_reset_cleanup_pending"]
                        .as_boolean()
                        .is_(True),
                    )
                    .distinct()
                )
                if session_id
            ]
        return {session_id: cleanup_reset_files(self, session_id) for session_id in pending}

    def _cancel_old_dispatch_runs(self) -> int:
        """End the runs of assistants that a much earlier version began in another form."""
        cancelled = 0
        with self.database.immediate_session() as session:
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
        return cancelled

    def wait(self, timeout: float | None = None) -> bool:
        return self._completed.wait(timeout)

    @property
    def completed(self) -> bool:
        return self._completed.is_set()
