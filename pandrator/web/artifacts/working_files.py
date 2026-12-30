"""Files that Pandrator makes again when it needs them: mixed soundtracks and previews.

A soundtrack is kept at full quality, about 1 GB for an hour, so that the next export with the
same mix does not mix again. Up to 0.23.0 every one of them stayed for good, and no page showed it.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Collection
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from pandrator.runtime import DataPaths

from ..db.database import Database
from ..db.job_execution import current_job_lease
from ..db.models import Artifact, Job, SessionRecord, SourceAsset, utcnow

logger = logging.getLogger(__name__)

SOUNDTRACK = "soundtrack_master"
PREVIEWS = ("source_video_preview", "source_audio_preview", "mix_preview")
# Made for one look at the page: a minute of a waveform, or some seconds of a mix.
_PASSING = ("waveform_peaks_window", "mix_preview")
_SOUNDTRACK_DAYS = 7
_ACTIVE = ("queued", "running", "cancel_requested")


class ProjectBusy(ValueError):
    """A job of the project may be reading the files."""

    def __init__(self) -> None:
        super().__init__(
            "Something is still running in this project. Try again when it has finished."
        )


def project_is_busy(session: Session, session_id: str | None) -> bool:
    """Whether a job of the project is waiting or at work, other than the one that asks."""
    if session_id is None:
        return False
    asking = current_job_lease.get()
    return (
        session.scalar(
            select(Job.id)
            .where(
                Job.session_id == session_id,
                Job.status.in_(_ACTIVE),
                Job.id != (asking["job_id"] if asking else ""),
            )
            .limit(1)
        )
        is not None
    )


def remove_working_files(
    database: Database,
    paths: DataPaths,
    *conditions: Any,
    roles: Collection[str] = (SOUNDTRACK, *PREVIEWS),
    keep_record: bool = True,
    stop: threading.Event | None = None,
) -> int:
    """Remove such files where no job can be reading them. Returns the bytes that became free."""
    with database.snapshot_session() as session:
        found = list(
            session.scalars(
                select(Artifact.id).where(
                    Artifact.role.in_(roles),
                    Artifact.state != "deleted",
                    ~select(SourceAsset.id).where(SourceAsset.artifact_id == Artifact.id).exists(),
                    *conditions,
                )
            )
        )
    freed = 0
    for artifact_id in found:
        if stop is not None and stop.is_set():
            break
        with database.immediate_session() as session:
            artifact = session.get(Artifact, artifact_id)
            if (
                artifact is None
                or artifact.state == "deleted"
                or project_is_busy(session, artifact.session_id)
            ):
                continue
            file = paths.managed_path(artifact.relative_path)
            try:
                size = file.stat().st_size if file.is_file() else 0
                file.unlink(missing_ok=True)
            except OSError as error:
                # Windows does not remove a file that a player still has open.
                logger.info("Kept %s for now: %s", file.name, error)
                continue
            freed += size
            if not keep_record:
                session.delete(artifact)
                continue
            artifact.state = "deleted"
            artifact.updated_at = utcnow()
            artifact.metadata_json = {
                **(artifact.metadata_json or {}),
                "deleted_at": artifact.updated_at.isoformat(),
            }
    return freed


def remove_earlier_soundtracks(database: Database, paths: DataPaths, latest: Artifact) -> None:
    """Keep the last two soundtracks of a project for each way of mixing it.

    Two, since one export can need a film's sound cut to the picture and the whole of it.
    """

    def mode(details: dict[str, Any] | None) -> Any:
        return ((details or {}).get("soundtrack") or {}).get("audio_mode")

    try:
        with database.snapshot_session() as session:
            earlier = [
                artifact_id
                for artifact_id, details in session.execute(
                    select(Artifact.id, Artifact.metadata_json)
                    .where(
                        Artifact.session_id == latest.session_id,
                        Artifact.role == SOUNDTRACK,
                        Artifact.state != "deleted",
                        Artifact.id != latest.id,
                        Artifact.created_at <= latest.created_at,
                    )
                    .order_by(Artifact.created_at.desc(), Artifact.id)
                )
                if mode(details) == mode(latest.metadata_json)
            ]
        if earlier[1:]:
            remove_working_files(database, paths, Artifact.id.in_(earlier[1:]), roles=(SOUNDTRACK,))
    except Exception:
        # The export goes on; the daily pass tries again.
        logger.exception("Could not remove the earlier soundtracks")


def remove_unused_working_files(
    database: Database, paths: DataPaths, days: int, stop: threading.Event | None = None
) -> int:
    """The daily pass: soundtracks after a week, previews of projects nobody changed for longer,
    and after a day what was made for one look."""
    since_soundtrack = utcnow() - timedelta(days=_SOUNDTRACK_DAYS)
    untouched_since: datetime = utcnow() - timedelta(days=days)
    freed = remove_working_files(
        database, paths, Artifact.created_at < since_soundtrack, roles=(SOUNDTRACK,), stop=stop
    )
    freed += remove_working_files(
        database,
        paths,
        Artifact.created_at < utcnow() - timedelta(days=1),
        roles=_PASSING,
        keep_record=False,
        stop=stop,
    )
    freed += remove_working_files(
        database,
        paths,
        Artifact.created_at < untouched_since,
        or_(
            Artifact.session_id.is_(None),
            select(SessionRecord.id)
            .where(
                SessionRecord.id == Artifact.session_id,
                SessionRecord.updated_at < untouched_since,
            )
            .exists(),
        ),
        roles=PREVIEWS,
        stop=stop,
    )
    if freed:
        logger.info("Removed %.1f GB of soundtracks and previews not in use", freed / 1e9)
    return freed
