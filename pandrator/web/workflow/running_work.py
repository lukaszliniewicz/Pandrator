"""What Pandrator is doing when the Manager wants to end it, and pausing that.

A recording is paused at the end of the passage that is being spoken. After a
restart or an update it goes on by itself; after a stop it waits for the person.
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from ..accounts.actor_models import JobActorRecord
from ..accounts.execution_actor import actor_from_storage, execution_actor_scope
from ..accounts.installation_mode import installation_mode_in_session
from ..db.database import Database
from ..db.models import AppSetting, GenerationRun, Job, SessionRecord, utcnow
from ..generation.generation_run_control import GenerationRunControl
from ..jobs.job_hold import hold_new_jobs, release_new_jobs
from ..jobs.jobs import JobQueue
from ..library.tasks import LibraryTasks

logger = logging.getLogger(__name__)

_PAUSED = "generation.paused_for_restart"
_BUSY = ("running", "cancel_requested")
_SPEAKING = frozenset({"queued", "running", "pausing"})
_LABELS = {
    "generation.run": "Narration",
    "generation.repair-existing": "Timing repair",
    "workflow.continue": "Several stages in a row",
    "outputs.refresh": "Exports",
    "export.create": "Export",
    "export.variant": "Export",
    "dubbing.transcribe": "Transcription",
    "dubbing.correct": "Correction",
    "dubbing.translate": "Translation",
    "source.clean": "Text cleaning",
    "speech.prepare": "Speech plan",
    "text.optimize_tts": "Speech optimisation",
    "transcription.quick": "Transcription",
    "project.copy.current": "Project copy",
    "media_edit.render": "Recording edit",
    "project.exports.bundle": "ZIP of a project",
    "tts.preview": "Voice preview",
}
# These save each part as soon as it is there.
_KEEPS_PARTS = frozenset(
    {
        "dubbing.correct",
        "dubbing.translate",
        "source.clean",
        "speech.prepare",
        "text.optimize_tts",
    }
)
_LIBRARY = {"backup": "Library backup", "restore": "Library restore"}


def _label(kind: str) -> str:
    return _LABELS.get(kind) or kind.replace(".", " ").replace("_", " ").capitalize()


def _note(kind: str, *, pauses: bool) -> str | None:
    if pauses and kind == "workflow.continue":
        return "the stages after it have to be started again"
    if kind in _KEEPS_PARTS:
        return "what is finished is kept"
    return None


class RunningWork:
    def __init__(
        self,
        database: Database,
        jobs: JobQueue,
        generation: GenerationRunControl,
        library_tasks: LibraryTasks,
    ) -> None:
        self._database = database
        self._jobs = jobs
        self._generation = generation
        self._library_tasks = library_tasks

    def items(self) -> list[dict[str, Any]]:
        """Everything that a stop would interrupt, the oldest first."""
        with self._database.snapshot_session() as session:
            # Whoever runs the computer may not know the projects of a shared installation.
            shared = installation_mode_in_session(session).enabled
            rows = session.execute(
                select(Job.id, Job.kind, Job.progress, SessionRecord.name)
                .outerjoin(SessionRecord, SessionRecord.id == Job.session_id)
                .where(Job.status.in_(_BUSY))
                .order_by(Job.started_at, Job.id)
            ).all()
            speaking = {
                job_id: self._speaking_run(session, job_id) is not None
                for job_id, _kind, _progress, _name in rows
            }
        found = [
            {
                "kind": kind,
                "label": (
                    "Narration"
                    if speaking[job_id] and kind == "workflow.continue"
                    else _label(kind)
                ),
                "project": None if shared else name,
                "progress": progress or 0.0,
                "pauses": speaking[job_id],
                "note": _note(kind, pauses=speaking[job_id]),
            }
            for job_id, kind, progress, name in rows
        ]
        library = self._library_tasks.running()
        if library is not None and library["kind"] in _LIBRARY:
            total = library["total_bytes"]
            found.append(
                {
                    "kind": f"library.{library['kind']}",
                    "label": _LIBRARY[library["kind"]],
                    "project": None,
                    "progress": library["done_bytes"] / total if total else 0.0,
                    "pauses": False,
                    "note": None,
                }
            )
        return found

    def pause(self, *, hold_seconds: float, goes_on: bool) -> list[dict[str, Any]]:
        """Take no new jobs, and pause what is being spoken; it ends a little later."""
        with self._database.immediate_session() as session:
            hold_new_jobs(session, hold_seconds)
            speaking = [
                (run_id, job_id)
                for job_id in session.scalars(select(Job.id).where(Job.status == "running"))
                if (run_id := self._speaking_run(session, job_id)) is not None
            ]
        paused = self._remembered()[0]
        for run_id, job_id in speaking:
            try:
                self._generation.request_pause(run_id)
            except (KeyError, ValueError):
                continue  # It has ended meanwhile.
            paused[run_id] = job_id
        with self._database.immediate_session() as session:
            session.merge(
                AppSetting(
                    key=_PAUSED,
                    value_json={"job_of_run": paused, "goes_on": goes_on},
                    updated_at=utcnow(),
                )
            )
        return self.items()

    def go_on(self, *, after_start: bool = False) -> None:
        """Take jobs again, and go on with what was paused for the restart."""
        paused, goes_on = self._remembered()
        # A passage can last longer than the Manager waits. Its recording is
        # paused only now that nobody speaks it any more.
        self._jobs.close_if_worker_ended(list(paused.values()))
        with self._database.immediate_session() as session:
            release_new_jobs(session)
            session.execute(delete(AppSetting).where(AppSetting.key == _PAUSED))
            if not after_start:
                # Somebody still speaks these passages, and need not stop after them.
                session.execute(
                    update(GenerationRun)
                    .where(GenerationRun.id.in_(paused), GenerationRun.status == "pausing")
                    .values(status="running", pause_requested=False, updated_at=utcnow())
                )
        if after_start and not goes_on:
            return
        for run_id in paused:
            try:
                with execution_actor_scope(self._actor(run_id)):
                    self._generation.resume(run_id)
            except (KeyError, ValueError):
                continue  # It was finished, stopped or deleted.
            except Exception:
                # It stays paused, and the person can go on with it.
                logger.warning(
                    "Generation run %s could not go on after the restart.", run_id, exc_info=True
                )

    def _remembered(self) -> tuple[dict[str, str], bool]:
        """The paused recordings, each with the job that made it, and whether they go on."""
        with self._database.snapshot_session() as session:
            setting = session.get(AppSetting, _PAUSED)
            value = dict(setting.value_json) if setting is not None else {}
        return dict(value.get("job_of_run") or {}), bool(value.get("goes_on"))

    @staticmethod
    def _speaking_run(session: Session, job_id: str) -> str | None:
        """The recording that this job makes, if it can be paused."""
        job = session.get(Job, job_id)
        if job is None:
            return None
        payload = job.payload_json if isinstance(job.payload_json, dict) else {}
        named = payload.get("generation_run_id")
        if job.kind == "generation.repair-existing":
            # Pausing the recording gives this pass up; going on starts it again.
            return named if isinstance(named, str) else None
        return session.scalar(
            select(GenerationRun.id)
            .where(GenerationRun.job_id == job_id, GenerationRun.status.in_(_SPEAKING))
            .order_by(GenerationRun.id != named, GenerationRun.sequence_number)
            .limit(1)
        )

    def _actor(self, run_id: str):
        with self._database.snapshot_session() as session:
            record = session.scalar(
                select(JobActorRecord)
                .join(GenerationRun, GenerationRun.job_id == JobActorRecord.job_id)
                .where(GenerationRun.id == run_id)
            )
            if record is None:
                return None
            return actor_from_storage(record.user_id, record.auth_revision, record.context_json)
