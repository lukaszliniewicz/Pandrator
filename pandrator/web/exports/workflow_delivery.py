"""Make the finished recording and the files that people take away."""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from pandrator.runtime import DataPaths

from ..access.assembly_execution_policy import (
    require_assembly_execution,
    require_export_assembly_job,
)
from ..access.delivery_execution_policy import (
    capture_delivery_execution,
    delivery_child_scope,
)
from ..accounts.execution_actor import current_execution_actor
from ..artifacts.artifacts import ArtifactService
from ..artifacts.stage_files import StageFiles
from ..artifacts.translation_selection_guard import require_selected_translation
from ..db.database import Database
from ..db.models import Artifact, GenerationRun, OutputAssembly, SessionRecord
from ..generation.generation_audio_version_assembly import (
    audio_version_assembly_selection,
)
from ..jobs.stage_progress import scaled_progress_callback
from ..jobs.workflow_output_context import OutputWorkflowContext
from ..settings.workspace_settings import WorkspaceSettingsService
from ..sounds.sound_workflow_outputs import finish_sound_assembly
from ..subtitles.export_contract import export_requires_generation_assembly
from .delivery_runtime import DeliveryRuntime
from .output_assembly import (
    find_current_recordings_assembly,
    find_matching_output_assembly,
)
from .workflow_export import export as _export
from .workflow_output_assembly import assemble_generation_output

if TYPE_CHECKING:
    from ..sounds.sound_mix_service import SoundMixService


