"""Delete a source of the library for good, together with its file."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from sqlalchemy import String, cast, delete, exists, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, aliased

from ..access.contracts import ProjectAction
from ..access.source_library_policy import require_source_asset_access
from ..artifacts.artifacts import VIEWS_OF_A_FILE, ArtifactService
from ..db.models import (
    Artifact,
    SessionSource,
    SessionStageSelection,
    SoundVariant,
    SourceAsset,
    SourceRecord,
    TranslationProject,
    TranslationProjectBranch,
    UploadSessionRecord,
    VoiceSample,
    utcnow,
)
from ..projects.speech_reference_models import ProjectSpeechReference
from ..settings.settings_policy import RevisionConflict
from ..settings.trash_policy import trash_days
from .managed_files import ManagedFiles, remove_managed_entry

logger = logging.getLogger(__name__)

#: What still needs the file when no project has the source attached any more.
_NEEDED_BY = (
    (VoiceSample.artifact_id, "A voice of the voice library uses this file."),
    (SoundVariant.artifact_id, "A sound of the sound library uses this file."),
    *(
        (column, "A project still uses this file.")
        for column in (
            SessionStageSelection.artifact_id,
            ProjectSpeechReference.input_artifact_id,
            TranslationProject.checkpoint_artifact_id,
            TranslationProjectBranch.source_checkpoint_artifact_id,
        )
    ),
)


class SourceInUse(ValueError):
    """The source cannot be deleted; the message says why."""


class SourceDeletion:
    def __init__(self, artifacts: ArtifactService):
        self.artifacts = artifacts
        self.database = artifacts.database
        self.paths = artifacts.paths

    def used_only_by(self, session_id: str) -> list[dict[str, Any]]:
        """The sources of a project that no other project has attached."""
        other = aliased(SessionSource)
        with self.database.snapshot_session() as session:
            rows = session.execute(
                select(SourceAsset.id, SourceAsset.display_name, SourceAsset.size_bytes)
                .where(
                    exists().where(
                        SessionSource.source_asset_id == SourceAsset.id,
                        SessionSource.session_id == session_id,
                    ),
                    ~exists().where(
                        other.source_asset_id == SourceAsset.id, other.session_id != session_id
                    ),
                )
                .order_by(SourceAsset.display_name, SourceAsset.id)
            )
            return [
                {"id": asset_id, "display_name": name, "size_bytes": size or 0}
                for asset_id, name, size in rows
            ]

    def delete(
        self, source_asset_id: str, expected_revision: int | None = None, *, trashed: bool = True
    ) -> dict[str, Any]:
        """Delete the source and its file. With ``trashed``, only one that is in the trash."""
        with self.database.immediate_session() as session:
            require_source_asset_access(session, source_asset_id, ProjectAction.PURGE)
            asset = session.get(SourceAsset, source_asset_id)
            if asset is None:
                raise KeyError(source_asset_id)
            if expected_revision is not None and asset.revision != expected_revision:
                raise RevisionConflict("The source asset changed in another client.")
            if trashed and asset.state != "trashed":
                raise SourceInUse("Move this source to the trash first.")
            artifact = session.get(Artifact, asset.artifact_id) if asset.artifact_id else None
            if artifact is not None and artifact.state == "deleted":
                artifact = None
            self._refuse_if_needed(session, asset, artifact)
            session.delete(asset)
            session.flush()
            freed = self._delete_file(session, artifact) if artifact is not None else 0
        return {"id": source_asset_id, "state": "deleted", "freed_bytes": freed}

    @staticmethod
    def _refuse_if_needed(session: Session, asset: SourceAsset, artifact: Artifact | None) -> None:
        if session.scalar(select(exists().where(SessionSource.source_asset_id == asset.id))):
            raise SourceInUse("Detach this source from its projects first.")
        if artifact is None:
            return
        for column, reason in _NEEDED_BY:
            if session.scalar(select(exists().where(column == artifact.id))):
                raise SourceInUse(reason)
        # Versions before 0.12 named the file by its path.
        name = ManagedFiles.parts(artifact.relative_path)[-1]
        if session.scalar(
            select(
                or_(
                    exists().where(
                        SourceAsset.id != asset.id,
                        or_(
                            SourceAsset.artifact_id == artifact.id,
                            SourceAsset.external_path.contains(name, autoescape=True),
                        ),
                    ),
                    exists().where(SourceRecord.external_path.contains(name, autoescape=True)),
                )
            )
        ):
            raise SourceInUse("Another source uses the same file.")

    def _delete_file(self, session: Session, artifact: Artifact) -> int:
        if artifact.role != "upload" and artifact.session_id is not None:
            # A result of a project that is still there, which only stood in the library too.
            return 0
        relative = artifact.relative_path
        info = ManagedFiles(self.paths.root).find(relative)[1]
        now = utcnow()
        self.artifacts.retire_made_from(
            session, artifact.id, now, roles=("epub_cover", *VIEWS_OF_A_FILE)
        )
        session.execute(
            delete(UploadSessionRecord).where(
                UploadSessionRecord.state == "completed",
                func.instr(cast(UploadSessionRecord.result_json, String), artifact.id) > 0,
            )
        )
        # What was made from it names it by its number only: neither its name nor its details stay.
        artifact.state = "deleted"
        artifact.metadata_json = {"deleted_at": now.isoformat()}
        artifact.updated_at = now
        session.flush()
        if artifact.session_id is None:
            try:
                with session.begin_nested():
                    session.delete(artifact)
            except IntegrityError:
                logger.debug("Kept the row of %s, which a project's history names", artifact.id)
        if info is not None:
            remove_managed_entry(self.paths.root, relative)
        return info.st_size if info is not None and info.st_nlink <= 1 else 0

    def sweep(self, now: datetime | None = None) -> int:
        """Delete the sources whose time in the trash is over. Returns the bytes that are free."""
        now = now or utcnow()
        with self.database.snapshot_session() as session:
            if trash_days(session) is None:
                return 0
            due = [
                (asset_id, revision)
                for asset_id, revision, after in session.execute(
                    select(
                        SourceAsset.id,
                        SourceAsset.revision,
                        SourceAsset.metadata_json["purge_after"].as_string(),
                    ).where(SourceAsset.state == "trashed")
                )
                if after and datetime.fromisoformat(after) <= now
            ]
        freed = 0
        for asset_id, revision in due:
            try:
                # Restored and thrown away again meanwhile, it has all its time once more.
                freed += self.delete(asset_id, revision)["freed_bytes"]
            except (KeyError, ValueError, OSError) as error:
                logger.info("Kept a source in the trash: %s", error)
        return freed
