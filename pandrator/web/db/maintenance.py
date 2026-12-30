"""What the program tidies away by itself: old history, texts nobody holds, and files left behind."""

from __future__ import annotations

import logging
import shutil
from datetime import timedelta
from pathlib import PurePosixPath
from typing import Any, cast

from sqlalchemy import (
    CursorResult,
    Text,
    delete,
    func,
    literal,
    or_,
    select,
    type_coerce,
    update,
)
from sqlalchemy.orm import Session

from pandrator.runtime import DataPaths
from pandrator.runtime.work_folders import abandoned

from ..http.idempotency import delete_expired_records
from ..projects.copy_contracts import PROJECT_COPY_JOB_KIND
from .database import Database
from .models import (
    AppSetting,
    AppSettingHistory,
    Artifact,
    ArtifactEdge,
    Base,
    Job,
    JobEvent,
    SessionSetting,
    SessionSettingHistory,
    SourceRecord,
    UsageEvent,
    Voice,
    WorkspaceSetting,
    WorkspaceSettingHistory,
    utcnow,
)

logger = logging.getLogger(__name__)

RETENTION_DAYS = range(1, 3651)
_ENDED_JOB = ("succeeded", "failed", "canceled")


def check_preferences(value: Any) -> None:
    """Refuse a retention that would silently become another one at the next start."""
    days = value.get("retention_days", 30) if isinstance(value, dict) else 30
    if type(days) is not int or days not in RETENTION_DAYS:
        raise ValueError("Logs and temporary history can be kept for 1 to 3,650 days.")


def apply_retention(database: Database, paths: DataPaths, days: int) -> dict[str, int]:
    days = max(RETENTION_DAYS.start, min(RETENTION_DAYS.stop - 1, int(days)))
    cutoff = utcnow() - timedelta(days=days)
    with database.session() as session:
        events = (
            cast(
                CursorResult[Any],
                session.execute(delete(JobEvent).where(JobEvent.created_at < cutoff)),
            ).rowcount
            or 0
        )
        app_history = (
            cast(
                CursorResult[Any],
                session.execute(
                    delete(AppSettingHistory).where(AppSettingHistory.created_at < cutoff)
                ),
            ).rowcount
            or 0
        )
        workspace_history = (
            cast(
                CursorResult[Any],
                session.execute(
                    delete(WorkspaceSettingHistory).where(
                        WorkspaceSettingHistory.created_at < cutoff
                    )
                ),
            ).rowcount
            or 0
        )
        session_history = (
            cast(
                CursorResult[Any],
                session.execute(
                    delete(SessionSettingHistory).where(SessionSettingHistory.created_at < cutoff)
                ),
            ).rowcount
            or 0
        )
    files = 0
    cutoff_timestamp = cutoff.timestamp()
    # Whoever waits for a lock has its file open, so a new file would be another lock.
    locks = paths.temporary / "upload-locks"
    for root in (paths.temporary, paths.logs, paths.root / "sounds" / "staging"):
        resolved_root = root.resolve()
        for candidate in root.rglob("*") if root.is_dir() else ():
            if candidate.is_relative_to(locks):
                continue
            try:
                resolved = candidate.resolve()
                if (
                    not resolved.is_relative_to(resolved_root)
                    or not candidate.is_file()
                    or candidate.stat().st_mtime >= cutoff_timestamp
                ):
                    continue
                candidate.unlink()
                files += 1
            except OSError:
                continue
    return {
        "job_events": events,
        "app_setting_history": app_history,
        "workspace_setting_history": workspace_history,
        "session_setting_history": session_history,
        "files": files,
    }


def remove_abandoned_work(database: Database, paths: DataPaths) -> int:
    """Remove the folders of exports, assemblies and copies that were interrupted.

    A finished copy of a project stays in the folder it was prepared in, so a
    folder goes only when no file of the library lies in it.
    """
    removed = 0
    for folder in abandoned(paths.root):
        inside = folder.relative_to(paths.root).as_posix() + "/"
        with database.snapshot_session() as session:
            named = session.scalar(
                select(Artifact.id)
                .where(Artifact.relative_path >= inside, Artifact.relative_path < inside[:-1] + "0")
                .limit(1)
            )
        if named is None:
            shutil.rmtree(folder, ignore_errors=True)
            removed += 1
    if removed:
        logger.info("Removed %d folders that interrupted work had left behind", removed)
    return removed


