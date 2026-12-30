"""Sounds somebody discarded. A piece of music of some minutes takes 100 MB."""

from __future__ import annotations

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from pandrator.runtime import DataPaths

from ..db.database import Database
from ..db.maintenance import artifact_in_use
from ..db.models import Artifact, SoundVariant
from .sound_project_models import ProjectSoundCue

# No version of a project's sounds may use it, also not an earlier one.
_DISCARDED = select(SoundVariant).where(
    SoundVariant.state == "discarded",
    SoundVariant.item_id.is_(None),
    ~select(ProjectSoundCue.id).where(ProjectSoundCue.variant_id == SoundVariant.id).exists(),
)


def remove_discarded_sounds(database: Database, paths: DataPaths) -> int:
    with database.snapshot_session() as session:
        found = [variant.id for variant in session.scalars(_DISCARDED)]
    removed = 0
    for variant_id in found:
        with database.immediate_session() as session:
            variant = session.scalar(_DISCARDED.where(SoundVariant.id == variant_id))
            if variant is not None and _remove_file(session, paths, variant):
                session.delete(variant)
                session.flush()
                if variant.artifact_id is not None:
                    session.execute(delete(Artifact).where(Artifact.id == variant.artifact_id))
                removed += 1
    return removed


def _remove_file(session: Session, paths: DataPaths, variant: SoundVariant) -> bool:
    artifact = session.get(Artifact, variant.artifact_id) if variant.artifact_id else None
    if artifact is None:
        return True
    shared = select(SoundVariant.id).where(
        SoundVariant.artifact_id == artifact.id, SoundVariant.id != variant.id
    )
    if session.scalar(shared.limit(1)) is not None or artifact_in_use(
        session, artifact, besides=SoundVariant.__table__.c.artifact_id
    ):
        return False
    try:
        paths.managed_path(artifact.relative_path).unlink(missing_ok=True)
    except (OSError, ValueError):
        # Windows keeps a file that is being played: the next hour takes it.
        return False
    return True
