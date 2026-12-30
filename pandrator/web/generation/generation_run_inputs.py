"""What a recording is made from: read, compared and settled once, before its first passage."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..access.generation_execution_policy import GenerationExecutionProof
from ..cast import plan_blocks
from ..db.models import Artifact, AudioTake, GenerationRun, GenerationSegment, utcnow
from ..jobs.job_lease_fence import require_job_lease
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
from ..plans.pronunciation_marks import PronunciationMarks
from ..plans.voice_conversion import in_voice, new_recording_conversion, recordings_to_convert
from ..settings.settings_policy import adapt_runtime_settings
from ..voices.pronunciations import pronunciation_backend

if TYPE_CHECKING:
    from pydub import AudioSegment

    from pandrator.runtime import DataPaths

    from ..artifacts.artifacts import ArtifactService
    from ..credentials.credentials import SecretRedactor
    from ..credentials.manager_proxy import LocalManagerProxy
    from ..db.database import Database
    from ..db.models import SessionRecord
    from ..providers.tts_providers import TtsProviderRegistry

Prove = Callable[[Session | None], GenerationExecutionProof]
ChangeSettings = Callable[[dict[str, Any]], dict[str, Any]]

# An address that the person gave for the passages chosen by hand stays as it is given.
_ENDPOINT_KEYS = (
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
)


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


@dataclass(frozen=True, slots=True)
class RunInputs:
    """The run as its job found it."""

    run_id: str
    # The run that owns the recordings: another one where a pass continues it.
    output_run_id: str
    session_id: str
    plan_revision_id: str
    workspace_id: str
    workflow_kind: str
    operation: str
    resuming: bool
    # The run's job, and the job that works here: the same one, except in a replayed run.
    job_id: str | None
    working_job_id: str
    snapshot: dict[str, Any]
    is_audio_version: bool
    selected_ids: set[str]
    # The semantic windows of the frozen snapshot, decoded once for the whole job:
    # every identity, the batch check and every passage reuse them.
    performance_contexts: dict[str, dict[str, str]]
    audio_identities: dict[str, dict[str, Any]]
    segment_ids: list[str]
    seeds: dict[str, dict[str, Any]]
    # Passages that already have a recording of this run which still fits them.
    completed: set[str]

    @property
    def converts_recordings(self) -> bool:
        return self.operation == "rvc"

    @property
    def guards(self) -> dict[str, Any]:
        """The recording that was chosen for each passage when the run was asked for."""
        return self.snapshot.get("generation_selection_guards") or {}


@dataclass(frozen=True, slots=True)
class SpeechSettings:
    """How this run speaks: the project's settings, or those chosen for marked passages."""

    context: GenerationExecutionContext
    base: dict[str, Any]
    override: dict[str, Any]
    # The whole settings of an alternate voice for the marked passages, None without one.
    alternate: dict[str, Any] | None
    note: str

    @property
    def used(self) -> dict[str, Any]:
        return self.alternate or self.base

    @property
    def is_cast(self) -> bool:
        return bool(self.used.get("casting_enabled"))

    def for_passage(self, *, language: str, voice: str | None) -> dict[str, Any]:
        """The settings with the passage's own language and voice.

        An alternate choice that names a language or a voice keeps it.
        """

        apply = self.context._apply_segment_tts_overrides
        if self.alternate is None:
            return self.context._apply_selected_segment_tts_override(
                apply(self.base, language=language, voice=voice), self.override
            )
        settings = deepcopy(self.alternate)
        if not _first_text(self.override, "language", "target_language"):
            settings = apply(settings, language=language)
        if not _first_text(self.override, "voice", "speaker"):
            settings = apply(settings, voice=voice)
        return settings


@dataclass(slots=True)
class SpokenForms:
    """The words to speak where they differ from the written ones, and how they were made."""

    words: dict[str, str] = field(default_factory=dict)
    model: str = ""
    # The corrected names in each passage, read before its words were made.
    marks: dict[str, list[list[str]] | None] = field(default_factory=dict)
    pronunciation_context: dict[str, str] = field(default_factory=dict)
    # How much of the progress bar this work takes.
    share: float = 0.0


@dataclass(frozen=True, slots=True)
class VoiceConversion:
    """RVC in this run: of recordings that exist, or of each new one."""

    settings: dict[str, Any]
    converts_new: bool
    sources: dict[str, str] = field(default_factory=dict)
    # Recordings that are in the wanted voice already.
    already_in_voice: dict[str, str] = field(default_factory=dict)


def _first_text(values: dict[str, Any], *names: str) -> str:
    return str(next((values[name] for name in names if values.get(name)), "") or "").strip()


