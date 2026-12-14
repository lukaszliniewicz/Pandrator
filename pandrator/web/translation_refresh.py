"""Refresh a translation branch's outputs from its reviewed translation (S6)."""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import (
    Artifact,
    DocumentRevision,
    GenerationPlan,
    GenerationPlanRevision,
    GenerationRun,
    SpeechPlanReview,
    TranslationProjectBranch,
    TranslationProjectOperation,
)
from .review_holds import hold_overrides_cover, live_holds_for_branch
from .settings_policy import RevisionConflict
from .speech_plan_context import plan_signature, signature_matches
from .speech_plan_source import TIMING_ONLY_WARNING, revision_source_compatibility
from .translation_projects import selected_translation_artifact

REFRESH_OUTPUTS = ("dub_audio", "dub_video", "subtitles")


def translation_revision_number(
    session: Session, artifact: Artifact | None
) -> int | None:
    """The document revision number stored on a translation artifact, if any."""
    if artifact is None:
        return None
    revision_id = str((artifact.metadata_json or {}).get("revision_id") or "")
    revision = session.get(DocumentRevision, revision_id) if revision_id else None
    return int(revision.revision_number) if revision is not None else None


def speech_plan_state(
    session: Session,
    session_id: str,
    translation_artifact: Artifact | None,
) -> dict[str, Any]:
    """Report the active speech plan's review and fit for the selected translation."""
    plan = session.scalar(
        select(GenerationPlan).where(GenerationPlan.session_id == session_id)
    )
    revision_id = plan.active_revision_id if plan is not None else None
    revision = (
        session.get(GenerationPlanRevision, revision_id)
        if revision_id is not None
        else None
    )
    if (
        plan is None
        or revision is None
        or revision.plan_id != plan.id
    ):
        return {
            "revision_id": None,
            "reviewed": False,
            "matches": False,
            "compatibility": "incompatible",
            "content_signature": None,
            "warnings": [],
        }
    live_signature = plan_signature(session, revision.id)
    review = session.get(SpeechPlanReview, revision.id)
    reviewed = bool(
        review is not None
        and signature_matches(
            session, revision.id, review.content_hash, live=live_signature
        )
    )
    frozen = revision.settings_json if isinstance(revision.settings_json, dict) else {}
    compatibility = revision_source_compatibility(
        session, frozen, translation_artifact
    )
    matches = bool(frozen.get("_source_artifact_id")) and compatibility != "incompatible"
    warnings = [TIMING_ONLY_WARNING] if compatibility == "timing_only" else []
    return {
        "revision_id": revision.id,
        "reviewed": reviewed,
        "matches": matches,
        "compatibility": compatibility,
        "content_signature": live_signature,
        "warnings": warnings,
    }


def public_speech_plan(state: dict[str, Any]) -> dict[str, Any]:
    return {
        "revision_id": state.get("revision_id"),
        "reviewed": bool(state.get("reviewed")),
        "matches": bool(state.get("matches")),
    }


def refresh_selection_view(
    services: Any,
    session_id: str,
    speech_plan_revision_id: str,
) -> dict[str, Any]:
    """The generation service's own stale-only reuse selection, without writes."""
    return services.generation.preview_selection(
        session_id,
        speech_plan_revision_id=speech_plan_revision_id,
        stale_only=True,
    )


def refresh_estimate(
    services: Any, session_id: str, blocks_to_generate: int
) -> dict[str, Any] | None:
    """Estimate synthesis time for the blocks this refresh would generate."""
    if blocks_to_generate <= 0:
        return None
    from .generation_estimates import plan_time_estimate
    from .settings_identity import settings_workspace_id

    with services.database.snapshot_session() as session:
        snapshot, _settings_hash = services.workspace_settings.resolve_in_session(
            session, session_id
        )
        workspace_id = settings_workspace_id(session, session_id=session_id)
        return plan_time_estimate(
            session,
            workspace_id=workspace_id,
            settings={"tts": dict(snapshot.get("tts") or {})},
            blocks=blocks_to_generate,
        )


def stamp_refresh_output(
    database: Any,
    artifact_id: str,
    *,
    translation_id: str,
    translation_revision: int | None,
    operation_id: str,
) -> None:
    """Record the selected translation and refresh operation on one output."""
    with database.immediate_session() as session:
        artifact = session.get(Artifact, artifact_id)
        if artifact is None:
            return
        artifact.metadata_json = {
            **dict(artifact.metadata_json or {}),
            "source_translation_artifact_id": translation_id,
            "source_translation_revision": translation_revision,
            "operation_id": operation_id,
        }


