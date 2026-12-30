"""Run what is missing or stale before a stage, then the stage itself."""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from sqlalchemy import select

from pandrator.logic.dubbing.languages import (
    require_distinct_translation_languages,
    translation_source_language_from_settings,
)

from ..access.delivery_execution_policy import (
    capture_delivery_execution,
    delivery_child_scope,
    require_delivery_execution,
)
from ..access.source_preparation_policy import source_processing_child_scope
from ..artifacts.artifact_selection import selected_artifacts
from ..db.database import Database
from ..db.models import (
    Artifact,
    GenerationPlan,
    MediaEditPlan,
    MediaEditPlanRevision,
    OutcomePlan,
    SessionRecord,
)
from ..exports.delivery_runtime import DeliveryRuntime
from ..exports.workflow_delivery import WorkflowDelivery
from ..jobs.workflow_generation_protocols import Progress
from ..jobs.workflow_inputs import workflow_transformations
from ..jobs.workflow_output_context import OutputWorkflowContext, output_access_options
from ..settings.outcome_plans import apply_outcome_to_settings, resolve_workflow_inputs
from ..settings.settings_policy import RevisionConflict
from ..settings.workflow_stage_types import (
    StageDefinition,
    stage_key_from_input,
    stage_settings_from_input,
)
from ..settings.workflow_stages import (
    AUDIOBOOK_STAGES,
    DUBBING_STAGES,
    MEDIA_EDIT_STAGES,
    matches_active_media_edit_revision,
)
from ..subtitles.export_contract import (
    export_requires_generation_assembly,
    export_uses_generated_audio,
)
from .finished_stages import FinishedStages
from .workflow_prerequisites import WorkflowPrerequisiteService, _settings_hash

if TYPE_CHECKING:
    from ..access.delivery_execution_policy import DeliveryExecutionProof

_WEIGHTS = {
    "clean_source": 0.12,
    "transcribe": 0.18,
    "correct": 0.10,
    "translate": 0.10,
    "optimize_tts": 0.10,
    "prepare_text": 0.05,
    # Speech synthesis is normally the dominant part of this action.
    "generate_audio": 0.65,
    "export": 0.10,
}
_AGENT_RUN_KINDS = {
    "correct": "correction",
    "translate": "translation",
    "optimize_tts": "tts_optimization",
}


class GenerateAudio(Protocol):
    def __call__(
        self,
        payload: dict[str, Any],
        progress: Progress,
        cancel_event: threading.Event,
        *,
        resolved_snapshot: dict[str, Any] | None = None,
        job_id: str | None = None,
    ) -> dict[str, Any]: ...


@dataclass
class _Request:
    """What one continuation was asked for, and what it has done so far."""

    payload: dict[str, Any]
    delivery: DeliveryExecutionProof
    context: OutputWorkflowContext
    record: SessionRecord
    target_key: str
    expected_speech_revision: str
    transformations: dict[str, Any]
    input_choices: dict[str, Any]
    stage_settings: dict[str, Any]
    direct_settings: dict[str, Any]
    reuse_stages: set[str]
    rerun_stages: set[str]
    finished: FinishedStages

    @property
    def access(self):
        return output_access_options(self.context)


@dataclass(frozen=True)
class _StageRun:
    """One stage that has to run: with what, and on what."""

    stage: StageDefinition
    job_kind: str
    settings: dict[str, Any]
    source: Artifact | None
    assembles_first: bool


