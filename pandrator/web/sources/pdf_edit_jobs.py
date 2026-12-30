"""Apply a saved plan of edits to a PDF, as a job."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from pandrator.runtime import DataPaths
from pandrator.runtime.work_folders import WorkFolder

from ..access.pdf_edit_policy import PdfEditInput, require_pdf_edit_access
from ..accounts.execution_actor import current_execution_actor
from ..artifacts.artifacts import ArtifactService, sha256_file
from ..artifacts.stage_files import StageFiles
from ..db.database import Database
from ..db.job_execution import current_job_lease
from .pdf_editor import PdfEditPlan, apply_pdf_edit_plan
from .pdf_publication import publish_pdf_edit


def run_pdf_edits(
    database: Database,
    paths: DataPaths,
    artifacts: ArtifactService,
    files: StageFiles,
    payload,
    progress,
    cancel_event,
):

    source_id = str(payload.get("source_artifact_id") or "")
    session_id = str(payload.get("session_id") or "") or None
    captured: PdfEditInput | None = None
    if current_execution_actor.get() is not None:
        with database.snapshot_session() as unit:
            captured = require_pdf_edit_access(unit, session_id, source_id)
    if captured is not None:
        source_path = paths.managed_path(captured.relative_path)
        if not source_path.is_file():
            raise FileNotFoundError(source_path)
        source_id = captured.source_artifact_id
        session_id = captured.target_session_id
        output_dir = paths.sessions / captured.storage_key
    else:
        source_artifact, source_path = files.resolve_input(source_id)
        if source_path.suffix.lower() != ".pdf":
            raise ValueError("PDF edit jobs require a PDF source artifact.")
        source_id = source_artifact.id
        session_id = str(payload.get("session_id") or source_artifact.session_id or "") or None
        output_dir = files.session_dir(session_id) if session_id else paths.artifacts
    if source_path.suffix.lower() != ".pdf":
        raise ValueError("PDF edit jobs require a PDF source artifact.")
    output_path = output_dir / f"{source_path.stem}_edited.pdf"
    progress(0.1, "Validating PDF edit plan")
    plan = PdfEditPlan.from_value(dict(payload.get("plan") or {}))
    if cancel_event.is_set():
        return {}
    if captured is not None:
        with database.snapshot_session() as unit:
            require_pdf_edit_access(unit, session_id, source_id, expected=captured)
        lease = current_job_lease.get()
        job_id = lease["job_id"] if lease is not None else None
        lease_generation = lease["lease_generation"] if lease is not None else None
        output_dir.mkdir(parents=True, exist_ok=True)
    else:
        job_id = str(payload.get("_job_id") or "").strip() or None
        raw_generation = payload.get("_lease_generation")
        lease_generation = int(raw_generation) if raw_generation is not None else None
    source_digest = (
        (captured.content_hash or sha256_file(source_path)) if captured is not None else None
    )
    publication_kwargs: dict[str, Any] = {}
    if captured is not None:
        publication_kwargs["_expected_input"] = captured
    try:
        with WorkFolder("pdf-edit", output_dir) as directory:
            destination, manifest, provenance = apply_pdf_edit_plan(
                source_path,
                Path(directory) / output_path.name,
                plan,
                parent_artifact_id=source_id,
            )
            if captured is not None:
                source_provenance = provenance.get("source")
                if (
                    not isinstance(source_provenance, dict)
                    or source_provenance.get("sha256") != source_digest
                ):
                    raise ValueError("The PDF source changed before publication.")
            progress(0.85, "Registering edited PDF")
            if cancel_event.is_set():
                return {}
            output_artifact, manifest_artifact = publish_pdf_edit(
                database,
                paths,
                artifacts,
                destination,
                manifest,
                provenance,
                output_path,
                source_artifact_id=source_id,
                session_id=session_id,
                cancel_event=cancel_event,
                job_id=job_id,
                lease_generation=lease_generation,
                **publication_kwargs,
            )
    except InterruptedError:
        if cancel_event.is_set():
            return {}
        raise
    progress(1.0, "Edited PDF ready")
    return {
        "artifact_id": output_artifact.id,
        "manifest_artifact_id": manifest_artifact.id,
        "page_count": provenance["output"]["page_count"],
    }