def forget_deleted_text(database: Database, paths: DataPaths, days: int) -> dict[str, int]:
    """Remove texts that no project holds any more, or that outlive the project they came from."""
    days = max(RETENTION_DAYS.start, min(RETENTION_DAYS.stop - 1, int(days)))
    cutoff = utcnow() - timedelta(days=days)
    return {
        "project_copies": _empty_ended_copies(database),
        "request_receipts": delete_expired_records(database),
        "voice_previews": _remove_old_previews(database, paths, cutoff),
        "voice_preview_jobs": _empty_old_preview_jobs(database, cutoff),
    }


def _empty_jobs(database: Database, jobs: Any, payload: Any) -> int:
    """Replace the payload of the jobs a query finds, a few at a time: one can hold megabytes."""
    emptied = 0
    while True:
        with database.snapshot_session() as session:
            found = list(session.scalars(jobs.limit(10)))
        if not found:
            return emptied
        with database.immediate_session() as session:
            session.execute(
                update(Job)
                .where(Job.id.in_(found))
                .values(payload_json=payload)
                .execution_options(synchronize_session=False)
            )
        emptied += len(found)


def _empty_ended_copies(database: Database) -> int:
    """The job of a copy holds all texts of its project, and only the copying reads them.

    Its state and a repeated request need the other fields, so the job stays.
    """
    held = Job.payload_json["snapshot_zlib_b64"].as_string()
    return _empty_jobs(
        database,
        select(Job.id).where(
            Job.kind == PROJECT_COPY_JOB_KIND, Job.status.in_(_ENDED_JOB), held != ""
        ),
        func.json_set(Job.payload_json, "$.snapshot_zlib_b64", ""),
    )


def _empty_old_preview_jobs(database: Database, cutoff: Any) -> int:
    return _empty_jobs(
        database,
        select(Job.id).where(
            Job.kind == "tts.preview",
            Job.status.in_(_ENDED_JOB),
            Job.updated_at < cutoff,
            Job.payload_json["text"].as_string() != "",
        ),
        func.json_set(Job.payload_json, "$.text", "", "$.settings", func.json("{}")),
    )


def artifact_in_use(session: Session, artifact: Artifact, *, besides: Any = None) -> bool:
    """Whether anything but its own receipts names a file: a row, another file or metadata."""
    not_a_use = {
        # What it was made from, and what it cost.
        ArtifactEdge.__table__.c.child_artifact_id,
        UsageEvent.__table__.c.artifact_id,
        besides,
    }
    for table in Base.metadata.tables.values():
        for key in table.foreign_keys:
            column = key.parent
            if key.column.table is not Artifact.__table__ or column in not_a_use:
                continue
            if session.scalar(select(column).where(column == artifact.id).limit(1)) is not None:
                return True
    file_name = PurePosixPath(artifact.relative_path).name
    for document, *only in (
        (Voice.metadata_json,),
        (AppSetting.value_json,),
        (WorkspaceSetting.value_json,),
        (SessionSetting.value_json,),
        (SourceRecord.external_path,),
        (Job.payload_json, Job.status.not_in(_ENDED_JOB)),
        (Artifact.metadata_json, Artifact.id != artifact.id),
    ):
        content = type_coerce(document, Text)
        named = select(literal(1)).where(
            or_(content.contains(artifact.id), content.contains(file_name, autoescape=True)), *only
        )
        if session.scalar(named.limit(1)) is not None:
            return True
    return False


def _remove_old_previews(database: Database, paths: DataPaths, cutoff: Any) -> int:
    """Remove the sentences somebody tried a voice with, unless a voice was made of one."""
    old = select(Artifact).where(
        Artifact.role == "tts_voice_preview",
        Artifact.session_id.is_(None),
        Artifact.updated_at < cutoff,
    )
    removed, after = 0, ""
    while True:
        with database.snapshot_session() as session:
            previews = session.scalars(
                old.where(Artifact.id > after).order_by(Artifact.id).limit(100)
            ).all()
            if not previews:
                return removed
            after = previews[-1].id
            unused = [preview.id for preview in previews if not artifact_in_use(session, preview)]
        for identifier in unused:
            with database.immediate_session() as session:
                preview = session.scalar(old.where(Artifact.id == identifier))
                if preview is None or artifact_in_use(session, preview):
                    continue
                try:
                    path = paths.managed_path(preview.relative_path)
                    if path.is_symlink() or path.is_dir():
                        continue
                    path.unlink(missing_ok=True)
                except (OSError, ValueError):
                    # Windows keeps a file that is being played: the next hour takes it.
                    continue
                session.execute(delete(Artifact).where(Artifact.id == identifier))
                removed += 1