class WorkflowContinuation:
    """The job behind the buttons that make everything up to a stage."""

    def __init__(
        self,
        database: Database,
        prerequisites: WorkflowPrerequisiteService,
        delivery: WorkflowDelivery,
        handlers: Mapping[str, Any],
        generate_audio: GenerateAudio,
        redact: Callable[[Any], Any],
    ):
        self.database = database
        self.prerequisites = prerequisites
        self.delivery = delivery
        self.handlers = handlers
        self.generate_audio = generate_audio
        self.redact = redact

    def run(
        self, payload: dict[str, Any], progress: Progress, cancel_event: threading.Event
    ) -> dict[str, Any]:
        """Run only missing/stale included prerequisites, then the requested outcome stage."""
        request = self._read(payload, cancel_event)
        stages = self._stages_to_run(request)
        weights = [_WEIGHTS.get(item.key, 0.08) for item in stages]
        total = sum(weights) or 1.0
        done = 0.0
        finished = request.finished
        for stage, weight in zip(stages, weights, strict=True):
            if cancel_event.is_set():
                return {"artifacts": finished.results}
            run = self._prepare(request, stage)
            start, width = done / total, weight / total
            done += weight
            made_from = _made_from(run) if run is not None else {}
            if run is None or finished.still_stands(request.record.id, stage.key, made_from):
                finished.take_over(stage.key)
                progress(min(0.99, done / total), f"{stage.title}: already done")
                continue

            def stage_progress(value, detail=None, start=start, width=width):
                progress(
                    min(0.99, start + max(0.0, min(1.0, float(value))) * width),
                    detail,
                )

            result = self._run(request, run, stage_progress, cancel_event)
            if result:
                finished.add(stage.key, result, made_from)
            if request.expected_speech_revision and stage.key == "prepare_text":
                # Segment narration stores a new plan revision; later stages of
                # this same continuation guard on the revision it stored.
                # Not the plan's active one by now: an edit made meanwhile must
                # still stop this continuation.
                request.expected_speech_revision = str(
                    (result or {}).get("generation_plan_revision_id")
                    or request.expected_speech_revision
                )
            if stage.key == "generate_audio" and str((result or {}).get("status") or "") in {
                "paused",
                "canceled",
            }:
                return {"artifacts": finished.results, "target_stage": request.target_key}
        progress(1.0, "Workflow continuation finished")
        return {"artifacts": finished.results, "target_stage": request.target_key}

    def _read(self, payload: dict[str, Any], cancel_event: threading.Event) -> _Request:
        with self.database.snapshot_session() as session:
            delivery = capture_delivery_execution(session, payload, entry="continue_workflow")
        context = DeliveryRuntime(self.delivery.context(), delivery, cancel_event).input_context()
        session_id = str(payload.get("session_id") or "")
        finished = FinishedStages.of(self.database, payload, self.redact)
        expected = str(payload.get("speech_plan_revision_id") or "")
        if expected:
            # A stage that this job has finished stored the plan it goes on with.
            expected = finished.speech_plan_revision() or expected
            with self.database.session() as session:
                require_delivery_execution(session, delivery)
                plan = session.scalar(
                    select(GenerationPlan).where(GenerationPlan.session_id == session_id)
                )
                if plan is None or plan.active_revision_id != expected:
                    raise RevisionConflict(
                        "The speech plan changed after this workflow was queued. Review the current revision and start again."
                    )
        record = context._session_record(session_id)
        with self.database.session() as session:
            require_delivery_execution(session, delivery)
            outcome = session.scalar(
                select(OutcomePlan).where(OutcomePlan.session_id == session_id)
            )
            outcome_value = dict(outcome.value_json or {}) if outcome else {}
            transformations = workflow_transformations(session, session_id, outcome, self.database)
        stage_settings = payload.get("stage_settings")
        direct_settings = payload.get("settings")
        return _Request(
            payload=payload,
            delivery=delivery,
            context=context,
            record=record,
            # A continuation queued by an earlier release may still name a stage
            # by a retired key.
            target_key=stage_key_from_input(str(payload.get("target_stage") or "generate_audio")),
            expected_speech_revision=expected,
            transformations=transformations,
            input_choices=resolve_workflow_inputs(record, outcome_value),
            stage_settings=(
                stage_settings_from_input(stage_settings)
                if isinstance(stage_settings, dict)
                else {}
            ),
            direct_settings=direct_settings if isinstance(direct_settings, dict) else {},
            reuse_stages=_stage_keys(payload.get("reuse_stages")),
            rerun_stages=_stage_keys(payload.get("rerun_stages")),
            finished=finished,
        )

    def _stages_to_run(self, request: _Request) -> list[StageDefinition]:
        """The stages up to the target that this project includes or needs."""
        record, target_key = request.record, request.target_key
        definitions = (
            AUDIOBOOK_STAGES
            if record.workflow_kind == "audiobook"
            else MEDIA_EDIT_STAGES
            if record.workflow_kind == "media_edit"
            else DUBBING_STAGES
        )
        is_srt_source = record.workflow_kind != "audiobook" and self._starts_from_captions(request)
        if is_srt_source:
            definitions = tuple(item for item in definitions if item.key != "transcribe")
        target_index = next(
            (index for index, item in enumerate(definitions) if item.key == target_key),
            None,
        )
        if target_index is None:
            raise ValueError(f"Unknown continuation stage: {target_key}")
        required = self.prerequisites._continuation_required_stages(
            record.workflow_kind,
            target_key,
            is_srt_source,
            request.input_choices,
            request.transformations,
        )
        if record.workflow_kind == "media_edit" and target_key not in {"transcribe", "edit_media"}:
            rendered = self.prerequisites._latest_stage_input(
                record.id, ("media_edit_subtitles",), **request.access
            )
            if not _matches_active_media_edit(self.database, record.id, rendered):
                raise ValueError(
                    "Review and render the media edit before running downstream stages."
                )
        keys = self.prerequisites._continuation_stage_keys(
            set(record.included_stages_json or []), required
        )
        needs_speech = target_key != "export" or _export_needs_speech(request)
        return [
            item
            for item in definitions[: target_index + 1]
            if item.executable
            and item.job_kind
            and item.key in keys
            and (needs_speech or item.key not in {"generate_audio", "optimize_tts"})
        ]

    def _starts_from_captions(self, request: _Request) -> bool:
        upload = self.prerequisites._latest_stage_input(
            request.record.id, ("upload",), **request.access
        )
        if upload is None:
            return False
        name = str((upload.metadata_json or {}).get("original_filename") or upload.relative_path)
        return name.lower().endswith((".srt", ".vtt"))

    def _prepare(self, request: _Request, stage: StageDefinition) -> _StageRun | None:
        """The input and settings of a stage, or nothing when its result can stay."""
        with self.database.snapshot_session() as session:
            require_delivery_execution(session, request.delivery)
        record = request.record
        own = request.stage_settings.get(stage.key)
        settings: dict[str, Any] = dict(own) if isinstance(own, dict) else {}
        if stage.key == request.target_key:
            settings = {**settings, **request.direct_settings}
        apply_outcome_to_settings(stage.key, settings, request.transformations)
        assembles_first = stage.key == "export" and export_requires_generation_assembly(
            workflow_kind=record.workflow_kind,
            settings=settings,
        )
        with self.database.session() as session:
            require_delivery_execution(session, request.delivery)
            existing = (
                selected_artifacts(session, record.id).get(stage.key) if stage.output_role else None
            )
        source = self._input_of(request, stage, settings)
        reusable = (
            existing is not None
            and stage.key != request.target_key
            and stage.key not in request.rerun_stages
        )
        if stage.prerequisite_roles and source is None and not assembles_first:
            if reusable:
                # Captions imported without a recording, for example: there
                # is nothing to make them from again.
                return None
            raise ValueError(f"Stage '{stage.key}' is missing a required input artifact.")
        if reusable:
            if stage.key in request.reuse_stages:
                # The caller explicitly chose to keep the current artifact
                # even though settings or source lineage changed. This is
                # meaningful only for prerequisites; the target stage is
                # always run by the continuation request.
                return None
            freshness = self.prerequisites._continuation_freshness(
                record.id, stage.key, settings, existing, source
            )
            if freshness["settings_match"] and freshness["source_match"]:
                return None
        if stage.key == "translate":
            require_distinct_translation_languages(
                translation_source_language_from_settings(settings, record.source_language),
                str(settings.get("target_language") or record.target_language or ""),
            )
        if stage.job_kind is None:
            raise RuntimeError("An executable continuation stage requires a job kind.")
        return _StageRun(stage, stage.job_kind, settings, source, assembles_first)

    def _input_of(
        self, request: _Request, stage: StageDefinition, settings: dict[str, Any]
    ) -> Artifact | None:
        roles = self.prerequisites._continuation_input_roles(
            stage.key,
            stage.prerequisite_roles,
            request.record.workflow_kind,
            request.input_choices,
            request.transformations,
        )
        requested = (
            str(settings.get("source_artifact_id") or "") if stage.key == "translate" else ""
        )
        source = self.prerequisites._requested_translation_input(
            request.record.id, requested, **request.access
        )
        if source is not None:
            return source
        return self.prerequisites._latest_stage_input(request.record.id, roles, **request.access)

    def _run(
        self,
        request: _Request,
        run: _StageRun,
        progress: Progress,
        cancel_event: threading.Event,
    ) -> dict[str, Any] | None:
        payload = _stage_payload(request, run)
        if run.stage.key == "generate_audio":
            # The audio stage has no handler of its own: it runs as
            # reviewable generation inside this continuation.
            return self.generate_audio(
                payload,
                progress,
                cancel_event,
                resolved_snapshot=request.payload.get("resolved_settings_snapshot"),
                job_id=str(request.payload.get("_job_id") or "") or None,
            )
        handler = self.handlers[run.job_kind]
        if run.stage.key == "export":
            entry = "export_variant" if run.assembles_first else "export"
            with delivery_child_scope(request.delivery, entry, payload):
                if run.assembles_first:
                    return self.delivery.export_variant(payload, progress, cancel_event)
                return handler(payload, progress, cancel_event)
        if run.job_kind in {"source.clean", "text.prepare", "text.optimize_tts"}:
            with source_processing_child_scope(request.delivery, run.job_kind, payload):
                return handler(payload, progress, cancel_event)
        return handler(payload, progress, cancel_event)


