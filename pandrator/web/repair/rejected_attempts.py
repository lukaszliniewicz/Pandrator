"""Clear what repairs that were not accepted left in the library.

Every attempt of a timing repair is a version of the speech plan with a run of its own. One
that is not accepted keeps its place in the history of repairs, with its outcome, and a pass
that goes on later finds by it where to begin. Its passages, recordings and settings are read
by nobody, and a film can have hundreds of attempts.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import Select, delete, exists, func, or_, select
from sqlalchemy.orm import Session, aliased

from pandrator.logic.dubbing.repair_markers import EARLY_REPAIR_REASON, REGROUP_REASON
from pandrator.runtime import DataPaths

from ..db import models as m
from ..db.batches import in_batches
from ..db.database import Database
from ..db.packed_json import without_packed
from ..sounds.sound_project_models import ProjectSoundPlan

logger = logging.getLogger(__name__)

_REPAIRS = (EARLY_REPAIR_REASON, REGROUP_REASON)
_ENDED_JOB = ("succeeded", "failed", "canceled", "interrupted")


def clear_rejected_attempts(
    database: Database, paths: DataPaths, days: int, stop: threading.Event | None = None
) -> int:
    """Clear the attempts that ended longer ago than history is kept; returns how many."""
    stop = stop or threading.Event()
    statement = _rejected(m.utcnow() - timedelta(days=days))
    with database.snapshot_session() as session:
        attempts = list(session.scalars(statement))
    cleared = 0
    for revision_id in attempts:
        # Each has a short transaction of its own, and others come in between.
        if stop.wait(0.02):
            break
        with database.immediate_session() as session:
            revision = session.scalar(statement.where(m.GenerationPlanRevision.id == revision_id))
            files = _clear(session, paths, revision_id) if revision else None
        if files is not None:
            cleared += 1
            for file in files:
                _remove(file)
    if cleared:
        logger.info("Cleared %d repair attempts that were not accepted", cleared)
    return cleared


def _rejected(before: datetime) -> Select[Any]:
    """Attempts without a use: neither accepted, nor under way, nor the start of anything."""
    revision, run, other = m.GenerationPlanRevision, m.GenerationRun, aliased(m.GenerationRun)
    lists = m.generation_revision_blocks_table
    later = aliased(revision)
    return (
        select(revision.id)
        .join(m.GenerationPlan, m.GenerationPlan.id == revision.plan_id)
        .where(
            revision.operation_json["reason"].as_string().in_(_REPAIRS),
            func.coalesce(revision.operation_json["repair_status"].as_string(), "") != "applied",
            revision.created_at < before,
            func.coalesce(m.GenerationPlan.active_revision_id, "") != revision.id,
            exists().where(lists.c.revision_id == revision.id),
            ~exists().where(later.parent_revision_id == revision.id),
            ~exists().where(m.SpeechPlanReview.revision_id == revision.id),
            ~exists().where(m.PerformancePlan.plan_revision_id == revision.id),
            ~exists().where(ProjectSoundPlan.speech_plan_revision_id == revision.id),
            ~exists().where(
                run.plan_revision_id == revision.id,
                or_(
                    exists().where(m.Job.id == run.job_id, m.Job.status.not_in(_ENDED_JOB)),
                    exists().where(m.OutputAssembly.generation_run_id == run.id),
                    exists().where(
                        or_(
                            other.source_generation_run_id == run.id,
                            other.output_generation_run_id == run.id,
                        ),
                        other.id != run.id,
                    ),
                ),
            ),
        )
        .order_by(revision.created_at)
    )


def _clear(session: Session, paths: DataPaths, revision_id: str) -> list[Path]:
    runs = list(
        session.scalars(
            select(m.GenerationRun).where(m.GenerationRun.plan_revision_id == revision_id)
        )
    )
    take, listed = m.AudioTake, m.generation_run_takes_table
    own_takes = take.generation_run_id.in_([run.id for run in runs])
    used = exists().where(
        listed.c.take_id == take.id, listed.c.run_id.not_in([run.id for run in runs])
    )
    audio = set(session.scalars(select(take.artifact_id).where(own_takes, ~used)))
    session.execute(
        delete(take).where(own_takes, ~used).execution_options(synchronize_session=False)
    )
    lists, blocks = m.generation_revision_blocks_table, m.generation_blocks_table
    elsewhere = lists.alias()
    here = select(lists.c.block_id).where(lists.c.revision_id == revision_id)
    session.execute(
        delete(blocks).where(
            blocks.c.id.in_(here),
            ~exists().where(
                elsewhere.c.block_id == blocks.c.id, elsewhere.c.revision_id != revision_id
            ),
            ~exists().where(take.generation_segment_id == blocks.c.id),
        )
    )
    session.execute(delete(lists).where(lists.c.revision_id == revision_id))
    for run in runs:
        run.settings_snapshot_json = without_packed(run.settings_snapshot_json)
    revision = session.get_one(m.GenerationPlanRevision, revision_id)
    revision.settings_json = without_packed(revision.settings_json)
    return _retire_unused(session, paths, {item for item in audio if item})


def _retire_unused(session: Session, paths: DataPaths, artifact_ids: Iterable[str]) -> list[Path]:
    """Mark the recordings that nothing else uses as deleted; returns their files."""
    unused: dict[str, m.Artifact] = {}
    for group in in_batches(sorted(artifact_ids)):
        for artifact in session.scalars(
            select(m.Artifact).where(
                m.Artifact.id.in_(group),
                m.Artifact.state != "deleted",
                ~exists().where(m.AudioTake.artifact_id == m.Artifact.id),
            )
        ):
            if not _named(session, artifact.id):
                unused[artifact.id] = artifact
    files = []
    for artifact in unused.values():
        made_from_it = session.scalars(
            select(m.ArtifactEdge.child_artifact_id)
            .join(m.Artifact, m.Artifact.id == m.ArtifactEdge.child_artifact_id)
            .where(m.ArtifactEdge.parent_artifact_id == artifact.id, m.Artifact.state != "deleted")
        )
        if any(child not in unused for child in made_from_it):
            continue
        artifact.state = "deleted"
        artifact.metadata_json = {"deleted_at": m.utcnow().isoformat()}
        files.append(paths.managed_path(artifact.relative_path))
    return files


def _named(session: Session, artifact_id: str) -> bool:
    """Whether a row refers to a file, other than the receipt of what it cost and its edges."""
    receipts = (m.ArtifactEdge.__table__, m.UsageEvent.__table__)
    return any(
        session.scalar(select(key.parent).where(key.parent == artifact_id).limit(1)) is not None
        for table in m.Base.metadata.tables.values()
        if table not in receipts
        for key in table.foreign_keys
        if key.column.table is m.Artifact.__table__
    )


def _remove(file: Path) -> None:
    try:
        file.unlink(missing_ok=True)
    except OSError:
        # Somebody listens to it. The database is what counts.
        logger.warning("Could not remove the recording of a repair attempt: %s", file.name)
