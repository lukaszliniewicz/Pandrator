"""Resumable per-segment generation with explicit dependencies."""

from __future__ import annotations

import logging
import os
import stat
import threading
import time
from collections.abc import Callable
from contextlib import ExitStack
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import insert, select, update
from sqlalchemy.orm import Session, defer

from pandrator.logic.dubbing.passage_regroup import selection_is_partial
from pandrator.logic.google_tts_audio import TtsNoAudioError
from pandrator.logic.local_audio_decode import load_local_audio_segment
from pandrator.logic.retry_utils import status_code_from_error
from pandrator.logic.tts_handler import TtsGenerationError
from pandrator.logic.tts_retry import (
    DEFAULT_TTS_MAX_ATTEMPTS,
    SKIPPABLE_TTS_FAILURES,
    TTS_FAILURE_LABELS,
    TtsConfigurationError,
    TtsRetryPaused,
    retry_reason_suffix,
    tts_failure_reason,
)

from ..access.contracts import AccessDenied
from ..access.generation_execution_policy import (
    GenerationExecutionProof,
    generation_child_scope,
    require_generation_execution,
)
from ..cast import plan_blocks
from ..cast.assembly_silences import remap_render_parts_after_rvc
from ..cast.speech_input_contracts import SpeechInputOwner
from ..db.models import (
    Artifact,
    AudioTake,
    GenerationRun,
    GenerationSegment,
    Job,
    generation_run_takes_table,
    new_id,
    utcnow,
)
from ..jobs.generation_progress import JobProgressState, open_job_progress_state
from ..jobs.job_lease_fence import (
    OWNED_JOB_STATUSES,
    JobLeaseLost,
    job_lease_held,
    require_job_lease,
)
from ..jobs.jobs import JobQueue
from ..jobs.workflow_generation_protocols import (
    ApplySegmentTtsOverridesProtocol,
    EnsureQwenVoiceProtocol,
    HydrateTtsSettingsProtocol,
    NegotiatedTtsBatchProtocol,
    OptimizeGenerationTextsProtocol,
    PrepareAudioCppVoiceReferenceProtocol,
    Progress,
    StreamingTtsBatchProtocol,
    TtsUsageEventProtocol,
    VoiceoverSecondPassProtocol,
)
from ..ownership.voice_execution_identity import voice_execution_workspace
from ..plans.pronunciation_marks import MARK_KEY as PRONUNCIATION_MARK_KEY
from ..plans.pronunciation_marks import PronunciationMarks
from ..plans.voice_conversion import in_voice, new_recording_conversion, recordings_to_convert
from ..providers.tts_provider_contracts import TtsSynthesisResult, synthesize_with_optional_timing
from ..voices.pronunciations import CONTEXT_KEY as PRONUNCIATION_CONTEXT_KEY
from ..voices.pronunciations import pronunciation_backend
from .workflow_generation_finalization import (
    finalize_generation_run,
    restore_optional_pass_status,
)
from .workflow_generation_publication import (
    GenerationTakePublication,
    publish_generation_take,
)

# A run stops after this many consecutive segments come back without audio
# for no stated reason: by then the provider, not the text, is the likely cause.
MAX_CONSECUTIVE_NO_AUDIO_SEGMENTS = 3

if TYPE_CHECKING:
    from pydub import AudioSegment

    from pandrator.runtime import DataPaths

    from ..artifacts.artifacts import ArtifactService
    from ..credentials.credentials import SecretRedactor
    from ..credentials.manager_proxy import LocalManagerProxy
    from ..db.database import Database
    from ..db.models import SessionRecord
    from ..providers.tts_providers import TtsProviderRegistry


def _keep_converted_take(
    session: Session,
    session_id: str,
    segment: GenerationSegment,
    run_id: str,
    take_id: str,
    expected_selection: dict[str, Any] | None,
) -> None:
    """Have a conversion run play a recording that is in its voice already."""

    from ..artifacts.output_assembly_lifecycle import mark_output_assemblies_stale
    from ..plans.generation_edit_audio import selection_is_unchanged
    from ..plans.speech_plan_audio_reuse import take_words_match

    session.execute(
        insert(generation_run_takes_table)
        .prefix_with("OR IGNORE")
        .values(run_id=run_id, block_id=segment.id, take_id=take_id)
    )
    takes = session.scalars(
        select(AudioTake).where(AudioTake.generation_segment_id == segment.id)
    ).all()
    selected = next((item for item in takes if item.is_active), None)
    if selected is None or selected.id != take_id:
        if not selection_is_unchanged(selected, expected_selection):
            return  # Somebody chose another recording while this run was waiting.
        # It was converted into another voice since: this recording plays again.
        for item in takes:
            item.is_active = item.id == take_id
            item.revision += 1
        segment.revision += 1
        mark_output_assemblies_stale(session, session_id)
    take = session.get_one(AudioTake, take_id)
    metadata = session.get_one(Artifact, take.artifact_id).metadata_json
    segment.status = "stale" if take_words_match(metadata, segment) is False else "completed"
    segment.updated_at = utcnow()


def _spoken_text_for_request(text: str, node_kind: str | None, tts_settings: dict[str, Any]) -> str:
    """Give a heading a sentence end for the speech service only.

    Chapter titles are stored and shown exactly as the book wrote them. Some
    engines speak an unpunctuated title with an open ending, so the mark is
    added where a request is built, never in the plan.

    A request whose speech markup covers its exact characters is left as it is.
    """
    if node_kind != "chapter_marker" or "_performance_markup_scope" in tts_settings:
        return text
    from pandrator.logic.text_preprocessor import (
        _ends_with_terminal_punctuation,
        _terminal_punctuation_for,
    )

    stripped = text.rstrip()
    marks = _terminal_punctuation_for(str(tts_settings.get("language") or "auto"), stripped)
    if not stripped or _ends_with_terminal_punctuation(stripped, marks):
        return text
    return stripped + "."


@dataclass(frozen=True, slots=True)
class GenerationExecutionContext:
    database: Database
    paths: DataPaths
    artifacts: ArtifactService
    manager_bridge: LocalManagerProxy | None
    tts_providers: TtsProviderRegistry
    _session_record: Callable[[str], SessionRecord]
    _session_dir: Callable[[str], Path]
    _usable_language: Callable[[Any], str]
    _optimize_generation_texts: OptimizeGenerationTextsProtocol
    _tts_urls: Callable[[dict[str, Any]], dict[str, str]]
    _negotiated_tts_batch_size: NegotiatedTtsBatchProtocol
    prepare_audio_cpp_voice_reference: PrepareAudioCppVoiceReferenceProtocol
    _ensure_qwen_cloned_voice: EnsureQwenVoiceProtocol
    _start_streaming_tts_batch: StreamingTtsBatchProtocol
    _verification_metadata: Callable[[AudioSegment, str, dict[str, Any]], dict[str, Any] | None]
    _tts_usage_event: TtsUsageEventProtocol
    _resume_generation_after_regeneration: Callable[[str, str], str | None]
    _finalize_run_audio_verification: Callable[[str], int]
    _hydrate_tts_settings: HydrateTtsSettingsProtocol
    _apply_segment_tts_overrides: ApplySegmentTtsOverridesProtocol
    _apply_selected_segment_tts_override: Callable[
        [dict[str, Any], dict[str, Any] | None], dict[str, Any]
    ]
    _secret_free_tts_settings: Callable[[dict[str, Any]], dict[str, Any]]
    _voiceover_second_pass: VoiceoverSecondPassProtocol
    _logger: logging.Logger
    _repair_early_generation_blocks: Callable[[str, Progress, threading.Event], dict[str, Any]]
    _regroup_generation_blocks: Callable[[str, Progress, threading.Event], dict[str, Any]]
    secret_redactor: SecretRedactor | None = None


