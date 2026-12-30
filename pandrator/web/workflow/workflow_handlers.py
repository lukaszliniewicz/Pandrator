"""Worker adapters that run existing Pandrator engines without Qt."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os as os  # Preserve the shared module seam for preview monkeypatches.
import re
import threading
import time
import unicodedata
from collections import OrderedDict
from copy import deepcopy
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from pandrator.logic import tts_service_catalogue as catalogue
from pandrator.logic.dubbing.languages import (
    require_distinct_translation_languages,
    translation_source_language_from_settings,
)
from pandrator.logic.dubbing.settings import normalize_correction_style
from pandrator.logic.dubbing.transcript_normalization import load_transcript
from pandrator.logic.frozen import copy_sharing_frozen
from pandrator.logic.tts_retry import DEFAULT_TTS_MAX_ATTEMPTS, retry_reason_suffix
from pandrator.runtime import DataPaths

from ..access.speech_preview_policy import preview_execution_workspace
from ..accounts.audit import AuditService
from ..artifacts.artifact_selection import selected_artifacts
from ..artifacts.artifacts import ArtifactService, sha256_file
from ..credentials.credentials import (
    hydrate_stt_settings,
    hydrate_tts_settings,
    redact_inline_secrets,
    resolve_auxiliary_credential,
)
from ..db.database import Database
from ..db.models import (
    Artifact,
    Document,
    DocumentRevision,
    GenerationPlan,
    GenerationRun,
    MediaEditPlan,
    MediaEditPlanRevision,
    OutcomePlan,
    OutputAssembly,
    Segment,
    SessionRecord,
    SessionSource,
    SourceAsset,
    TimedWord,
    UsageEvent,
    Voice,
    new_id,
    utcnow,
)
from ..exports.workflow_export import export as _export
from ..exports.workflow_output_assembly import (
    assemble_generation_output as _assemble_generation_output,
)
from ..generation.audio_verification import add_run_rms_warning, run_rms_outliers, verify_audio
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
from ..generation.workflow_generation_binding import (
    subtitle_speaker_map as _binding_subtitle_speaker_map,
)
from ..generation.workflow_generation_execution import GenerationExecutionContext
from ..generation.workflow_generation_execution import run_generation as _execution_run_generation
from ..generation.workflow_generation_finalization import finalize_run_audio_verification
from ..generation.workflow_generation_start import (
    GenerationStartContext,
    count_recorded_with_other_settings,
)
from ..generation.workflow_generation_start import (
    run_reviewable_generation as _start_run_reviewable_generation,
)
from ..jobs.job_inputs import artifact_job_ownership
from ..jobs.jobs import JobQueue
from ..jobs.workflow_fingerprints import _stage_settings_fingerprint as _stage_settings_fingerprint
from ..jobs.workflow_generation_protocols import Progress
from ..jobs.workflow_inputs import workflow_transformations
from ..jobs.workflow_output_context import OutputWorkflowContext
from ..media_edit.workflow_media_edit_render import MediaEditRenderContext
from ..media_edit.workflow_media_edit_render import media_edit_render as _media_edit_render_impl
from ..plans.generation_plan_store import GenerationPlanStoreContext, PreparedGenerationPlanRows
from ..plans.generation_plan_store import (
    prepare_generation_plan_rows as _prepare_generation_plan_rows_impl,
)
from ..plans.generation_plan_store import store_generation_plan as _store_generation_plan_impl
from ..plans.workflow_speech_optimization import SpeechOptimizationContext
from ..plans.workflow_speech_optimization import (
    optimize_generation_texts as _optimize_generation_texts_impl,
)
from ..plans.workflow_speech_optimization import optimize_tts as _optimize_tts_impl
from ..plans.workflow_speech_optimization import (
    save_speech_plan_proposals as _save_speech_plan_proposals_impl,
)
from ..settings.outcome_plans import apply_outcome_to_settings, resolve_workflow_inputs
from ..settings.project_choices import VOICES_STAY, acts_for_guest
from ..settings.settings_policy import selected_translation_backend
from ..settings.workflow_stage_types import stage_key_from_input, stage_settings_from_input
from ..settings.workflow_stages import (
    _generation_segmentation_settings,
    _speech_block_settings,
    matches_active_media_edit_revision,
)
from ..sources.source_urls import parse_source_url
from ..sources.workflow_web_research import WebResearchContext
from ..sources.workflow_web_research import research_metadata as _research_metadata_impl
from ..sources.workflow_web_research import run_stage_web_research as _run_stage_web_research_impl
from ..subtitles.export_contract import export_requires_generation_assembly
from ..subtitles.logical_passages import (
    load_timing_reference,
    map_output_passages,
    passage_srt,
    pin_raw_source_passages,
    same_timing_language,
)
from ..subtitles.subtitle_sources import labels_left_in_text
from ..subtitles.workflow_srt_documents import _dominant_speaker as _dominant_speaker
from ..subtitles.workflow_srt_documents import _hash_segments as _hash_segments
from ..subtitles.workflow_srt_documents import _structured_speaker as _structured_speaker
from ..subtitles.workflow_srt_documents import store_srt_document_in_session
from ..subtitles.workflow_subtitle_transforms import SubtitleTransformContext
from ..subtitles.workflow_subtitle_transforms import correct as _correct_impl
from ..subtitles.workflow_subtitle_transforms import translate as _translate_impl
from ..transcription.workflow_caption_alignment import CaptionAlignmentContext
from ..transcription.workflow_caption_alignment import (
    transcribe_media_edit_with_caption as _transcribe_media_edit_with_caption_impl,
)
from ..transcription.workflow_caption_alignment import (
    transcribe_media_edit_with_ctc as _transcribe_media_edit_with_ctc_impl,
)
from ..voices.google_voice_design import design_google_voice as _design_google_voice_impl
from ..voices.workflow_voice import VoiceWorkflowContext
from ..voices.workflow_voice import convert_with_rvc as _voice_convert_with_rvc
from ..voices.workflow_voice import normalize_voice_recording as _voice_normalize_voice_recording
from ..voices.workflow_voice import publish_voice as _voice_publish_voice
from ..voices.workflow_voice import transcribe_voice as _voice_transcribe_voice
from ..voices.workflow_voice import unpublish_voice as _voice_unpublish_voice
from ..voices.workflow_voice import upload_rvc_model as _voice_upload_rvc_model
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


def _media_edit_token_count(text: str) -> int:
    """Count authoritative lexical tokens using media-edit normalization."""

    return sum(
        bool(
            "".join(
                character
                for character in unicodedata.normalize("NFKC", token).casefold()
                if character.isalnum()
            )
        )
        for token in re.findall(r"\S+", text)
    )


def _scaled_progress_callback(progress, start: float, end: float):
    """Map a child operation's 0..1 progress into a reserved job span."""
    lower = max(0.0, min(1.0, float(start)))
    upper = max(lower, min(1.0, float(end)))

    def report(value: float, detail: str | None = None) -> None:
        try:
            fraction = max(0.0, min(1.0, float(value)))
        except (TypeError, ValueError):
            fraction = 0.0
        progress(lower + (upper - lower) * fraction, detail)

    return report


