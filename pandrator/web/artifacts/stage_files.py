"""Where a stage finds its input, and where it puts what it makes."""

from __future__ import annotations

from pathlib import Path

from pandrator.runtime import DataPaths

from ..db.database import Database
from ..db.models import Artifact, SessionRecord, new_id
from .artifacts import ArtifactService


class StageFiles:
    """The folders and input files of a project's stages."""

    def __init__(self, database: Database, paths: DataPaths, artifacts: ArtifactService):
        self.database = database
        self.paths = paths
        self.artifacts = artifacts

    def session_dir(self, session_id: str) -> Path:
        with self.database.session() as session:
            record = session.get(SessionRecord, session_id)
            if record is None:
                raise ValueError(f"Session not found: {session_id}")
            path = self.paths.sessions / record.storage_key
        path.mkdir(parents=True, exist_ok=True)
        return path

    def operation_dir(self, session_id: str, stage_key: str) -> Path:
        """Allocate a unique directory so reruns never overwrite prior files."""
        path = self.session_dir(session_id) / "stage-runs" / f"{stage_key}-{new_id()}"
        path.mkdir(parents=True, exist_ok=False)
        return path

    def resolve_input(self, artifact_id: str) -> tuple[Artifact, Path]:
        artifact, path = self.artifacts.resolve(artifact_id)
        if not path.is_file():
            raise FileNotFoundError(path)
        return artifact, path