def run_generation(
    context: GenerationExecutionContext,
    payload: dict[str, Any],
    progress: Progress,
    cancel_event: threading.Event,
) -> dict[str, Any]:
    """Keep current generation authority across speech transport and publication."""
    from pandrator.logic.tts_io_policy import tts_io_scope

    with context.database.snapshot_session() as session:
        captured = require_generation_execution(session, payload)

    def prove_root(current: Session | None = None) -> GenerationExecutionProof:
        if current is not None:
            return require_generation_execution(current, payload, expected=captured)
        with context.database.snapshot_session() as session:
            return prove_root(session)

    from ..cast.generation_speech_inputs import GenerationSpeechInputs
    from .generation_runtime_speech import GenerationSpeechRuntime

    with ExitStack() as stack:
        secrets: set[str] = set()

        def remember_secret(value: str) -> None:
            if value and value not in secrets and context.secret_redactor is not None:
                stack.enter_context(context.secret_redactor.scoped_values((value,)))
                secrets.add(value)

        speech = GenerationSpeechRuntime(
            context.database,
            context.paths,
            context.tts_providers,
            context.manager_bridge,
            captured,
            prove_root,
            context._hydrate_tts_settings,
            remember_secret,
        )
        stack.callback(speech.close)

        def prove(current: Session | None = None) -> GenerationExecutionProof:
            if current is None:
                with context.database.snapshot_session() as session:
                    return prove(session)
            proof = prove_root(current)
            speech.check(current)
            inputs.check(current)
            return proof

        def before_io() -> None:
            if cancel_event.is_set():
                raise ValueError("Audio generation was cancelled before its next request.")
            prove()

        inputs = GenerationSpeechInputs(
            context.database,
            context.paths,
            SpeechInputOwner(captured.workspace_id, captured.project_id, captured.session_id),
            before_io,
        )

        def prepare_reference(settings: dict[str, Any]) -> dict[str, Any]:
            def legacy_prepare(value: dict[str, Any]) -> dict[str, Any]:
                from pandrator.logic.speech_performance import resolve_capabilities

                from ..access.contracts import AccessDenied, WorkspaceNotFound
                from ..access.voice_policy import require_current_voice_library_read
                from ..cast.speech_inputs import speech_input_adapter

                if (
                    speech_input_adapter(value)[0] == "audio_cpp"
                    and "audio_cpp_voice_ref" not in value
                ):
                    before_io()
                    try:
                        with context.database.snapshot_session() as current:
                            require_current_voice_library_read(current, captured.workspace_id)
                    except (AccessDenied, WorkspaceNotFound):
                        if resolve_capabilities(value).get("voice_mode") in {"prebuilt", "design"}:
                            # The model speaks with voices of its own; none is in the library.
                            return value
                        voice = str(value.get("voice") or value.get("speaker") or "").strip()
                        raise ValueError(
                            f"The project has no copy of the voice “{voice}”, and the voice library"
                            " belongs to its owner. Ask the owner to choose the voice for this"
                            " project once more; the project then keeps a copy."
                        ) from None
                return context.prepare_audio_cpp_voice_reference(
                    value, workspace_id=captured.workspace_id
                )

            return inputs.prepare(settings, legacy_prepare=legacy_prepare)

        with tts_io_scope(
            before_io,
            allow_environment_credentials=captured.host_credentials_allowed,
            allow_host_adc=captured.host_credentials_allowed,
            redact_diagnostic=context.secret_redactor.redact if context.secret_redactor else None,
        ):
            try:
                with open_job_progress_state(
                    str(payload.get("_job_id") or "") or None
                ) as progress_state:
                    return _run_generation(
                        context,
                        payload,
                        progress,
                        cancel_event,
                        prove=prove,
                        hydrate=speech.hydrate,
                        validate=speech.validate,
                        prepare_reference=prepare_reference,
                        progress_state=progress_state,
                    )
            except Exception as error:
                if context.secret_redactor is None:
                    raise
                from pandrator.logic.tts_io_policy import TtsIoDenied

                from ..access.contracts import AccessDenied

                if isinstance(error, (AccessDenied, TtsIoDenied)):
                    raise
                visible: BaseException | None = error
                seen: set[int] = set()
                needs_redaction = False
                while visible is not None and id(visible) not in seen:
                    seen.add(id(visible))
                    if context.secret_redactor.redact(visible) != str(visible):
                        needs_redaction = True
                        break
                    visible = visible.__cause__ or (
                        None if visible.__suppress_context__ else visible.__context__
                    )
                if not needs_redaction:
                    raise
                from ..providers.tts_provider_contracts import TtsProviderError

                message = context.secret_redactor.redact(error)
                if isinstance(error, TtsProviderError):
                    raise TtsProviderError(
                        error.service_id, error.operation, message, retryable=error.retryable
                    ) from None
                raise RuntimeError(message) from None