def read_run_inputs(
    context: GenerationExecutionContext,
    payload: dict[str, Any],
    progress: Progress,
    prove: Prove,
) -> RunInputs:
    """Start the run and say what it is made from.

    Refuses when the plan or a voice changed since the run was asked for.
    """

    from ..plans.generation_performance_snapshot import frozen_semantic_contexts

    run_id = str(payload.get("generation_run_id") or "")
    selected_ids = {str(value) for value in (payload.get("segment_ids") or []) if str(value)}
    operation = str(payload.get("operation") or "generate")
    resuming = operation == "resume"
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
        snapshot = dict(run.settings_snapshot_json or {})
        audio_version = run.audio_version_json
        session_id = run.session_id
        plan_revision_id = run.plan_revision_id
        job_id = run.job_id or str(payload.get("_job_id") or "") or None
    # A continuation of a stopped voiceover whose passages all have a recording
    # by now. It speaks nothing and only finishes the voiceover.
    nothing_to_speak = (
        not selected_ids
        and bool(snapshot.get("missing_only"))
        and snapshot.get("generation_request_segment_ids") == []
    )
    # This run proves the blocks it renders, the same scope a resume of it requests.
    scope = (
        audio_version["target_segment_ids"]
        if audio_version is not None
        else sorted(selected_ids)
        if selected_ids or nothing_to_speak
        else None
    )
    performance_contexts = frozen_semantic_contexts(snapshot)
    audio_identities = _unchanged_identities(
        context, plan_revision_id, snapshot, scope, performance_contexts, prove
    )
    workflow_kind = context._session_record(session_id).workflow_kind
    segment_ids, seeds, completed = _passages(
        context,
        plan_revision_id,
        output_run_id,
        selected_ids if selected_ids or nothing_to_speak else None,
        audio_version,
        audio_identities,
        converts_recordings=operation == "rvc",
    )
    if not segment_ids and not nothing_to_speak:
        with context.database.immediate_session() as session:
            require_job_lease(session)
            run = session.get(GenerationRun, run_id)
            if run is not None:
                run.status = "failed"
                run.updated_at = utcnow()
        raise ValueError("No generation segments match this request.")
    return RunInputs(
        run_id=run_id,
        output_run_id=output_run_id,
        session_id=session_id,
        plan_revision_id=plan_revision_id,
        workspace_id=workspace_id,
        workflow_kind=workflow_kind,
        operation=operation,
        resuming=resuming,
        job_id=job_id,
        working_job_id=str(payload.get("_job_id") or ""),
        snapshot=snapshot,
        is_audio_version=audio_version is not None,
        selected_ids=selected_ids,
        performance_contexts=performance_contexts,
        audio_identities=audio_identities,
        segment_ids=segment_ids,
        seeds=seeds,
        completed=completed,
    )


def _unchanged_identities(
    context: GenerationExecutionContext,
    plan_revision_id: str,
    snapshot: dict[str, Any],
    scope: list[str] | None,
    performance_contexts: dict[str, dict[str, str]],
    prove: Prove,
) -> dict[str, dict[str, Any]]:
    """What each recording depends on; refuses when it differs from what was asked for."""

    from ..plans.generation_audio_identity import identity_matches, plan_audio_identities
    from ..plans.speech_plan_context import signature_matches

    # This can take minutes on a long plan. Holding a writer here would stop this
    # job's own heartbeats. Use a plain session, not a snapshot: voice checks prove
    # the lease, and a pinned snapshot would never see it being renewed.
    with context.database.session() as session:
        signature = snapshot.get("speech_plan_signature")
        plan_changed = bool(
            signature and not signature_matches(session, plan_revision_id, signature)
        )
        identities = plan_audio_identities(
            session,
            plan_revision_id,
            snapshot,
            segment_ids=scope,
            _semantic_contexts=performance_contexts,
        )
    # Stored identities of blocks outside the scope are not compared; a block in it
    # without a stored identity counts as changed.
    frozen = snapshot.get("generation_audio_identities") or {}
    stored = (
        dict(frozen) if scope is None else {item: frozen[item] for item in scope if item in frozen}
    )
    # Runs frozen before the derived timing key was excluded still carry the
    # earlier settings hash, so compare through the shared acceptance.
    voices_changed = bool(
        frozen
        and (
            set(stored) != set(identities)
            or any(not identity_matches(old, identities[item]) for item, old in stored.items())
        )
    )
    if plan_changed or voices_changed:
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
    if voices_changed:
        raise ValueError(
            "A voice reference changed after generation was queued. Start a new run to use the current voice consistently."
        )
    return identities