def _fraction_message_callback(progress, start: float, end: float):
    """Map messages containing ``current/total`` into a bounded progress span."""
    mapped = _scaled_progress_callback(progress, start, end)
    last_fraction = 0.0

    def report(message: str) -> None:
        nonlocal last_fraction
        detail = str(message)
        matches = re.findall(r"(\d+)\s*/\s*(\d+)", detail)
        if matches:
            current, total = (int(value) for value in matches[0])
            if total > 0:
                # These messages are emitted immediately before the numbered
                # unit starts, so only earlier units are complete.
                last_fraction = max(
                    last_fraction,
                    max(0.0, min(1.0, (current - 1) / total)),
                )
        mapped(last_fraction, detail)

    return report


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
    mapped = _scaled_progress_callback(progress, start, end)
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
        from ..media_edit.media_edit import MediaEditService

        self.media_edit = MediaEditService(database, self.artifacts, self._session_dir)
        if tts_providers is None:
            from ..providers.tts_providers import TtsProviderRegistry

            tts_providers = TtsProviderRegistry()
        self.tts_providers = tts_providers
        self.manager_bridge = manager_bridge
        self.jobs = jobs or JobQueue(database)
        self._copy_audit = audit
        from ..sounds.sound_mix_service import SoundMixService

        self.sound_mixes = sound_mixes or SoundMixService(
            database, paths, self.artifacts, self.jobs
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
                self._session_dir,
                paths,
            )
        self.subtitle_evidence = subtitle_evidence
        self._audio_cpp_voice_ref_cache: OrderedDict[str, str] = OrderedDict()
        self._audio_cpp_voice_ref_cache_lock = threading.Lock()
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

    def prepare_audio_cpp_voice_reference(
        self,
        settings: dict[str, Any],
        *,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Link the selected local voice to the newest ready WAV reference."""
        from ..ownership.voice_identity import voice_creation_workspace

        with self.database.session() as session:
            workspace_id = voice_creation_workspace(session, workspace_id=workspace_id).id
        prepared = deepcopy(settings or {})
        if self.tts_providers.service_id_for_settings(prepared) != "audio_cpp":
            return prepared
        if "audio_cpp_voice_ref" in prepared:
            return prepared

        from ..voices.voice_library import resolve_audio_cpp_voice_reference

        with self.database.session() as session:
            match = resolve_audio_cpp_voice_reference(
                session, self.paths, prepared, workspace_id=workspace_id
            )

        if match is None:
            return prepared
        content_hash, path, _artifact, sample = match
        with self._audio_cpp_voice_ref_cache_lock:
            encoded = self._audio_cpp_voice_ref_cache.get(content_hash)
            if encoded is None:
                encoded = "data:audio/wav;base64," + base64.b64encode(path.read_bytes()).decode(
                    "ascii"
                )
                self._audio_cpp_voice_ref_cache[content_hash] = encoded
                self._audio_cpp_voice_ref_cache.move_to_end(content_hash)
                while len(self._audio_cpp_voice_ref_cache) > 8:
                    self._audio_cpp_voice_ref_cache.popitem(last=False)
            else:
                self._audio_cpp_voice_ref_cache.move_to_end(content_hash)
        prepared["audio_cpp_voice_ref"] = {
            "type": "base64",
            "data": encoded,
        }
        prepared["audio_cpp_voice_ref_hash"] = content_hash
        prepared["audio_cpp_reference_text"] = (
            str(sample.transcript or "").strip() if sample.transcript_reviewed else ""
        )
        return deepcopy(prepared)

    def preview_tts_voice(self, payload, progress, cancel_event):
        """Generate a workspace audition under current execution and IO fences."""
        from sqlalchemy.orm import Session

        from pandrator.logic import tts_handler
        from pandrator.logic.tts_io_policy import TtsIoDenied, tts_io_scope
        from pandrator.logic.tts_service_identity import (
            SERVICE_ADDRESS_SETTINGS,
            normalize_service_id,
        )

        from ..cast.speech_input_contracts import SpeechInputOwner, validate_speech_input_pin
        from ..cast.speech_inputs import check_speech_input, load_speech_input
        from ..ownership.credential_identity import credential_namespace
        from ..ownership.usage_identity import bind_usage_ownership
        from ..providers.speech_preview_settings import public_preview_settings
        from ..providers.voice_provider_settings import check_voice_provider_settings

        captured_workspace: str | None = None
        host_allowed: bool | None = None
        speech_input = validate_speech_input_pin(payload.get("speech_input"))
        retained_audio_hash: str | None = None

        def prove(session: Session | None = None) -> str:
            if session is None:
                with self.database.snapshot_session() as current:
                    return prove(current)
            owner = preview_execution_workspace(
                session, payload, expected_workspace_id=captured_workspace
            )
            check_voice_provider_settings(session, payload, owner)
            if (
                host_allowed is not None
                and credential_namespace(session, owner).host_credentials_allowed != host_allowed
            ):
                raise ValueError("The host credential policy changed during execution.")
            if speech_input is not None:
                check_speech_input(
                    session,
                    speech_input,
                    owner=SpeechInputOwner(owner),
                    audio_sha256=retained_audio_hash,
                )
            return owner

        with self.database.snapshot_session() as session:
            workspace_id = prove(session)
            captured_workspace = workspace_id
            host_allowed = credential_namespace(session, workspace_id).host_credentials_allowed
        text = str(payload.get("text") or "").strip()
        if not text:
            raise ValueError("Preview text is required.")
        submitted = dict(payload.get("settings") or {})

        def hydrate() -> tuple[dict[str, Any], str, str]:
            prove()
            current = hydrate_tts_settings(
                self.database,
                self.paths,
                submitted,
                manager_bridge=self.manager_bridge,
                workspace_id=workspace_id,
            )
            prove()
            selected = str(current.get("service") or current.get("tts_service") or "XTTS")
            if selected.strip().lower() in {"openai compatible", "openai-compatible", "custom"}:
                selected = str(current.get("openai_audio_endpoint") or selected)
            profile = tts_handler.get_service_config(current, selected) or {}
            connection_id = normalize_service_id(profile.get("id") or profile.get("name"))
            if not connection_id or (
                current.get("preview_service_id")
                and normalize_service_id(current["preview_service_id"]) != connection_id
            ):
                raise ValueError("The preview service no longer matches its saved connection.")
            key_env = str(profile.get("api_key_env") or "")
            key = str(profile.get("api_key") or "")
            if host_allowed and key_env:
                key = os.getenv(key_env, "").strip() or key
            identity = {
                name: profile.get(name)
                for name in (
                    "id",
                    "adapter",
                    "api_base",
                    "base_url",
                    "connection_mode",
                    "vertex_project",
                    "vertex_location",
                    "location",
                )
            }
            identity["credential"] = key
            pin = hashlib.sha256(
                json.dumps(identity, sort_keys=True, default=str).encode()
            ).hexdigest()
            return current, pin, key

        settings, credential_pin, credential_value = hydrate()

        def before_io() -> None:
            if cancel_event.is_set():
                raise ValueError("Voice preview was cancelled before its next request.")
            _current, current_pin, _credential = hydrate()
            if current_pin != credential_pin:
                raise ValueError("The preview connection or credential changed during execution.")

        if cancel_event.is_set():
            return {}
        progress(0.1, "Requesting voice preview")
        urls = self._tts_urls(settings)
        service_id = normalize_service_id(
            settings.get("preview_service_id")
            or self.tts_providers.service_id_for_settings(settings)
        )
        adapter_id = self.tts_providers.service_id_for_settings(settings)
        api_base = str(settings.get("preview_api_base") or "").strip()
        url_key = SERVICE_ADDRESS_SETTINGS.get(adapter_id)
        if url_key and api_base:
            urls[url_key] = api_base
        with self.jobs.secret_redactor.scoped_values((credential_value,)):
            try:
                with tts_io_scope(
                    before_io,
                    allow_environment_credentials=host_allowed,
                    allow_host_adc=host_allowed,
                    redact_diagnostic=self.jobs.secret_redactor.redact,
                ):
                    before_io()
                    if "speech_input" not in payload:
                        settings = self.prepare_audio_cpp_voice_reference(
                            settings, workspace_id=workspace_id
                        )
                    elif speech_input is not None:
                        settings = load_speech_input(
                            self.database,
                            self.paths,
                            speech_input,
                            settings,
                            owner=SpeechInputOwner(workspace_id),
                            before_io=before_io,
                        )
                        retained_audio_hash = str(settings.get("audio_cpp_voice_ref_hash") or "")
                        if not retained_audio_hash:
                            raise ValueError("The retained speech reference is unavailable.")
                    before_io()
                    self._ensure_qwen_cloned_voice(
                        settings,
                        base_url=urls["kobold_qwen_base_url"],
                        verified=set(),
                        workspace_id=workspace_id,
                    )
                    before_io()
                    audio = self.tts_providers.synthesize(
                        text,
                        settings,
                        max_attempts=int(settings.get("max_attempts") or DEFAULT_TTS_MAX_ATTEMPTS),
                        cancel_event=cancel_event,
                        retry_callback=lambda attempt, total, delay, reason="": progress(
                            0.1,
                            f"Voice preview retry {attempt} of {total} in {delay:.1f}s"
                            + retry_reason_suffix(reason),
                        ),
                        recovery_callback=lambda cycle, total, timeout: progress(
                            0.1,
                            f"Waiting for Qwen3 TTS to recover ({cycle}/{total}, up to {timeout:.0f}s)",
                        ),
                        **urls,
                    )
            except TtsIoDenied:
                raise
            except Exception as error:
                import traceback

                message = self.jobs.secret_redactor.redact(error)
                trace = self.jobs.secret_redactor.redact(traceback.format_exc())
                logger.error("Voice preview failed: %s\n%s", message, trace)
                raise RuntimeError(message) from None
        if cancel_event.is_set():
            return {}
        if audio is None:
            raise RuntimeError("The speech service did not return preview audio.")
        prove()
        generation_prompt = str(settings.get("generation_prompt") or "").strip()
        seed = settings.get("seed")
        if seed is None:
            seed = settings.get("audio_cpp_seed")
        preview_identity = {
            "service_id": service_id,
            "service_adapter": str(settings.get("preview_adapter") or ""),
            "model": str(settings.get("model") or ""),
            "voice": str(settings.get("voice") or ""),
            "language": str(settings.get("language") or ""),
            "preview_text": text,
            "generation_prompt": generation_prompt,
            "seed": seed if seed is not None else None,
        }
        preview_job_id = str(payload.get("_job_id") or "").strip() or new_id()
        preview_key = hashlib.sha256(
            json.dumps(
                {**preview_identity, "preview_job_id": preview_job_id, "attempt_id": new_id()},
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        prove()
        target_dir = self.paths.artifacts / "tts-previews" / workspace_id
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / f"{preview_key}.wav"
        identity = None
        committed = False
        try:
            prove()
            with target.open("xb") as output:
                stat = os.fstat(output.fileno())
                identity = stat.st_dev, stat.st_ino
                audio.export(output, format="wav")
            preview_settings = public_preview_settings(settings)
            prepared = self.artifacts.prepare_registration(target, settings=preview_settings)
            with self.database.immediate_session() as session:
                prove(session)
                artifact = self.artifacts.register_in_session(
                    session,
                    target,
                    kind="audio",
                    role="tts_voice_preview",
                    workspace_id=workspace_id,
                    settings=preview_settings,
                    parent_ids=[speech_input["artifact_id"]] if speech_input is not None else None,
                    metadata={
                        **preview_identity,
                        "preview_job_id": preview_job_id,
                        "service": settings.get("service"),
                        "generation_settings": preview_settings,
                    },
                    _prepared=prepared,
                )
                session.flush()
                usage = self._tts_usage_event(
                    "",
                    settings,
                    text,
                    len(audio),
                    job_id=str(payload.get("_job_id") or "") or None,
                    artifact_id=artifact.id,
                )
                if usage is not None:
                    bind_usage_ownership(session, usage)
                    session.add(usage)
            committed = True
        finally:
            if not committed and identity is not None:
                try:
                    stat = target.lstat()
                    if (stat.st_dev, stat.st_ino) == identity:
                        target.unlink()
                except OSError:
                    pass
        progress(1.0, "Preview ready")
        return {"artifact_id": artifact.id, "duration_ms": len(audio), "workspace_id": workspace_id}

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
            _resolve_input=self._resolve_input,
            _session_dir=self._session_dir,
            _operation_dir=self._operation_dir,
            _session_record=self._session_record,
            _store_generation_plan=self._store_generation_plan,
            _validate_download_url=self._validate_download_url,
            _scaled_progress_callback=_scaled_progress_callback,
            _fraction_message_callback=_fraction_message_callback,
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

    def _matches_active_media_edit_revision(
        self, session_id: str, artifact: Artifact | None
    ) -> bool:
        if artifact is None or artifact.role != "media_edit_subtitles":
            return False
        with self.database.session() as session:
            revision = session.scalar(
                select(MediaEditPlanRevision)
                .join(
                    MediaEditPlan,
                    MediaEditPlan.active_revision_id == MediaEditPlanRevision.id,
                )
                .where(MediaEditPlan.session_id == session_id)
            )
        return matches_active_media_edit_revision(artifact, revision)

    def continue_workflow(self, payload, progress, cancel_event):
        """Run only missing/stale included prerequisites, then the requested outcome stage."""
        from ..access.delivery_execution_policy import (
            capture_delivery_execution,
            delivery_child_scope,
            require_delivery_execution,
        )
        from ..access.source_preparation_policy import source_processing_child_scope
        from ..exports.delivery_runtime import DeliveryRuntime
        from ..jobs.workflow_output_context import output_access_options
        from ..settings.workflow_stages import AUDIOBOOK_STAGES, DUBBING_STAGES, MEDIA_EDIT_STAGES

        with self.database.snapshot_session() as session:
            delivery = capture_delivery_execution(session, payload, entry="continue_workflow")
        source_context = DeliveryRuntime(
            self._output_workflow_context(), delivery, cancel_event
        ).input_context()
        session_id = str(payload.get("session_id") or "")
        # A continuation queued by an earlier release may still name a stage
        # by a retired key.
        target_key = stage_key_from_input(str(payload.get("target_stage") or "generate_audio"))
        expected_speech_revision = str(payload.get("speech_plan_revision_id") or "")
        if expected_speech_revision:
            with self.database.session() as session:
                require_delivery_execution(session, delivery)
                current_plan = session.scalar(
                    select(GenerationPlan).where(GenerationPlan.session_id == session_id)
                )
                if (
                    current_plan is None
                    or current_plan.active_revision_id != expected_speech_revision
                ):
                    from ..settings.settings_policy import RevisionConflict

                    raise RevisionConflict(
                        "The speech plan changed after this workflow was queued. Review the current revision and start again."
                    )
        record = source_context._session_record(session_id)
        definitions = (
            AUDIOBOOK_STAGES
            if record.workflow_kind == "audiobook"
            else MEDIA_EDIT_STAGES
            if record.workflow_kind == "media_edit"
            else DUBBING_STAGES
        )
        is_srt_source = False
        if record.workflow_kind != "audiobook":
            upload = self._latest_stage_input(
                session_id,
                ("upload",),
                **output_access_options(source_context),
            )
            filename = (
                str(
                    (upload.metadata_json or {}).get("original_filename") or upload.relative_path
                ).lower()
                if upload
                else ""
            )
            is_srt_source = filename.endswith((".srt", ".vtt"))
            if is_srt_source:
                definitions = tuple(item for item in definitions if item.key != "transcribe")
        target_index = next(
            (index for index, item in enumerate(definitions) if item.key == target_key),
            None,
        )
        if target_index is None:
            raise ValueError(f"Unknown continuation stage: {target_key}")
        included = set(record.included_stages_json or [])
        with self.database.session() as session:
            require_delivery_execution(session, delivery)
            outcome = session.scalar(
                select(OutcomePlan).where(OutcomePlan.session_id == session_id)
            )
            outcome_value = dict(outcome.value_json or {}) if outcome else {}
            transformations = workflow_transformations(session, session_id, outcome, self.database)
        input_choices = resolve_workflow_inputs(record, outcome_value)
        stage_settings = (
            stage_settings_from_input(payload["stage_settings"])
            if isinstance(payload.get("stage_settings"), dict)
            else {}
        )
        direct_settings = (
            payload.get("settings") if isinstance(payload.get("settings"), dict) else {}
        )
        reuse_stages = {
            stage_key_from_input(str(value))
            for value in (payload.get("reuse_stages") or [])
            if str(value)
        }
        rerun_stages = {
            stage_key_from_input(str(value))
            for value in (payload.get("rerun_stages") or [])
            if str(value)
        }
        required = self._continuation_required_stages(
            record.workflow_kind,
            target_key,
            is_srt_source,
            input_choices,
            transformations,
        )
        if record.workflow_kind == "media_edit" and target_key not in {
            "transcribe",
            "edit_media",
        }:
            rendered_subtitles = self._latest_stage_input(
                session_id,
                ("media_edit_subtitles",),
                **output_access_options(source_context),
            )
            if not self._matches_active_media_edit_revision(session_id, rendered_subtitles):
                raise ValueError(
                    "Review and render the media edit before running downstream stages."
                )
        stage_keys = self._continuation_stage_keys(included, required)
        uses_generated_audio = True
        if target_key == "export":
            from ..subtitles.export_contract import export_uses_generated_audio

            export_settings: dict[str, Any] = {}
            resolved_settings_snapshot = payload.get("resolved_settings_snapshot")
            if isinstance(resolved_settings_snapshot, dict):
                export_settings.update(
                    {
                        key: value
                        for key, value in resolved_settings_snapshot.items()
                        if not isinstance(value, dict)
                    }
                )
                if isinstance(resolved_settings_snapshot.get("output"), dict):
                    export_settings.update(resolved_settings_snapshot["output"])
            # The flat values are the effective ones: the plan and the export
            # read them, saved settings with this run's own over them.
            export_settings.update(direct_settings)
            try:
                uses_generated_audio = export_uses_generated_audio(
                    workflow_kind=str(record.workflow_kind or "voiceover"),
                    settings=export_settings,
                )
            except ValueError:
                # An unset audio mode never skips speech generation by itself.
                uses_generated_audio = True
        runnable = [
            item
            for index, item in enumerate(definitions)
            if index <= target_index
            and item.executable
            and item.job_kind
            and item.key in stage_keys
            and (uses_generated_audio or item.key not in {"generate_audio", "optimize_tts"})
        ]
        produced: list[dict[str, Any]] = []
        handlers = self.handler_registry
        stage_weights = {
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
        weights = [stage_weights.get(item.key, 0.08) for item in runnable]
        weight_total = sum(weights) or 1.0
        completed_weight = 0.0
        for index, definition in enumerate(runnable):
            if cancel_event.is_set():
                return {"artifacts": produced}
            with self.database.snapshot_session() as session:
                require_delivery_execution(session, delivery)
            raw_stage_settings = stage_settings.get(definition.key)
            settings: dict[str, Any] = (
                dict(raw_stage_settings) if isinstance(raw_stage_settings, dict) else {}
            )
            if definition.key == target_key:
                settings = {**settings, **direct_settings}
            apply_outcome_to_settings(definition.key, settings, transformations)
            deferred_export_assembly = (
                definition.key == "export"
                and export_requires_generation_assembly(
                    workflow_kind=record.workflow_kind,
                    settings=settings,
                )
            )
            with self.database.session() as session:
                require_delivery_execution(session, delivery)
                existing = (
                    selected_artifacts(session, session_id).get(definition.key)
                    if definition.output_role
                    else None
                )
            input_roles = self._continuation_input_roles(
                definition.key,
                definition.prerequisite_roles,
                record.workflow_kind,
                input_choices,
                transformations,
            )
            requested_source_id = (
                str(settings.get("source_artifact_id") or "")
                if definition.key == "translate"
                else ""
            )
            source = self._requested_translation_input(
                session_id,
                requested_source_id,
                **output_access_options(source_context),
            )
            if source is None:
                source = self._latest_stage_input(
                    session_id,
                    input_roles,
                    **output_access_options(source_context),
                )
            reusable = (
                existing is not None
                and definition.key != target_key
                and definition.key not in rerun_stages
            )
            if definition.prerequisite_roles and source is None and not deferred_export_assembly:
                if reusable:
                    # Captions imported without a recording, for example: there
                    # is nothing to make them from again.
                    continue
                raise ValueError(f"Stage '{definition.key}' is missing a required input artifact.")
            if reusable:
                if definition.key in reuse_stages:
                    # The caller explicitly chose to keep the current artifact
                    # even though settings or source lineage changed. This is
                    # meaningful only for prerequisites; the target stage is
                    # always run by the continuation request.
                    continue
                freshness = self._continuation_freshness(
                    session_id,
                    definition.key,
                    settings,
                    existing,
                    source,
                )
                if freshness["settings_match"] and freshness["source_match"]:
                    continue
            if definition.key == "translate":
                require_distinct_translation_languages(
                    translation_source_language_from_settings(settings, record.source_language),
                    str(settings.get("target_language") or record.target_language or ""),
                )
            job_kind = definition.job_kind
            if job_kind is None:
                raise RuntimeError("An executable continuation stage requires a job kind.")
            width = weights[index] / weight_total
            start = completed_weight / weight_total

            def stage_progress(value, detail=None, start=start, width=width):
                progress(
                    min(0.99, start + max(0.0, min(1.0, float(value))) * width),
                    detail,
                )

            handler_payload = {
                "session_id": session_id,
                "source_artifact_id": source.id if source else None,
                "settings": settings,
                "_job_id": str(payload.get("_job_id") or "") or None,
            }
            # Trusted direct callers omit both worker fields. A real queued
            # continuation must preserve its complete lease pair in children.
            if "_lease_generation" in payload:
                handler_payload["_lease_generation"] = payload["_lease_generation"]
            elif handler_payload["_job_id"] is None:
                handler_payload.pop("_job_id")
            requested_agent_runs = payload.get("_agent_run_ids")
            if isinstance(requested_agent_runs, dict):
                run_kind = {
                    "correct": "correction",
                    "translate": "translation",
                    "optimize_tts": "tts_optimization",
                }.get(definition.key)
                if run_kind and requested_agent_runs.get(run_kind):
                    handler_payload["_agent_run_id"] = str(requested_agent_runs[run_kind])
            if definition.key == "export":
                handler_payload["export_contract"] = payload.get("export_contract")
                handler_payload["resolved_settings_snapshot"] = payload.get(
                    "resolved_settings_snapshot"
                )
                if "display_subtitle_snapshot" in payload:
                    handler_payload["display_subtitle_snapshot"] = payload[
                        "display_subtitle_snapshot"
                    ]
            if definition.key == "generate_audio":
                # The audio stage has no handler of its own: it runs as
                # reviewable generation inside this continuation.
                handler_payload["speech_plan_revision_id"] = expected_speech_revision or None
                if payload.get("missing_only"):
                    handler_payload["missing_only"] = True
                if payload.get("completes_generation_run_id"):
                    handler_payload["completes_generation_run_id"] = str(
                        payload["completes_generation_run_id"]
                    )
                result = self._run_reviewable_generation(
                    handler_payload,
                    stage_progress,
                    cancel_event,
                    resolved_snapshot=payload.get("resolved_settings_snapshot"),
                    job_id=str(payload.get("_job_id") or "") or None,
                )
            else:
                handler = handlers[job_kind]
                if definition.key == "export":
                    entry = "export_variant" if deferred_export_assembly else "export"
                    export_handler = self.export_variant if deferred_export_assembly else handler
                    with delivery_child_scope(delivery, entry, handler_payload):
                        result = export_handler(handler_payload, stage_progress, cancel_event)
                elif job_kind in {"source.clean", "text.prepare", "text.optimize_tts"}:
                    with source_processing_child_scope(delivery, job_kind, handler_payload):
                        result = handler(handler_payload, stage_progress, cancel_event)
                else:
                    result = handler(handler_payload, stage_progress, cancel_event)
            if result:
                produced.append({"stage": definition.key, **result})
            if expected_speech_revision and definition.key == "prepare_text":
                # Segment narration stores a new plan revision; later stages of
                # this same continuation guard on the revision it stored.
                # Not the plan's active one by now: an edit made meanwhile must
                # still stop this continuation.
                expected_speech_revision = str(
                    (result or {}).get("generation_plan_revision_id") or expected_speech_revision
                )
            completed_weight += weights[index]
            if definition.key == "generate_audio" and str((result or {}).get("status") or "") in {
                "paused",
                "canceled",
            }:
                return {"artifacts": produced, "target_stage": target_key}
        progress(1.0, "Workflow continuation finished")
        return {"artifacts": produced, "target_stage": target_key}

    def _session_dir(self, session_id: str) -> Path:
        with self.database.session() as session:
            record = session.get(SessionRecord, session_id)
            if record is None:
                raise ValueError(f"Session not found: {session_id}")
            path = self.paths.sessions / record.storage_key
        path.mkdir(parents=True, exist_ok=True)
        return path

    def _operation_dir(self, session_id: str, stage_key: str) -> Path:
        """Allocate a unique directory so reruns never overwrite prior files."""
        path = self._session_dir(session_id) / "stage-runs" / f"{stage_key}-{new_id()}"
        path.mkdir(parents=True, exist_ok=False)
        return path

    def _resolve_input(self, artifact_id: str) -> tuple[Artifact, Path]:
        artifact, path = self.artifacts.resolve(artifact_id)
        if not path.is_file():
            raise FileNotFoundError(path)
        return artifact, path

    def _current_media_edit_transcript(self, session_id: str) -> Artifact | None:
        """Return the current caption attachment for a media-edit session."""

        with self.database.session() as session:
            record = session.get(SessionRecord, session_id)
            if record is None or record.workflow_kind != "media_edit":
                return None
            artifact = session.scalar(
                select(Artifact)
                .join(SourceAsset, SourceAsset.artifact_id == Artifact.id)
                .join(SessionSource, SessionSource.source_asset_id == SourceAsset.id)
                .where(
                    SessionSource.session_id == session_id,
                    SessionSource.role == "transcript",
                    SessionSource.is_current.is_(True),
                    SourceAsset.state == "current",
                    Artifact.state == "current",
                )
                .order_by(SessionSource.updated_at.desc(), SessionSource.id.desc())
            )
            if artifact is not None:
                session.expunge(artifact)
            return artifact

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
            _resolve_input=self._resolve_input,
            _operation_dir=self._operation_dir,
            _latest_stage_input=self._latest_stage_input,
            _usable_language=self._usable_language,
            _subtitle_speaker_map=self._subtitle_speaker_map,
            _subtitle_generation_records=self._subtitle_generation_records,
            _store_generation_plan=self._store_generation_plan,
            _generation_source_for_plan_refresh=self._generation_source_for_plan_refresh,
            _generation_language=self._generation_language,
            _materialize_subtitle_generation_plan=self._materialize_subtitle_generation_plan,
            _structured_speaker=_structured_speaker,
            _speech_block_settings=_speech_block_settings,
            _speech_block_generation_mode=_speech_block_generation_mode,
            _generation_segmentation_settings=_generation_segmentation_settings,
            _logger=logger,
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

    def _subtitle_speaker_map(
        self,
        artifact: Artifact,
        source_path: Path | None = None,
    ) -> dict[int, str]:
        return _binding_subtitle_speaker_map(
            self._generation_binding_context(), artifact, source_path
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

    @staticmethod
    def _resolve_run_passage_settings(
        session_id: str,
        payload_settings: dict[str, Any] | None,
        *,
        database=None,
    ) -> tuple[dict[str, int], int]:
        """Resolve the exact effective settings one run constructs with.

        Payload-provided values (resolved job settings or per-run overrides)
        win; otherwise the live session effective settings are read once.
        Invalid values raise instead of silently falling back to defaults.
        """
        from pandrator.logic.dubbing.source_passage_settings import (
            RUNTIME_TO_WEB,
            from_runtime_keys,
            normalize_source_passage_settings,
        )

        from ..settings.workspace_settings import WorkspaceSettingsService

        payload = dict(payload_settings or {})
        has_nested = isinstance(payload.get("source_passages"), dict)
        has_prefixed = any(key in payload for key in RUNTIME_TO_WEB)
        if has_nested or has_prefixed:
            effective = from_runtime_keys(payload)
            try:
                revision = int(payload.get("source_passage_settings_revision") or 0)
            except (TypeError, ValueError) as error:
                raise ValueError("source_passage_settings_revision must be an integer.") from error
            if revision == 0 and database is not None:
                # Provenance only: values stay exactly as the payload resolved
                # them; the live revision is recorded when readable.
                try:
                    with database.session() as session:
                        live = WorkspaceSettingsService(database).get_in_session(
                            session, session_id, "source_passages"
                        )
                    revision = int(live.get("revision") or 0)
                except (KeyError, TypeError, ValueError):
                    revision = 0
            return effective, revision
        if database is None:
            raise ValueError("Source-passage settings are unavailable for this session.")
        with database.session() as session:
            snapshot = WorkspaceSettingsService(database).get_in_session(
                session, session_id, "source_passages"
            )
        return (
            normalize_source_passage_settings(snapshot["effective"]),
            int(snapshot.get("revision") or 0),
        )

    def _prepare_passage_input(
        self,
        artifact: Artifact,
        source_path: Path,
        directory: Path,
        *,
        source_passage_settings: dict[str, Any] | None = None,
        source_passage_settings_revision: int | None = None,
    ) -> tuple[Path, list[dict[str, Any]], dict[int, str]]:
        with self.database.session() as session:
            managed = session.get(Artifact, artifact.id)
            if (
                managed is not None
                and managed.content_hash
                and sha256_file(source_path) != managed.content_hash
            ):
                raise ValueError(
                    "The subtitle file changed after its revision was saved. Import the updated file before processing it."
                )
            if source_passage_settings is None:
                # Resolved once here so construction matches the run ledger;
                # never a second live read mid-job.
                settings_session_id = managed.session_id if managed is not None else ""
                if settings_session_id is None:
                    raise KeyError(None)
                effective, revision = self._resolve_run_passage_settings(
                    settings_session_id,
                    None,
                    database=self.database,
                )
            else:
                from pandrator.logic.dubbing.source_passage_settings import (
                    normalize_source_passage_settings,
                )

                effective = normalize_source_passage_settings(source_passage_settings)
                revision = (
                    0
                    if source_passage_settings_revision is None
                    else int(source_passage_settings_revision)
                )
            rows = (
                pin_raw_source_passages(
                    session,
                    managed,
                    effective=effective,
                    settings_revision=revision,
                )
                if managed
                else []
            )
        if not rows:
            return source_path, [], self._subtitle_speaker_map(artifact, source_path)
        path = directory / f"{source_path.stem}.passages.srt"
        path.write_text(passage_srt(rows), encoding="utf-8")
        return (
            path,
            rows,
            {
                index + 1: str(row.get("speaker") or "")
                for index, row in enumerate(rows)
                if row.get("speaker")
            },
        )

    def _passage_display_settings(self, session_id: str) -> dict[str, Any]:
        from ..settings.settings_policy import adapt_runtime_settings
        from ..settings.workspace_settings import WorkspaceSettingsService

        with self.database.session() as session:
            effective = WorkspaceSettingsService(self.database).get_in_session(
                session,
                session_id,
                "subtitles",
            )["effective"]
        return adapt_runtime_settings("subtitles", effective)

    def _source_passage_run_ledger(
        self,
        session_id: str,
        requested_settings: dict[str, Any],
        *,
        effective: dict[str, int] | None = None,
        settings_revision: int | None = None,
    ) -> dict[str, Any]:
        """Pin effective source-passage settings into a run ledger (no writes).

        The caller resolves ``(effective, revision)`` once via
        :meth:`_resolve_run_passage_settings` and shares it with construction,
        so the ledger always describes what was actually built. Existing
        explicit keys (e.g. per-run overrides) are preserved.
        """
        from pandrator.logic.dubbing.source_passage_settings import (
            SOURCE_PASSAGE_POLICY_VERSION,
            normalize_source_passage_settings,
            source_passage_settings_hash,
            to_runtime_keys,
        )

        if effective is None or settings_revision is None:
            effective, settings_revision = self._resolve_run_passage_settings(
                session_id, requested_settings, database=self.database
            )
        live_effective = normalize_source_passage_settings(effective)
        live_revision = int(settings_revision)
        ledger = dict(requested_settings)
        # Flattened payloads carry only the prefixed runtime keys (never bare
        # min_chars-style names) plus the nested web-key snapshot.
        for key, value in to_runtime_keys(live_effective).items():
            ledger.setdefault(key, value)
        ledger.setdefault("source_passage_policy_version", SOURCE_PASSAGE_POLICY_VERSION)
        ledger.setdefault(
            "source_passage_settings_hash",
            source_passage_settings_hash(live_effective),
        )
        ledger.setdefault("source_passage_settings_revision", live_revision)
        ledger.setdefault("source_passages", deepcopy(live_effective))
        return ledger

    def _render_passage_output(
        self,
        source: Artifact,
        result: Any,
        inputs: list[dict[str, Any]],
        settings: dict[str, Any],
        language: str,
    ) -> tuple[list[dict[str, Any]] | None, dict[int, str]]:
        from pandrator.logic.dubbing.subtitle_projection import project_subtitle_display

        raw_rows = getattr(result, "logical_passages", None)
        if not inputs or raw_rows is None:
            return None, getattr(result, "speaker_by_subtitle", {})
        rows = map_output_passages(raw_rows, inputs)
        with self.database.session() as session:
            managed = session.get(Artifact, source.id)
            words, reference = load_timing_reference(session, managed) if managed else ([], None)
        display = project_subtitle_display(
            rows,
            {**dict(settings.get("_logical_passage_display") or {}), "subtitle_language": language},
            timing_words=words,
            match_source_words=same_timing_language(language, (reference or {}).get("language")),
        )
        Path(result.output_path).write_text(passage_srt(display), encoding="utf-8")
        return rows, {
            index + 1: str(row.get("speaker") or "")
            for index, row in enumerate(display)
            if row.get("speaker")
        }

    def _store_srt_document(
        self,
        session_id: str,
        artifact: Artifact,
        stage: str,
        *,
        language: str | None = None,
        parent_artifact: Artifact | None = None,
        speaker_overrides: dict[int, str] | None = None,
        logical_passages: list[dict[str, Any]] | None = None,
    ) -> tuple[str, str]:
        from pandrator.logic.dubbing.srt_utils import parse_srt

        _record, path = self.artifacts.resolve(artifact.id)
        # What is made from an import with labels in its text has them as well.
        labels_in_text = parent_artifact is not None and labels_left_in_text(parent_artifact)
        segments = parse_srt(path.read_text(encoding="utf-8-sig"), infer_speakers=labels_in_text)
        parent_revision_id = ""
        if parent_artifact:
            with self.database.session() as session:
                managed_parent = session.get(Artifact, parent_artifact.id)
                if managed_parent is not None and managed_parent.session_id is not None:
                    candidate_revision_id = str(
                        (managed_parent.metadata_json or {}).get("revision_id") or ""
                    )
                    if candidate_revision_id:
                        parent_revision_id = (
                            session.scalar(
                                select(DocumentRevision.id)
                                .join(Document, DocumentRevision.document_id == Document.id)
                                .where(
                                    DocumentRevision.id == candidate_revision_id,
                                    Document.session_id == managed_parent.session_id,
                                    Document.session_id.is_not(None),
                                )
                            )
                            or ""
                        )
        parent_file_segments: list[Any] = []
        if parent_artifact and not parent_revision_id:
            try:
                _parent_record, parent_path = self.artifacts.resolve(parent_artifact.id)
                if parent_path.suffix.lower() == ".srt":
                    parent_file_segments = parse_srt(
                        parent_path.read_text(encoding="utf-8-sig"),
                        infer_speakers=labels_in_text,
                    )
            except (KeyError, OSError):
                logger.warning(
                    "Could not load parent subtitle metadata for artifact %s",
                    parent_artifact.id,
                )

        with self.database.session() as session:
            managed = session.get(Artifact, artifact.id)
            if managed is None:
                raise KeyError(artifact.id)
            parents = (
                list(
                    session.scalars(
                        select(Segment)
                        .join(DocumentRevision, Segment.revision_id == DocumentRevision.id)
                        .join(Document, DocumentRevision.document_id == Document.id)
                        .join(Artifact, Document.session_id == Artifact.session_id)
                        .where(
                            Segment.revision_id == parent_revision_id,
                            Artifact.id == parent_artifact.id,
                            Artifact.session_id.is_not(None),
                        )
                        .order_by(Segment.ordinal)
                    ).all()
                )
                if parent_revision_id and parent_artifact is not None
                else []
            )
            return store_srt_document_in_session(
                session,
                session_id,
                artifact,
                managed,
                stage,
                segments,
                parents,
                parent_file_segments,
                language=language,
                speaker_overrides=speaker_overrides,
                logical_passages=logical_passages,
                parent_artifact=parent_artifact,
            )

    def _store_timed_words(
        self,
        revision_id: str,
        metadata_path: Path,
        *,
        segment_by_source_cue_id: dict[str, int] | None = None,
        segment_by_word_ordinal: dict[int, int] | None = None,
    ) -> int:
        transcript = load_transcript(metadata_path)
        canonical_words = transcript.words
        words = [
            {
                "text": word.text,
                "start_ms": word.start_ms,
                "end_ms": word.end_ms,
                "speaker": word.speaker or None,
                "confidence": word.confidence,
                "metadata": dict(word.metadata),
            }
            for word in canonical_words
        ]
        with self.database.session() as session:
            segments = list(
                session.scalars(
                    select(Segment)
                    .where(Segment.revision_id == revision_id)
                    .order_by(Segment.ordinal)
                ).all()
            )
            segments_by_ordinal = {segment.ordinal: segment for segment in segments}
            if segment_by_word_ordinal is not None and any(
                target not in segments_by_ordinal for target in segment_by_word_ordinal.values()
            ):
                raise ValueError("Timed-word ownership references an unknown segment ordinal.")
            assigned_speakers: dict[str, list[Any]] = {}
            for ordinal, word in enumerate(words):
                source_cue_id = str(word["metadata"].get("source_cue_id") or "")
                owner = None
                if segment_by_word_ordinal is not None:
                    owner_ordinal = segment_by_word_ordinal.get(ordinal)
                    if owner_ordinal is not None:
                        owner = segments_by_ordinal[owner_ordinal]
                elif segment_by_source_cue_id and source_cue_id:
                    owner_ordinal = segment_by_source_cue_id.get(source_cue_id)
                    owner = next(
                        (segment for segment in segments if segment.ordinal == owner_ordinal),
                        None,
                    )
                if owner is None and segment_by_word_ordinal is None:
                    owner = next(
                        (
                            segment
                            for segment in segments
                            if segment.start_ms is not None
                            and segment.end_ms is not None
                            and min(segment.end_ms, word["end_ms"])
                            > max(segment.start_ms, word["start_ms"])
                        ),
                        None,
                    )
                if owner is not None and word["speaker"]:
                    assigned_speakers.setdefault(owner.id, []).append(canonical_words[ordinal])
                session.add(
                    TimedWord(
                        revision_id=revision_id,
                        segment_id=owner.id if owner else None,
                        ordinal=ordinal,
                        text=word["text"],
                        start_ms=word["start_ms"],
                        end_ms=word["end_ms"],
                        speaker=word["speaker"],
                        confidence=(
                            float(word["confidence"]) if word["confidence"] is not None else None
                        ),
                        metadata_json=word["metadata"],
                    )
                )

            segment_speaker_candidates = [item for item in transcript.segments if item.speaker]
            for segment in segments:
                if segment.start_ms is None or segment.end_ms is None:
                    continue
                if (
                    str((segment.metadata_json or {}).get("speaker_source") or "")
                    == "model_reviewed"
                ):
                    continue
                speaker_candidates = (
                    assigned_speakers.get(segment.id, []) if words else segment_speaker_candidates
                )
                if not speaker_candidates:
                    continue
                speaker = _dominant_speaker(
                    segment.start_ms,
                    segment.end_ms,
                    speaker_candidates,
                )
                if speaker:
                    segment.speaker = speaker
            revision = session.get(DocumentRevision, revision_id)
            if revision is not None:
                revision.content_hash = _hash_segments(segments)
        return len(words)

    @staticmethod
    def _llm_usage_is_commercial(settings: dict[str, Any], model: str, has_price: bool) -> bool:
        if has_price:
            return True
        if selected_translation_backend(settings) == "deepl":
            return True
        provider = model.split("/", 1)[0].lower() if "/" in model else ""
        if provider in {"ollama", "lm_studio", "local", "custom_local"}:
            return False
        for record in settings.get("llm_provider_configs", []):
            if not isinstance(record, dict):
                continue
            models = {str(item) for item in record.get("models", [])}
            if model not in models and str(record.get("default_model") or "") != model:
                continue
            api_base = str(record.get("api_base") or "").lower()
            if any(host in api_base for host in ("127.0.0.1", "localhost", "0.0.0.0")):
                return False
            return str(record.get("kind") or "commercial").lower() != "local"
        return bool(provider and provider not in {"ollama", "local"})

    def run_speech_preparation(self, payload, progress, cancel_event):
        from ..plans.speech_plan_preparation import run_speech_preparation

        return run_speech_preparation(self, payload, progress, cancel_event)

    def run_performance_analysis(self, payload, progress, cancel_event):
        """Analyse immutable speech blocks into a reviewable pSSML sidecar."""
        from ..plans.performance_plans import run_analysis

        return run_analysis(self, payload, progress, cancel_event)

    def _record_usage(
        self,
        session_id: str,
        stage: str,
        settings: dict[str, Any],
        result,
        *,
        job_id: str | None = None,
        artifact_id: str | None = None,
        generation_run_id: str | None = None,
        agent_run_id: str | None = None,
        request_key: str | None = None,
        running_total: bool = False,
    ) -> None:
        """Enter what a stage has used.

        What an agent run enters again under the same ``request_key`` is another
        paid attempt and adds up, unless it is the ``running_total`` so far.
        """
        sources = tuple(getattr(result, "cost_sources", ()) or ())
        single_source = str(getattr(result, "cost_source", "") or "")
        if single_source and single_source not in sources:
            sources = (*sources, single_source)
        raw_cost = getattr(result, "cost", None)
        cost = (
            float(raw_cost)
            if raw_cost is not None and (sources or float(raw_cost) != 0.0)
            else None
        )
        raw_usage = getattr(result, "usage", {})
        usage = raw_usage if isinstance(raw_usage, dict) else {}
        response_count = int(getattr(result, "response_count", 0) or 0)
        if not response_count:
            try:
                response_count = int(usage.get("provider_response_count") or 0)
            except (TypeError, ValueError):
                response_count = 0
        if cost is None and not response_count and not usage:
            return
        model = str(
            settings.get(f"{stage}_model")
            or settings.get("model_name")
            or settings.get("llm_default_model")
            or settings.get("default_model")
            or "default"
        )
        if stage == "translation" and selected_translation_backend(settings) == "deepl":
            model = "deepl"
        provider = model.split("/", 1)[0] if "/" in model else "default"
        commercial = self._llm_usage_is_commercial(settings, model, cost is not None)
        from ..ownership.usage_identity import bind_usage_ownership

        with self.database.immediate_session() as session:
            candidate = UsageEvent(
                session_id=session_id,
                stage=stage,
                job_id=job_id or None,
                artifact_id=artifact_id or None,
                generation_run_id=generation_run_id or None,
                agent_run_id=agent_run_id or None,
                request_key=request_key or None,
                provider_key=provider,
                model_id=model,
            )
            owner = bind_usage_ownership(session, candidate)
            event = None
            if agent_run_id and request_key:
                event = session.scalar(
                    select(UsageEvent).where(
                        UsageEvent.agent_run_id == agent_run_id,
                        UsageEvent.request_key == request_key,
                    )
                )
            if event is None:
                event = candidate
                session.add(event)
                event.raw_usage_json = {
                    "response_count": 0,
                    "commercial": commercial,
                    "estimated": False,
                }
            else:
                if bind_usage_ownership(session, event) != owner:
                    raise ValueError("The usage replay belongs to another owner.")
                for field in ("session_id", "generation_run_id", "agent_run_id"):
                    previous, submitted = getattr(event, field), getattr(candidate, field)
                    if previous is not None and submitted is not None and previous != submitted:
                        raise ValueError("The usage replay references another execution root.")
                if running_total:
                    event.input_tokens = event.cached_input_tokens = event.output_tokens = 0
                    event.cost_usd = event.cost_source = None
                    event.raw_usage_json = {}
                else:
                    event.raw_usage_json = dict(event.raw_usage_json or {})
            event.job_id = job_id or event.job_id
            event.artifact_id = artifact_id or event.artifact_id
            bind_usage_ownership(session, event)
            event.provider_key = provider
            event.model_id = model
            event.input_tokens = int(event.input_tokens or 0) + int(usage.get("prompt_tokens") or 0)
            event.cached_input_tokens = int(event.cached_input_tokens or 0) + int(
                usage.get("cached_prompt_tokens") or 0
            )
            event.output_tokens = int(event.output_tokens or 0) + int(
                usage.get("completion_tokens") or 0
            )
            if cost is not None:
                event.cost_usd = float(event.cost_usd or 0.0) + cost
            cost_sources = [item for item in str(event.cost_source or "").split(",") if item]
            event.cost_source = ",".join(dict.fromkeys([*cost_sources, *sources])) or None
            raw_usage = event.raw_usage_json
            raw_usage["response_count"] = int(raw_usage.get("response_count") or 0) + response_count
            raw_usage["commercial"] = commercial
            raw_usage["estimated"] = False
            for key, value in usage.items():
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    previous = raw_usage.get(key)
                    if isinstance(value, float) or isinstance(previous, float):
                        raw_usage[key] = float(previous or 0.0) + float(value)
                    else:
                        raw_usage[key] = int(previous or 0) + int(value)
                else:
                    raw_usage[key] = value
            event.raw_usage_json = raw_usage

    @staticmethod
    def _tts_usage_event(
        session_id: str,
        settings: dict[str, Any],
        text: str,
        duration_ms: int,
        *,
        job_id: str | None = None,
        artifact_id: str | None = None,
        generation_run_id: str | None = None,
    ) -> UsageEvent | None:
        from pandrator.logic.tts_handler import estimate_tts_usage

        usage = estimate_tts_usage(text, duration_ms, settings)
        if usage is None:
            return None
        return UsageEvent(
            session_id=session_id or None,
            job_id=job_id or None,
            artifact_id=artifact_id or None,
            generation_run_id=generation_run_id or None,
            stage="tts_generation",
            provider_key=str(usage["provider"]),
            model_id=str(usage["model"]),
            input_tokens=int(usage.get("input_tokens") or 0),
            output_tokens=int(usage.get("output_audio_tokens") or 0),
            cost_usd=usage.get("cost_usd"),
            cost_source=str(usage.get("cost_source") or "") or None,
            raw_usage_json=usage,
        )

    def _transcribe_media_edit_with_caption(
        self,
        *,
        session_id: str,
        source_artifact: Artifact,
        caption_artifact: Artifact,
        transcription_result: Any,
        submitted_settings: dict[str, Any],
        progress,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Project ASR timing onto the authoritative attached captions."""
        return _transcribe_media_edit_with_caption_impl(
            self._caption_alignment_context(),
            session_id=session_id,
            source_artifact=source_artifact,
            caption_artifact=caption_artifact,
            transcription_result=transcription_result,
            submitted_settings=submitted_settings,
            progress=progress,
            cancel_event=cancel_event,
        )

    def _caption_alignment_context(self) -> CaptionAlignmentContext:
        return CaptionAlignmentContext(
            artifacts=self.artifacts,
            _operation_dir=self._operation_dir,
            _store_srt_document=self._store_srt_document,
            _store_timed_words=self._store_timed_words,
            _media_edit_token_count=_media_edit_token_count,
        )

    def _speech_optimization_context(self) -> SpeechOptimizationContext:
        return SpeechOptimizationContext(
            database=self.database,
            artifacts=self.artifacts,
            _resolve_input=self._resolve_input,
            _session_dir=self._session_dir,
            _store_srt_document=self._store_srt_document,
            _with_database_llm_settings=self._with_database_llm_settings,
            _begin_agentic_operation=self._begin_agentic_operation,
            _save_speech_plan_proposals=self._save_speech_plan_proposals,
            _optimization_text_hash=self._optimization_text_hash,
            _record_usage=self._record_usage,
            _scaled_progress_callback=_scaled_progress_callback,
            new_id=new_id,
            utcnow=utcnow,
        )

    def _transcribe_media_edit_with_ctc(
        self,
        *,
        session_id: str,
        source_artifact: Artifact,
        source_path: Path,
        caption_artifact: Artifact,
        submitted_settings: dict[str, Any],
        runtime_settings: dict[str, Any],
        ffmpeg_executable: str,
        crispasr_executable: str,
        progress,
        cancel_event: threading.Event,
    ) -> dict[str, Any]:
        """Align authoritative attached captions without whole-recording ASR."""
        return _transcribe_media_edit_with_ctc_impl(
            self._caption_alignment_context(),
            session_id=session_id,
            source_artifact=source_artifact,
            source_path=source_path,
            caption_artifact=caption_artifact,
            submitted_settings=submitted_settings,
            runtime_settings=runtime_settings,
            ffmpeg_executable=ffmpeg_executable,
            crispasr_executable=crispasr_executable,
            progress=progress,
            cancel_event=cancel_event,
        )

    def transcribe(self, payload, progress, cancel_event):
        from pandrator.logic.cancellable_process import ProcessCancelled
        from pandrator.logic.dubbing.transcription import (
            transcribe_source_file_with_metadata,
        )

        session_id = str(payload.get("session_id") or "")
        source_artifact, source_path = self._resolve_input(
            str(payload.get("source_artifact_id") or "")
        )
        progress(0.05, "Preparing transcription")
        if cancel_event.is_set():
            return {}
        submitted_settings = dict(payload.get("settings") or {})
        runtime_settings = hydrate_stt_settings(
            self.database,
            self.paths,
            submitted_settings,
            session_id=session_id,
        )
        from pandrator.logic.dubbing.caption_alignment import (
            normalize_alignment_settings,
        )

        runtime_settings = normalize_alignment_settings(runtime_settings)
        caption_artifact = self._current_media_edit_transcript(session_id)
        if payload.get("caption_artifact_id"):
            from ..artifacts.source_resolution import resolve_media_source

            with self.database.session() as session:
                current_media = resolve_media_source(session, session_id)
                if (
                    current_media.artifact is None
                    or current_media.artifact.id != source_artifact.id
                ):
                    raise ValueError("The attached recording changed after alignment was queued.")
            caption_artifact, _caption_path = self._resolve_input(
                str(payload["caption_artifact_id"])
            )
            if caption_artifact.session_id != session_id or caption_artifact.state == "deleted":
                raise ValueError("The selected subtitle revision is not available in this session.")
            if source_artifact.content_hash != payload.get(
                "source_content_hash"
            ) or caption_artifact.content_hash != payload.get("caption_content_hash"):
                raise ValueError(
                    "The recording or subtitle source changed after alignment was queued."
                )
        alignment_method = (
            str(runtime_settings.get("caption_alignment_method") or "ctc").strip().lower()
        )
        if caption_artifact is not None and alignment_method in {
            "ctc",
            "ctc_asr_fallback",
        }:
            return self._transcribe_media_edit_with_ctc(
                session_id=session_id,
                source_artifact=source_artifact,
                source_path=source_path,
                caption_artifact=caption_artifact,
                submitted_settings=submitted_settings,
                runtime_settings=runtime_settings,
                ffmpeg_executable=str(payload.get("ffmpeg_executable") or "ffmpeg"),
                crispasr_executable=str(payload.get("crispasr_executable") or ""),
                progress=progress,
                cancel_event=cancel_event,
            )
        session_dir = self._operation_dir(session_id, "transcribe")
        transcription_result = transcribe_source_file_with_metadata(
            session_dir,
            source_path,
            runtime_settings,
            ffmpeg_executable=str(payload.get("ffmpeg_executable") or "ffmpeg"),
            crispasr_executable=str(payload.get("crispasr_executable") or ""),
            progress_callback=_scaled_progress_callback(progress, 0.05, 0.85),
            cancel_event=cancel_event,
        )
        if caption_artifact is not None:
            return self._transcribe_media_edit_with_caption(
                session_id=session_id,
                source_artifact=source_artifact,
                caption_artifact=caption_artifact,
                transcription_result=transcription_result,
                submitted_settings=submitted_settings,
                progress=progress,
                cancel_event=cancel_event,
            )
        output_path = Path(transcription_result.srt_path)
        progress(0.9, "Registering transcription")
        if cancel_event.is_set():
            raise ProcessCancelled("Transcription cancelled before publication.")
        requested_language = str(
            submitted_settings.get("original_language")
            or submitted_settings.get("stt_language")
            or "auto"
        )
        resolved_language = str(getattr(transcription_result, "resolved_language", "") or "")
        output_language = (
            resolved_language
            if resolved_language.lower() not in {"", "auto", "und", "unknown"}
            else requested_language
        )
        routing = dict(getattr(transcription_result, "routing", {}) or {})
        raw_check = routing.get("language_check")
        language_check = (
            {key: raw_check.get(key) for key in ("used", "heard", "share", "message")}
            if isinstance(raw_check, dict)
            else None
        )
        artifact = self.artifacts.register(
            output_path,
            kind="srt",
            role="transcription_candidate",
            session_id=session_id,
            parent_ids=[source_artifact.id],
            settings=dict(payload.get("settings") or {}),
            metadata={
                "engine": transcription_result.engine,
                "model": transcription_result.engine,
                "model_quantization": str(
                    (payload.get("settings") or {}).get("stt_model_quantization") or "f16"
                ),
                "compute_backend": transcription_result.compute_backend,
                "language": output_language,
                "requested_language": requested_language,
                "stt_routing": routing,
                "requested_settings": redact_inline_secrets(submitted_settings),
            },
        )
        timing_artifact = self.artifacts.register(
            Path(transcription_result.word_timestamps_path),
            kind="json",
            role="word_timestamps",
            session_id=session_id,
            parent_ids=[source_artifact.id, artifact.id],
            settings={
                **dict(payload.get("settings") or {}),
                "stt_engine": transcription_result.engine,
                "stt_compute_backend": transcription_result.compute_backend,
            },
            metadata={
                "language": output_language,
                "requested_language": requested_language,
                "stt_routing": routing,
                "requested_settings": redact_inline_secrets(submitted_settings),
            },
        )
        _document_id, revision_id = self._store_srt_document(
            session_id,
            artifact,
            "transcription",
            language=output_language or None,
        )
        word_count = self._store_timed_words(
            revision_id, Path(transcription_result.word_timestamps_path)
        )
        speaker_by_subtitle = self._subtitle_speaker_map(artifact, output_path)
        with self.database.session() as session:
            managed = session.get(Artifact, artifact.id)
            if managed is not None:
                speakers = {speaker.casefold() for speaker in speaker_by_subtitle.values()}
                managed.metadata_json = {
                    **(managed.metadata_json or {}),
                    "has_speaker_metadata": bool(speakers),
                    "speaker_count": len(speakers),
                }
        if cancel_event.is_set():
            raise ProcessCancelled("Transcription cancelled before publication.")
        stored_artifact, _ = self.artifacts.resolve(artifact.id)
        artifact = self.artifacts.register(
            output_path,
            kind="srt",
            role="transcription",
            session_id=session_id,
            parent_ids=[source_artifact.id],
            settings=submitted_settings,
            metadata=stored_artifact.metadata_json,
        )
        progress(1.0, "Transcription ready")
        return {
            "artifact_id": artifact.id,
            "path": artifact.relative_path,
            "word_timestamps_artifact_id": timing_artifact.id,
            "word_timestamps_path": timing_artifact.relative_path,
            "word_count": word_count,
            "speaker_count": len({speaker.casefold() for speaker in speaker_by_subtitle.values()}),
            "revision_id": revision_id,
            "overlaps_clamped": int(getattr(transcription_result, "overlaps_clamped", 0) or 0),
            "overlaps_unresolved": int(
                getattr(transcription_result, "overlaps_unresolved", 0) or 0
            ),
            "language_check": language_check,
        }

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
            self._record_usage(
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
            _subtitle_speaker_map=self._subtitle_speaker_map,
            _resolve_auxiliary_credential=resolve_auxiliary_credential,
            _fraction_message_callback=_fraction_message_callback,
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
            _resolve_input=self._resolve_input,
            _operation_dir=self._operation_dir,
            _resolve_run_passage_settings=self._resolve_run_passage_settings,
            _prepare_passage_input=self._prepare_passage_input,
            _passage_display_settings=self._passage_display_settings,
            _source_passage_run_ledger=self._source_passage_run_ledger,
            _with_database_llm_settings=self._with_database_llm_settings,
            _begin_agentic_operation=self._begin_agentic_operation,
            _run_stage_web_research=self._run_stage_web_research,
            _research_metadata=self._research_metadata,
            _render_passage_output=self._render_passage_output,
            _store_srt_document=self._store_srt_document,
            _record_usage=self._record_usage,
            _stage_settings_fingerprint=_stage_settings_fingerprint,
            _scaled_progress_callback=_scaled_progress_callback,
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
                self._record_usage(
                    session_id,
                    "media_edit",
                    settings,
                    partial,
                    job_id=str(payload.get("_job_id") or "") or None,
                )
            raise
        self._record_usage(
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
            _resolve_input=self._resolve_input,
            _media_edit_cues=self._media_edit_cues,
            _operation_dir=self._operation_dir,
            _store_srt_document=self._store_srt_document,
            _store_timed_words=self._store_timed_words,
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
            _resolve_input=self._resolve_input,
            _session_dir=self._session_dir,
            _scaled_progress_callback=_scaled_progress_callback,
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

    @staticmethod
    def _tts_urls(settings: dict[str, Any]) -> dict[str, str]:
        return {
            "audio_cpp_base_url": str(
                settings.get("audio_cpp_base_url") or catalogue.AUDIO_CPP_API_BASE_URL
            ),
            "xtts_base_url": str(settings.get("xtts_base_url") or catalogue.XTTS_API_BASE_URL),
            "voxcpm_base_url": str(
                settings.get("voxcpm_base_url") or catalogue.VOXCPM_API_BASE_URL
            ),
            "fishs2_base_url": str(
                settings.get("fishs2_base_url") or catalogue.FISHS2_API_BASE_URL
            ),
            "voxtral_base_url": str(
                settings.get("voxtral_base_url") or catalogue.VOXTRAL_API_BASE_URL
            ),
            "kokoro_base_url": str(
                settings.get("kokoro_base_url") or catalogue.KOKORO_API_BASE_URL
            ),
            "silero_base_url": str(
                settings.get("silero_base_url") or catalogue.SILERO_API_BASE_URL
            ),
            "chatterbox_base_url": str(
                settings.get("chatterbox_base_url") or catalogue.CHATTERBOX_API_BASE_URL
            ),
            "kobold_qwen_base_url": str(
                settings.get("kobold_qwen_base_url") or catalogue.KOBOLD_QWEN_API_BASE_URL
            ),
            "magpie_base_url": str(
                settings.get("magpie_base_url") or catalogue.MAGPIE_API_BASE_URL
            ),
        }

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

    def _ensure_qwen_cloned_voice(
        self,
        settings: dict[str, Any],
        *,
        base_url: str,
        verified: set[str],
        workspace_id: str | None = None,
    ) -> None:
        """Refuse a cloned Qwen voice that the speech server does not have.

        A job may only use a voice. Sending its sample to the server again is a job of its
        own, which a person starts in the Voice Library.
        """
        from pandrator.logic import tts_handler

        from ..ownership.voice_identity import voice_creation_workspace
        from ..ownership.voice_queries import voices_in_workspace

        with self.database.session() as session:
            workspace_id = voice_creation_workspace(session, workspace_id=workspace_id).id
        if self.tts_providers.service_id_for_settings(settings) != "kobold_qwen":
            return
        model = tts_handler.resolve_kobold_qwen_model(settings)
        if str(model).strip().lower() not in {
            "voice cloning",
            "qwen3-tts",
            "qwen3-tts-base",
        }:
            return
        requested_voice = str(
            settings.get("speaker") or settings.get("voice") or tts_handler.KOBOLD_QWEN_SAMPLE_VOICE
        ).strip()
        voice_key = requested_voice.removesuffix(".wav").lower()
        if not voice_key or voice_key == tts_handler.KOBOLD_QWEN_SAMPLE_VOICE.lower():
            return
        # A remote catalogue entry or a verified-cache hit cannot authorize a
        # managed reference registered only in another workspace.
        managed = False
        foreign_match = False

        def matching_provider(name, metadata):
            for provider_id, record in dict((metadata or {}).get("providers") or {}).items():
                normalized_provider = (
                    str(provider_id).strip().lower().replace("-", "_").replace(" ", "_")
                )
                if normalized_provider not in {
                    "kobold_qwen",
                    "qwen",
                    "qwen3",
                    "qwen3_tts",
                } or not isinstance(record, dict):
                    continue
                provider_voice = str(record.get("voice_id") or name).removesuffix(".wav").lower()
                if provider_voice == voice_key:
                    return True
            return False

        with self.database.session() as session:
            managed = any(
                matching_provider(voice.name, voice.metadata_json)
                for voice in voices_in_workspace(session, workspace_id=workspace_id)
            )
            if not managed:
                foreign_match = any(
                    matching_provider(name, metadata)
                    for name, metadata in session.execute(
                        select(Voice.name, Voice.metadata_json).where(
                            Voice.workspace_id != workspace_id
                        )
                    )
                )
        # Whether a library has the name is its owner's affair: a guest gets one answer.
        guest_refusal = (
            f"{VOICES_STAY} The speech server does not have this one. Ask the owner of the"
            " project to prepare it again."
            if acts_for_guest()
            else ""
        )
        if foreign_match:
            raise ValueError(
                guest_refusal or "The Qwen voice reference is unavailable in this workspace."
            )
        verified_key = json.dumps([workspace_id, voice_key], separators=(",", ":"))
        if verified_key in verified:
            return

        from pandrator.logic.tts_io_policy import current_tts_io_policy

        if current_tts_io_policy() is not None:
            catalogue = tts_handler.get_kobold_qwen_voice_catalog(
                base_url, api_key=tts_handler._resolve_kobold_qwen_api_key(settings)
            )
        else:
            catalogue = tts_handler.get_kobold_qwen_voice_catalog(base_url)
        available = {
            str(item.get("id") or "").removesuffix(".wav").lower()
            for item in catalogue
            if str(item.get("type") or "").lower() != "preset"
        }
        if voice_key in available:
            verified.add(verified_key)
            return

        raise ValueError(
            guest_refusal
            or f"The speech server no longer has the Qwen voice '{requested_voice}'. "
            + (
                "Prepare it again in the Voice Library, then try again."
                if managed
                else "Add a voice with a recording in the Voice Library and prepare it for Qwen."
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
        job_id: str | None = None,
        generation_run_id: str | None = None,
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
            job_id=job_id,
            generation_run_id=generation_run_id,
            source_artifact_id=source_artifact_id,
            pronunciation_settings=pronunciation_settings,
            pronunciation_language=pronunciation_language,
            pronunciation_voice_language=pronunciation_voice_language,
        )

    def _generation_start_context(self) -> GenerationStartContext:
        return GenerationStartContext(
            database=self.database,
            _resolve_input=self._resolve_input,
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
        artifact, _path = self._resolve_input(source_artifact_id)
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
            _session_dir=self._session_dir,
            _usable_language=self._usable_language,
            _optimize_generation_texts=self._optimize_generation_texts,
            _tts_urls=self._tts_urls,
            _negotiated_tts_batch_size=self._negotiated_tts_batch_size,
            prepare_audio_cpp_voice_reference=self.prepare_audio_cpp_voice_reference,
            _ensure_qwen_cloned_voice=self._ensure_qwen_cloned_voice,
            _start_streaming_tts_batch=self._start_streaming_tts_batch,
            _verification_metadata=self._verification_metadata,
            _tts_usage_event=self._tts_usage_event,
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

    def _output_workflow_context(self) -> OutputWorkflowContext:
        return OutputWorkflowContext(
            database=self.database,
            paths=self.paths,
            artifacts=self.artifacts,
            _resolve_input=self._resolve_input,
            _session_dir=self._session_dir,
            _session_record=self._session_record,
            _operation_dir=self._operation_dir,
            _render_sound_mix=self.sound_mixes.render_for_artifact,
        )

    def refresh_outputs(self, payload, progress, cancel_event):
        """Regenerate stale takes and make a branch refresh's requested outputs."""
        from ..languages.translation_refresh import run_refresh_outputs

        return run_refresh_outputs(self, payload, progress, cancel_event)

    def assemble_generation_output(self, payload, progress, cancel_event):
        """Assemble the current selected takes in plan order into an immutable artifact."""
        from ..sounds.sound_workflow_outputs import finish_sound_assembly

        context = self._output_workflow_context()
        result = _assemble_generation_output(context, payload, progress, cancel_event)
        if result.get("artifact_id"):
            from ..access.assembly_execution_policy import require_assembly_execution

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
            from ..exports.delivery_runtime import DeliveryRuntime

            context = DeliveryRuntime(
                context, proof, cancel_event, assembly_payload=payload
            ).input_context()
        return finish_sound_assembly(context, result, payload, progress, cancel_event)

    def generate_waveform(self, payload, progress, cancel_event):
        """Create an independent peak file and fence its publication."""
        from pandrator.logic.media.media_process import MediaProcessCancelled

        from ..access.media_execution_policy import (
            MediaSourceSnapshot,
            require_media_execution_artifact,
        )
        from ..artifacts.waveform import generate_waveform_peaks

        if cancel_event.is_set():
            return {}
        with self.database.snapshot_session() as session:
            source = require_media_execution_artifact(session, payload, "audio.waveform")
            snapshot = MediaSourceSnapshot.from_artifact(source)
            source_path = self.paths.managed_path(source.relative_path)
            if not source_path.is_file():
                raise FileNotFoundError("The source audio file is missing.")
        max_points = max(128, min(5000, int(payload.get("max_points") or 1600)))
        start_ms = max(0, int(payload.get("start_ms") or 0))
        raw_end_ms = payload.get("end_ms")
        end_ms = int(raw_end_ms) if raw_end_ms is not None else None
        bounded = raw_end_ms is not None or start_ms > 0
        destination_dir = (
            self._session_dir(source.session_id)
            if source.session_id
            else self.paths.artifacts / "waveforms"
        )
        destination_dir.mkdir(parents=True, exist_ok=True)
        progress(0.1, "Downsampling audio for waveform")
        try:
            waveform = generate_waveform_peaks(
                source_path,
                max_points=max_points,
                cancel_event=cancel_event,
                start_ms=start_ms,
                end_ms=end_ms,
            )
        except MediaProcessCancelled:
            return {}
        if cancel_event.is_set():
            return {}
        progress(0.9, "Writing waveform peaks")
        destination = destination_dir / (
            f"waveform-{source.id}-{waveform.start_ms}-{waveform.end_ms}-{max_points}-{new_id()}.json"
        )
        created = False
        committed = False
        settings = {
            "max_points": max_points,
            "start_ms": waveform.start_ms,
            "end_ms": waveform.end_ms,
            "timeline": 2,
        }
        try:
            with destination.open("x", encoding="utf-8") as output:
                created = True
                output.write(
                    json.dumps(
                        {
                            "duration_ms": waveform.duration_ms,
                            "start_ms": waveform.start_ms,
                            "end_ms": waveform.end_ms,
                            "channels": waveform.channels,
                            "points": waveform.points,
                        },
                        separators=(",", ":"),
                    )
                    + "\n"
                )
            prepared = self.artifacts.prepare_registration(destination, settings=settings)
            if cancel_event.is_set():
                return {}
            with self.database.immediate_session() as session:
                current = require_media_execution_artifact(
                    session,
                    payload,
                    "audio.waveform",
                    expected_source=snapshot,
                )
                if cancel_event.is_set():
                    return {}
                artifact = self.artifacts.register_in_session(
                    session,
                    destination,
                    kind="json",
                    role="waveform_peaks_window" if bounded else "waveform_peaks",
                    session_id=current.session_id,
                    workspace_id=current.workspace_id,
                    project_id=current.project_id,
                    parent_ids=[current.id],
                    settings=settings,
                    metadata={
                        "source_artifact_id": current.id,
                        "duration_ms": waveform.duration_ms,
                        "start_ms": waveform.start_ms,
                        "end_ms": waveform.end_ms,
                        "max_points": max_points,
                        "timeline": 2,
                        "analysis_sample_rate_hz": waveform.analysis_sample_rate_hz,
                    },
                    _prepared=prepared,
                )
            committed = True
            progress(1.0, "Waveform ready")
            return {
                "artifact_id": artifact.id,
                "source_artifact_id": source.id,
                "point_count": len(waveform.points),
                "start_ms": waveform.start_ms,
                "end_ms": waveform.end_ms,
            }
        finally:
            if created and not committed:
                destination.unlink(missing_ok=True)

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
            resolve_input=lambda artifact_id: self._resolve_input(artifact_id),
            session_dir=lambda session_id: self._session_dir(session_id),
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

    def _ensure_export_generation_assembly(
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

        from ..access.assembly_execution_policy import require_export_assembly_job
        from ..generation.workspace import (
            find_current_recordings_assembly,
            find_matching_output_assembly,
        )
        from ..settings.workspace_settings import WorkspaceSettingsService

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
                from ..generation.generation_audio_version_assembly import (
                    audio_version_assembly_selection,
                )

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
        result = self.assemble_generation_output(
            {"output_assembly_id": assembly_id},
            _scaled_progress_callback(progress, 0.0, 0.68),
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

        from ..access.delivery_execution_policy import (
            capture_delivery_execution,
            delivery_child_scope,
        )

        with self.database.snapshot_session() as session:
            delivery = capture_delivery_execution(session, payload, entry="export_variant")
        settings = dict(payload.get("settings") or {})
        generation_run_id = str(settings.get("generation_run_id") or "").strip()
        resolved_snapshot = payload.get("resolved_settings_snapshot")
        resolved_snapshot = resolved_snapshot if isinstance(resolved_snapshot, dict) else {}
        record = self._session_record(str(payload.get("session_id") or ""))
        needs_assembly = export_requires_generation_assembly(
            workflow_kind=record.workflow_kind,
            settings=settings,
        )
        pinned_assembly_artifact_id = None
        if needs_assembly:
            pinned_assembly_artifact_id = self._ensure_export_generation_assembly(
                session_id=record.id,
                generation_run_id=generation_run_id,
                resolved_settings_snapshot=resolved_snapshot,
                audio_version_side=str(settings.get("audio_version_side") or "after"),
                progress=progress,
                cancel_event=cancel_event,
            )
            if cancel_event.is_set():
                return {}
            export_progress = _scaled_progress_callback(progress, 0.7, 1.0)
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
        from ..access.delivery_execution_policy import capture_delivery_execution
        from ..accounts.execution_actor import current_execution_actor
        from ..exports.delivery_runtime import DeliveryRuntime

        with self.database.snapshot_session() as session:
            delivery = capture_delivery_execution(session, payload, entry="export")
        context = self._output_workflow_context()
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
            from ..artifacts.translation_selection_guard import require_selected_translation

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

    def apply_pdf_edits(self, payload, progress, cancel_event):
        import tempfile

        from ..access.pdf_edit_policy import PdfEditInput, require_pdf_edit_access
        from ..accounts.execution_actor import current_execution_actor
        from ..artifacts.artifacts import sha256_file
        from ..db.job_execution import current_job_lease
        from ..sources.pdf_editor import PdfEditPlan, apply_pdf_edit_plan
        from ..sources.pdf_publication import publish_pdf_edit

        source_id = str(payload.get("source_artifact_id") or "")
        session_id = str(payload.get("session_id") or "") or None
        captured: PdfEditInput | None = None
        if current_execution_actor.get() is not None:
            with self.database.snapshot_session() as unit:
                captured = require_pdf_edit_access(unit, session_id, source_id)
        if captured is not None:
            source_path = self.paths.managed_path(captured.relative_path)
            if not source_path.is_file():
                raise FileNotFoundError(source_path)
            source_id = captured.source_artifact_id
            session_id = captured.target_session_id
            output_dir = self.paths.sessions / captured.storage_key
        else:
            source_artifact, source_path = self._resolve_input(source_id)
            if source_path.suffix.lower() != ".pdf":
                raise ValueError("PDF edit jobs require a PDF source artifact.")
            source_id = source_artifact.id
            session_id = str(payload.get("session_id") or source_artifact.session_id or "") or None
            output_dir = self._session_dir(session_id) if session_id else self.paths.artifacts
        if source_path.suffix.lower() != ".pdf":
            raise ValueError("PDF edit jobs require a PDF source artifact.")
        output_path = output_dir / f"{source_path.stem}_edited.pdf"
        progress(0.1, "Validating PDF edit plan")
        plan = PdfEditPlan.from_value(dict(payload.get("plan") or {}))
        if cancel_event.is_set():
            return {}
        if captured is not None:
            with self.database.snapshot_session() as unit:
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
            with tempfile.TemporaryDirectory(prefix=".pdf-edit-", dir=output_dir) as directory:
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
                    self.database,
                    self.paths,
                    self.artifacts,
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

    def export_session_bundle(self, payload, progress, cancel_event):
        from dataclasses import replace

        from ..access.session_bundle_policy import BundleExportInput, require_bundle_export_access
        from ..accounts.execution_actor import current_execution_actor
        from ..sessions.bundles import SessionBundleService

        session_id = str(payload.get("session_id") or "")
        if current_execution_actor.get() is None:
            record = self._session_record(session_id)
            destination = (
                self._session_dir(session_id)
                / "exports"
                / f"{record.storage_key}.pandrator-session"
            )
            progress(0.02, "Preparing session bundle export")
            result = SessionBundleService(self.database, self.paths).export_bundle(
                session_id,
                destination,
                include_sources=bool(payload.get("include_sources", True)),
                progress_callback=_scaled_progress_callback(progress, 0.02, 0.95),
            )
            if cancel_event.is_set():
                return {}
            progress(0.97, "Registering session bundle")
            artifact = self.artifacts.register(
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
                self.artifacts.prepare_registration(path, calculate_hash=False), content_hash=digest
            )
            if cancel_event.is_set():
                raise InterruptedError("Session bundle export was canceled.")
            with self.database.immediate_session() as unit:
                require_bundle_export_access(unit, session_id, inputs=identities)
                artifact = self.artifacts.register_in_session(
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
            result = SessionBundleService(self.database, self.paths).export_bundle(
                session_id,
                None,
                include_sources=bool(payload.get("include_sources", True)),
                progress_callback=_scaled_progress_callback(progress, 0.02, 0.95),
                cancel_event=cancel_event,
                publish_callback=publish,
            )
        except InterruptedError:
            if cancel_event.is_set():
                return {}
            raise
        progress(1.0, "Session bundle ready")
        return result

    def import_session_bundle(self, payload, progress, cancel_event):
        from ..accounts.execution_actor import current_execution_actor
        from ..sessions.bundles import SessionBundleService

        if current_execution_actor.get() is None:
            _artifact, source = self._resolve_input(str(payload.get("source_artifact_id") or ""))
            with self.database.session() as session:
                owner = artifact_job_ownership(session, [_artifact.id], project_scoped=False)
            progress(0.02, "Preparing session bundle import")
            if cancel_event.is_set():
                return {}
            result = SessionBundleService(self.database, self.paths).import_bundle(
                source,
                name=payload.get("name"),
                workspace_id=owner.workspace_id,
                progress_callback=_scaled_progress_callback(progress, 0.02, 0.98),
            )
            progress(1.0, "Session imported")
            return result

        progress(0.02, "Preparing session bundle import")
        try:
            result = SessionBundleService(self.database, self.paths).import_bundle(
                None,
                source_artifact_id=str(payload.get("source_artifact_id") or ""),
                name=payload.get("name"),
                progress_callback=_scaled_progress_callback(progress, 0.02, 0.98),
                cancel_event=cancel_event,
            )
        except InterruptedError:
            if cancel_event.is_set():
                return {}
            raise
        progress(1.0, "Session imported")
        return result
