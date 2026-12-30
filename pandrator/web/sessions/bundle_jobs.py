"""Write a project into one file, and read it in again, as jobs."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

from pandrator.runtime import DataPaths

from ..access.session_bundle_policy import BundleExportInput, require_bundle_export_access
from ..accounts.execution_actor import current_execution_actor
from ..artifacts.artifacts import ArtifactService
from ..artifacts.stage_files import StageFiles
from ..db.database import Database
from ..db.models import SessionRecord
from ..jobs.job_inputs import artifact_job_ownership
from ..jobs.stage_progress import scaled_progress_callback
from .bundles import SessionBundleService


def run_bundle_export(
    database: Database,
    paths: DataPaths,
    artifacts: ArtifactService,
    files: StageFiles,
    session_record: Callable[[str], SessionRecord],
    payload,
    progress,
    cancel_event,
):

    session_id = str(payload.get("session_id") or "")
    if current_execution_actor.get() is None:
        record = session_record(session_id)
        destination = (
            files.session_dir(session_id) / "exports" / f"{record.storage_key}.pandrator-session"
        )
        progress(0.02, "Preparing session bundle export")
        result = SessionBundleService(database, paths).export_bundle(
            session_id,
            destination,
            include_sources=bool(payload.get("include_sources", True)),
            progress_callback=scaled_progress_callback(progress, 0.02, 0.95),
        )
        if cancel_event.is_set():
            return {}
        progress(0.97, "Registering session bundle")
        artifact = artifacts.register(
            Path(result.get("path") or destination),
            kind="bundle",
            role="session_bundle",
            session_id=session_id,
        )
        progress(1.0, "Session bundle ready")
        return {**result, "artifact_id": artifact.id}

    def publish(
        path: Path, digest: str, identities: tuple[BundleExportInput, ...]
    ) -> dict[str, Any]:
        progress(0.97, "Registering session bundle")
        if cancel_event.is_set():
            raise InterruptedError("Session bundle export was canceled.")
        prepared = replace(
            artifacts.prepare_registration(path, calculate_hash=False), content_hash=digest
        )
        if cancel_event.is_set():
            raise InterruptedError("Session bundle export was canceled.")
        with database.immediate_session() as unit:
            require_bundle_export_access(unit, session_id, inputs=identities)
            artifact = artifacts.register_in_session(
                unit,
                path,
                kind="bundle",
                role="session_bundle",
                session_id=session_id,
                _prepared=prepared,
            )
            result = {"artifact_id": artifact.id}
        return result

    progress(0.02, "Preparing session bundle export")
    try:
        result = SessionBundleService(database, paths).export_bundle(
            session_id,
            None,
            include_sources=bool(payload.get("include_sources", True)),
            progress_callback=scaled_progress_callback(progress, 0.02, 0.95),
            cancel_event=cancel_event,
            publish_callback=publish,
        )
    except InterruptedError:
        if cancel_event.is_set():
            return {}
        raise
    progress(1.0, "Session bundle ready")
    return result


def run_bundle_import(
    database: Database, paths: DataPaths, files: StageFiles, payload, progress, cancel_event
):

    if current_execution_actor.get() is None:
        _artifact, source = files.resolve_input(str(payload.get("source_artifact_id") or ""))
        with database.session() as session:
            owner = artifact_job_ownership(session, [_artifact.id], project_scoped=False)
        progress(0.02, "Preparing session bundle import")
        if cancel_event.is_set():
            return {}
        result = SessionBundleService(database, paths).import_bundle(
            source,
            name=payload.get("name"),
            workspace_id=owner.workspace_id,
            progress_callback=scaled_progress_callback(progress, 0.02, 0.98),
        )
        progress(1.0, "Session imported")
        return result

    progress(0.02, "Preparing session bundle import")
    try:
        result = SessionBundleService(database, paths).import_bundle(
            None,
            source_artifact_id=str(payload.get("source_artifact_id") or ""),
            name=payload.get("name"),
            progress_callback=scaled_progress_callback(progress, 0.02, 0.98),
            cancel_event=cancel_event,
        )
    except InterruptedError:
        if cancel_event.is_set():
            return {}
        raise
    progress(1.0, "Session imported")
    return result