def _passages(
    context: GenerationExecutionContext,
    plan_revision_id: str,
    output_run_id: str,
    selected_ids: set[str] | None,
    audio_version: dict[str, Any] | None,
    audio_identities: dict[str, dict[str, Any]],
    *,
    converts_recordings: bool,
) -> tuple[list[str], dict[str, dict[str, Any]], set[str]]:
    """The passages in their order, their words, and those that have a fitting recording."""

    from ..plans.generation_audio_identity import take_reuse_reason

    statement = (
        select(GenerationSegment)
        .where(
            GenerationSegment.plan_revision_id == plan_revision_id,
            GenerationSegment.removed.is_(False),
        )
        .order_by(GenerationSegment.ordinal)
    )
    if selected_ids is not None:
        statement = statement.where(GenerationSegment.id.in_(selected_ids))
    recordings = (
        select(AudioTake, Artifact)
        .join(Artifact, Artifact.id == AudioTake.artifact_id)
        .where(
            AudioTake.generation_run_id == output_run_id,
            AudioTake.status == "completed",
            AudioTake.artifact_id.is_not(None),
        )
    )
    if audio_version is not None:
        recordings = recordings.where(
            AudioTake.id.in_(list(audio_version["generated_take_ids"].values()))
        )
    with context.database.session() as session:
        by_id = {segment.id: segment for segment in session.scalars(statement)}
        seeds = {
            item.id: {
                "text": item.text,
                "optimized_text": item.optimized_text,
                "language": context._usable_language(item.language),
                "voice": str(item.voice or "").strip() or None,
                "node_kind": item.node_kind,
            }
            for item in by_id.values()
        }
        completed = {
            take.generation_segment_id
            for take, artifact in session.execute(recordings)
            if take.generation_segment_id in by_id
            and (
                converts_recordings
                or take_reuse_reason(
                    by_id[take.generation_segment_id],
                    take,
                    artifact,
                    audio_identities[take.generation_segment_id],
                )
                == "reusable"
            )
        }
    return list(by_id), seeds, completed


def read_speech_settings(
    context: GenerationExecutionContext,
    inputs: RunInputs,
    *,
    hydrate: ChangeSettings,
    validate: ChangeSettings,
    prove: Prove,
) -> SpeechSettings:
    """The complete settings of the speech service, its key and address included."""

    from .generation_provider_preflight import left_out_speed

    snapshot = inputs.snapshot
    speaks = not inputs.converts_recordings
    base = {
        **adapt_runtime_settings("tts", dict(snapshot.get("tts") or {})),
        **adapt_runtime_settings("audio", dict(snapshot.get("audio") or {})),
    }
    override = dict((snapshot.get("selected_segment_override") or {}).get("tts") or {})
    prove(None)
    if speaks and not override:
        base = hydrate(base)
    prove(None)
    note = left_out_speed(base) if speaks else ""
    if note:
        context._logger.warning(note)
    alternate: dict[str, Any] | None = None
    if override:
        # Alternate settings are a small UI payload, not a complete TTS configuration.
        # Adapt and hydrate them against the effective run settings so a
        # catalogue/custom provider retains its saved endpoint and credential
        # metadata. Keep this copy run-local: persistent/session settings must
        # remain unchanged.
        endpoints = {key: deepcopy(override[key]) for key in _ENDPOINT_KEYS if key in override}
        alternate = adapt_runtime_settings(
            "tts", context._apply_selected_segment_tts_override(base, override)
        )
        # ``adapt_runtime_settings`` fills service-derived endpoint aliases for
        # normal catalogue choices. An alternate payload that names an endpoint
        # explicitly is authoritative, however.
        alternate.update(endpoints)
        if speaks:
            alternate = hydrate(alternate)
            alternate.update(endpoints)
            alternate = validate(alternate)
    return SpeechSettings(
        context=context, base=base, override=override, alternate=alternate, note=note
    )