def _validate_refresh_job_state(
    session: Session,
    payload: dict[str, Any],
) -> tuple[TranslationProjectBranch, Artifact, dict[str, Any]]:
    session_id = str(payload.get("session_id") or "")
    branch_id = str(payload.get("branch_id") or "")
    operation_id = str(payload.get("operation_id") or "")
    translation_id = str(payload.get("translation_artifact_id") or "")
    expected_revision_id = str(payload.get("speech_plan_revision_id") or "")
    branch = session.get(TranslationProjectBranch, branch_id)
    if branch is None or branch.session_id != session_id:
        raise RevisionConflict("The branch for this refresh is no longer available.")
    operation = session.get(TranslationProjectOperation, operation_id)
    if operation is None or operation.project_id != branch.project_id:
        raise RevisionConflict("The refresh operation is no longer available.")
    translation = selected_translation_artifact(session, branch)
    if translation is None or translation.id != translation_id:
        raise RevisionConflict(
            "The branch's selected translation moved after the refresh preview."
        )
    holds = live_holds_for_branch(session, branch_id)
    if not hold_overrides_cover(
        holds,
        payload.get("override_hold_ids"),
        payload.get("override_note"),
    ):
        labels = "; ".join(str(hold.get("label") or "") for hold in holds)
        raise RevisionConflict(
            f"A review hold is active on this branch: {labels}."
        )
    plan_state = speech_plan_state(session, session_id, translation)
    if (
        plan_state["revision_id"] != expected_revision_id
        or not plan_state["reviewed"]
        or not plan_state["matches"]
    ):
        raise RevisionConflict(
            "The reviewed speech plan changed or no longer matches the selected translation."
        )
    if plan_state["content_signature"] != payload.get("speech_plan_signature"):
        raise RevisionConflict(
            "The reviewed speech plan changed after the refresh preview."
        )
    return branch, translation, plan_state


def _export_payload_for(
    handler: Any,
    *,
    session_id: str,
    job_id: str,
    lease_generation: int,
    overrides: dict[str, Any],
    assembly_artifact_id: str,
    generation_run_id: str | None = None,
) -> dict[str, Any]:
    from .export_contract import export_uses_generated_audio
    from .workflows import WorkflowService

    workflow = WorkflowService(handler.database, handler.jobs)
    stage_settings = dict(overrides)
    if generation_run_id:
        stage_settings["generation_run_id"] = generation_run_id
    resolved = workflow.resolve_stage(
        session_id, "export", stage_settings, continuation=False
    )
    export_payload = dict(resolved.payload)
    export_payload["_job_id"] = job_id
    export_payload["_lease_generation"] = lease_generation
    settings = export_payload.get("settings")
    settings = settings if isinstance(settings, dict) else {}
    if export_uses_generated_audio(
        workflow_kind=resolved.workflow_kind, settings=settings
    ):
        export_payload["expected_assembly_artifact_id"] = assembly_artifact_id
    return export_payload