def _run_generation(
    context: GenerationExecutionContext,
    payload: dict[str, Any],
    progress: Progress,
    cancel_event: threading.Event,
    *,
    prove: Callable[[Session | None], GenerationExecutionProof],
    hydrate: Callable[[dict[str, Any]], dict[str, Any]],
    validate: Callable[[dict[str, Any]], dict[str, Any]],
    prepare_reference: Callable[[dict[str, Any]], dict[str, Any]],
    progress_state: JobProgressState | None = None,
) -> dict[str, Any]:
    """Generate immutable per-segment takes with safe pause and resume boundaries."""

    from pandrator.logic import rvc_handler
    from pandrator.logic.media.media_process import MediaProcessCancelled

    run_id = str(payload.get("generation_run_id") or "")
    selected_ids = {str(value) for value in (payload.get("segment_ids") or []) if str(value)}
    operation = str(payload.get("operation") or "generate")
    resuming = operation == "resume"
    speech_input_parents: dict[str, set[str]] = {}
    input_parent_lock = threading.RLock()
    identity_catalogue_cache: dict[Any, Any] | None = None

    def prepare_segment_reference(settings: dict[str, Any], segment_id: str) -> dict[str, Any]:
        from ..cast.generation_speech_inputs import retained_generation_input

        prepared = prepare_reference(settings)
        retained = retained_generation_input(prepared)
        if retained is not None and retained.pin is not None:
            with input_parent_lock:
                speech_input_parents.setdefault(segment_id, set()).add(retained.pin["artifact_id"])
        return prepared

    progress(0.0, "Checking speech plan and voice references")
    with context.database.immediate_session() as session:
        prove(session)
        run = session.get(GenerationRun, run_id)
        if run is None:
            raise KeyError(run_id)
        workspace_id = voice_execution_workspace(session, {}, session_id=run.session_id).id
        output_run_id = str(run.output_generation_run_id or run.id)
        output_run = session.get(GenerationRun, output_run_id)
        if (
            output_run is None
            or output_run.session_id != run.session_id
            or output_run.plan_revision_id != run.plan_revision_id
            or (output_run.operation == "rvc" and output_run_id != run.id)
        ):
            raise ValueError("The output generation run does not match this session and plan.")
        if run.operation == "rvc":
            # A paused conversion goes on converting: resumed as speech, the rest
            # of the book would be spoken again with the project's own voice.
            operation = "rvc"
        run.status = "running"
        run.updated_at = utcnow()
        settings_snapshot = dict(run.settings_snapshot_json or {})
        # A continuation of a stopped voiceover whose passages all have a recording
        # by now. It speaks nothing and only finishes the voiceover.
        nothing_to_speak = (
            not selected_ids
            and bool(settings_snapshot.get("missing_only"))
            and settings_snapshot.get("generation_request_segment_ids") == []
        )
        audio_version = run.audio_version_json
        is_audio_version = audio_version is not None
        session_id = run.session_id
        plan_revision_id = run.plan_revision_id
        job_id = run.job_id or str(payload.get("_job_id") or "") or None

    from ..plans.generation_audio_identity import (
        identity_for_storage,
        identity_matches,
        plan_audio_identities,
    )
    from ..plans.generation_performance_snapshot import (
        frozen_semantic_contexts,
        performance_enabled,
    )
    from ..plans.speech_plan_context import signature_matches

    # The semantic windows of the frozen snapshot, decoded once for the whole
    # job: every identity context, the batch check and every block reuse them.
    performance_contexts = frozen_semantic_contexts(settings_snapshot)

    # This can take minutes on a long plan. Holding a writer here would stop this
    # job's own heartbeats. Use a plain session, not a snapshot: voice checks prove
    # the lease, and a pinned snapshot would never see it being renewed.
    with context.database.session() as session:
        stored_plan_signature = settings_snapshot.get("speech_plan_signature")
        plan_changed = bool(
            stored_plan_signature
            and not signature_matches(session, plan_revision_id, stored_plan_signature)
        )
        # This run proves the blocks it renders, the same scope a resume of it
        # requests. Stored identities of other blocks are not compared; a block
        # in scope without a stored identity counts as changed.
        identity_scope = (
            audio_version["target_segment_ids"]
            if audio_version is not None
            else sorted(selected_ids)
            if selected_ids or nothing_to_speak
            else None
        )
        audio_identities = plan_audio_identities(
            session,
            plan_revision_id,
            settings_snapshot,
            segment_ids=identity_scope,
            _semantic_contexts=performance_contexts,
        )
        frozen_identities = settings_snapshot.get("generation_audio_identities") or {}
        stored_identities = (
            dict(frozen_identities)
            if identity_scope is None
            else {
                segment_id: frozen_identities[segment_id]
                for segment_id in identity_scope
                if segment_id in frozen_identities
            }
        )
        # Runs frozen before the derived timing key was excluded still carry the
        # pre-fix settings hash, so compare through the shared acceptance.
        audio_identity_changed = bool(
            frozen_identities
            and (
                set(stored_identities) != set(audio_identities)
                or any(
                    not identity_matches(stored, audio_identities[segment_id])
                    for segment_id, stored in stored_identities.items()
                )
            )
        )

    if plan_changed or audio_identity_changed:
        # An expired lease denies voice access and the identity check can omit
        # those unavailable references. Re-prove ownership before attributing a
        # mismatch to the inputs. Let the owning queue transition the run with
        # its terminal job event; failing the run here would race with a cancel
        # arriving after this check and leave job/run terminal states divergent.
        with context.database.session() as session:
            prove(session)
    if plan_changed:
        raise ValueError(
            "The selected speech plan changed after generation was queued. Review and submit it again."
        )
    if audio_identity_changed:
        raise ValueError(
            "A voice reference changed after generation was queued. Start a new run to use the current voice consistently."
        )
    workflow_kind = context._session_record(session_id).workflow_kind
    completion_progress = progress
    second_pass = (
        None
        if is_audio_version
        else context._voiceover_second_pass(
            settings_snapshot,
            operation=operation,
            has_selected_ids=selection_is_partial(settings_snapshot, selected_ids),
            workflow_kind=workflow_kind,
        )
    )
    # At most one optional second pass may run: early cue-boundary repair
    # takes precedence when enabled, otherwise passage regrouping may run.
    # Child runs carry a parent marker so neither pass can recursively run.
    repair_requested = second_pass == "repair"
    regroup_requested = second_pass == "regroup"
    if repair_requested:

        def generation_progress(value, detail=None):
            completion_progress(0.85 * value, detail)

        progress = generation_progress
    elif regroup_requested:

        def regroup_generation_progress(value, detail=None):
            completion_progress(0.85 * value, detail)

        progress = regroup_generation_progress
    statement = (
        select(GenerationSegment)
        .where(
            GenerationSegment.plan_revision_id == plan_revision_id,
            GenerationSegment.removed.is_(False),
        )
        .order_by(GenerationSegment.ordinal)
    )
    if selected_ids or nothing_to_speak:
        statement = statement.where(GenerationSegment.id.in_(selected_ids))
    with context.database.session() as session:
        selected_segments = list(session.scalars(statement).all())
        segment_ids = [item.id for item in selected_segments]
        segment_seeds = {
            item.id: {
                "text": item.text,
                "optimized_text": item.optimized_text,
                "language": context._usable_language(item.language),
                "voice": str(item.voice or "").strip() or None,
                "node_kind": item.node_kind,
            }
            for item in selected_segments
        }
        from ..plans.generation_audio_identity import take_reuse_reason

        selected_by_id = {segment.id: segment for segment in selected_segments}
        completed_takes_query = (
            select(AudioTake, Artifact)
            .join(
                Artifact,
                Artifact.id == AudioTake.artifact_id,
            )
            .where(
                AudioTake.generation_run_id == output_run_id,
                AudioTake.status == "completed",
                AudioTake.artifact_id.is_not(None),
            )
        )
        if audio_version is not None:
            completed_takes_query = completed_takes_query.where(
                AudioTake.id.in_(list(audio_version["generated_take_ids"].values()))
            )
        completed_take_ids = {
            take.generation_segment_id
            for take, artifact in session.execute(completed_takes_query)
            if take.generation_segment_id in selected_by_id
            and (
                operation == "rvc"
                or take_reuse_reason(
                    selected_by_id[take.generation_segment_id],
                    take,
                    artifact,
                    audio_identities[take.generation_segment_id],
                )
                == "reusable"
            )
        }
    if not segment_ids and not nothing_to_speak:
        with context.database.immediate_session() as session:
            require_job_lease(session)
            run = session.get(GenerationRun, run_id)
            if run is not None:
                run.status = "failed"
                run.updated_at = utcnow()
        raise ValueError("No generation segments match this request.")

    from ..artifacts.output_assembly_lifecycle import mark_output_assemblies_stale
    from ..settings.settings_policy import adapt_runtime_settings
    from .generation_provider_preflight import left_out_speed

    progress(0.0, "Loading speech provider settings")
    tts_settings = {
        **adapt_runtime_settings("tts", dict(settings_snapshot.get("tts") or {})),
        **adapt_runtime_settings("audio", dict(settings_snapshot.get("audio") or {})),
    }
    selected_segment_override = dict(settings_snapshot.get("selected_segment_override") or {})
    selected_tts_override = dict(selected_segment_override.get("tts") or {})
    selected_rvc_override = dict(selected_segment_override.get("rvc") or {})
    prove(None)
    if operation != "rvc" and not selected_tts_override:
        tts_settings = hydrate(tts_settings)
    prove(None)
    speed_note = "" if operation == "rvc" else left_out_speed(tts_settings)
    if speed_note:
        context._logger.warning(speed_note)
    selected_tts_runtime: dict[str, Any] | None = None
    if selected_tts_override:
        # Alternate settings are a small UI payload, not a complete TTS
        # configuration.  Adapt and hydrate them against the effective
        # run settings so a catalogue/custom provider retains its saved
        # endpoint and credential metadata.  Keep this copy run-local:
        # persistent/session settings must remain unchanged.
        selected_tts_runtime = context._apply_selected_segment_tts_override(
            tts_settings,
            selected_tts_override,
        )
        explicit_endpoint_keys = {
            "audio_cpp_base_url",
            "openai_audio_endpoint",
            "xtts_base_url",
            "voxcpm_base_url",
            "fishs2_base_url",
            "voxtral_base_url",
            "kokoro_base_url",
            "silero_base_url",
            "chatterbox_base_url",
            "kobold_qwen_base_url",
            "magpie_base_url",
        }
        explicit_endpoints = {
            key: deepcopy(selected_tts_override[key])
            for key in explicit_endpoint_keys
            if key in selected_tts_override
        }
        selected_tts_runtime = adapt_runtime_settings(
            "tts",
            selected_tts_runtime,
        )
        # ``adapt_runtime_settings`` fills service-derived endpoint aliases
        # for normal catalogue choices.  An alternate payload that names
        # an endpoint explicitly is authoritative, however.
        selected_tts_runtime.update(explicit_endpoints)
        if operation != "rvc":
            selected_tts_runtime = hydrate(selected_tts_runtime)
        selected_tts_runtime.update(explicit_endpoints)
        if operation != "rvc":
            selected_tts_runtime = validate(selected_tts_runtime)

    def _assert_current_audio_identity(segment_id: str) -> None:
        nonlocal identity_catalogue_cache
        from ..plans.generation_audio_identity import AudioIdentityContext

        # Share pure catalogue data within this attempt; identities stay fresh.
        if identity_catalogue_cache is None:
            with input_parent_lock:
                if identity_catalogue_cache is None:
                    identity_catalogue_cache = {}
        with context.database.session() as session:
            prove(session)
            segment = plan_blocks.block_in_revision(session, plan_revision_id, segment_id)
            if (
                segment is None
                or AudioIdentityContext(
                    session,
                    settings_snapshot,
                    _service_config_cache=identity_catalogue_cache,
                    _semantic_contexts=performance_contexts,
                ).for_segment(segment)
                != audio_identities[segment_id]
            ):
                raise ValueError(
                    "A voice reference or segment delivery setting changed during generation. Start a new run to keep its audio consistent."
                )

    def _tts_settings_for_segment(
        segment_settings: dict[str, Any],
        *,
        language: str,
        voice: str | None,
    ) -> dict[str, Any]:
        if selected_tts_runtime is None:
            return context._apply_selected_segment_tts_override(
                segment_settings,
                selected_tts_override,
            )
        resolved = deepcopy(selected_tts_runtime)
        if not str(
            selected_tts_override.get("language")
            or selected_tts_override.get("target_language")
            or ""
        ).strip():
            resolved = context._apply_segment_tts_overrides(
                resolved,
                language=language,
            )
        if not str(
            selected_tts_override.get("voice") or selected_tts_override.get("speaker") or ""
        ).strip():
            resolved = context._apply_segment_tts_overrides(
                resolved,
                voice=voice,
            )
        return resolved

    text_settings = adapt_runtime_settings("text", dict(settings_snapshot.get("text") or {}))
    frozen = bool(settings_snapshot.get("speech_plan_frozen"))
    optimization_model = ""
    pronunciation_context: dict[str, str] = {}
    pronunciations_by_id: dict[str, list[list[str]] | None] = {}
    optimized_by_id: dict[str, str] = (
        {key: value["optimized_text"] or value["text"] for key, value in segment_seeds.items()}
        if frozen
        else {}
    )
    optimization_share = (
        0.2 if operation != "rvc" and bool(text_settings.get("llm_tts_optimization")) else 0.0
    )
    if operation != "rvc":
        try:
            alternate_pronunciation_settings = None
            alternate_pronunciation_language = None
            alternate_pronunciation_voice_language = None
            if selected_tts_runtime is not None:
                # Only copy provider identity and the explicit language
                # choice into optimization.  The hydrated runtime may
                # contain API keys; it must remain confined to synthesis.
                alternate_pronunciation_settings = {
                    key: deepcopy(selected_tts_runtime[key])
                    for key in (
                        "service",
                        "tts_service",
                        "backend",
                        "openai_audio_endpoint",
                    )
                    if key in selected_tts_runtime
                }
                alternate_pronunciation_language = (
                    str(
                        selected_tts_override.get("language")
                        or selected_tts_override.get("target_language")
                        or ""
                    ).strip()
                    or None
                )
                alternate_pronunciation_voice_language = (
                    str(selected_tts_override.get("voice_language") or "").strip() or None
                )
                pronunciation_context = {
                    "backend": pronunciation_backend(alternate_pronunciation_settings),
                    **(
                        {"language": alternate_pronunciation_language}
                        if alternate_pronunciation_language
                        else {}
                    ),
                }
            optimization_segment_ids = [
                segment_id
                for segment_id in segment_ids
                if not resuming or segment_id not in completed_take_ids
            ]
            # Read before the words are made: a name corrected in between then counts as
            # changed afterwards, and is not passed over.
            with context.database.session() as session:
                marks = PronunciationMarks(
                    session,
                    plan_revision_id,
                    settings_snapshot,
                    alternate=alternate_pronunciation_settings,
                    language=alternate_pronunciation_language,
                )
                for offset in range(0, len(optimization_segment_ids), 500):
                    pronunciations_by_id.update(
                        (block.id, marks.words(block))
                        for block in plan_blocks.blocks_in_revision(
                            session,
                            plan_revision_id,
                            optimization_segment_ids[offset : offset + 500],
                        ).values()
                    )
            if frozen:
                # A reviewed plan keeps every spoken form it already has. Only
                # blocks without one get reviewed pronunciations, with no model
                # call and no second rewriting of a prepared spoken form. An
                # adopted performance directs these very words, so they all stay.
                plain_ids = [
                    segment_id
                    for segment_id in optimization_segment_ids
                    if not segment_seeds[segment_id]["optimized_text"]
                    and not performance_enabled(settings_snapshot)
                ]
                if plain_ids:
                    optimized, _ = context._optimize_generation_texts(
                        session_id,
                        plain_ids,
                        [segment_seeds[segment_id]["text"] for segment_id in plain_ids],
                        {
                            **text_settings,
                            **tts_settings,
                            "llm_tts_optimization": False,
                            # No model here: the cast's analysis is not this pass's work.
                            "llm_tts_annotation_mode": "off",
                        },
                        cancel_event,
                        lambda value, detail=None: None,
                        job_id=job_id,
                        generation_run_id=output_run_id,
                        source_artifact_id=str(settings_snapshot.get("source_artifact_id") or "")
                        or None,
                        pronunciation_settings=alternate_pronunciation_settings,
                        pronunciation_language=alternate_pronunciation_language,
                        pronunciation_voice_language=alternate_pronunciation_voice_language,
                    )
                    optimized_by_id.update(zip(plain_ids, optimized, strict=True))
            elif optimization_segment_ids:
                optimized, optimization_model = context._optimize_generation_texts(
                    session_id,
                    optimization_segment_ids,
                    [segment_seeds[segment_id]["text"] for segment_id in optimization_segment_ids],
                    {
                        **text_settings,
                        **tts_settings,
                        # Speakers and dialogue are worked out while a text is
                        # prepared. Without a rewrite this pass only applies
                        # pronunciations.
                        **(
                            {}
                            if text_settings.get("llm_tts_optimization")
                            else {"llm_tts_annotation_mode": "off"}
                        ),
                    },
                    cancel_event,
                    lambda value, detail=None: progress(float(value) * optimization_share, detail),
                    job_id=job_id,
                    generation_run_id=output_run_id,
                    source_artifact_id=str(settings_snapshot.get("source_artifact_id") or "")
                    or None,
                    pronunciation_settings=alternate_pronunciation_settings,
                    pronunciation_language=alternate_pronunciation_language,
                    pronunciation_voice_language=alternate_pronunciation_voice_language,
                )
                optimized_by_id = dict(zip(optimization_segment_ids, optimized, strict=True))
        except Exception:
            with context.database.immediate_session() as session:
                require_job_lease(session)
                run = session.get(GenerationRun, run_id)
                if run is not None:
                    run.status = (
                        "canceled"
                        if cancel_event.is_set()
                        or (run.cancel_requested and run.status == "running")
                        else "failed"
                    )
                    run.updated_at = utcnow()
            raise
    rvc_settings = adapt_runtime_settings("rvc", dict(settings_snapshot.get("rvc") or {}))
    if selected_rvc_override:
        rvc_settings.update(adapt_runtime_settings("rvc", selected_rvc_override))
    converts_new = bool(new_recording_conversion(settings_snapshot))
    if operation == "rvc" or converts_new:
        # Before the first passage: nothing is spoken for a conversion that cannot follow.
        rvc_handler.require_rvc(rvc_settings)
    conversion_sources: dict[str, str] = {}
    already_converted: dict[str, str] = {}
    if operation == "rvc":
        with context.database.session() as session:
            conversion_sources = recordings_to_convert(
                session,
                session_id=session_id,
                plan_revision_id=plan_revision_id,
                segment_ids=segment_ids,
                source_run_id=str(rvc_settings.get("source_run_id") or "").strip(),
            )
            already_converted = in_voice(
                session, conversion_sources, str(rvc_settings.get("rvc_model") or "").strip()
            )
        completed_take_ids.difference_update(already_converted)
        # A book need not be complete to be converted.
        segment_ids = [item for item in segment_ids if item in conversion_sources]
        if not segment_ids:
            raise ValueError("There is no recording to convert yet.")
    generated = 0
    # A resume keeps every block that already has a completed take. Count them
    # all before the loop: the pace estimate must divide by the blocks that
    # still need synthesis, and counting a kept block only when the loop
    # reaches it made the earlier blocks look as if they had taken its time.
    # The report below counts every kept block as done from the start, so
    # done - kept is always the number of blocks synthesised in this attempt.
    skipped = (
        sum(1 for segment_id in segment_ids if segment_id in completed_take_ids) if resuming else 0
    ) + sum(1 for segment_id in segment_ids if segment_id in already_converted)
    # Kept blocks the loop has already passed. They are added to the reported
    # done count, so keeping them does not make the loop's own index lag.
    kept_seen = 0
    # Segments the provider declined or returned without audio. The run goes
    # on and finishes partial; these are reported with their reasons.
    failed_segments: list[dict[str, Any]] = []
    consecutive_no_audio = 0
    # After a passage fails at its last attempt, the next passages get one
    # attempt each: an outage then stops quickly, while one bad sentence does
    # not end the book.
    consecutive_failed_segments = 0
    last_refusal: BaseException | None = None
    single_attempt_next = False

    class _PauseSignal:
        """Observe the run's pause flag while waiting between attempts."""

        def __init__(self) -> None:
            self._local = threading.Event()
            self._last_check = -1.0

        def is_set(self) -> bool:
            if self._local.is_set():
                return True
            now = time.monotonic()
            if now - self._last_check < 1.0:
                return False
            self._last_check = now
            with context.database.snapshot_session() as session:
                paused = session.scalar(
                    select(GenerationRun.pause_requested).where(GenerationRun.id == run_id)
                )
            if paused:
                self._local.set()
            return bool(paused)

        def wait(self, timeout: float | None = None) -> bool:
            deadline = None if timeout is None else time.monotonic() + timeout
            while True:
                if self.is_set():
                    return True
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    return False
                self._local.wait(0.2 if remaining is None else min(0.2, remaining))

    pause_event = _PauseSignal()

    def own_write(session: Session) -> None:
        """Take the writer with the pending change, then check whose job it is."""
        session.flush()
        require_job_lease(session)

    def segment_status_after_attempt(
        session: Session, block_id: str, *, canceled: bool = False
    ) -> str:
        """What a block is after a failed or cancelled attempt.

        A previous completed take stays usable: regeneration does not hide good
        audio behind a failed status. Without one, a cancellation leaves the
        block ready and a failure leaves it failed.
        """

        has_active_take = session.scalar(
            select(AudioTake.id)
            .where(
                AudioTake.generation_segment_id == block_id,
                AudioTake.is_active.is_(True),
                AudioTake.status == "completed",
            )
            .limit(1)
        )
        return "completed" if has_active_take else ("ready" if canceled else "failed")

    def skip_failed_segment(
        segment_id: str, index: int, error: BaseException, *, after_attempts: bool = False
    ) -> bool:
        """Mark one failed passage with the provider's sentence and go on.

        ``after_attempts`` means every attempt has been spent. Three failures
        in a row still stop the run; wrong settings and a missing service stop
        immediately whatever the attempt count.
        """

        nonlocal consecutive_no_audio, consecutive_failed_segments, last_refusal
        reason = tts_failure_reason(error)
        status = status_code_from_error(error)
        if (
            isinstance(error, TtsConfigurationError)
            or reason == "unreachable"
            or status in {401, 403}
            or (status == 400 and "rejected" in str(error).lower())
        ):
            return False
        declined = reason in SKIPPABLE_TTS_FAILURES and not getattr(error, "retryable", False)
        if not declined and not after_attempts:
            return False
        with context.database.immediate_session() as session:
            prove(session)
            segment = plan_blocks.block_in_revision(session, plan_revision_id, segment_id)
            if segment is None:
                return False
            # A regenerated segment keeps its earlier take, so it stays usable
            # and a run of empty responses cannot lose audio that is already there.
            status = segment_status_after_attempt(
                session, segment_id, canceled=cancel_event.is_set()
            )
            kept_previous_take = status == "completed"
            # The failure that ends the run is reported with the others.
            stops_run = False
            if declined:
                if reason == "no_audio" and not kept_previous_take:
                    consecutive_no_audio += 1
                    stops_run = consecutive_no_audio >= MAX_CONSECUTIVE_NO_AUDIO_SEGMENTS
                else:
                    consecutive_no_audio = 0
            else:
                consecutive_failed_segments += 1
                stops_run = consecutive_failed_segments >= MAX_CONSECUTIVE_NO_AUDIO_SEGMENTS
            segment.status = status
            segment.updated_at = utcnow()
            ordinal = segment.ordinal
            content_hash = segment.content_hash
        sentence = (
            context.secret_redactor.redact(str(error))
            if context.secret_redactor is not None
            else str(error)
        ).splitlines()
        # The failure that ends the run is asked about twice on its way out.
        failed_segments[:] = [item for item in failed_segments if item["segment_id"] != segment_id]
        failed_segments.append(
            {
                "segment_id": segment_id,
                "ordinal": ordinal,
                "reason": reason,
                "kept_previous_take": kept_previous_take,
                "message": (sentence[0] if sentence else "")[:500],
                "run_id": run_id,
                "content_hash": content_hash,
                "attempt_at": utcnow().isoformat(),
            }
        )
        if stops_run:
            return False
        if reason not in SKIPPABLE_TTS_FAILURES:
            # Not about this passage alone, as a missing model or a wrong voice.
            last_refusal = error
        context._logger.warning(
            "Skipped generation segment %s: %s", segment_id, TTS_FAILURE_LABELS[reason]
        )
        progress(
            optimization_share + ((index + 1) / len(segment_ids)) * (1.0 - optimization_share),
            f"Skipped passage {ordinal + 1} of {plan_total}: {TTS_FAILURE_LABELS[reason]}",
        )
        return True

    def keep_failures() -> None:
        """Leave what failed with the job before the run ends in an error."""

        job_id = str(payload.get("_job_id") or "")
        if not failed_segments or not job_id:
            return
        with context.database.immediate_session() as session:
            require_job_lease(session)
            job = session.get(Job, job_id)
            if job is not None:
                job.result_json = {
                    "generation_run_id": run_id,
                    "generated": generated,
                    "failed_segments": failed_segments,
                }

    with context.database.session() as session:
        plan_total = plan_blocks.revision_block_counts(session, [plan_revision_id]).get(
            plan_revision_id, (0, 0)
        )[0]
    verified_qwen_voices: set[str] = set()
    batch_results = None
    batch_contexts: dict[str, dict[str, Any]] = {}
    parallel_batch_boundaries: set[str] = set()
    parallel_synthesis_batch = False

    def _preparation_interruption() -> dict[str, Any] | None:
        with context.database.immediate_session() as session:
            flags = session.execute(
                select(
                    GenerationRun.cancel_requested,
                    GenerationRun.pause_requested,
                ).where(GenerationRun.id == run_id)
            ).one_or_none()
            if flags is None:
                raise KeyError(run_id)
            status = (
                "canceled"
                if cancel_event.is_set() or flags.cancel_requested
                else "paused"
                if flags.pause_requested
                else None
            )
            if status is None:
                return None
            require_job_lease(session)
            session.execute(
                update(GenerationRun)
                .where(GenerationRun.id == run_id)
                .values(status=status, updated_at=utcnow())
            )
        return {
            "generation_run_id": run_id,
            "status": status,
            "generated": generated,
        }

    # The selected alternate owns the provider endpoint for this run.  In
    # particular, a first-class service's explicit base URL must reach the
    # legacy synthesis boundary instead of the source provider's URL.
    tts_urls = context._tts_urls(selected_tts_runtime or tts_settings)
    from ..plans.generation_performance_snapshot import segment_performance_settings

    if operation != "rvc":
        # The selected-only setting set may switch provider.  Do not reuse
        # the source provider's streaming/batching capabilities for it.
        batch_capabilities = None
        if not selected_tts_override:
            batch_capabilities = context.tts_providers.synthesis_capabilities(
                tts_settings,
                **tts_urls,
            )
        effective_batch_size = (
            1
            if selected_tts_override
            else context._negotiated_tts_batch_size(
                tts_settings,
                tts_urls,
                capabilities=batch_capabilities,
            )
        )
        # A composite segment owns its internal requests and publishes one
        # take only after every voice part succeeds.
        if (selected_tts_runtime or tts_settings).get("casting_enabled"):
            effective_batch_size = 1
        if effective_batch_size > 1:
            batch_items: list[tuple[str, str, dict[str, Any]]] = []
            batch_request_total = sum(
                1
                for segment_id in segment_ids
                if not resuming or segment_id not in completed_take_ids
            )
            progress(
                optimization_share,
                f"Preparing speech requests: 0 of {batch_request_total}",
            )
            interruption = _preparation_interruption()
            if interruption is not None:
                return interruption
            for segment_id in segment_ids:
                if resuming and segment_id in completed_take_ids:
                    continue
                seed = segment_seeds[segment_id]
                segment_tts_settings = context._apply_segment_tts_overrides(
                    tts_settings,
                    language=seed["language"],
                    voice=seed["voice"],
                )
                segment_tts_settings = _tts_settings_for_segment(
                    segment_tts_settings,
                    language=seed["language"],
                    voice=seed["voice"],
                )
                synthesized_text = optimized_by_id.get(
                    segment_id,
                    str(seed["text"]),
                )
                segment_tts_settings = segment_performance_settings(
                    segment_tts_settings,
                    settings_snapshot,
                    segment_id,
                    synthesized_text,
                    contexts=performance_contexts,
                )
                segment_tts_settings = validate(segment_tts_settings)
                segment_tts_settings = prepare_segment_reference(segment_tts_settings, segment_id)
                context._ensure_qwen_cloned_voice(
                    segment_tts_settings,
                    base_url=tts_urls["kobold_qwen_base_url"],
                    verified=verified_qwen_voices,
                    workspace_id=workspace_id,
                )
                batch_contexts[segment_id] = {
                    "text": str(seed["text"]),
                    "synthesized_text": synthesized_text,
                    "settings": segment_tts_settings,
                }
                batch_items.append(
                    (
                        segment_id,
                        _spoken_text_for_request(
                            synthesized_text, seed["node_kind"], segment_tts_settings
                        ),
                        segment_tts_settings,
                    )
                )
                prepared_count = len(batch_items)
                if prepared_count % 25 == 0:
                    progress(
                        optimization_share,
                        f"Preparing speech requests: {prepared_count} of {batch_request_total}",
                    )
                    interruption = _preparation_interruption()
                    if interruption is not None:
                        return interruption
            if batch_items:
                prepared_count = len(batch_items)
                if prepared_count % 25 != 0:
                    progress(
                        optimization_share,
                        f"Preparing speech requests: {prepared_count} of {batch_request_total}",
                    )
                    interruption = _preparation_interruption()
                    if interruption is not None:
                        return interruption
                prepared_ids = [item[0] for item in batch_items]
                with context.database.session() as session:
                    current_audio_identities = plan_audio_identities(
                        session,
                        plan_revision_id,
                        settings_snapshot,
                        segment_ids=prepared_ids,
                        _semantic_contexts=performance_contexts,
                    )
                expected_audio_identities = {
                    segment_id: audio_identities.get(segment_id) for segment_id in prepared_ids
                }
                if (
                    set(current_audio_identities) != set(prepared_ids)
                    or current_audio_identities != expected_audio_identities
                ):
                    raise ValueError(
                        "A voice reference or segment delivery setting changed during generation. Start a new run to keep its audio consistent."
                    )
                interruption = _preparation_interruption()
                if interruption is not None:
                    return interruption
                batch_results = context._start_streaming_tts_batch(
                    batch_items,
                    batch_size=effective_batch_size,
                    tts_urls=tts_urls,
                    cancel_event=cancel_event,
                    retry_tracker=(progress_state.retry if progress_state is not None else None),
                )
                if batch_capabilities is not None and batch_capabilities.parallel_synthesis:
                    parallel_synthesis_batch = True
                    ordered_batch_ids = list(batch_contexts)
                    parallel_batch_boundaries = set(ordered_batch_ids[::effective_batch_size])
                context._logger.info(
                    "Using grouped %s-item TTS batches for %d generation segments.",
                    effective_batch_size,
                    len(batch_items),
                )
    parallel_wave_error: Exception | None = None
    for index, segment_id in enumerate(segment_ids):
        if parallel_wave_error is not None and segment_id in parallel_batch_boundaries:
            keep_failures()
            raise parallel_wave_error
        with context.database.session() as session:
            # The job holds the snapshot from its first load, so a per-block
            # read of the run defers the 12 MB document rather than decoding it.
            run = session.get(
                GenerationRun,
                run_id,
                options=[defer(GenerationRun.settings_snapshot_json, raiseload=True)],
            )
            segment = plan_blocks.block_in_revision(session, plan_revision_id, segment_id)
            table_number = int(segment.ordinal if segment is not None else index) + 1
            if run is None:
                raise KeyError(run_id)
            if run.cancel_requested or cancel_event.is_set():
                run.status = "canceled"
                run.updated_at = utcnow()
                own_write(session)
                return {
                    "generation_run_id": run_id,
                    "status": "canceled",
                    "generated": generated,
                    **({"failed_segments": failed_segments} if failed_segments else {}),
                }
            if run.pause_requested and (
                not parallel_batch_boundaries or segment_id in parallel_batch_boundaries
            ):
                run.status = "paused"
                run.updated_at = utcnow()
                own_write(session)
                return {
                    "generation_run_id": run_id,
                    "status": "paused",
                    "generated": generated,
                    **({"failed_segments": failed_segments} if failed_segments else {}),
                }
            if resuming and segment_id in completed_take_ids:
                kept_seen += 1
                progress(
                    optimization_share
                    + ((index + 1) / len(segment_ids)) * (1.0 - optimization_share),
                    f"Kept completed segment {index + 1} of {len(segment_ids)}",
                )
                continue
            if segment is None:
                raise KeyError(segment_id)
            if segment_id in already_converted:
                prove(session)
                _keep_converted_take(
                    session,
                    session_id,
                    segment,
                    output_run_id,
                    already_converted[segment_id],
                    (settings_snapshot.get("generation_selection_guards") or {}).get(segment_id),
                )
                own_write(session)
                kept_seen += 1
                progress(
                    (index + 1) / len(segment_ids),
                    f"Kept segment {index + 1} of {len(segment_ids)}, already in this voice",
                )
                continue
            segment.status = "running"
            segment.updated_at = utcnow()
            own_write(session)
            text = segment.text
            segment_node_kind = segment.node_kind
            preserve_assembly_boundaries = (
                workflow_kind == "audiobook" and segment.node_kind != "subtitle_cue"
            )
            segment_speaker = segment.speaker
            segment_language = context._usable_language(segment.language)
            segment_voice = str(segment.voice or "").strip() or None
        progress(
            optimization_share + (index / len(segment_ids)) * (1.0 - optimization_share),
            f"Generating speech: passage {table_number} of {plan_total}",
        )
        if progress_state is not None:
            # Structured counts for the running estimate; never parsed from text.
            # Kept blocks count as done from the start, so done - kept is the
            # number of blocks this attempt has actually synthesised.
            progress_state.set_blocks(index + (skipped - kept_seen), len(segment_ids), kept=skipped)
        take_path: Path | None = None
        take_file_identity: tuple[int, int] | None = None
        take_committed = False
        take_parent_ids: list[str] = []
        render_manifest: list[dict[str, Any]] = []
        speech_timing: dict[str, Any] | None = None
        cast_render = operation != "rvc" and bool(
            (selected_tts_runtime or tts_settings).get("casting_enabled")
        )
        try:
            synthesized_text = text
            take_model = optimization_model
            if operation == "rvc":
                with context.database.session() as session:
                    source_take = session.get(AudioTake, conversion_sources[segment_id])
                    if source_take is None or source_take.artifact_id is None:
                        raise ValueError(
                            f"The recording of passage {table_number} is not there any more."
                        )
                    source_artifact = session.get(Artifact, source_take.artifact_id)
                    if source_artifact is None:
                        raise KeyError(source_take.artifact_id)
                    take_parent_ids = [source_artifact.id]
                    source_take_id = source_take.id
                source_path = context.paths.managed_path(source_artifact.relative_path)
                source_audio = load_local_audio_segment(source_path)
                audio = rvc_handler.process_with_rvc(source_audio, rvc_settings)
                render_manifest = remap_render_parts_after_rvc(
                    (source_artifact.metadata_json or {}).get("render_parts") or [],
                    source_frames=int(source_audio.frame_count()),
                    source_rate=source_audio.frame_rate,
                    target_frames=int(audio.frame_count()),
                    target_rate=audio.frame_rate,
                    preserve_assembly_boundaries=preserve_assembly_boundaries,
                )
                # The words are those of the recording that is converted, with what
                # says how they were made.
                source_metadata = source_artifact.metadata_json or {}
                synthesized_text = str(source_metadata.get("synthesized_text") or synthesized_text)
                take_model = str(source_metadata.get("llm_model") or "")
                pronunciations_by_id[segment_id] = source_metadata.get(PRONUNCIATION_MARK_KEY)
                pronunciation_context = source_metadata.get(PRONUNCIATION_CONTEXT_KEY) or {}
                take_kind = "rvc"
                parent_take_id = source_take_id
                take_settings = rvc_settings
            else:
                previous_active_take_id = None
                if operation == "regenerate":
                    with context.database.session() as session:
                        previous_active_take_id = session.scalar(
                            select(AudioTake.id)
                            .where(
                                AudioTake.generation_segment_id == segment_id,
                                AudioTake.generation_run_id == output_run_id,
                                AudioTake.status.in_(("completed", "stale")),
                                AudioTake.artifact_id.is_not(None),
                            )
                            .order_by(AudioTake.created_at.desc())
                        )
                        if previous_active_take_id is None:
                            previous_active_take_id = session.scalar(
                                select(AudioTake.id)
                                .where(
                                    AudioTake.generation_segment_id == segment_id,
                                    AudioTake.is_active.is_(True),
                                )
                                .order_by(AudioTake.created_at.desc())
                            )
                batch_context = batch_contexts.get(segment_id)
                if batch_context is not None:
                    text = str(batch_context["text"])
                    synthesized_text = str(batch_context["synthesized_text"])
                    segment_tts_settings = dict(batch_context["settings"])
                else:
                    synthesized_text = optimized_by_id.get(segment_id, text)
                    segment_tts_settings = context._apply_segment_tts_overrides(
                        tts_settings,
                        language=segment_language,
                        voice=segment_voice,
                    )
                    segment_tts_settings = _tts_settings_for_segment(
                        segment_tts_settings,
                        language=segment_language,
                        voice=segment_voice,
                    )
                    segment_tts_settings = segment_performance_settings(
                        segment_tts_settings,
                        settings_snapshot,
                        segment_id,
                        synthesized_text,
                        contexts=performance_contexts,
                    )
                    segment_tts_settings = validate(segment_tts_settings)
                    if not segment_tts_settings.get("casting_enabled"):
                        segment_tts_settings = prepare_segment_reference(
                            segment_tts_settings, segment_id
                        )
                        context._ensure_qwen_cloned_voice(
                            segment_tts_settings,
                            base_url=tts_urls["kobold_qwen_base_url"],
                            verified=verified_qwen_voices,
                            workspace_id=workspace_id,
                        )
                    _assert_current_audio_identity(segment_id)

                def synthesize_request(
                    *,
                    text_to_synthesize: str = synthesized_text,
                    settings_for_segment: dict[str, Any] = segment_tts_settings,
                    segment_index: int = index,
                    node_kind: str | None = segment_node_kind,
                    passage_number: int = table_number,
                    attempts_limit: int = 1
                    if single_attempt_next
                    else int(segment_tts_settings.get("max_attempts") or DEFAULT_TTS_MAX_ATTEMPTS),
                ) -> TtsSynthesisResult:
                    first_reason = [""]

                    def report_retry(attempt, total, delay, reason=""):
                        if not first_reason[0]:
                            first_reason[0] = str(reason or "provider_error")
                        progress(
                            optimization_share
                            + (segment_index / len(segment_ids)) * (1.0 - optimization_share),
                            f"Retrying passage {passage_number} ({attempt}/{total}) in {delay:.1f}s"
                            + retry_reason_suffix(first_reason[0]),
                        )

                    return synthesize_with_optional_timing(
                        context.tts_providers,
                        _spoken_text_for_request(
                            text_to_synthesize, node_kind, settings_for_segment
                        ),
                        settings_for_segment,
                        max_attempts=attempts_limit,
                        cancel_event=cancel_event,
                        pause_event=pause_event,
                        retry_callback=report_retry,
                        recovery_callback=lambda cycle, total, timeout: progress(
                            optimization_share
                            + (segment_index / len(segment_ids)) * (1.0 - optimization_share),
                            f"Waiting for Qwen3 TTS before passage {passage_number} ({cycle}/{total}, up to {timeout:.0f}s)",
                        ),
                        **tts_urls,
                    )

                def synthesize_one(
                    *,
                    segment_tts_settings: dict[str, Any] = segment_tts_settings,
                    segment_id: str = segment_id,
                    synthesized_text: str = synthesized_text,
                ) -> AudioSegment | None:
                    nonlocal render_manifest, speech_timing
                    if not segment_tts_settings.get("casting_enabled"):
                        result = synthesize_request()
                        speech_timing = result.speech_timing
                        return result.audio
                    from ..cast.generation_cast_runtime import segment_render_parts
                    from ..cast.generation_rendering import execute_render_parts

                    parts = segment_render_parts(
                        segment_tts_settings,
                        settings_snapshot,
                        segment_id,
                        synthesized_text,
                    )

                    def render_part(
                        part_text: str,
                        part_settings: dict[str, Any],
                        segment_id: str = segment_id,
                    ) -> TtsSynthesisResult:
                        part_settings = validate(part_settings)
                        prepared = prepare_segment_reference(part_settings, segment_id)
                        context._ensure_qwen_cloned_voice(
                            prepared,
                            base_url=tts_urls["kobold_qwen_base_url"],
                            verified=verified_qwen_voices,
                            workspace_id=workspace_id,
                        )
                        _assert_current_audio_identity(segment_id)
                        return synthesize_request(
                            text_to_synthesize=part_text,
                            settings_for_segment=prepared,
                        )

                    def cancelled():
                        if cancel_event.is_set():
                            return True
                        with context.database.session() as db:
                            # The flag alone: the row's snapshot is not needed
                            # here, and a missing row counts as cancelled.
                            flags = db.execute(
                                select(GenerationRun.cancel_requested).where(
                                    GenerationRun.id == run_id
                                )
                            ).one_or_none()
                            return flags is None or bool(flags.cancel_requested)

                    assembled, render_manifest = execute_render_parts(
                        parts,
                        synthesize=render_part,
                        cancelled=cancelled,
                    )
                    _assert_current_audio_identity(segment_id)
                    return assembled

                if batch_results is not None and batch_context is not None:
                    try:
                        batch_result = next(batch_results)
                    except StopIteration as error:
                        raise RuntimeError(
                            "The grouped TTS batch ended before every segment completed."
                        ) from error
                    if batch_result.id != segment_id:
                        raise RuntimeError("The grouped TTS batch returned segments out of order.")
                    if batch_result.error is not None:
                        if skip_failed_segment(segment_id, index, batch_result.error):
                            continue
                        if parallel_synthesis_batch:
                            parallel_wave_error = parallel_wave_error or batch_result.error
                            with context.database.immediate_session() as session:
                                require_job_lease(session)
                                failed_segment = plan_blocks.block_in_revision(
                                    session, plan_revision_id, segment_id
                                )
                                if failed_segment is not None:
                                    failed_segment.status = segment_status_after_attempt(
                                        session, segment_id
                                    )
                                    failed_segment.updated_at = utcnow()
                                failed_run = session.get(GenerationRun, run_id)
                                if failed_run is not None:
                                    failed_run.status = "failed"
                                    failed_run.updated_at = utcnow()
                            continue
                        if not batch_result.error.retryable:
                            raise batch_result.error
                        context._logger.warning(
                            "Grouped TTS batch failed for segment %s; retrying it through the ordinary synthesis path.",
                            segment_id,
                        )
                        audio = synthesize_one()
                    else:
                        audio = batch_result.audio
                        speech_timing = getattr(batch_result, "speech_timing", None)
                        if not isinstance(speech_timing, dict):
                            speech_timing = None
                else:
                    audio = synthesize_one()
                if audio is None:
                    no_audio = TtsNoAudioError("The speech service returned no audio.")
                    if skip_failed_segment(segment_id, index, no_audio, after_attempts=True):
                        single_attempt_next = True
                        continue
                    raise no_audio
                take_kind = "tts"
                parent_take_id = previous_active_take_id
                take_settings = segment_tts_settings
                if converts_new:
                    source_frames, source_rate = int(audio.frame_count()), audio.frame_rate
                    audio = rvc_handler.process_with_rvc(audio, rvc_settings)
                    render_manifest = remap_render_parts_after_rvc(
                        render_manifest,
                        source_frames=source_frames,
                        source_rate=source_rate,
                        target_frames=int(audio.frame_count()),
                        target_rate=audio.frame_rate,
                        preserve_assembly_boundaries=preserve_assembly_boundaries,
                    )
                    speech_timing = None
                    take_kind = "tts_rvc"
                    take_settings = {**segment_tts_settings, "rvc": rvc_settings}
            prove(None)
            verification = context._verification_metadata(
                audio,
                synthesized_text,
                {**tts_settings, **take_settings},
            )
            if cast_render and cancel_event.is_set():
                raise MediaProcessCancelled("Audio generation was canceled.")
            take_dir = (
                context._session_dir(session_id) / "generation" / plan_revision_id / segment_id
            )
            take_dir.mkdir(parents=True, exist_ok=True)
            take_path = take_dir / f"{take_kind}-{new_id()}.wav"
            with take_path.open("xb") as output:
                info = os.fstat(output.fileno())
                take_file_identity = (info.st_dev, info.st_ino)
                audio.export(output, format="wav")
            stored_take_settings = context._secret_free_tts_settings(take_settings)
            prepared_artifact = context.artifacts.prepare_registration(
                take_path,
                settings=stored_take_settings,
            )
            with context.database.immediate_session() as session:
                prove(session)
                if cast_render:
                    # The cancel flag alone; a missing row counts as cancelled.
                    cancel_flags = session.execute(
                        select(GenerationRun.cancel_requested).where(GenerationRun.id == run_id)
                    ).one_or_none()
                    if (
                        cancel_event.is_set()
                        or cancel_flags is None
                        or cancel_flags.cancel_requested
                    ):
                        raise MediaProcessCancelled("Audio generation was canceled.")
                segment = plan_blocks.block_in_revision(session, plan_revision_id, segment_id)
                if segment is None:
                    raise KeyError(segment_id)
                duration_ms = len(audio)
                publish_generation_take(
                    session,
                    context.artifacts,
                    GenerationTakePublication(
                        segment=segment,
                        session_id=session_id,
                        run_id=run_id,
                        output_run_id=output_run_id,
                        recast_controls_revision=settings_snapshot.get(
                            "generation_recast_controls_revision"
                        ),
                        path=take_path,
                        kind=take_kind,
                        duration_ms=duration_ms,
                        parent_ids=list(
                            dict.fromkeys(
                                [
                                    *take_parent_ids,
                                    *sorted(speech_input_parents.get(segment_id, set())),
                                ]
                            )
                        ),
                        parent_take_id=parent_take_id,
                        settings=stored_take_settings,
                        metadata={
                            "generation_segment_id": segment_id,
                            "generation_run_id": output_run_id,
                            **(
                                {
                                    "generation_audio_identity": identity_for_storage(
                                        audio_identities[segment_id]
                                    )
                                }
                                if operation != "rvc"
                                else {}
                            ),
                            **(
                                {"generation_task_run_id": run_id}
                                if output_run_id != run_id
                                else {}
                            ),
                            "kind": take_kind,
                            "speaker": segment_speaker,
                            "source_text": text,
                            "synthesized_text": synthesized_text,
                            **(
                                {PRONUNCIATION_CONTEXT_KEY: pronunciation_context}
                                if pronunciation_context
                                else {}
                            ),
                            **(
                                {PRONUNCIATION_MARK_KEY: pronunciations_by_id[segment_id]}
                                if pronunciations_by_id.get(segment_id) is not None
                                else {}
                            ),
                            **({"render_parts": render_manifest} if render_manifest else {}),
                            **(
                                {"speech_timing": speech_timing}
                                if speech_timing is not None
                                else {}
                            ),
                            "llm_optimized": (operation != "rvc" and synthesized_text != text),
                            "llm_model": take_model or None,
                            **(
                                {"audio_verification": verification}
                                if verification is not None
                                else {}
                            ),
                        },
                        prepared=prepared_artifact,
                        expected_selection=(
                            settings_snapshot.get("generation_selection_guards") or {}
                        ).get(segment_id),
                        verification=verification,
                    ),
                    usage_event_factory=(
                        lambda artifact_id, take_settings=take_settings, synthesized_text=synthesized_text, duration_ms=duration_ms: (
                            context._tts_usage_event(
                                session_id,
                                take_settings,
                                synthesized_text,
                                duration_ms,
                                job_id=job_id,
                                artifact_id=artifact_id,
                                generation_run_id=output_run_id,
                            )
                        )
                    )
                    if operation != "rvc"
                    else None,
                    mark_stale=mark_output_assemblies_stale,
                )
            take_committed = True
            generated += 1
            consecutive_no_audio = 0
            consecutive_failed_segments = 0
            single_attempt_next = False
            progress(
                optimization_share + ((index + 1) / len(segment_ids)) * (1.0 - optimization_share),
                f"Generated passage {table_number} of {plan_total}",
            )
        except Exception as error:
            if take_path is not None and take_file_identity is not None and not take_committed:
                try:
                    info = take_path.lstat()
                    if (
                        stat.S_ISREG(info.st_mode)
                        and (info.st_dev, info.st_ino) == take_file_identity
                    ):
                        take_path.unlink(missing_ok=True)
                except FileNotFoundError:
                    pass
                except OSError:
                    context._logger.warning(
                        "Could not remove uncommitted generation take %s",
                        take_path,
                        exc_info=True,
                    )
            if isinstance(error, (AccessDenied, JobLeaseLost)):
                # This worker no longer owns the run; another one may, so
                # leave the segment and run exactly as they are.
                raise
            if isinstance(error, TtsRetryPaused):
                interruption = _preparation_interruption()
                return {
                    "generation_run_id": run_id,
                    "status": "paused" if interruption is None else interruption["status"],
                    "generated": generated,
                    **({"failed_segments": failed_segments} if failed_segments else {}),
                }
            from ..providers.tts_provider_contracts import TtsProviderError

            speech_failure = isinstance(
                error,
                (TtsGenerationError, TtsProviderError, TtsNoAudioError, TtsConfigurationError),
            )
            if (
                speech_failure
                and not take_committed
                and not cancel_event.is_set()
                and skip_failed_segment(segment_id, index, error, after_attempts=True)
            ):
                single_attempt_next = True
                continue
            with context.database.immediate_session() as session:
                if not job_lease_held(session, statuses=OWNED_JOB_STATUSES):
                    raise
                segment = plan_blocks.block_in_revision(session, plan_revision_id, segment_id)
                run = session.get(GenerationRun, run_id)
                # A lost lease also sets cancel_event, so ownership was proved
                # before looking at cancellation.
                canceled = cancel_event.is_set() or run is None or bool(run.cancel_requested)
                if segment is not None and not take_committed:
                    segment.status = segment_status_after_attempt(
                        session, segment_id, canceled=canceled
                    )
                    segment.updated_at = utcnow()
                if run is not None and run.status in JobQueue.GENERATION_ACTIVE_STATUSES:
                    run.status = "canceled" if canceled else "failed"
                    run.updated_at = utcnow()
            if canceled:
                return {
                    "generation_run_id": run_id,
                    "status": "canceled",
                    "generated": generated,
                    **({"failed_segments": failed_segments} if failed_segments else {}),
                }
            keep_failures()
            raise

    if parallel_wave_error is not None:
        keep_failures()
        raise parallel_wave_error

    verification_warning_count = context._finalize_run_audio_verification(output_run_id)
    final_status, incomplete = finalize_generation_run(
        context.database,
        run_id=run_id,
        output_run_id=output_run_id,
        plan_revision_id=plan_revision_id,
        operation=operation,
        repair_requested=repair_requested or regroup_requested,
        declined=len(failed_segments),
        nothing_spoken=not generated and last_refusal is not None,
        keep_parent_completed=bool(failed_segments)
        and all(item.get("kept_previous_take") for item in failed_segments),
    )
    if final_status == "failed" and last_refusal is not None:
        keep_failures()
        raise last_refusal
    progress(
        1.0,
        "Generation paused"
        if final_status == "paused"
        else "Generation canceled"
        if final_status in {"cancel_requested", "canceled"}
        else "Generation run complete"
        if final_status == "completed"
        else "Generation saved; "
        + ", ".join(
            part
            for part in (
                f"{incomplete} segment(s) remain" if incomplete else "",
                f"{len(failed_segments)} declined or without audio" if failed_segments else "",
            )
            if part
        ),
    )
    auto_resume_source_id = str(payload.get("auto_resume_source_generation_run_id") or "")
    resumed_job_id = (
        context._resume_generation_after_regeneration(
            run_id,
            auto_resume_source_id,
        )
        if auto_resume_source_id
        else None
    )
    result = {
        "generation_run_id": run_id,
        "status": final_status,
        "generated": generated,
        "skipped": skipped,
        "remaining": incomplete,
        "verification_warnings": verification_warning_count,
        **({"speed_note": speed_note} if speed_note else {}),
        **({"failed_segments": failed_segments} if failed_segments else {}),
    }
    if auto_resume_source_id:
        result["resumed_source_job_id"] = resumed_job_id
    if final_status == "completed" and repair_requested:
        try:
            with generation_child_scope(prove(None), payload):
                result.update(
                    context._repair_early_generation_blocks(
                        run_id,
                        lambda value, detail=None: completion_progress(0.85 + 0.14 * value, detail),
                        cancel_event,
                    )
                )
        except Exception:
            context._logger.warning(
                "Optional voiceover repair could not finish; the generated audio remains available.",
                exc_info=True,
            )
            result["early_repair_status"] = "failed"
        finally:
            result["status"] = restore_optional_pass_status(context.database, run_id, final_status)
        if result.get("repaired_blocks"):
            result["source_generation_run_id"] = run_id
            result["generation_run_id"] = result["repaired_generation_run_id"]
    if repair_requested and final_status == "completed":
        completion_progress(
            1.0,
            "The timing was not checked; the recordings are as they were."
            if result.get("early_repair_status") == "failed"
            else f"Voiceover timing checked; {result.get('repaired_blocks', 0)} block(s) repaired",
        )
    if final_status == "completed" and regroup_requested:
        try:
            with generation_child_scope(prove(None), payload):
                result.update(
                    context._regroup_generation_blocks(
                        run_id,
                        lambda value, detail=None: completion_progress(0.85 + 0.14 * value, detail),
                        cancel_event,
                    )
                )
        except Exception:
            context._logger.warning(
                "Optional voiceover regroup could not finish; the generated audio remains available.",
                exc_info=True,
            )
            result["regroup_status"] = "failed"
        finally:
            result["status"] = restore_optional_pass_status(context.database, run_id, final_status)
        if result.get("regrouped_groups"):
            result["source_generation_run_id"] = run_id
            result["generation_run_id"] = result["regrouped_generation_run_id"]
    if regroup_requested and final_status == "completed":
        # Frozen wrapper contract: skipped_active_plan_changed carries
        # regroup_status/regroup_reason zero attempt/group counts plus
        # source/active plan IDs via result.update above; surface the skip
        # instead of "0 groups regenerated".
        if result.get("regroup_status") == "skipped_active_plan_changed":
            completion_progress(1.0, "Regroup skipped: speech plan was edited during generation")
        elif result.get("regroup_status") == "failed":
            completion_progress(
                1.0, "The passages were not regrouped; the recordings are as they were."
            )
        else:
            completion_progress(
                1.0,
                f"Voiceover regroup checked; {result.get('regrouped_groups', 0)} group(s) regenerated",
            )
    return result