class WorkflowDelivery:
    """Joining, sounds and export of one project."""

    def __init__(
        self,
        database: Database,
        paths: DataPaths,
        artifacts: ArtifactService,
        files: StageFiles,
        sound_mixes: SoundMixService,
        session_record: Callable[[str], SessionRecord],
    ):
        self.database = database
        self.paths = paths
        self.artifacts = artifacts
        self.files = files
        self.sound_mixes = sound_mixes
        self.session_record = session_record

    def context(self) -> OutputWorkflowContext:
        return OutputWorkflowContext(
            database=self.database,
            paths=self.paths,
            artifacts=self.artifacts,
            _resolve_input=self.files.resolve_input,
            _session_dir=self.files.session_dir,
            _session_record=self.session_record,
            _operation_dir=self.files.operation_dir,
            _render_sound_mix=self.sound_mixes.render_for_artifact,
        )

    def assemble(self, payload, progress, cancel_event):
        """Assemble the current selected takes in plan order into an immutable artifact."""

        context = self.context()
        result = assemble_generation_output(context, payload, progress, cancel_event)
        if result.get("artifact_id"):
            with self.database.snapshot_session() as session:
                proof = require_assembly_execution(session, payload)
                # Inline exports apply sounds afterward with their frozen delivery
                # settings. Keep their assembly as reusable clean speech.
                if proof.job_kind in {"export.variant", "workflow.continue"}:
                    return result
                session_record = session.get(SessionRecord, proof.session_id)
                assembly = session.get(OutputAssembly, proof.assembly_id)
                assembly_settings = (
                    assembly.settings_json
                    if assembly is not None and isinstance(assembly.settings_json, dict)
                    else {}
                )
                # Sound mixing is an optional audiobook finalization step. The
                # choice lives outside the clean-audio snapshot/hash so changing
                # it does not invalidate reusable speech assemblies.
                if (
                    session_record is None
                    or session_record.workflow_kind != "audiobook"
                    or result.get("outdated")
                    or assembly_settings.get("include_sounds", True) is False
                ):
                    return result

            context = DeliveryRuntime(
                context, proof, cancel_event, assembly_payload=payload
            ).input_context()
        return finish_sound_assembly(context, result, payload, progress, cancel_event)

    def ensure_assembly(
        self,
        *,
        session_id: str,
        generation_run_id: str,
        resolved_settings_snapshot: dict[str, Any],
        audio_version_side: str = "after",
        progress,
        cancel_event: threading.Event,
    ) -> str | None:
        """Reuse or synchronously build the exact assembly required by an export plan.

        Without a run it is the assembly of the recordings chosen now.
        """

        cached_artifact_id = None
        assembly_id = None
        with self.database.immediate_session() as session:
            parent_job_id = require_export_assembly_job(session, session_id)
            run = session.get(GenerationRun, generation_run_id) if generation_run_id else None
            if generation_run_id and (run is None or run.session_id != session_id):
                raise ValueError("The selected generation run does not belong to this session.")
            if run is None:
                tts_settings = WorkspaceSettingsService(self.database).resolve_in_session(
                    session, session_id, ["tts"]
                )[0]["tts"]
                existing, assembly_snapshot, settings_hash, plan_revision_id = (
                    find_current_recordings_assembly(
                        session,
                        session_id=session_id,
                        resolved_settings_snapshot=resolved_settings_snapshot,
                        tts_settings=tts_settings,
                    )
                )
            else:
                if run.status != "completed" and run.audio_version_json is None:
                    raise ValueError("Only a completed generation run can be exported.")
                plan_revision_id = run.plan_revision_id
                existing, assembly_snapshot, settings_hash = find_matching_output_assembly(
                    session,
                    session_id=session_id,
                    run=run,
                    resolved_settings_snapshot=resolved_settings_snapshot,
                    audio_version_side=audio_version_side,
                )
            if existing is not None and existing.artifact_id:
                output = resolved_settings_snapshot.get("output", {})
                record = session.get(SessionRecord, session_id)
                book_timing = (
                    output.get("export_mode") in {"video_book", "subtitles"}
                    and record is not None
                    and record.workflow_kind == "audiobook"
                )
                artifact = session.get(Artifact, existing.artifact_id)
                if not book_timing or (
                    artifact is not None and (artifact.metadata_json or {}).get("audio_timeline")
                ):
                    cached_artifact_id = existing.artifact_id
            if cached_artifact_id is None:
                selection, _rows = audio_version_assembly_selection(
                    session,
                    session_id,
                    run,
                    audio_version_side,
                )
                assembly = OutputAssembly(
                    session_id=session_id,
                    generation_run_id=run.id if run else None,
                    job_id=parent_job_id,
                    status="queued",
                    settings_json={
                        "resolved": assembly_snapshot,
                        "plan_revision_id": plan_revision_id,
                        **(selection or {}),
                    },
                    settings_hash=settings_hash,
                )
                session.add(assembly)
                session.flush()
                assembly_id = assembly.id
        if cached_artifact_id is not None:
            progress(0.68, "Using the audio that was assembled before")
            return cached_artifact_id
        assert assembly_id is not None
        result = self.assemble(
            {"output_assembly_id": assembly_id},
            scaled_progress_callback(progress, 0.0, 0.68),
            cancel_event,
        )
        if cancel_event.is_set():
            return None
        artifact_id = str((result or {}).get("artifact_id") or "")
        if not artifact_id:
            raise ValueError("The selected recordings could not be assembled for export.")
        if not generation_run_id:
            with self.database.session() as session:
                state = session.scalar(select(Artifact.state).where(Artifact.id == artifact_id))
            if state != "current":
                raise ValueError(
                    "The recordings were changed while this file was being made. Export again."
                )
        return artifact_id

    def export_variant(self, payload, progress, cancel_event):
        """Assemble the chosen recordings when needed, then export once."""

        with self.database.snapshot_session() as session:
            delivery = capture_delivery_execution(session, payload, entry="export_variant")
        settings = dict(payload.get("settings") or {})
        generation_run_id = str(settings.get("generation_run_id") or "").strip()
        resolved_snapshot = payload.get("resolved_settings_snapshot")
        resolved_snapshot = resolved_snapshot if isinstance(resolved_snapshot, dict) else {}
        record = self.session_record(str(payload.get("session_id") or ""))
        needs_assembly = export_requires_generation_assembly(
            workflow_kind=record.workflow_kind,
            settings=settings,
        )
        pinned_assembly_artifact_id = None
        if needs_assembly:
            pinned_assembly_artifact_id = self.ensure_assembly(
                session_id=record.id,
                generation_run_id=generation_run_id,
                resolved_settings_snapshot=resolved_snapshot,
                audio_version_side=str(settings.get("audio_version_side") or "after"),
                progress=progress,
                cancel_event=cancel_event,
            )
            if cancel_event.is_set():
                return {}
            export_progress = scaled_progress_callback(progress, 0.7, 1.0)
        else:
            export_progress = progress
        # A run's assembly is found again by its run; the current recordings have none,
        # so the export is bound to the file by its ID, as a planned export is.
        binding = (
            "pinned_assembly_artifact_id" if generation_run_id else "expected_assembly_artifact_id"
        )
        export_payload = (
            {
                **payload,
                "resolved_settings_snapshot": resolved_snapshot,
                binding: pinned_assembly_artifact_id,
            }
            if pinned_assembly_artifact_id
            else payload
        )
        with delivery_child_scope(delivery, "export", export_payload):
            return self.export(export_payload, export_progress, cancel_event)

    def export(self, payload, progress, cancel_event):
        """Create immutable, managed exports from the explicitly selected inputs."""

        with self.database.snapshot_session() as session:
            delivery = capture_delivery_execution(session, payload, entry="export")
        context = self.context()
        # Captured anonymous jobs are confined to the original legacy workspace
        # and have no actor record. Keep those trusted adapters on their existing
        # IO path; authenticated workers use the scoped delivery fences below.
        publication_guard: Any = None
        translation_pin = payload.get("refresh_translation_pin")
        if (
            isinstance(translation_pin, dict)
            and translation_pin.get("branch_id")
            and translation_pin.get("translation_artifact_id")
        ):
            branch_id = str(translation_pin["branch_id"])
            expected_translation = str(translation_pin["translation_artifact_id"])

            def _publication_guard(session, _branch=branch_id, _expected=expected_translation):
                require_selected_translation(session, _branch, _expected)

            publication_guard = _publication_guard

        if delivery.job_id is None or current_execution_actor.get() is None:
            return _export(context, payload, progress, cancel_event)
        with DeliveryRuntime(
            context,
            delivery,
            cancel_event,
            publication_guard=publication_guard,
        ) as scoped:
            return _export(scoped, payload, progress, cancel_event)