def run_refresh_outputs(
    handler: Any,
    payload: dict[str, Any],
    progress: Callable[[float, str | None], None],
    cancel_event: threading.Event,
) -> dict[str, Any]:
    """Regenerate stale blocks, assemble dub audio and make requested exports."""
    from .access.delivery_execution_policy import (
        capture_delivery_execution,
        delivery_child_scope,
    )
    from .job_execution import current_job_lease
    from .workspace import GenerationService
    from .workspace_settings import WorkspaceSettingsService

    session_id = str(payload.get("session_id") or "")
    operation_id = str(payload.get("operation_id") or "")
    translation_id = str(payload.get("translation_artifact_id") or "")
    speech_plan_revision_id = str(payload.get("speech_plan_revision_id") or "")
    selection_hash = str(payload.get("selection_hash") or "")
    outputs = list(payload.get("outputs") or [])
    lease = current_job_lease.get() or {}
    job_id = str(payload.get("_job_id") or lease.get("job_id") or "")
    raw_generation = payload.get("_lease_generation", lease.get("lease_generation"))
    if not isinstance(raw_generation, int) or raw_generation <= 0:
        raise ValueError("The refresh job lease is incomplete.")
    lease_generation = raw_generation
    if not job_id:
        raise ValueError("The refresh job is missing its work identity.")

    progress(0.01, "Checking the reviewed translation")
    with handler.database.session() as session:
        branch, translation, _plan_state = _validate_refresh_job_state(session, payload)
        translation_revision = translation_revision_number(session, translation)

    generation = GenerationService(
        handler.database,
        handler.jobs,
        WorkspaceSettingsService(handler.database),
        artifacts=handler.artifacts,
    )
    if cancel_event.is_set():
        return {}
    selection = generation.preview_selection(
        session_id,
        speech_plan_revision_id=speech_plan_revision_id,
        stale_only=True,
    )
    if selection.get("selection_hash") != selection_hash:
        raise RevisionConflict(
            "The speech plan, audio selection, or settings changed after the refresh preview."
        )
    generate_count = int(selection.get("generate_count") or 0)
    new_run_id: str | None = None
    if generate_count > 0:
        progress(0.04, "Preparing required speech blocks")
        prepared = generation.prepare_start(
            session_id,
            speech_plan_revision_id=speech_plan_revision_id,
            stale_only=True,
            expected_selection_hash=selection_hash,
            retain_speech_inputs=False,
        )
        run = None
        try:
            with handler.database.immediate_session() as session:
                run = generation.start_in_session(
                    session,
                    session_id,
                    prepared=prepared,
                    include_history=False,
                    existing_job_id=job_id,
                )
        finally:
            generation.cleanup_prepared_start(prepared)
        if not isinstance(run, dict) or not run.get("id"):
            raise RuntimeError("The refresh could not create its generation run.")
        new_run_id = str(run["id"])
        if cancel_event.is_set():
            return {}
        progress(0.08, "Generating only the blocks without reusable audio")
        generation_payload = {
            "generation_run_id": new_run_id,
            "segment_ids": list(prepared.get("requested_segment_ids") or []),
            "operation": "generate",
            "_job_id": job_id,
            "_lease_generation": lease_generation,
        }
        try:
            generated = handler.run_generation(
                generation_payload,
                lambda value, detail=None: progress(
                    0.08 + max(0.0, min(1.0, float(value))) * 0.52, detail
                ),
                cancel_event,
            )
        except Exception:
            with handler.database.immediate_session() as session:
                run_row = session.get(GenerationRun, new_run_id)
                if run_row is not None and run_row.status in {
                    "queued",
                    "running",
                    "pausing",
                    "pause_requested",
                    "cancel_requested",
                }:
                    run_row.status = "canceled" if cancel_event.is_set() else "failed"
            raise
        if cancel_event.is_set():
            return {}
        if str(generated.get("status") or "") != "completed":
            raise ValueError(
                "Refresh speech generation did not complete: "
                f"{generated.get('status') or 'unknown'}."
            )

    if cancel_event.is_set():
        return {}
    progress(0.62, "Assembling dub audio")
    prepared_assembly = generation.prepare_assembly(
        session_id,
        generation_run_id=new_run_id,
        audio_version_side="after",
    )
    with handler.database.immediate_session() as session:
        if new_run_id is None:
            from .output_assembly_lifecycle import mark_output_assemblies_stale

            mark_output_assemblies_stale(session, session_id)
        assembly = generation.create_assembly_in_session(
            session,
            session_id,
            generation_run_id=new_run_id,
            prepared=prepared_assembly,
            existing_job_id=job_id,
        )
    assembly_id = str(assembly["id"])
    assembled = handler.assemble_generation_output(
        {
            "output_assembly_id": assembly_id,
            "_job_id": job_id,
            "_lease_generation": lease_generation,
        },
        lambda value, detail=None: progress(
            0.62 + max(0.0, min(1.0, float(value))) * 0.16, detail
        ),
        cancel_event,
    )
    if cancel_event.is_set():
        return {}
    assembly_artifact_id = str((assembled or {}).get("artifact_id") or "")
    if not assembly_artifact_id:
        raise ValueError("The refresh could not assemble dub audio.")
    stamp_refresh_output(
        handler.database,
        assembly_artifact_id,
        translation_id=translation_id,
        translation_revision=translation_revision,
        operation_id=operation_id,
    )

    with handler.database.snapshot_session() as session:
        delivery = capture_delivery_execution(
            session, payload, entry="refresh_outputs"
        )

    produced: list[dict[str, Any]] = []
    if "dub_audio" in outputs:
        produced.append({"kind": "dub_audio", "artifact_id": assembly_artifact_id})

    def export(
        kind: str,
        overrides: dict[str, Any],
        start: float,
        *,
        generation_run_id: str | None = None,
    ) -> None:
        export_payload = _export_payload_for(
            handler,
            session_id=session_id,
            job_id=job_id,
            lease_generation=lease_generation,
            overrides=overrides,
            assembly_artifact_id=assembly_artifact_id,
            generation_run_id=generation_run_id,
        )
        with delivery_child_scope(delivery, "export", export_payload):
            exported = handler.export(
                export_payload,
                lambda value, detail=None: progress(
                    start + max(0.0, min(1.0, float(value))) * (0.96 - start), detail
                ),
                cancel_event,
            )
        if cancel_event.is_set():
            return
        result = exported if isinstance(exported, dict) else {}
        artifact_ids = result.get("artifact_ids")
        if not isinstance(artifact_ids, list):
            artifact_ids = (
                [result["artifact_id"]] if result.get("artifact_id") else []
            )
        if not artifact_ids:
            raise ValueError(f"The refresh produced no {kind} artifact.")
        for artifact_id in artifact_ids:
            stamp_refresh_output(
                handler.database,
                str(artifact_id),
                translation_id=translation_id,
                translation_revision=translation_revision,
                operation_id=operation_id,
            )
            produced.append({"kind": kind, "artifact_id": str(artifact_id)})

    if "dub_video" in outputs:
        export(
            "dub_video",
            {"export_mode": "media", "subtitle_text_source": "selected_artifact"},
            0.78,
            generation_run_id=new_run_id,
        )
    if "subtitles" in outputs:
        export(
            "subtitles",
            {
                "export_mode": "subtitles",
                "subtitle_mode": "translation",
                "subtitle_format": "srt",
                "subtitle_selection": "translation",
                "subtitle_text_source": "selected_artifact",
            },
            0.86,
        )
    progress(1.0, "Refresh outputs ready")
    return {
        "outputs": produced,
        "operation_id": operation_id,
        "translation_artifact_id": translation_id,
        "translation_revision": translation_revision,
        "generation_run_id": new_run_id,
        "assembly_artifact_id": assembly_artifact_id,
    }