def make_spoken_forms(
    context: GenerationExecutionContext,
    inputs: RunInputs,
    speech: SpeechSettings,
    progress: Progress,
    cancel_event: threading.Event,
) -> SpokenForms:
    """The words of each passage as they are to be spoken."""

    from ..plans.generation_performance_snapshot import performance_enabled

    snapshot, seeds = inputs.snapshot, inputs.seeds
    text_settings = adapt_runtime_settings("text", dict(snapshot.get("text") or {}))
    frozen = bool(snapshot.get("speech_plan_frozen"))
    forms = SpokenForms()
    if frozen:
        forms.words = {
            segment_id: seed["optimized_text"] or seed["text"] for segment_id, seed in seeds.items()
        }
    if inputs.converts_recordings:
        return forms
    rewrites = bool(text_settings.get("llm_tts_optimization"))
    forms.share = 0.2 if rewrites else 0.0

    def report(value: float, detail: str | None = None) -> None:
        if not frozen:
            progress(float(value) * forms.share, detail)

    alternate_service: dict[str, Any] | None = None
    language: str | None = None
    voice_language: str | None = None
    try:
        if speech.alternate is not None:
            # Only copy provider identity and the explicit language choice into
            # optimization. The hydrated settings may contain API keys; they must
            # remain confined to synthesis.
            alternate_service = {
                key: deepcopy(speech.alternate[key])
                for key in ("service", "tts_service", "backend", "openai_audio_endpoint")
                if key in speech.alternate
            }
            language = _first_text(speech.override, "language", "target_language") or None
            voice_language = _first_text(speech.override, "voice_language") or None
            forms.pronunciation_context = {
                "backend": pronunciation_backend(alternate_service),
                **({"language": language} if language else {}),
            }
        wanted = [
            segment_id
            for segment_id in inputs.segment_ids
            if not inputs.resuming or segment_id not in inputs.completed
        ]
        # Read before the words are made: a name corrected in between then counts as
        # changed afterwards, and is not passed over.
        with context.database.session() as session:
            marks = PronunciationMarks(
                session,
                inputs.plan_revision_id,
                snapshot,
                alternate=alternate_service,
                language=language,
            )
            for offset in range(0, len(wanted), 500):
                forms.marks.update(
                    (block.id, marks.words(block))
                    for block in plan_blocks.blocks_in_revision(
                        session, inputs.plan_revision_id, wanted[offset : offset + 500]
                    ).values()
                )
        changes: dict[str, Any] = {}
        if frozen:
            # A reviewed plan keeps every spoken form it already has. Only
            # blocks without one get reviewed pronunciations, with no model
            # call and no second rewriting of a prepared spoken form. An
            # adopted performance directs these very words, so they all stay.
            wanted = [
                segment_id
                for segment_id in wanted
                if not seeds[segment_id]["optimized_text"] and not performance_enabled(snapshot)
            ]
            # No model here: the cast's analysis is not this pass's work.
            changes = {"llm_tts_optimization": False, "llm_tts_annotation_mode": "off"}
        elif not rewrites:
            # Speakers and dialogue are worked out while a text is prepared.
            # Without a rewrite this pass only applies pronunciations.
            changes = {"llm_tts_annotation_mode": "off"}
        if wanted:
            words, model = context._optimize_generation_texts(
                inputs.session_id,
                wanted,
                [seeds[segment_id]["text"] for segment_id in wanted],
                {**text_settings, **speech.base, **changes},
                cancel_event,
                report,
                job_id=inputs.job_id,
                generation_run_id=inputs.output_run_id,
                source_artifact_id=str(snapshot.get("source_artifact_id") or "") or None,
                pronunciation_settings=alternate_service,
                pronunciation_language=language,
                pronunciation_voice_language=voice_language,
            )
            forms.words.update(zip(wanted, words, strict=True))
            if not frozen:
                forms.model = model
    except Exception:
        with context.database.immediate_session() as session:
            require_job_lease(session)
            run = session.get(GenerationRun, inputs.run_id)
            if run is not None:
                canceled = cancel_event.is_set() or (
                    run.cancel_requested and run.status == "running"
                )
                run.status = "canceled" if canceled else "failed"
                run.updated_at = utcnow()
        raise
    return forms


def prepare_voice_conversion(
    context: GenerationExecutionContext, inputs: RunInputs
) -> tuple[RunInputs, VoiceConversion]:
    """RVC of this run, and the run without the passages that have nothing to convert."""

    from pandrator.logic import rvc_handler

    snapshot = inputs.snapshot
    settings = adapt_runtime_settings("rvc", dict(snapshot.get("rvc") or {}))
    override = dict((snapshot.get("selected_segment_override") or {}).get("rvc") or {})
    if override:
        settings.update(adapt_runtime_settings("rvc", override))
    converts_new = bool(new_recording_conversion(snapshot))
    if inputs.converts_recordings or converts_new:
        # Before the first passage: nothing is spoken for a conversion that cannot follow.
        rvc_handler.require_rvc(settings)
    if not inputs.converts_recordings:
        return inputs, VoiceConversion(settings, converts_new)
    with context.database.session() as session:
        sources = recordings_to_convert(
            session,
            session_id=inputs.session_id,
            plan_revision_id=inputs.plan_revision_id,
            segment_ids=inputs.segment_ids,
            source_run_id=str(settings.get("source_run_id") or "").strip(),
        )
        in_this_voice = in_voice(session, sources, str(settings.get("rvc_model") or "").strip())
    # A book need not be complete to be converted.
    segment_ids = [item for item in inputs.segment_ids if item in sources]
    if not segment_ids:
        raise ValueError("There is no recording to convert yet.")
    return (
        replace(inputs, segment_ids=segment_ids, completed=inputs.completed - in_this_voice.keys()),
        VoiceConversion(settings, converts_new, sources, in_this_voice),
    )