def _made_from(run: _StageRun) -> dict[str, Any]:
    return {
        "source_artifact_id": run.source.id if run.source else None,
        "settings_hash": _settings_hash(run.settings),
    }


def _stage_keys(values: Any) -> set[str]:
    return {stage_key_from_input(str(value)) for value in (values or []) if str(value)}


def _export_needs_speech(request: _Request) -> bool:
    settings: dict[str, Any] = {}
    snapshot = request.payload.get("resolved_settings_snapshot")
    if isinstance(snapshot, dict):
        settings.update(
            {key: value for key, value in snapshot.items() if not isinstance(value, dict)}
        )
        if isinstance(snapshot.get("output"), dict):
            settings.update(snapshot["output"])
    # The flat values are the effective ones: the plan and the export
    # read them, saved settings with this run's own over them.
    settings.update(request.direct_settings)
    try:
        return export_uses_generated_audio(
            workflow_kind=str(request.record.workflow_kind or "voiceover"),
            settings=settings,
        )
    except ValueError:
        # An unset audio mode never skips speech generation by itself.
        return True


def _stage_payload(request: _Request, run: _StageRun) -> dict[str, Any]:
    payload, key = request.payload, run.stage.key
    result: dict[str, Any] = {
        "session_id": request.record.id,
        "source_artifact_id": run.source.id if run.source else None,
        "settings": run.settings,
    }
    # Trusted direct callers omit both worker fields. A real queued
    # continuation must preserve its complete lease pair in children.
    job_id = str(payload.get("_job_id") or "") or None
    if job_id is not None or "_lease_generation" in payload:
        result["_job_id"] = job_id
    if "_lease_generation" in payload:
        result["_lease_generation"] = payload["_lease_generation"]
    agent_runs = payload.get("_agent_run_ids")
    kind = _AGENT_RUN_KINDS.get(key)
    if isinstance(agent_runs, dict) and kind and agent_runs.get(kind):
        result["_agent_run_id"] = str(agent_runs[kind])
    if key == "export":
        result["export_contract"] = payload.get("export_contract")
        result["resolved_settings_snapshot"] = payload.get("resolved_settings_snapshot")
        if "display_subtitle_snapshot" in payload:
            result["display_subtitle_snapshot"] = payload["display_subtitle_snapshot"]
    if key == "generate_audio":
        result["speech_plan_revision_id"] = request.expected_speech_revision or None
        if payload.get("missing_only"):
            result["missing_only"] = True
        if payload.get("completes_generation_run_id"):
            result["completes_generation_run_id"] = str(payload["completes_generation_run_id"])
    return result


def _matches_active_media_edit(
    database: Database, session_id: str, artifact: Artifact | None
) -> bool:
    """Require rendered cleanup inputs to match the accepted cut."""
    if artifact is None or artifact.role != "media_edit_subtitles":
        return False
    with database.session() as session:
        revision = session.scalar(
            select(MediaEditPlanRevision)
            .join(
                MediaEditPlan,
                MediaEditPlan.active_revision_id == MediaEditPlanRevision.id,
            )
            .where(MediaEditPlan.session_id == session_id)
        )
    return matches_active_media_edit_revision(artifact, revision)
