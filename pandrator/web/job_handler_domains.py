"""Domain-specific durable job registrations."""

from __future__ import annotations

from functools import wraps
from typing import TYPE_CHECKING, Protocol

from .job_lane_kinds import DELIVERY_LANE_JOB_KINDS as DELIVERY_LANE_JOB_KINDS
from .job_lane_kinds import SESSION_BESIDE_JOB_KINDS as SESSION_BESIDE_JOB_KINDS
from .job_registry import JobHandlerRegistry, JobPayloadContract
from .jobs import JobHandler
from .projects.copy_contracts import PROJECT_COPY_JOB_KIND

if TYPE_CHECKING:
    from pandrator.runtime import DataPaths

    from .artifacts import ArtifactService
    from .database import Database


class _WorkflowInfrastructure(Protocol):
    database: Database
    paths: DataPaths
    artifacts: ArtifactService


def _late_bound(
    handlers: object,
    method_name: str,
) -> JobHandler:
    """Resolve the method at dispatch time so test/runtime overrides remain valid."""

    original = getattr(handlers, method_name)

    @wraps(original)
    def dispatch(payload, progress, cancel_event):
        return getattr(handlers, method_name)(payload, progress, cancel_event)

    return dispatch


def _bind_many(
    handlers: object,
    registrations: dict[str, str],
) -> dict[str, JobHandler]:
    return {
        kind: _late_bound(handlers, method_name)
        for kind, method_name in registrations.items()
    }


def _contracts(
    fields_by_kind: dict[str, tuple[str, ...]],
) -> dict[str, JobPayloadContract]:
    return {
        kind: JobPayloadContract(required_fields=fields)
        for kind, fields in fields_by_kind.items()
    }


def register_text_handlers(
    registry: JobHandlerRegistry,
    handlers: object,
) -> None:
    registry.register_many(
        "text",
        _bind_many(
            handlers,
            {
                "dubbing.transcribe": "transcribe",
                "dubbing.correct": "correct",
                "dubbing.translate": "translate",
                "text.optimize_tts": "optimize_tts",
                "speech.performance": "run_performance_analysis",
                "speech.prepare": "run_speech_preparation",
                "source.clean": "clean_source",
                "text.prepare": "prepare_text",
                "subtitle.evidence": "run_subtitle_evidence",
            },
        ),
        payload_contracts=_contracts(
            {
                "dubbing.transcribe": ("session_id", "source_artifact_id"),
                "dubbing.correct": ("session_id", "source_artifact_id"),
                "dubbing.translate": ("session_id", "source_artifact_id"),
                "text.optimize_tts": ("session_id", "source_artifact_id"),
                "speech.performance": ("session_id", "performance_plan_id"),
                "speech.prepare": ("session_id", "source_artifact_id"),
                "source.clean": ("session_id", "source_artifact_id"),
                "text.prepare": ("session_id", "source_artifact_id"),
                "subtitle.evidence": ("evidence_id", "session_id"),
            }
        ),
    )


def register_generation_handlers(
    registry: JobHandlerRegistry,
    handlers: object,
) -> None:
    registry.register_many(
        "generation",
        _bind_many(
            handlers,
            {
                "generation.run": "run_generation",
                "generation.repair-existing": "run_repair_existing_generation",
                "generation.repair-preview": "run_repair_preview",
                "generation.admit": "run_generation_admission",
                "generation.assemble": "assemble_generation_output",
                "audio.waveform": "generate_waveform",
                "audio.preview": "generate_audio_preview",
                "video.preview": "generate_video_preview",
                "tts.preview": "preview_tts_voice",
            },
        ),
        payload_contracts=_contracts(
            {
                "generation.run": ("generation_run_id",),
                "generation.repair-existing": ("generation_run_id", "session_id"),
                "generation.repair-preview": ("generation_run_id", "session_id"),
                "generation.admit": ("admission_id", "session_id", "speech_plan_revision_id", "active_revision_id_at_admission", "snapshot_guard", "settings_revision_guard", "request"),
                "generation.assemble": ("output_assembly_id",),
                "audio.waveform": ("source_artifact_id",),
                "audio.preview": ("source_artifact_id",),
                "video.preview": ("source_artifact_id", "source_content_hash", "preview_version"),
                "tts.preview": ("text", "settings"),
            }
        ),
    )


def register_voice_handlers(
    registry: JobHandlerRegistry,
    handlers: object,
) -> None:
    registry.register_many(
        "voice",
        _bind_many(
            handlers,
            {
                "voice.transcribe": "transcribe_voice",
                "voice.google_design": "design_google_voice",
                "voice.normalize_recording": "normalize_voice_recording",
                "voice.publish": "publish_voice",
                "voice.unpublish": "unpublish_voice",
                "rvc.model.upload": "upload_rvc_model",
                "rvc.convert": "convert_with_rvc",
                "training.xtts": "train_xtts",
            },
        ),
        payload_contracts=_contracts(
            {
                "voice.transcribe": ("voice_id", "sample_artifact_id"),
                "voice.google_design": (
                    "voice_id",
                    "service_id",
                    "model",
                    "name",
                    "prompt",
                    "language",
                    "scope_fingerprint",
                    "job_id",
                ),
                "voice.normalize_recording": (
                    "voice_id",
                    "source_artifact_id",
                ),
                "voice.publish": ("voice_id", "service_id"),
                "voice.unpublish": ("voice_id", "service_id"),
                "rvc.model.upload": (
                    "pth_artifact_id",
                    "index_artifact_id",
                ),
                "rvc.convert": ("source_artifact_id",),
                "training.xtts": ("training_id", "source_artifact_id"),
            }
        ),
    )


