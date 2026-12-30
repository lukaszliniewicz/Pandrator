"""Worker adapters that run existing Pandrator engines without Qt."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
from copy import deepcopy
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from pandrator.logic.dubbing.settings import normalize_correction_style
from pandrator.logic.frozen import copy_sharing_frozen
from pandrator.runtime import DataPaths

from ..accounts.audit import AuditService
from ..artifacts.artifacts import ArtifactService, sha256_file
from ..artifacts.stage_files import StageFiles
from ..artifacts.waveform_jobs import run_waveform
from ..credentials.credentials import (
    hydrate_tts_settings,
    resolve_auxiliary_credential,
)
from ..db.database import Database
from ..db.models import (
    Artifact,
    GenerationPlan,
    GenerationRun,
    new_id,
    utcnow,
)
from ..exports.workflow_delivery import WorkflowDelivery
from ..generation.audio_verification import add_run_rms_warning, run_rms_outliers, verify_audio
from ..generation.generation_run_inputs import GenerationExecutionContext
from ..generation.voice_previews import VoicePreviews
from ..generation.workflow_audio_preview import AudioPreviewContext
from ..generation.workflow_audio_preview import (
    generate_audio_preview as _generate_audio_preview_impl,
)
from ..generation.workflow_audio_preview import preview_output_mix as _preview_output_mix_impl
from ..generation.workflow_generation_binding import GenerationBindingContext
from ..generation.workflow_generation_binding import (
    generation_language as _binding_generation_language,
)
from ..generation.workflow_generation_binding import (
    generation_source_for_plan_refresh as _binding_generation_source_for_plan_refresh,
)
from ..generation.workflow_generation_binding import (
    materialize_subtitle_generation_plan as _binding_materialize_subtitle_generation_plan,
)
from ..generation.workflow_generation_binding import (
    refresh_generation_plan as _binding_refresh_generation_plan,
)
from ..generation.workflow_generation_binding import (
    subtitle_generation_records as _binding_subtitle_generation_records,
)
from ..generation.workflow_generation_execution import run_generation as _execution_run_generation
from ..generation.workflow_generation_finalization import finalize_run_audio_verification
from ..generation.workflow_generation_start import (
    GenerationStartContext,
    count_recorded_with_other_settings,
)
from ..generation.workflow_generation_start import (
    run_reviewable_generation as _start_run_reviewable_generation,
)
from ..jobs.jobs import JobQueue
from ..jobs.stage_progress import fraction_message_callback, scaled_progress_callback
from ..jobs.usage_records import UsageRecords, tts_usage_event
from ..jobs.workflow_fingerprints import _stage_settings_fingerprint
from ..jobs.workflow_generation_protocols import Progress
from ..media_edit.workflow_media_edit_render import MediaEditRenderContext
from ..media_edit.workflow_media_edit_render import media_edit_render as _media_edit_render_impl
from ..plans.generation_plan_store import GenerationPlanStoreContext, PreparedGenerationPlanRows
from ..plans.generation_plan_store import (
    prepare_generation_plan_rows as _prepare_generation_plan_rows_impl,
)
from ..plans.generation_plan_store import store_generation_plan as _store_generation_plan_impl
from ..plans.run_wording import (
    optimize_generation_texts as _optimize_generation_texts_impl,
)
from ..plans.workflow_speech_optimization import SpeechOptimizationContext
from ..plans.workflow_speech_optimization import optimize_tts as _optimize_tts_impl
from ..plans.workflow_speech_optimization import (
    save_speech_plan_proposals as _save_speech_plan_proposals_impl,
)
from ..providers.speech_service_urls import speech_service_urls
from ..settings.workflow_stage_types import stage_settings_from_input
from ..settings.workflow_stages import (
    _generation_segmentation_settings,
    _speech_block_settings,
)
from ..sources.pdf_edit_jobs import run_pdf_edits
from ..sources.source_urls import parse_source_url
from ..sources.workflow_web_research import WebResearchContext
from ..sources.workflow_web_research import research_metadata as _research_metadata_impl
from ..sources.workflow_web_research import run_stage_web_research as _run_stage_web_research_impl
from ..subtitles.subtitle_records import SubtitleRecords
from ..subtitles.workflow_passages import WorkflowPassages, resolve_run_passage_settings
from ..subtitles.workflow_subtitle_transforms import SubtitleTransformContext
from ..subtitles.workflow_subtitle_transforms import correct as _correct_impl
from ..subtitles.workflow_subtitle_transforms import translate as _translate_impl
from ..transcription.workflow_transcription import WorkflowTranscription
from ..voices.google_voice_design import design_google_voice as _design_google_voice_impl
from ..voices.voice_references import VoiceReferences
from ..voices.workflow_voice import VoiceWorkflowContext
from ..voices.workflow_voice import convert_with_rvc as _voice_convert_with_rvc
from ..voices.workflow_voice import normalize_voice_recording as _voice_normalize_voice_recording
from ..voices.workflow_voice import publish_voice as _voice_publish_voice
from ..voices.workflow_voice import transcribe_voice as _voice_transcribe_voice
from ..voices.workflow_voice import unpublish_voice as _voice_unpublish_voice
from ..voices.workflow_voice import upload_rvc_model as _voice_upload_rvc_model
from .workflow_continuation import WorkflowContinuation
from .workflow_prerequisites import WorkflowPrerequisiteService
from .workflow_source import SourceWorkflowContext
from .workflow_source import clean_source as _source_clean_source
from .workflow_source import download_source_url as _source_download_source_url
from .workflow_source import (
    prepare_source_cleaning_dispatch as _source_prepare_source_cleaning_dispatch,
)
from .workflow_source import prepare_text as _source_prepare_text
from .workflow_source import reuse_source as _source_reuse_source

if TYPE_CHECKING:
    from ..credentials.manager_proxy import LocalManagerProxy
    from ..providers.tts_providers import TtsProviderRegistry
    from ..sounds.sound_mix_service import SoundMixService
    from ..subtitles.subtitle_evidence import SubtitleEvidenceService


logger = logging.getLogger(__name__)


def _required_media_edit_time(record: dict[str, Any], field: str) -> int:
    value = record.get(field)
    if value is None:
        raise TypeError(f"Media-edit {field} is required.")
    return int(value)


def _source_cleaning_progress_callback(
    progress,
    start: float,
    end: float,
    *,
    phase_names: list[str],
    phase_budgets: dict[str, int],
):
    """Turn phase/LLM-turn messages into progress across the full agent budget."""
    from pandrator.logic.source_cleaning import current_phase_names

    # The pipeline counts its phases without a retired one, so this does too.
    names = current_phase_names(phase_names)
    budgets = [max(1, int(phase_budgets.get(name, 1))) for name in names]
    total_budget = max(1, sum(budgets))
    mapped = scaled_progress_callback(progress, start, end)
    current_phase = 0
    last_fraction = 0.0

    def report(message: str) -> None:
        nonlocal current_phase, last_fraction
        detail = str(message)
        phase_match = re.search(r"\bPhase\s+(\d+)\s*/\s*(\d+)", detail, re.IGNORECASE)
        if phase_match and names:
            current_phase = max(0, min(len(names) - 1, int(phase_match.group(1)) - 1))
            completed_budget = sum(budgets[:current_phase])
            last_fraction = max(last_fraction, completed_budget / total_budget)
        else:
            turn_match = re.search(r"\bLLM turn\s+(\d+)\s*/\s*(\d+)", detail, re.IGNORECASE)
            if turn_match and names:
                turn = max(1, int(turn_match.group(1)))
                phase_budget = budgets[current_phase]
                completed_budget = sum(budgets[:current_phase]) + min(
                    phase_budget,
                    turn - 1,
                )
                last_fraction = max(last_fraction, completed_budget / total_budget)
        mapped(last_fraction, detail)

    return report


def _speech_block_generation_mode(settings: dict[str, Any]) -> str:
    """Planning mode for dubbing speech blocks (passage-first by default)."""

    from pandrator.logic.dubbing.passage_regroup import normalize_generation_mode

    try:
        return normalize_generation_mode(settings.get("speech_block_generation_mode"))
    except ValueError:
        return "passage"


def _voiceover_second_pass(
    settings_snapshot: dict[str, Any],
    *,
    operation: str,
    has_selected_ids: bool,
    workflow_kind: str,
) -> str | None:
    """Select the optional post-generation pass: repair, regroup, or neither.

    Thin wrapper over the logic-layer helper so the runner, status
    reporting, and tests share one wiring point.
    """

    from pandrator.logic.dubbing.passage_regroup import select_second_pass

    return select_second_pass(
        settings_snapshot,
        operation=operation,
        has_selected_ids=has_selected_ids,
        workflow_kind=workflow_kind,
    )


def _default_silence_after_ms(
    record: dict[str, Any],
    settings: dict[str, Any],
    *,
    is_subtitle: bool = False,
) -> int:
    from ..plans.speech_boundaries import default_record_pause

    return default_record_pause(record, settings, is_subtitle=is_subtitle)


def _apply_segment_tts_overrides(
    settings: dict[str, Any],
    *,
    language: str | None = None,
    voice: str | None = None,
) -> dict[str, Any]:
    if not language and not voice:
        return settings
    resolved = dict(settings)
    if language:
        resolved.update({"language": language, "target_language": language})
    if voice:
        # Runtime adapters consume the legacy ``speaker`` alias, while newer
        # and OpenAI-compatible adapters consume ``voice``.
        resolved.update({"voice": voice, "speaker": voice})
    return resolved


def _apply_selected_segment_tts_override(
    settings: dict[str, Any], override: dict[str, Any] | None
) -> dict[str, Any]:
    """Apply an immutable run-local override after persistent segment settings."""
    selected = dict(override or {})
    if not selected:
        return settings
    resolved = deepcopy(settings)
    for key, value in selected.items():
        if isinstance(value, dict) and isinstance(resolved.get(key), dict):
            resolved[key] = {**resolved[key], **deepcopy(value)}
        else:
            resolved[key] = deepcopy(value)
    return _apply_segment_tts_overrides(
        resolved,
        language=str(selected.get("language") or selected.get("target_language") or "").strip()
        or None,
        voice=str(selected.get("voice") or selected.get("speaker") or "").strip() or None,
    )


def _secret_free_tts_settings(settings: dict[str, Any]) -> dict[str, Any]:
    """Keep useful runtime settings while excluding inline audio references."""
    result = copy_sharing_frozen(settings or {})
    for key in (
        "audio_cpp_voice_ref",
        "audio_cpp_voice_ref_hash",
        "audio_cpp_reference_text",
    ):
        result.pop(key, None)
    return result


class WorkflowHandlers(WorkflowPrerequisiteService):
    def __init__(
        self,
        database: Database,
        paths: DataPaths,
        *,
        tts_providers: TtsProviderRegistry | None = None,
        manager_bridge: LocalManagerProxy | None = None,
        jobs: JobQueue | None = None,
        subtitle_evidence: SubtitleEvidenceService | None = None,
        sound_mixes: SoundMixService | None = None,
        audit: AuditService | None = None,
    ):
        self.database = database
        self.paths = paths
        self.artifacts = ArtifactService(database, paths)
        self.files = StageFiles(database, paths, self.artifacts)
        self.subtitles = SubtitleRecords(database, self.artifacts)
        self.usage = UsageRecords(database)
        self.passages = WorkflowPassages(database, self.subtitles)
        self.transcription = WorkflowTranscription(
            database, paths, self.artifacts, self.files, self.subtitles
        )
        from ..media_edit.media_edit import MediaEditService

        self.media_edit = MediaEditService(database, self.artifacts, self.files.session_dir)
        if tts_providers is None:
            from ..providers.tts_providers import TtsProviderRegistry

            tts_providers = TtsProviderRegistry()
        self.tts_providers = tts_providers
        self.manager_bridge = manager_bridge
        self.jobs = jobs or JobQueue(database)
        self.voice_references = VoiceReferences(database, paths, tts_providers)
        self.voice_previews = VoicePreviews(
            database,
            paths,
            self.artifacts,
            self.jobs,
            tts_providers,
            self.voice_references,
            manager_bridge,
        )
        self._copy_audit = audit
        from ..sounds.sound_mix_service import SoundMixService

        self.sound_mixes = sound_mixes or SoundMixService(
            database, paths, self.artifacts, self.jobs
        )
        self.delivery = WorkflowDelivery(
            database, paths, self.artifacts, self.files, self.sound_mixes, self._session_record
        )
        from ..transcription.quick_transcription import QuickTranscriptionService

        self.quick_transcriptions = QuickTranscriptionService(database, paths, self.jobs)
        if subtitle_evidence is None:
            from ..settings.workspace_settings import WorkspaceSettingsService
            from ..subtitles.subtitle_evidence import SubtitleEvidenceService

            subtitle_evidence = SubtitleEvidenceService(
                database,
                self.artifacts,
                self.jobs,
                WorkspaceSettingsService(database),
                self.files.session_dir,
                paths,
            )
        self.subtitle_evidence = subtitle_evidence
        from .job_handler_domains import build_workflow_handler_registry

        self.handler_registry = build_workflow_handler_registry(self)
        self.handler_registry.register(
            "transcription.quick", self.quick_transcriptions.run, domain="transcription"
        )

    def run_subtitle_evidence(self, payload, progress, cancel_event):
        """Delegate the durable subtitle-evidence job to its service."""
        from ..subtitles.evidence_execution import prepare_evidence_execution

        execution = prepare_evidence_execution(self.database, self.jobs, payload)
        if execution is not None:
            return self.subtitle_evidence.run_request(
                execution.evidence_id,
                progress,
                cancel_event,
                force_refresh=payload.get("force_refresh", False),
                _execution=execution,
            )
        evidence_id = str(payload.get("evidence_id") or "")
        if payload.get("force_refresh", False):
            return self.subtitle_evidence.run_request(
                evidence_id, progress, cancel_event, force_refresh=True
            )
        return self.subtitle_evidence.run_request(evidence_id, progress, cancel_event)

    def _resume_generation_after_regeneration(
        self,
        child_run_id: str,
        source_run_id: str,
    ) -> str | None:
        """Queue a checkpoint-preserving resume after a temporary regen pause."""
        with self.database.immediate_session() as session:
            child_run = session.get(GenerationRun, child_run_id)
            source_run = session.get(GenerationRun, source_run_id)
            from ..jobs.generation_scheduling import interrupted_run_id, release_interrupted_run

            if (
                child_run is None
                or interrupted_run_id(child_run) != source_run_id
                or not child_run.resume_source_on_completion
                or source_run is None
                or child_run.session_id != source_run.session_id
            ):
                return None
            return release_interrupted_run(session, self.jobs, child_run)

    @staticmethod
    def _verification_metadata(
        audio,
        synthesized_text: str,
        settings: dict[str, Any],
    ) -> dict[str, Any] | None:
        return verify_audio(audio, synthesized_text, settings)

    def _finalize_run_audio_verification(self, run_id: str) -> int:
        """Check the latest available take per segment within this output run."""
        return finalize_run_audio_verification(
            self.database,
            run_id,
            find_outliers=run_rms_outliers,
            add_warning=add_run_rms_warning,
        )

    def handlers(self):
        """Compatibility mapping for callers not yet accepting a registry."""

        return self.handler_registry.as_dict()

    def transcribe(self, payload, progress, cancel_event):
        return self.transcription.run(payload, progress, cancel_event)

    def preview_tts_voice(self, payload, progress, cancel_event):
        return self.voice_previews.run(payload, progress, cancel_event)

    @staticmethod
    def _validate_download_url(raw_url: str) -> str:
        """Check the address that was given; ``yt-dlp`` follows redirects by itself."""
        from pandrator.logic.network_reach import is_public_address, resolved_addresses

        parsed = parse_source_url(raw_url)
        addresses = resolved_addresses(str(parsed.hostname), parsed.port or 443)
        if not addresses:
            raise ValueError(f"The address of {parsed.hostname} could not be found.")
        if not all(is_public_address(address) for address in addresses):
            raise ValueError("Source URL resolves to a non-public network address.")
        return parsed.geturl()

    def _source_workflow_context(self) -> SourceWorkflowContext:
        return SourceWorkflowContext(
            database=self.database,
            paths=self.paths,
            artifacts=self.artifacts,
            _resolve_input=self.files.resolve_input,
            _session_dir=self.files.session_dir,
            _operation_dir=self.files.operation_dir,
            _session_record=self._session_record,
            _store_generation_plan=self._store_generation_plan,
            _validate_download_url=self._validate_download_url,
            _scaled_progress_callback=scaled_progress_callback,
            _fraction_message_callback=fraction_message_callback,
            _source_cleaning_progress_callback=_source_cleaning_progress_callback,
            _prepare_generation_plan_rows=self._prepare_generation_plan_rows,
        )

    def download_source_url(self, payload, progress, cancel_event):
        return _source_download_source_url(
            self._source_workflow_context(), payload, progress, cancel_event
        )

    def reuse_source(self, payload, progress, cancel_event):
        return _source_reuse_source(
            self._source_workflow_context(), payload, progress, cancel_event
        )

    @staticmethod
    def _is_subtitle_generation_record(record: dict[str, Any]) -> bool:
        """Identify generation units whose timing comes from subtitle cues."""
        return str(record.get("node_kind") or "") == "subtitle_cue" or bool(record.get("subtitles"))

    @staticmethod
    def _usable_language(value: Any) -> str:
        normalized = str(value or "").strip()
        return "" if normalized.lower() in {"", "auto", "und", "unknown"} else normalized

    def _generation_binding_context(self) -> GenerationBindingContext:
        return GenerationBindingContext(
            database=self.database,
            artifacts=self.artifacts,
            _session_record=self._session_record,
            _resolve_input=self.files.resolve_input,
            _operation_dir=self.files.operation_dir,
            _latest_stage_input=self._latest_stage_input,
            _usable_language=self._usable_language,
            _subtitle_speaker_map=self.subtitles.speaker_map,
            _subtitle_generation_records=self._subtitle_generation_records,
            _store_generation_plan=self._store_generation_plan,
            _generation_source_for_plan_refresh=self._generation_source_for_plan_refresh,
            _generation_language=self._generation_language,
            _materialize_subtitle_generation_plan=self._materialize_subtitle_generation_plan,
            _speech_block_settings=_speech_block_settings,
            _speech_block_generation_mode=_speech_block_generation_mode,
            _generation_segmentation_settings=_generation_segmentation_settings,
        )

    def _generation_language(
        self,
        session_id: str,
        source_artifact: Artifact,
        settings: dict[str, Any],
    ) -> str:
        return _binding_generation_language(
            self._generation_binding_context(), session_id, source_artifact, settings
        )

    def _subtitle_generation_records(
        self,
        source_artifact: Artifact,
        source_path: Path,
        settings: dict[str, Any],
        language: str,
        session_id: str | None = None,
    ) -> tuple[list[dict[str, Any]], str | None, Artifact]:
        return _binding_subtitle_generation_records(
            self._generation_binding_context(),
            source_artifact,
            source_path,
            settings,
            language,
            session_id=session_id,
        )

    def _materialize_subtitle_generation_plan(
        self,
        session_id: str,
        source_artifact: Artifact,
        source_path: Path,
        settings: dict[str, Any],
        language: str,
    ) -> str:
        return _binding_materialize_subtitle_generation_plan(
            self._generation_binding_context(),
            session_id,
            source_artifact,
            source_path,
            settings,
            language,
        )

    def _generation_source_for_plan_refresh(
        self,
        session_id: str,
    ) -> Artifact | None:
        return _binding_generation_source_for_plan_refresh(
            self._generation_binding_context(), session_id
        )

    def refresh_generation_plan(
        self,
        session_id: str,
        resolved_snapshot: dict[str, Any],
    ) -> str | None:
        return _binding_refresh_generation_plan(
            self._generation_binding_context(), session_id, resolved_snapshot
        )

    def run_speech_preparation(self, payload, progress, cancel_event):
        from ..plans.speech_plan_preparation import run_speech_preparation

        return run_speech_preparation(self, payload, progress, cancel_event)

    def run_performance_analysis(self, payload, progress, cancel_event):
        """Analyse immutable speech blocks into a reviewable pSSML sidecar."""
        from ..plans.performance_plans import run_analysis

        return run_analysis(self, payload, progress, cancel_event)

    def _speech_optimization_context(self) -> SpeechOptimizationContext:
        return SpeechOptimizationContext(
            database=self.database,
            artifacts=self.artifacts,
            _resolve_input=self.files.resolve_input,
            _session_dir=self.files.session_dir,
            _store_srt_document=self.subtitles.store_srt_document,
            _with_database_llm_settings=self._with_database_llm_settings,
            _begin_agentic_operation=self._begin_agentic_operation,
            _save_speech_plan_proposals=self._save_speech_plan_proposals,
            _optimization_text_hash=self._optimization_text_hash,
            _record_usage=self.usage.record,
            _scaled_progress_callback=scaled_progress_callback,
            new_id=new_id,
            utcnow=utcnow,
        )

    def _begin_agentic_operation(
        self,
        *,
        payload: dict[str, Any],
        kind: str,
        source_artifact: Artifact,
        requested_settings: dict[str, Any],
        instructions: str,
        usage_settings: dict[str, Any],
    ):
        """Start or resume a transform and return its durable checkpoint sink."""
        from types import SimpleNamespace

        from ..jobs.agentic_runs import AgenticRunStore, operation_settings_snapshot

        store = AgenticRunStore(self.database)
        settings_hash, stored_settings = operation_settings_snapshot(
            kind=kind,
            requested_settings=requested_settings,
            instructions=instructions,
            usage_settings=usage_settings,
        )
        started = store.start(
            kind=kind,
            session_id=str(payload.get("session_id") or ""),
            source_artifact=source_artifact,
            settings_hash=settings_hash,
            settings=stored_settings,
            job_id=str(payload.get("_job_id") or "") or None,
            requested_run_id=str(payload.get("_agent_run_id") or "") or None,
        )
        checkpoint_lock = threading.Lock()
        known_keys = set(started.completed_units)
        next_ordinal = [started.next_ordinal]

        def persist_checkpoint(
            unit_key: str,
            output: dict[str, Any],
            *,
            phase: str = "transform",
            usage_stage: str = kind,
            usage_settings: dict[str, Any] = usage_settings,
            running_total: bool = False,
        ) -> None:
            with checkpoint_lock:
                is_new = unit_key not in known_keys
                store.checkpoint(
                    started.id,
                    unit_key=unit_key,
                    ordinal=next_ordinal[0],
                    input_value={
                        "kind": output.get("kind"),
                        "stage": output.get("stage"),
                        "source_hash": output.get("source_hash"),
                        "original_indices": output.get("original_indices", []),
                    },
                    output=output,
                    phase=phase,
                    summary=(f"Saved {phase.replace('_', ' ')} checkpoint {unit_key}."),
                    cost_usd=(
                        float(output.get("cost") or 0.0) if output.get("cost_sources") else None
                    ),
                )
                if is_new:
                    known_keys.add(unit_key)
                    next_ordinal[0] += 1
            usage_result = SimpleNamespace(
                cost=float(output.get("cost") or 0.0),
                response_count=int(output.get("response_count") or 0),
                cost_sources=tuple(output.get("cost_sources") or ()),
                usage=(
                    dict(output.get("usage") or {}) if isinstance(output.get("usage"), dict) else {}
                ),
            )
            self.usage.record(
                str(payload.get("session_id") or ""),
                usage_stage,
                usage_settings,
                usage_result,
                job_id=str(payload.get("_job_id") or "") or None,
                agent_run_id=started.id,
                request_key=unit_key,
                running_total=running_total,
            )

        return store, started, persist_checkpoint

    def _web_research_context(self) -> WebResearchContext:
        return WebResearchContext(
            database=self.database,
            paths=self.paths,
            _subtitle_speaker_map=self.subtitles.speaker_map,
            _resolve_auxiliary_credential=resolve_auxiliary_credential,
            _fraction_message_callback=fraction_message_callback,
        )

    def _run_stage_web_research(
        self,
        *,
        stage: str,
        session_id: str,
        source_artifact: Artifact,
        source_path: Path,
        settings: dict[str, Any],
        progress,
        cancel_event,
        completed_units: dict[str, dict[str, Any]],
        persist_checkpoint,
    ):
        return _run_stage_web_research_impl(
            self._web_research_context(),
            stage=stage,
            session_id=session_id,
            source_artifact=source_artifact,
            source_path=source_path,
            settings=settings,
            progress=progress,
            cancel_event=cancel_event,
            completed_units=completed_units,
            persist_checkpoint=persist_checkpoint,
        )

    @staticmethod
    def _research_metadata(result, run_id: str) -> dict[str, Any] | None:
        return _research_metadata_impl(result, run_id)

    def _subtitle_transform_context(self) -> SubtitleTransformContext:
        return SubtitleTransformContext(
            database=self.database,
            paths=self.paths,
            artifacts=self.artifacts,
            _resolve_input=self.files.resolve_input,
            _operation_dir=self.files.operation_dir,
            _resolve_run_passage_settings=resolve_run_passage_settings,
            _prepare_passage_input=self.passages.prepare_input,
            _passage_display_settings=self.passages.display_settings,
            _source_passage_run_ledger=self.passages.run_ledger,
            _with_database_llm_settings=self._with_database_llm_settings,
            _begin_agentic_operation=self._begin_agentic_operation,
            _run_stage_web_research=self._run_stage_web_research,
            _research_metadata=self._research_metadata,
            _render_passage_output=self.passages.render_output,
            _store_srt_document=self.subtitles.store_srt_document,
            _record_usage=self.usage.record,
            _stage_settings_fingerprint=_stage_settings_fingerprint,
            _scaled_progress_callback=scaled_progress_callback,
            _normalize_correction_style=normalize_correction_style,
            _resolve_auxiliary_credential=resolve_auxiliary_credential,
        )

    def correct(self, payload, progress, cancel_event):
        return _correct_impl(self._subtitle_transform_context(), payload, progress, cancel_event)

    def media_edit_propose(self, payload, progress, cancel_event):
        """Ask the configured correction model for removal-only cue spans."""

        from types import SimpleNamespace

        from pandrator.logic import llm_handler

        session_id = str(payload.get("session_id") or "")
        try:
            revision_number = int(payload.get("revision"))
        except (TypeError, ValueError) as error:
            raise ValueError("Media-edit proposal revision must be an integer.") from error
        revision = self.media_edit.revision(session_id, revision_number)
        if revision is None:
            raise ValueError(
                f"Media-edit revision {revision_number} is not available for this session."
            )
        instructions = str(payload.get("instructions") or "").strip()
        if not instructions:
            raise ValueError("Media-edit proposal instructions must not be empty.")
        cues = [
            {
                "id": str(item.get("id") or ""),
                "start_ms": _required_media_edit_time(item, "start_ms"),
                "end_ms": _required_media_edit_time(item, "end_ms"),
                "speaker": item.get("speaker"),
                "text": str(item.get("text") or ""),
            }
            for item in revision.get("cues") or []
            if isinstance(item, dict)
        ]
        if not cues:
            raise ValueError("The selected media-edit revision has no cues to review.")
        settings = dict(payload.get("settings") or {})
        settings = self._with_database_llm_settings(settings, "correction", session_id=session_id)
        correction_model = str(
            settings.get("correction_model") or settings.get("llm_default_model") or ""
        ).strip()
        settings["media_edit_model"] = correction_model
        llm_settings = SimpleNamespace(
            provider_configs=settings["llm_provider_configs"],
            default_model=settings["llm_default_model"],
            request_timeout_seconds=settings["request_timeout_seconds"],
        )
        request_payload = {
            "instructions": instructions,
            "keep_ranges": revision.get("keep_ranges") or [],
            "cues": cues,
        }
        messages = [
            {
                "role": "system",
                "content": (
                    "Review this immutable transcript for removal-only video edits. "
                    "Existing cuts are retained; propose only additional removals. "
                    "Return JSON only, with exactly this shape: "
                    '{"cuts":[{"start_cue_id":"cue-...",'
                    '"end_cue_id":"cue-...","reason":"..."}]}. '
                    "Use only the supplied cue IDs; a cut includes every cue from "
                    "start through end. Do not return markdown or any other fields."
                ),
            },
            {
                "role": "user",
                "content": json.dumps(request_payload, ensure_ascii=False, separators=(",", ":")),
            },
        ]
        progress(0.08, "Requesting media-edit proposal")
        try:
            result = llm_handler.chat_completion_with_metadata(
                messages=messages,
                model_name=correction_model or None,
                llm_settings=llm_settings,
                cancel_event=cancel_event,
            )
        except (llm_handler.LLMRequestError, InterruptedError) as error:
            partial = getattr(error, "result", None)
            if partial is not None:
                self.usage.record(
                    session_id,
                    "media_edit",
                    settings,
                    partial,
                    job_id=str(payload.get("_job_id") or "") or None,
                )
            raise
        self.usage.record(
            session_id,
            "media_edit",
            settings,
            result,
            job_id=str(payload.get("_job_id") or "") or None,
        )
        if cancel_event.is_set():
            raise InterruptedError("Media-edit proposal was canceled.")
        content = (
            result.get("content")
            if isinstance(result, dict) and "content" in result
            else getattr(result, "content", result)
        )
        if isinstance(content, dict):
            decoded = content
        else:
            raw_content = str(content or "").strip()
            if raw_content.startswith("```"):
                raw_content = re.sub(
                    r"^```(?:json)?\s*|\s*```$", "", raw_content, flags=re.IGNORECASE
                ).strip()
            try:
                decoded = json.loads(raw_content)
            except (TypeError, json.JSONDecodeError) as error:
                raise ValueError("Media-edit proposal must be valid JSON.") from error
        if not isinstance(decoded, dict) or set(decoded) != {"cuts"}:
            raise ValueError("Media-edit proposal must contain only a cuts array.")
        proposed = decoded.get("cuts")
        if not isinstance(proposed, list):
            raise TypeError("Media-edit proposal cuts must be an array.")
        if len(proposed) > 500:
            raise ValueError("Media-edit proposal contains more than 500 cuts.")
        cue_order = {item["id"]: index for index, item in enumerate(cues)}
        cuts: list[dict[str, str]] = []
        for item in proposed:
            if not isinstance(item, dict) or set(item) != {
                "start_cue_id",
                "end_cue_id",
                "reason",
            }:
                raise ValueError("Each proposal cut must contain exactly three fields.")
            start_id = item.get("start_cue_id")
            end_id = item.get("end_cue_id")
            if not isinstance(item.get("reason"), str):
                raise TypeError("Proposal cut reason must be a string.")
            reason = item["reason"].strip()
            if not isinstance(start_id, str) or start_id not in cue_order:
                raise ValueError("Proposal cut references an unknown start cue ID.")
            if not isinstance(end_id, str) or end_id not in cue_order:
                raise ValueError("Proposal cut references an unknown end cue ID.")
            if cue_order[end_id] < cue_order[start_id]:
                raise ValueError("Proposal cut cue IDs are out of order.")
            if not reason:
                raise ValueError("Proposal cut reasons must not be empty.")
            if len(reason) > 500:
                raise ValueError("Proposal cut reasons must be at most 500 characters.")
            cuts.append(
                {
                    "start_cue_id": start_id,
                    "end_cue_id": end_id,
                    "reason": reason,
                }
            )
        if not cuts:
            progress(1.0, "No removals proposed")
            return {
                "plan_id": revision.get("plan_id"),
                "revision_id": revision.get("revision_id"),
                "revision": revision.get("revision"),
                "cut_count": 0,
            }
        progress(0.72, "Applying media-edit proposal")
        state = self.media_edit.apply_proposal(session_id, revision_number, cuts)
        plan = state.get("plan") or {}
        progress(1.0, "Media-edit proposal ready")
        return {
            "plan_id": plan.get("plan_id"),
            "revision_id": plan.get("revision_id"),
            "revision": plan.get("revision"),
            "cut_count": len(cuts),
        }

    @staticmethod
    def _media_edit_cues(payload: dict[str, Any]):
        from pandrator.logic.media_edit import MediaCue, MediaWord

        cues = []
        for item in payload.get("cues") or []:
            if not isinstance(item, dict):
                continue
            words = tuple(
                MediaWord(
                    text=str(word.get("text") or ""),
                    start_ms=_required_media_edit_time(word, "start_ms"),
                    end_ms=_required_media_edit_time(word, "end_ms"),
                    confidence=(
                        float(word["confidence"]) if word.get("confidence") is not None else None
                    ),
                )
                for word in item.get("words") or []
                if isinstance(word, dict)
            )
            cues.append(
                MediaCue(
                    id=str(item.get("id") or ""),
                    start_ms=_required_media_edit_time(item, "start_ms"),
                    end_ms=_required_media_edit_time(item, "end_ms"),
                    text=str(item.get("text") or ""),
                    speaker=item.get("speaker"),
                    words=words,
                    timing_confidence=(
                        float(item["timing_confidence"])
                        if item.get("timing_confidence") is not None
                        else None
                    ),
                    timing_source=str(item.get("timing_source") or "caption"),
                )
            )
        return cues

    def _media_edit_render_context(self) -> MediaEditRenderContext:
        return MediaEditRenderContext(
            database=self.database,
            artifacts=self.artifacts,
            media_edit=self.media_edit,
            _resolve_input=self.files.resolve_input,
            _media_edit_cues=self._media_edit_cues,
            _operation_dir=self.files.operation_dir,
            _store_srt_document=self.subtitles.store_srt_document,
            _store_timed_words=self.subtitles.store_timed_words,
            _sha256_file=sha256_file,
            _required_media_edit_time=_required_media_edit_time,
            _monotonic=time.monotonic,
        )

    def media_edit_render(self, payload, progress, cancel_event):
        """Render one reviewed immutable media-edit revision."""

        return _media_edit_render_impl(
            self._media_edit_render_context(), payload, progress, cancel_event
        )

    def translate(self, payload, progress, cancel_event):
        return _translate_impl(self._subtitle_transform_context(), payload, progress, cancel_event)

    def optimize_tts(self, payload, progress, cancel_event):
        """Create a separate, previewable text revision optimized only for speech."""
        return _optimize_tts_impl(
            self._speech_optimization_context(),
            payload,
            progress,
            cancel_event,
        )

    def _voice_workflow_context(self) -> VoiceWorkflowContext:
        return VoiceWorkflowContext(
            database=self.database,
            paths=self.paths,
            artifacts=self.artifacts,
            tts_providers=self.tts_providers,
            manager_bridge=self.manager_bridge,
            _resolve_input=self.files.resolve_input,
            _session_dir=self.files.session_dir,
            _scaled_progress_callback=scaled_progress_callback,
        )

    def transcribe_voice(self, payload, progress, cancel_event):
        return _voice_transcribe_voice(
            self._voice_workflow_context(), payload, progress, cancel_event
        )

    def design_google_voice(self, payload, progress, cancel_event):
        return _design_google_voice_impl(
            self._voice_workflow_context(), payload, progress, cancel_event
        )

    def normalize_voice_recording(self, payload, progress, cancel_event):
        return _voice_normalize_voice_recording(
            self._voice_workflow_context(), payload, progress, cancel_event
        )

    def publish_voice(self, payload, progress, cancel_event):
        return _voice_publish_voice(self._voice_workflow_context(), payload, progress, cancel_event)

    def unpublish_voice(self, payload, progress, cancel_event):
        return _voice_unpublish_voice(
            self._voice_workflow_context(), payload, progress, cancel_event
        )

    def upload_rvc_model(self, payload, progress, cancel_event):
        return _voice_upload_rvc_model(
            self._voice_workflow_context(), payload, progress, cancel_event
        )

    def convert_with_rvc(self, payload, progress, cancel_event):
        return _voice_convert_with_rvc(
            self._voice_workflow_context(), payload, progress, cancel_event
        )

    def clean_source(self, payload, progress, cancel_event):
        return _source_clean_source(
            self._source_workflow_context(), payload, progress, cancel_event
        )

    def prepare_source_cleaning_dispatch(self, payload, progress, cancel_event):
        return _source_prepare_source_cleaning_dispatch(
            self._source_workflow_context(), payload, progress, cancel_event
        )

    def prepare_text(self, payload, progress, cancel_event):
        return _source_prepare_text(
            self._source_workflow_context(), payload, progress, cancel_event
        )

    def _generation_plan_store_context(self) -> GenerationPlanStoreContext:
        return GenerationPlanStoreContext(
            database=self.database,
            _is_subtitle_generation_record=self._is_subtitle_generation_record,
            _usable_language=self._usable_language,
            _optimization_text_hash=self._optimization_text_hash,
            _generation_segmentation_settings=_generation_segmentation_settings,
            _secret_free_tts_settings=_secret_free_tts_settings,
            _default_silence_after_ms=_default_silence_after_ms,
        )

    def _store_generation_plan(
        self,
        session_id: str,
        records: list[dict[str, Any]],
        *,
        settings: dict[str, Any],
        source_revision_id: str | None = None,
        source_artifact_id: str | None = None,
        db_session=None,
        force_new: bool = False,
        prepared_rows: PreparedGenerationPlanRows | None = None,
    ) -> tuple[str, list[str]]:
        return _store_generation_plan_impl(
            self._generation_plan_store_context(),
            session_id,
            records,
            settings=settings,
            source_revision_id=source_revision_id,
            source_artifact_id=source_artifact_id,
            db_session=db_session,
            force_new=force_new,
            prepared_rows=prepared_rows,
        )

    def _prepare_generation_plan_rows(
        self,
        session_id: str,
        records: list[dict[str, Any]],
        *,
        settings: dict[str, Any],
    ) -> PreparedGenerationPlanRows:
        """Build a plan's segment rows in a read session, before any writer opens."""
        from ..cast.generation_controls import get_generation_controls

        with self.database.session() as session:
            characters = get_generation_controls(session, session_id)["characters"]
        return _prepare_generation_plan_rows_impl(
            self._generation_plan_store_context(),
            records,
            settings=settings,
            characters=characters,
        )

    def _negotiated_tts_batch_size(
        self,
        settings: dict[str, Any],
        tts_urls: dict[str, str],
        *,
        capabilities: Any | None = None,
    ) -> int:
        """Return the selected provider's bounded synthesis group size."""
        if capabilities is None:
            capabilities = self.tts_providers.synthesis_capabilities(
                settings,
                **tts_urls,
            )
        if capabilities.parallel_synthesis:
            try:
                return max(
                    1,
                    min(8, int(settings.get("tts_concurrent_requests") or 1)),
                )
            except (TypeError, ValueError):
                return 1
        try:
            requested = max(
                1,
                min(32, int(settings.get("tts_batch_size") or 10)),
            )
        except (TypeError, ValueError):
            requested = 10
        if requested == 1:
            return 1

        if not (capabilities.batch_synthesis and capabilities.streaming_batch):
            return 1
        return min(requested, max(1, capabilities.max_batch_size))

    def _start_streaming_tts_batch(
        self,
        items: list[tuple[str, str, dict[str, Any]]],
        *,
        batch_size: int,
        tts_urls: dict[str, str],
        cancel_event,
        retry_tracker: Any = None,
    ):
        from ..providers.tts_providers import TtsBatchItem

        return iter(
            self.tts_providers.synthesize_batch(
                [
                    TtsBatchItem(id=item_id, text=text, settings=item_settings)
                    for item_id, text, item_settings in items
                ],
                batch_size=batch_size,
                cancel_event=cancel_event,
                retry_tracker=retry_tracker,
                **tts_urls,
            )
        )

    @staticmethod
    def _optimization_text_hash(text: str) -> str:
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    def _save_speech_plan_proposals(
        self,
        *,
        library,
        session_id: str,
        plan: dict[str, Any],
        backend: str,
        model_name: str,
        default_language: str,
    ) -> list[dict[str, Any]]:
        """Persist model pronunciations as review-only entries, never active ones."""
        return _save_speech_plan_proposals_impl(
            library=library,
            session_id=session_id,
            plan=plan,
            backend=backend,
            model_name=model_name,
            default_language=default_language,
        )

    def _optimize_generation_texts(
        self,
        session_id: str,
        segment_ids: list[str],
        texts: list[str],
        settings: dict[str, Any],
        cancel_event,
        progress,
        *,
        generation_run_id: str,
        job_id: str | None = None,
        source_artifact_id: str | None = None,
        pronunciation_settings: dict[str, Any] | None = None,
        pronunciation_language: str | None = None,
        pronunciation_voice_language: str | None = None,
    ) -> tuple[list[str], str]:
        """Resolve reviewed or newly batched inline optimization for generation."""
        return _optimize_generation_texts_impl(
            self._speech_optimization_context(),
            session_id,
            segment_ids,
            texts,
            settings,
            cancel_event,
            progress,
            generation_run_id=generation_run_id,
            job_id=job_id,
            source_artifact_id=source_artifact_id,
            pronunciation_settings=pronunciation_settings,
            pronunciation_language=pronunciation_language,
            pronunciation_voice_language=pronunciation_voice_language,
        )

    def _generation_start_context(self) -> GenerationStartContext:
        return GenerationStartContext(
            database=self.database,
            _resolve_input=self.files.resolve_input,
            _generation_language=self._generation_language,
            _materialize_subtitle_generation_plan=self._materialize_subtitle_generation_plan,
            _store_generation_plan=self._store_generation_plan,
            run_generation=self.run_generation,
            _secret_free_tts_settings=_secret_free_tts_settings,
        )

    def continuation_records_again(
        self,
        payload: dict[str, Any],
        *,
        source_artifact_id: str,
        plan_revision_id: str,
        preserve_take_ids: dict[str, str],
        stopped_run_id: str,
    ) -> int:
        """Count the recordings a queued continuation would make again.

        It reads the audio stage's settings as ``run_continue_workflow`` does.
        """

        stage_settings = (
            stage_settings_from_input(payload["stage_settings"])
            if isinstance(payload.get("stage_settings"), dict)
            else {}
        )
        settings = {
            **dict(stage_settings.get("generate_audio") or {}),
            **dict(payload.get("settings") or {}),
        }
        artifact, _path = self.files.resolve_input(source_artifact_id)
        language = self._generation_language(
            str(payload.get("session_id") or ""), artifact, settings
        )
        return count_recorded_with_other_settings(
            self.database,
            _secret_free_tts_settings,
            {**settings, "language": language, "target_language": language},
            payload.get("resolved_settings_snapshot"),
            source_artifact=artifact,
            plan_revision_id=plan_revision_id,
            preserve_take_ids=preserve_take_ids,
            stopped_run_id=stopped_run_id,
        )

    def _run_reviewable_generation(
        self,
        payload: dict[str, Any],
        progress,
        cancel_event,
        *,
        resolved_snapshot: Any = None,
        job_id: str | None = None,
    ) -> dict[str, Any]:
        return _start_run_reviewable_generation(
            self._generation_start_context(),
            payload,
            progress,
            cancel_event,
            resolved_snapshot=resolved_snapshot,
            job_id=job_id,
        )

    def run_generation(self, payload, progress, cancel_event):
        """Run synthesis and release any temporary scheduling interruption."""
        try:
            return self._run_generation(payload, progress, cancel_event)
        finally:
            try:
                from ..jobs.generation_scheduling import interrupted_run_id

                # A queued sibling's cancellation can transfer permission
                # after this worker loaded its payload. Read durable ownership;
                # the resume transaction rechecks it against concurrent pauses.
                with self.database.session() as session:
                    child = session.get(GenerationRun, str(payload.get("generation_run_id") or ""))
                    source_id = (
                        interrupted_run_id(child)
                        if child is not None
                        and child.resume_source_on_completion
                        and child.status
                        in {"completed", "partial", "failed", "canceled", "cancelled"}
                        else None
                    )
                    child_id = child.id if child is not None else None
                if child_id and source_id:
                    self._resume_generation_after_regeneration(child_id, source_id)
            except Exception:
                logger.exception("Could not release the temporary regeneration pause.")

    def run_generation_admission(self, payload, progress, cancel_event):
        from ..generation.generation_admission import run_generation_admission

        return run_generation_admission(
            self.database, self.jobs, self.artifacts, payload, progress, cancel_event
        )

    def _generation_execution_context(self) -> GenerationExecutionContext:
        return GenerationExecutionContext(
            database=self.database,
            paths=self.paths,
            artifacts=self.artifacts,
            manager_bridge=self.manager_bridge,
            tts_providers=self.tts_providers,
            _session_record=self._session_record,
            _session_dir=self.files.session_dir,
            _usable_language=self._usable_language,
            _optimize_generation_texts=self._optimize_generation_texts,
            _tts_urls=speech_service_urls,
            _negotiated_tts_batch_size=self._negotiated_tts_batch_size,
            prepare_audio_cpp_voice_reference=self.voice_references.prepare_audio_cpp,
            _ensure_qwen_cloned_voice=self.voice_references.require_qwen_voice,
            _start_streaming_tts_batch=self._start_streaming_tts_batch,
            _verification_metadata=self._verification_metadata,
            _tts_usage_event=tts_usage_event,
            _resume_generation_after_regeneration=self._resume_generation_after_regeneration,
            _finalize_run_audio_verification=self._finalize_run_audio_verification,
            _hydrate_tts_settings=hydrate_tts_settings,
            _apply_segment_tts_overrides=_apply_segment_tts_overrides,
            _apply_selected_segment_tts_override=_apply_selected_segment_tts_override,
            _secret_free_tts_settings=_secret_free_tts_settings,
            _voiceover_second_pass=_voiceover_second_pass,
            _logger=logger,
            _repair_early_generation_blocks=self._repair_early_generation_blocks,
            _regroup_generation_blocks=self._regroup_generation_blocks,
            secret_redactor=self.jobs.secret_redactor,
        )

    def _repair_early_generation_blocks(
        self,
        run_id: str,
        progress: Progress,
        cancel_event: threading.Event,
        *,
        stage_job_id: str | None = None,
        thresholds: dict[str, int] | None = None,
    ) -> dict[str, Any]:
        from ..repair.voiceover_repair import repair_early_blocks

        # Omitted keys stay absent so the facade call keeps its exact shape.
        repair_kwargs: dict[str, Any] = {}
        if stage_job_id is not None:
            repair_kwargs["stage_job_id"] = stage_job_id
        if thresholds is not None:
            repair_kwargs["thresholds"] = thresholds
        return repair_early_blocks(self, run_id, progress, cancel_event, **repair_kwargs)

    def run_repair_existing_generation(
        self, payload: dict[str, Any], progress: Progress, cancel_event: threading.Event
    ) -> dict[str, Any]:
        """Run an explicit passage timing check without redoing source synthesis."""
        from ..access.contracts import ProjectAction
        from ..access.generation_resource_policy import require_generation_resource_access

        run_id = str(payload.get("generation_run_id") or "")
        session_id = str(payload.get("session_id") or "")
        with self.database.session() as session:
            require_generation_resource_access(session, "run", run_id, ProjectAction.RUN)
            run = session.get(GenerationRun, run_id)
            plan = session.scalar(
                select(GenerationPlan).where(GenerationPlan.session_id == session_id)
            )
            # A continuation names the interrupted pass's root, whose child is
            # the active revision; the predicate proves that state instead of
            # requiring the root to still be active.
            from ..generation.repair_continuation import interrupted_repair_pass

            if (
                run is None
                or run.session_id != session_id
                or run.status != "completed"
                or plan is None
                or (
                    plan.active_revision_id != run.plan_revision_id
                    and interrupted_repair_pass(session, run_id) is None
                )
            ):
                raise ValueError("Completed run is no longer on the active speech plan.")
        # An explicit request does not consult the frozen automatic-pass flag:
        # it was admitted with the thresholds resolved at request time.
        thresholds = payload.get("repair_thresholds")
        result = self._repair_early_generation_blocks(
            run_id,
            progress,
            cancel_event,
            stage_job_id=str(payload.get("_job_id") or "") or None,
            thresholds=thresholds if isinstance(thresholds, dict) else None,
        )
        return {"source_generation_run_id": run_id, **result}

    def run_repair_preview(
        self, payload: dict[str, Any], progress: Progress, cancel_event: threading.Event
    ) -> dict[str, Any]:
        """Measure the repair preview; CPU only, never synthesises or stages."""
        from ..access.contracts import ProjectAction
        from ..access.generation_resource_policy import require_generation_resource_access
        from ..repair.voiceover_repair import preview_early_blocks

        run_id = str(payload.get("generation_run_id") or "")
        with self.database.session() as session:
            require_generation_resource_access(session, "run", run_id, ProjectAction.RUN)
        thresholds = payload.get("repair_thresholds")
        progress(0.05, "Measuring speech placement")
        result = preview_early_blocks(
            self.database,
            self.paths,
            run_id,
            thresholds=thresholds if isinstance(thresholds, dict) else None,
            cancel_event=cancel_event,
        )
        progress(1.0, "Timing preview complete")
        return result

    def _regroup_generation_blocks(
        self, run_id: str, progress: Progress, cancel_event: threading.Event
    ) -> dict[str, Any]:
        from ..repair.voiceover_regroup import repair_regroup_blocks

        return repair_regroup_blocks(self, run_id, progress, cancel_event)

    def _run_generation(self, payload, progress, cancel_event):
        """Generate immutable per-segment takes with safe pause and resume boundaries."""
        return _execution_run_generation(
            self._generation_execution_context(), payload, progress, cancel_event
        )

    def refresh_outputs(self, payload, progress, cancel_event):
        """Regenerate stale takes and make a branch refresh's requested outputs."""
        from ..languages.translation_refresh import run_refresh_outputs

        return run_refresh_outputs(self, payload, progress, cancel_event)

    def generate_project_export_bundle(self, payload, progress, cancel_event):
        """Publish frozen export receipts without constructing request services."""
        from types import SimpleNamespace

        from ..languages.project_export_bundles import ProjectExportBundleService

        worker_services = SimpleNamespace(
            database=self.database, paths=self.paths, artifacts=self.artifacts
        )
        return ProjectExportBundleService(worker_services).generate(payload, progress, cancel_event)

    def copy_current_project(self, payload, progress, cancel_event):
        """Copy frozen saved state through the existing leased queue."""
        from ..project_copy.copy_jobs import ProjectCopyWorker

        audit = self._copy_audit or AuditService(self.database, self.jobs.secret_redactor)
        return ProjectCopyWorker(self.database, self.paths, self.jobs, audit).run(
            payload, progress, cancel_event
        )

    def create_translation_project(self, payload, progress, cancel_event):
        """Fork a pinned source into language branches through the leased queue."""
        from ..languages.translation_project_jobs import run_creation

        return run_creation(
            self.database,
            self.paths,
            self.artifacts,
            payload,
            progress=progress,
            cancel_event=cancel_event,
        )

    def generate_video_preview(self, payload, progress, cancel_event):
        """Generate a bounded compatible derivative without changing its source."""
        from ..artifacts.video_previews import VideoPreviewService

        return VideoPreviewService(self.database, self.paths, self.artifacts, self.jobs).generate(
            payload, progress, cancel_event
        )

    def _audio_preview_context(self) -> AudioPreviewContext:
        return AudioPreviewContext(
            paths=self.paths,
            artifacts=self.artifacts,
            resolve_input=lambda artifact_id: self.files.resolve_input(artifact_id),
            session_dir=lambda session_id: self.files.session_dir(session_id),
            new_id=lambda: new_id(),
        )

    def generate_audio_preview(self, payload, progress, cancel_event):
        return _generate_audio_preview_impl(
            self._audio_preview_context(), payload, progress, cancel_event
        )

    def preview_output_mix(self, payload, progress, cancel_event):
        return _preview_output_mix_impl(
            self._audio_preview_context(), payload, progress, cancel_event
        )

    def assemble_generation_output(self, payload, progress, cancel_event):
        return self.delivery.assemble(payload, progress, cancel_event)

    def export_variant(self, payload, progress, cancel_event):
        return self.delivery.export_variant(payload, progress, cancel_event)

    def export(self, payload, progress, cancel_event):
        return self.delivery.export(payload, progress, cancel_event)

    def generate_waveform(self, payload, progress, cancel_event):
        return run_waveform(
            self.database, self.paths, self.artifacts, self.files, payload, progress, cancel_event
        )

    def apply_pdf_edits(self, payload, progress, cancel_event):
        return run_pdf_edits(
            self.database, self.paths, self.artifacts, self.files, payload, progress, cancel_event
        )

    def export_session_bundle(self, payload, progress, cancel_event):
        from ..sessions.bundle_jobs import run_bundle_export

        return run_bundle_export(
            self.database,
            self.paths,
            self.artifacts,
            self.files,
            self._session_record,
            payload,
            progress,
            cancel_event,
        )

    def import_session_bundle(self, payload, progress, cancel_event):
        from ..sessions.bundle_jobs import run_bundle_import

        return run_bundle_import(
            self.database, self.paths, self.files, payload, progress, cancel_event
        )

    def continue_workflow(self, payload, progress, cancel_event):
        return WorkflowContinuation(
            self.database,
            self,
            self.delivery,
            self.handler_registry,
            self._run_reviewable_generation,
            self.jobs.redact_diagnostic,
        ).run(payload, progress, cancel_event)
