"""The ZIPs that were made of a project's exports: a list, and removing one."""

from __future__ import annotations

import logging
from contextlib import suppress
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from pandrator.runtime import DataPaths

from ..db.models import Artifact, SourceAsset

logger = logging.getLogger(__name__)

_ZIP, _MANIFEST = "project_export_bundle", "project_export_manifest"


def _files(session: Session, project_id: str, role: str) -> list[Artifact]:
    """Also those that belong to no session any more, since their language was deleted."""
    return [
        artifact
        for artifact in session.scalars(
            select(Artifact)
            .where(Artifact.role == role, Artifact.state != "deleted")
            .order_by(Artifact.created_at.desc(), Artifact.id)
        )
        if (artifact.metadata_json or {}).get("project_id") == project_id
    ]


def project_export_files(session: Session, project_id: str) -> list[dict[str, Any]]:
    return [
        {
            "artifact_id": artifact.id,
            "created_at": artifact.created_at.isoformat(),
            "size_bytes": artifact.size_bytes or 0,
        }
        for artifact in _files(session, project_id, _ZIP)
    ]


def delete_project_export(
    session: Session, paths: DataPaths, project_id: str, artifact_id: str
) -> None:
    """Remove a ZIP and the list that was made with it. The exports in it stay."""
    archive = next(
        (file for file in _files(session, project_id, _ZIP) if file.id == artifact_id), None
    )
    if archive is None:
        raise KeyError(artifact_id)
    folder = archive.relative_path.rpartition("/")[0]
    pair = [
        archive,
        *(
            file
            for file in _files(session, project_id, _MANIFEST)
            if file.relative_path.rpartition("/")[0] == folder
        ),
    ]
    used = select(SourceAsset.id).where(SourceAsset.artifact_id.in_([file.id for file in pair]))
    if session.scalar(used.limit(1)) is not None:
        raise ValueError("This ZIP is a source in the library. Delete it there.")
    for file in pair:
        path = paths.managed_path(file.relative_path)
        try:
            path.unlink(missing_ok=True)
        except OSError as error:
            # Windows does not remove a file that somebody is downloading.
            if file is archive:
                raise ValueError("This ZIP is in use. Try again in a moment.") from error
            logger.info("Kept %s: %s", path, error)
            continue
        # Its path follows from what is in it: the same ZIP made again needs it.
        session.delete(file)
    with suppress(OSError):
        paths.managed_path(folder).rmdir()