def register_source_handlers(
    registry: JobHandlerRegistry,
    handlers: object,
) -> None:
    registry.register_many(
        "source",
        _bind_many(
            handlers,
            {
                "source.download_url": "download_source_url",
                "source.reuse": "reuse_source",
                "source.cleaning_dispatch.prepare": "prepare_source_cleaning_dispatch",
            },
        ),
        payload_contracts=_contracts(
            {
                "source.download_url": ("session_id", "url"),
                "source.reuse": ("session_id", "artifact_id"),
                "source.cleaning_dispatch.prepare": (
                    "session_id",
                    "source_artifact_id",
                    "source_cleaning_dispatch_run_id",
                ),
            }
        ),
    )


def register_delivery_handlers(
    registry: JobHandlerRegistry,
    handlers: object,
) -> None:
    registry.register_many(
        "delivery",
        _bind_many(
            handlers,
            {
                "export.create": "export",
                "export.variant": "export_variant",
                "outputs.refresh": "refresh_outputs",
                "output.mix_preview": "preview_output_mix",
                "pdf.apply_edits": "apply_pdf_edits",
                "session.bundle.export": "export_session_bundle",
                "session.bundle.import": "import_session_bundle",
                "project.exports.bundle": "generate_project_export_bundle",
                PROJECT_COPY_JOB_KIND: "copy_current_project",
            },
        ),
        payload_contracts=_contracts(
            {
                "export.create": ("session_id",),
                "export.variant": ("session_id",),
                "outputs.refresh": (
                    "session_id",
                    "branch_id",
                    "operation_id",
                    "translation_artifact_id",
                    "speech_plan_revision_id",
                    "selection_hash",
                    "outputs",
                ),
                "output.mix_preview": (
                    "session_id",
                    "source_artifact_id",
                    "dubbing_artifact_id",
                ),
                "pdf.apply_edits": ("source_artifact_id",),
                "session.bundle.export": ("session_id",),
                "session.bundle.import": ("source_artifact_id",),
                "project.exports.bundle": ("operation_id", "project_id", "manifest_digest", "input_digest", "languages"),
                PROJECT_COPY_JOB_KIND: (
                    "copy_version", "copy_id", "source_project_id", "source_session_id",
                    "destination_workspace_id", "source_fingerprint", "snapshot_sha256",
                    "snapshot_zlib_b64",
                ),
            }
        ),
    )


def register_media_edit_handlers(
    registry: JobHandlerRegistry,
    handlers: object,
) -> None:
    registry.register_many(
        "media_edit",
        _bind_many(
            handlers,
            {
                "media_edit.propose": "media_edit_propose",
                "media_edit.render": "media_edit_render",
            },
        ),
        payload_contracts=_contracts(
            {
                "media_edit.propose": ("session_id", "revision", "instructions"),
                "media_edit.render": ("session_id", "revision", "settings"),
            }
        ),
    )


def register_project_handlers(
    registry: JobHandlerRegistry,
    handlers: object,
) -> None:
    """Queue a translation project's branch forks without holding the request."""

    from .translation_projects import TRANSLATION_PROJECT_CREATE_JOB_KIND

    registry.register(
        TRANSLATION_PROJECT_CREATE_JOB_KIND,
        _late_bound(handlers, "create_translation_project"),
        domain="projects",
        payload_contract=JobPayloadContract(
            required_fields=("session_id", "checkpoint_artifact_id", "expected_revision")
        ),
    )


def register_workflow_handlers(
    registry: JobHandlerRegistry,
    handlers: object,
) -> None:
    registry.register(
        "workflow.continue",
        _late_bound(handlers, "continue_workflow"),
        domain="workflow",
        payload_contract=JobPayloadContract(required_fields=("session_id",)),
    )


def build_workflow_handler_registry(
    handlers: _WorkflowInfrastructure,
) -> JobHandlerRegistry:
    registry = JobHandlerRegistry()
    register_text_handlers(registry, handlers)
    register_generation_handlers(registry, handlers)
    register_voice_handlers(registry, handlers)
    register_source_handlers(registry, handlers)
    register_delivery_handlers(registry, handlers)
    register_media_edit_handlers(registry, handlers)
    register_project_handlers(registry, handlers)
    register_workflow_handlers(registry, handlers)
    from .comparison_export_render import ComparisonExportContext, render_comparison_export
    from .comparison_exports import COMPARISON_EXPORT_JOB_KIND
    from .session_purge_jobs import purge_job_handlers

    database = handlers.database
    paths = handlers.paths
    comparison_context = ComparisonExportContext(
        database, paths, handlers.artifacts
    )
    registry.register(
        COMPARISON_EXPORT_JOB_KIND,
        lambda payload, progress, cancel_event: render_comparison_export(
            comparison_context, payload, progress, cancel_event
        ),
        domain="delivery",
        payload_contract=JobPayloadContract(
            required_fields=("session_id", "clips", "selection_hash")
        ),
    )
    from .scene_break_proposals import PROPOSE_JOB_KIND, run_scene_break_proposals

    # Not a method of the workflow handlers module: the maintainer's file stays untouched.
    registry.register(
        PROPOSE_JOB_KIND,
        lambda payload, progress, cancel_event: run_scene_break_proposals(
            handlers, payload, progress, cancel_event
        ),
        domain="generation",
        payload_contract=JobPayloadContract(
            required_fields=("session_id", "plan_revision_id")
        ),
    )
    registry.register_many(
        "maintenance", purge_job_handlers(database, paths),
        payload_contracts=_contracts({
            "maintenance.session_purge_preview": ("target_session_id",),
            "maintenance.session_purge": (
                "target_session_id", "expected_revision", "impact_fingerprint"
            ),
        }),
    )
    return registry
