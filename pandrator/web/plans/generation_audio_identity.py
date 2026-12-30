"""Audio compatibility, independent of speech-plan topology and output settings."""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping
from copy import deepcopy
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from pandrator.logic.speech_performance import copy_record
from pandrator.runtime import DataPaths

from ..access.contracts import AccessDenied, WorkspaceNotFound
from ..access.voice_policy import require_current_voice_library_read
from ..accounts.models import Workspace
from ..cast.generation_voice_references import voice_key, voice_reference_index
from ..cast.speech_input_contracts import (
    PROJECT_SPEECH_BINDING_KEY,
    PROJECT_SPEECH_INPUT_KEY,
    PROJECT_SPEECH_SELECTOR_KEY,
    PROJECT_SPEECH_SOURCE_KEY,
    SHA256,
    PendingSpeechProof,
    RootSpeechBinding,
    apply_base_voice_settings,
    validate_speech_input_pin,
    validate_speech_source_reference,
)
from ..db.frozen_scope import PLAN_FREEZES
from ..db.models import (
    Artifact,
    AudioTake,
    GenerationPlan,
    GenerationPlanRevision,
    GenerationSegment,
    SessionSetting,
)
from ..http.abandoned_requests import raise_if_abandoned
from ..ownership.settings_identity import workspace_setting_in_workspace
from ..ownership.voice_identity import voice_creation_workspace
from ..projects.identity import session_project
from ..settings.settings_policy import legacy_xtts_vocabulary, stable_hash
from .pronunciation_marks import CHANGED as PRONUNCIATION_CHANGED
from .pronunciation_marks import PronunciationMarks
from .voice_conversion import new_recording_conversion

IDENTITY_KEY = "generation_audio_identity"
IDENTITY_VERSION = 1
_MATERIAL_PROVIDER_IDENTITY_FIELDS = frozenset(
    {
        "id",
        "adapter",
        "api_base",
        "settings",
        "request_defaults",
        "extra_body",
        "speech_path",
    }
)
_MATERIAL_PROVIDER_LOOKUP_FIELDS = _MATERIAL_PROVIDER_IDENTITY_FIELDS | {"default_model"}
# Takes store a hash of these settings, so retired TTS defaults stay in the
# material settings: the same recorded settings must keep the same hash.
_RETIRED_TTS_DEFAULTS = {
    "use_external_server": False,
    "external_server_url": "",
    "fishs2_chunk_length": 200,
    "fishs2_latency": "balanced",
    "fishs2_normalize": True,
    "fishs2_prosody_volume": 0,
    "fishs2_normalize_loudness": True,
    "kokoro_default_voices": {"en": "af_heart"},
}

if TYPE_CHECKING:
    from ..cast.generation_rendering import ParsedMarkupMemo
    from ..cast.project_segment_speech import SegmentSpeechReferenceIndex


def audio_cpp_reference_identity(
    sample_id: str,
    artifact_id: str,
    audio_hash: str,
    transcript: object,
    transcript_reviewed: bool,
) -> dict[str, str]:
    """The legacy live-reference vocabulary, shared with captured source facts."""
    return {
        "sample_id": sample_id,
        "artifact_id": artifact_id,
        "content_hash": audio_hash,
        "transcript_hash": stable_hash(
            str(transcript or "").strip() if transcript_reviewed else ""
        ),
    }


# In place of the voice's hash where the reader may not open the voice library: a guest,
# or an assistant with one project. It is the same whatever the library holds, and a
# recording is not called out of date for it: nobody knows. Its name is in the settings.
UNKNOWN_VOICE_REFERENCE = stable_hash("the voice library is closed to this reader")
_VOICE_HASHES = (
    "voice_reference_hash",
    "source_voice_reference_hash",
    "legacy_voice_reference_hash",
)


def same_voice_reference(
    stored: Mapping[str, Any], expected: Mapping[str, Any], names: Collection[str] = _VOICE_HASHES
) -> bool:
    """Whether two identities speak with the same recording of a voice, as far as is known."""
    ours, theirs = (
        {
            value
            for name in names
            if type(value := identity.get(name)) is str and SHA256.fullmatch(value)
        }
        for identity in (stored, expected)
    )
    return bool(ours & theirs) or UNKNOWN_VOICE_REFERENCE in ours | theirs


def voice_reference_hash(references: list[dict[str, Any]]) -> str:
    """Preserve the version1 sorted/deduplicated reference hash exactly."""
    return stable_hash(sorted({stable_hash(item) for item in references}))


def source_reference_identity(settings: dict[str, Any]) -> dict[str, str] | None:
    """Validate v2 compatibility evidence against this exact retained choice."""
    from ..cast.generation_speech_inputs import retained_generation_input

    try:
        retained = retained_generation_input(settings)
    except (ValueError, TypeError):
        return None
    if retained is None:
        return None
    return validate_speech_source_reference(
        settings.get(PROJECT_SPEECH_SOURCE_KEY),
        retained.pin,
        retained.binding,
    )


def source_cast_reference_hashes(settings: dict[str, Any]) -> list[str] | None:
    """Copy optional legacy item hashes only from exact bound v2 evidence."""
    if source_reference_identity(settings) is None:
        return None
    value = settings[PROJECT_SPEECH_SOURCE_KEY]
    return list(value["cast_reference_hashes"]) if "cast_reference_hashes" in value else None


def source_voice_reference_hash(settings: dict[str, Any]) -> str | None:
    """Read optional compatibility evidence only for its exact retained choice."""
    reference = source_reference_identity(settings)
    if reference is not None:
        return voice_reference_hash([reference])
    from ..cast.generation_speech_inputs import retained_generation_input
    from ..cast.project_speech_references import normalize_speech_reference_binding

    value = settings.get(PROJECT_SPEECH_SOURCE_KEY)
    if (
        type(value) is not dict
        or set(value)
        != {
            "version",
            "pin",
            "binding",
            "source_voice_reference_hash",
        }
        or type(value["version"]) is not int
        or value["version"] != 1
    ):
        return None
    digest = value["source_voice_reference_hash"]
    if type(digest) is not str or SHA256.fullmatch(digest) is None:
        return None
    try:
        pin = validate_speech_input_pin(value["pin"])
        binding = normalize_speech_reference_binding(value["binding"])
        retained = retained_generation_input(settings)
    except (ValueError, TypeError):
        return None
    if (
        pin is None
        or retained is None
        or pin != retained.pin
        or binding != value["binding"]
        or binding != retained.binding
    ):
        return None
    return digest


def _material_settings(snapshot: dict[str, Any], _service_config_cache=None) -> dict[str, Any]:
    # Imported lazily: workspace owns the persisted settings vocabulary and
    # consumes this module at its generation boundary.
    from pandrator.logic import tts_handler
    from pandrator.logic.audio_cpp_parameters import (
        request_parameters_for_family,
        validate_model_options,
    )

    from ..settings.settings_policy import (
        BUILTIN_DEFAULTS,
        RUNTIME_SETTING_ALIASES,
        _secret_free,
        adapt_runtime_settings,
    )

    values = {
        **adapt_runtime_settings("tts", snapshot.get("tts") or {}, _service_config_cache),
        **adapt_runtime_settings("audio", snapshot.get("audio") or {}),
    }
    values = legacy_xtts_vocabulary({**_RETIRED_TTS_DEFAULTS, **values})
    inline_reference = values.get("audio_cpp_voice_ref")
    if inline_reference is not None:
        values["inline_voice_reference_hash"] = stable_hash(
            {
                "reference": inline_reference,
                "transcript": values.get("audio_cpp_reference_text"),
            }
        )
    unrelated = {
        key
        for section, defaults in BUILTIN_DEFAULTS.items()
        if section != "tts"
        for key in (*defaults, *RUNTIME_SETTING_ALIASES.get(section, {}).values())
    } - set(BUILTIN_DEFAULTS["tts"])
    unrelated.update(
        {
            "max_attempts",
            "retry_timeout_seconds",
            "tts_batch_size",
            "tts_concurrent_requests",
            "combined_prompt",
            "first_prompt",
            "second_prompt",
            "third_prompt",
            "mix_audio_bitrate",
            "web_research_source_chars",
            "boundary_correction_enabled",
            "provider_configs",
            "service_configs",
            "pricing",
            "timeout",
            "request_timeout_seconds",
            "audio_cpp_voice_ref",
            "audio_cpp_voice_ref_hash",
            "audio_cpp_reference_text",
            PROJECT_SPEECH_INPUT_KEY,
            PROJECT_SPEECH_BINDING_KEY,
            PROJECT_SPEECH_SELECTOR_KEY,
            PROJECT_SPEECH_SOURCE_KEY,
            "selected_segment_override",
            "use_existing_speech_plans",
            "performance_enabled",
            "casting_enabled",
            "voice_mode_version",
            "speech_analysis_preferences",
            "performance_allow_vocalizations",
            "performance_context_before",
            "performance_context_after",
            "performance_context_max_chars",
            "tts_context_mode",
            "secret_ref",
            "api_key_env",
            # Derived for correction and translation by adapt_runtime_settings;
            # it never changes synthesized audio.
            "timing_context_enabled",
        }
    )
    selected = str(values.get("service") or values.get("tts_service") or "")
    if selected == tts_handler.OPENAI_COMPAT_SERVICE:
        selected = str(values.get("openai_audio_endpoint") or selected)
    raw_model_settings = values.pop("audio_cpp_model_settings", None)
    selected_model_options: tuple[str, dict[str, Any]] | None = None
    selected_model = str(values.get("xtts_model") or values.get("model") or "").strip()
    provider = tts_handler.get_service_config(
        values,
        selected,
        _cache=_service_config_cache,
        _fields=_MATERIAL_PROVIDER_LOOKUP_FIELDS,
    )
    if not selected_model and isinstance(provider, dict):
        selected_model = str(provider.get("default_model") or "").strip()
    provider_adapter = str((provider or {}).get("adapter") or "").strip().lower()
    audio_cpp_selected = provider_adapter == "audio_cpp" or selected in {
        "audio_cpp",
        "audio.cpp",
        "audio-cpp",
        "audiocpp",
    }
    if audio_cpp_selected and isinstance(raw_model_settings, dict):
        raw_selected_options = raw_model_settings.get(selected_model)
        if selected_model in raw_model_settings and (
            raw_selected_options is None or isinstance(raw_selected_options, dict)
        ):
            model_metadata = tts_handler.get_service_config(
                values,
                selected,
                _cache=_service_config_cache,
                _fields=frozenset({"model_catalog", "model_voice_modes"}),
                _model_catalog_id=selected_model,
            )
            metadata = tts_handler._audio_cpp_model_metadata(
                selected_model,
                model_metadata if isinstance(model_metadata, dict) else {},
            )
            family = str(metadata.get("family") or "").strip()
            normalized_options = validate_model_options(
                family,
                raw_selected_options or {},
            )
            if normalized_options is not None:
                selected_model_options = (family, normalized_options)
    values = {
        key: value
        for key, value in _secret_free(values).items()
        if key not in unrelated
        and not key.startswith(("_", "speech_block_", "speech_plan_", "llm_", "source_"))
    }
    if selected_model_options is not None:
        family, model_options = selected_model_options
        # A selected model map suppresses legacy tuning sources at request
        # time, so ignored values must not invalidate reusable audio either.
        ignored_tuning_keys = {
            "audio_cpp_options",
            "options",
            "seed",
            "speed",
            "audio_cpp_speed",
        }
        ignored_tuning_keys.update(
            f"audio_cpp_{key}" for key in request_parameters_for_family(family)
        )
        values = {key: value for key, value in values.items() if key not in ignored_tuning_keys}
        values["audio_cpp_model_settings"] = {
            selected_model: model_options,
        }
    # Other installed providers, credentials, labels and catalog ordering do
    # not change the selected service's audio.
    if provider:
        values["provider"] = _secret_free(
            {
                key: value
                for key, value in provider.items()
                if key in _MATERIAL_PROVIDER_IDENTITY_FIELDS
            }
        )
    return values


def settings_source_material_diff(run_tts: Any, current_tts: Any) -> dict[str, dict[str, Any]]:
    """Material TTS differences a replayed run would impose on current settings.

    Compares both sections through :func:`_material_settings`, so the diff uses
    the same exclusions as a take's audio identity: credentials, provider
    catalogues and derived keys that never change synthesized audio stay out.
    Only keys literally present in one of the two ``tts`` sections are
    reported, so derived identity inputs never appear as if they were settings.
    """

    run_section = run_tts if isinstance(run_tts, dict) else {}
    current_section = current_tts if isinstance(current_tts, dict) else {}
    run_material = _material_settings({"tts": run_section})
    current_material = _material_settings({"tts": current_section})
    keys = (
        (set(run_section) | set(current_section)) & (set(run_material) | set(current_material))
    ) - set(_RETIRED_TTS_DEFAULTS)
    diff: dict[str, dict[str, Any]] = {}
    for key in sorted(keys):
        run_value = run_material.get(key)
        current_value = current_material.get(key)
        if run_value != current_value:
            diff[key] = {"run": run_value, "current": current_value}
    return diff


class AudioIdentityContext:
    """Resolve one settings snapshot and managed voice inventory per inspection."""

    conversion: Mapping[str, Any] = {}
    # Set when the reader turns out to have no right to the voice library.
    _library_closed = False

    def __init__(
        self,
        session: Session,
        snapshot: dict[str, Any],
        *,
        _service_config_cache=None,
        _segment_references: SegmentSpeechReferenceIndex | None = None,
        _pending_proof: PendingSpeechProof | None = None,
        _live_cast_material: bool = True,
        _cast_segment_ids: Collection[str] | None = None,
        _semantic_contexts: dict[str, dict[str, str]] | None = None,
        _parsed_markup: ParsedMarkupMemo | None = None,
        _plan_signature: str | None = None,
    ):
        from ..cast.generation_cast_runtime import filter_segment_tts_override
        from ..providers.tts_providers import TtsProviderRegistry
        from ..settings.settings_policy import adapt_runtime_settings

        self._pending_proof = _pending_proof
        # A listing page freezes the cast for its own segments only; None keeps
        # the whole-revision freeze every other caller relies on. The scope
        # applies to every revision this context freezes, so pass it only for
        # a page of one revision, as the segment listing does.
        self._cast_segment_ids = (
            frozenset(_cast_segment_ids) if _cast_segment_ids is not None else None
        )
        # The semantic context windows of a frozen snapshot a caller already
        # decoded. They depend only on that snapshot, which a run never
        # changes, so one set can serve every block of the job; voice
        # references and identities are still rebuilt for every context.
        self._semantic_contexts = _semantic_contexts
        self._live_cast_material = (
            _live_cast_material and "generation_audio_identities" not in snapshot
        )
        self._live_cast_references: dict[
            tuple[str, str, str, str], list[dict[str, Any]] | None
        ] = {}
        self.session = session
        self.snapshot = snapshot
        # Request-scoped memoization only: this context is built fresh for one
        # inspection call, so entries can never leak across requests. Every key
        # hashes the complete input settings, never a subset, so a settings,
        # voice, or casting change always misses and recomputes.
        self._service_config_cache: dict = (
            _service_config_cache if _service_config_cache is not None else {}
        )
        # Retained cast pins already proven in this context; a failing proof is
        # never recorded, so it runs again and raises as before.
        self._retained_proofs: set[tuple[Any, ...]] = set()
        self._material_settings_cache: dict[str, dict[str, Any]] = {}
        # Validated characters and cast of the pinned controls, for this pass.
        self._validated_controls: dict[str, tuple[object, Any]] = {}
        # Speech XML this context's own cast freeze parsed, for its renders. A
        # caller that froze and then computes identities in one request shares
        # its memo: a record is a pure function of its key and the characters,
        # so sharing it keeps every identity fresh.
        self._parsed_markup: ParsedMarkupMemo = _parsed_markup if _parsed_markup is not None else {}
        self._voice_reference_cache: dict[str, Any] = {}
        # Stored speech layers of each session, and the model an XTTS service
        # filled in for a project that named none (``_as_held_before``).
        self._stored_speech: dict[str, dict[str, Any]] = {}
        self._service_id_cache: dict[str, str] = {}
        self._inspection_catalogue_copies: dict[int, Any] = {}
        self._inspection_catalogue_sources: dict[int, Any] = {}
        self._registry = TtsProviderRegistry()
        self.performance_states: dict[str, tuple[dict[str, Any], dict[str, dict[str, str]]]] = {}
        self.effective_settings_cache: dict[tuple[str, str, str, str, str], dict[str, Any]] = {}
        self._root_narrators: dict[str, tuple[dict[str, Any], str | None]] = {}
        # The SQLite database and managed artifacts share the DataPaths root.
        self.paths = DataPaths(Path(str(session.get_bind().engine.url.database)).parent)
        self.settings = {
            **adapt_runtime_settings(
                "tts", snapshot.get("tts") or {}, _service_config_cache=self._service_config_cache
            ),
            **adapt_runtime_settings("audio", snapshot.get("audio") or {}),
        }
        # Whether saved per-block voices apply follows from ``self.settings``
        # alone, which nothing changes after this point, and answering it
        # normalises the whole speech provider catalogue: once per context,
        # not once per block.
        self._uses_segment_references: bool | None = None
        selected = snapshot.get("selected_segment_override") or {}
        self.selected_tts = filter_segment_tts_override(
            snapshot.get("tts") or {}, selected.get("tts") or {}
        )
        self.conversion = new_recording_conversion(snapshot)
        self.voices: dict[str, list[dict[str, Any]]] = {}
        self._voice_references_loaded = False
        self.workspace_id: str | None = None
        # Ownership facts belong to this request's caller-owned DB unit, just
        # like the settings and voice snapshots above. Keep each owning session
        # separate so a context still rejects segments from another workspace.
        self._segment_workspaces: dict[str, Workspace] = {}
        self._session_ids_by_revision: dict[str, str] = {}
        # SQLAlchemy's identity map weakly retains clean rows. Keep the plan and
        # revision ORM objects alive for this inspection so 5,000 segments do
        # not each fetch the same two rows again. All access/lease checks below
        # still execute for every segment.
        self._revision_plan_rows: dict[str, tuple[GenerationPlanRevision, GenerationPlan]] = {}
        self._segment_references = _segment_references
        # Revision signature read by the caller in this transaction, so the
        # performance freeze does not hash the whole plan again.
        self._plan_signature = _plan_signature
        self.cache: dict[tuple[str, str, str, str, str], dict[str, Any]] = {}

    def _ensure_segment_workspace(self, segment: GenerationSegment) -> None:
        revision = self.session.get(GenerationPlanRevision, segment.plan_revision_id)
        plan = self.session.get(GenerationPlan, revision.plan_id) if revision else None
        if revision is None or plan is None:
            raise ValueError("The speech plan is unavailable.")
        self._revision_plan_rows[segment.plan_revision_id] = (revision, plan)
        known_workspace = self._segment_workspaces.get(plan.session_id)
        workspace_id = (
            known_workspace.id
            if known_workspace is not None
            else session_project(self.session, plan.session_id).workspace_id
        )
        # Retain the row within this unit so the identity map avoids repeated
        # SELECTs, but still check active state before every identity-cache hit.
        workspace = voice_creation_workspace(self.session, workspace_id=workspace_id)
        self._segment_workspaces[plan.session_id] = workspace
        if self.workspace_id is not None and self.workspace_id != workspace_id:
            raise ValueError("Audio identity segments have inconsistent workspace ownership.")
        if self.workspace_id is None:
            self.workspace_id = workspace_id
        self._session_ids_by_revision[segment.plan_revision_id] = plan.session_id

    def _as_held_before(
        self, segment: GenerationSegment, settings: Mapping[str, Any], material: dict[str, Any]
    ) -> dict[str, Any]:
        """XTTS ``material`` as 0.22.2 held it for the same stored settings.

        Two things were written differently then, and recordings carry a hash of
        them. A project that names its model only in ``xtts_model``, the name
        synthesis reads, had the service's own model under ``model``. A stored
        empty value stayed empty, beside its old send switch.
        """
        if str(settings.get("service") or settings.get("tts_service") or "").lower() != "xtts":
            return material
        from pandrator.logic.tts_handler import XTTS_OVERRIDE_SPECS

        stored = self._stored_speech_values(
            self._session_ids_by_revision[segment.plan_revision_id], settings
        )
        held = dict(material)
        if stored.get("xtts_model") and held.get("model") == held.get("xtts_model"):
            held["model"] = stored.get("model") or stored["service_model"]
        for _sent, name, send_flag, _coercer, _built_in in XTTS_OVERRIDE_SPECS:
            if settings.get(name) not in (None, ""):
                continue
            # Settings frozen by 0.22.2 carry the switch beside the empty value;
            # settings resolved today may not, so the stored layers are asked.
            if send_flag in settings:
                held[name], held[send_flag] = settings.get(name), settings[send_flag]
            elif name in stored and stored[name] in (None, ""):
                held[name], held[send_flag] = stored[name], stored.get(send_flag, False)
        return held

    def _stored_speech_values(self, session_id: str, settings: Mapping[str, Any]) -> dict[str, Any]:
        """The stored speech layers, merged without any of today's conversions."""
        known = self._stored_speech.get(session_id)
        if known is not None:
            return known
        assert self.workspace_id is not None
        rows = {
            key: workspace_setting_in_workspace(self.session, self.workspace_id, key)
            for key in ("defaults.tts", "services.tts")
        }
        workspace, connections = (
            row.value_json if row is not None and isinstance(row.value_json, dict) else {}
            for row in rows.values()
        )
        from pandrator.logic import tts_handler

        service = (
            tts_handler.get_service_config(
                dict(settings), "XTTS", _cache=self._service_config_cache
            )
            or {}
        )
        saved = service.get("settings")
        defaults: Mapping[str, Any] = saved if isinstance(saved, Mapping) else {}
        project = self.session.get(SessionSetting, (session_id, "tts"))
        values = {
            **workspace,
            **connections,
            **defaults,
            **(project.value_json if project is not None else {}),
        }
        values["service_model"] = defaults.get("model") or service.get("default_model") or ""
        self._stored_speech[session_id] = values
        return values

    def _ensure_voice_references(self) -> None:
        if not self._voice_references_loaded:
            try:
                self.voices = voice_reference_index(
                    self.session, self.paths, workspace_id=self.workspace_id
                )
            except (AccessDenied, WorkspaceNotFound):
                # Project readers may inspect history without a library grant.
                # Actual fresh use has its own required source authority.
                self.voices = {}
                self._library_closed = True
            self._voice_references_loaded = True

    def _current_narrator_settings(
        self,
        session_id: str,
        settings: dict[str, Any],
    ) -> tuple[dict[str, Any], str | None]:
        from ..cast.project_tts_settings import bind_project_tts_reference
        from ..cast.speech_inputs import speech_input_adapter
        from ..settings.settings_policy import adapt_runtime_settings

        if (
            PROJECT_SPEECH_INPUT_KEY in settings
            or PROJECT_SPEECH_BINDING_KEY in settings
            or "audio_cpp_voice_ref" in settings
            or speech_input_adapter(settings)[0] != "audio_cpp"
        ):
            return settings, None
        if session_id not in self._root_narrators:
            snapshot = {"tts": {**(self.snapshot.get("tts") or {}), **self.selected_tts}}
            error_message = None
            selected = settings
            try:
                bind_project_tts_reference(
                    self.session,
                    session_id,
                    snapshot,
                    _resolve_missing_managed=True,
                )
                base = {
                    key: value
                    for key, value in settings.items()
                    if key
                    not in {
                        PROJECT_SPEECH_INPUT_KEY,
                        PROJECT_SPEECH_BINDING_KEY,
                        PROJECT_SPEECH_SELECTOR_KEY,
                        PROJECT_SPEECH_SOURCE_KEY,
                    }
                }
                selected = {
                    **base,
                    **adapt_runtime_settings(
                        "tts",
                        snapshot["tts"],
                        self._service_config_cache,
                    ),
                }
            except (ValueError, AccessDenied, WorkspaceNotFound) as error:
                error_message = str(error)
            self._root_narrators[session_id] = selected, error_message
        selected, error_message = self._root_narrators[session_id]
        return selected, error_message

    def _live_narrator_binding(self, segment: GenerationSegment) -> RootSpeechBinding | None:
        """Bind a cast project's narrator as a start does, without capturing anything.

        A start records the project's saved narrator voice for every narrated
        part. A freeze made only to inspect the plan has to name the same copy,
        or finished narration reads as made with another voice. A copy that
        cannot be used leaves the settings as they are: a start refuses it, and
        this view has to stay readable. One binding per distinct input, as in
        ``freeze_speech_snapshot``.
        """
        from ..cast.generation_rendering import is_strict_single_voice
        from ..cast.project_tts_settings import bind_project_tts_reference
        from ..cast.speech_inputs import speech_input_adapter
        from .generation_performance_snapshot import performance_runtime_settings

        tts = performance_runtime_settings(self.snapshot)
        if (
            not tts.get("casting_enabled")
            or is_strict_single_voice(tts)
            or speech_input_adapter(tts)[0] != "audio_cpp"
        ):
            return None
        session_id = self._session_ids_by_revision[segment.plan_revision_id]
        bound: dict[str, dict[str, Any]] = {}

        def bind(
            session: Session, settings: dict[str, Any], _allow_capture: bool
        ) -> dict[str, Any]:
            key = stable_hash(settings)
            if key not in bound:
                local = {"tts": settings}
                try:
                    bind_project_tts_reference(
                        session,
                        session_id,
                        local,
                        _resolve_missing_managed=True,
                    )
                except (ValueError, AccessDenied, WorkspaceNotFound):
                    local = {"tts": settings}
                bound[key] = copy_record(local["tts"])
            return copy_record(bound[key])

        return bind

    def _references_for_settings(self, settings: dict[str, Any]) -> list[dict[str, Any]]:
        from ..cast.generation_speech_inputs import retained_generation_input

        retained = retained_generation_input(settings)
        if retained is not None:
            return [{"retained_content_hash": retained.pin["content_hash"]}] if retained.pin else []
        self._ensure_voice_references()
        voice = str(settings.get("voice") or settings.get("speaker") or "")
        references = list(self.voices.get(voice_key(voice), []))
        managed_id = settings.get("_cast_voice_id")
        if managed_id:
            references.extend(self.voices.get(voice_key(managed_id), []))
        return references

    def _live_cast_material_references(
        self, settings: dict[str, Any]
    ) -> list[dict[str, Any]] | None:
        """Current inspection only: guarded selected metadata, never source bytes."""
        from ..cast.speech_inputs import speech_input_adapter
        from ..voices.voice_library import resolve_audio_cpp_voice_reference

        if not self._live_cast_material or speech_input_adapter(settings)[0] != "audio_cpp":
            return None
        service = str(
            settings.get("preview_service_id")
            or settings.get("service_id")
            or settings.get("openai_audio_endpoint")
            or settings.get("service")
            or settings.get("tts_service")
            or ""
        )
        model = str(settings.get("xtts_model") or settings.get("model") or "")
        alias = str(settings.get("voice") or settings.get("speaker") or "").strip()
        managed_id = str(settings.get("_cast_voice_id") or settings.get("voice_id") or "").strip()
        key = (service, model, alias, managed_id)
        try:
            assert self.workspace_id is not None
            require_current_voice_library_read(self.session, self.workspace_id)
            if key not in self._live_cast_references:
                reference = resolve_audio_cpp_voice_reference(
                    self.session,
                    self.paths,
                    settings,
                    self._service_config_cache,
                    workspace_id=self.workspace_id,
                    voice_id=managed_id or None,
                    strict_selection=True,
                    _metadata_only=True,
                )
                if reference is None:
                    self._live_cast_references[key] = None
                    return None
                material = []
                if reference is not None:
                    audio_hash, _path, artifact, sample = reference
                    if type(audio_hash) is not str or SHA256.fullmatch(audio_hash) is None:
                        raise ValueError(
                            "The audio.cpp reference has an invalid published content hash."
                        )
                    material = [
                        audio_cpp_reference_identity(
                            sample.id,
                            artifact.id,
                            audio_hash,
                            sample.transcript,
                            sample.transcript_reviewed,
                        )
                    ]
                self._live_cast_references[key] = material
        except (ValueError, AccessDenied, WorkspaceNotFound):
            self._live_cast_references[key] = None
        value = self._live_cast_references[key]
        return deepcopy(value) if value is not None else None

    def _memoized_material_settings(self, settings: dict[str, Any]) -> dict[str, Any]:
        key = stable_hash(settings)
        result = self._material_settings_cache.get(key)
        if result is None:
            result = _material_settings({"tts": settings}, self._service_config_cache)
            self._material_settings_cache[key] = copy_record(result)
        return copy_record(result)

    def _copy_inspection_settings(self, settings: dict[str, Any]) -> dict[str, Any]:
        """Own catalogue copies once for transient, read-only identity planning.

        Internal cast callbacks change only top-level settings. Keep source
        objects alive so their IDs cannot be reused within this request; public
        planners and synthesis never use this copy policy.
        """
        for key in ("provider_configs", "service_configs"):
            source = settings.get(key)
            if not isinstance(source, (dict, list)):
                continue
            source_id = id(source)
            if source_id not in self._inspection_catalogue_copies:
                owned = deepcopy(source)
                self._inspection_catalogue_sources[source_id] = source
                self._inspection_catalogue_copies[source_id] = owned
                self._inspection_catalogue_copies[id(owned)] = owned
        # The same result as deepcopy(settings, memo), without a call for each
        # of the many immutable top-level values.
        return copy_record(settings, dict(self._inspection_catalogue_copies))

    def _with_performance(
        self, segment: GenerationSegment, identity: dict[str, Any], settings: dict[str, Any]
    ) -> dict[str, Any]:
        """Only effective directions/context invalidate a previously rendered take.

        History inspection must still work when a newly edited plan has no
        compatible performance sidecar. Such audio is non-reusable; the actual
        generation boundary independently rejects the missing/stale snapshot.
        """
        directed = (
            settings.get("performance_enabled")
            or settings.get("casting_enabled")
            or str(settings.get("tts_context_mode") or "off") != "off"
        )
        general = str(
            settings.get("generation_prompt") or settings.get("openai_audio_instructions") or ""
        ).strip()
        if not directed and not general:
            return identity
        from pandrator.logic.speech_performance import compile_performance

        from .generation_performance_snapshot import (
            freeze_generation_performance_snapshot,
            frozen_semantic_contexts,
            segment_performance_settings,
        )

        revision_id = segment.plan_revision_id
        try:
            if revision_id not in self.performance_states:
                pinned = self.snapshot
                frozen_revision = (
                    pinned.get("generation_control_snapshot")
                    or pinned.get("performance_snapshot")
                    or pinned.get("semantic_context_snapshot")
                    or {}
                ).get("plan_revision_id")
                if not frozen_revision or frozen_revision != revision_id:
                    pinned = deepcopy(self.snapshot)
                    freeze_generation_performance_snapshot(
                        self.session,
                        revision_id,
                        pinned,
                        self._service_config_cache,
                        _root_binding=self._live_narrator_binding(segment),
                        _settings_copy=self._copy_inspection_settings,
                        _voice_reference_index=self.voices
                        if self._voice_references_loaded
                        else None,
                        _freeze_segment_ids=self._cast_segment_ids,
                        _parsed_markup=self._parsed_markup,
                        _plan_signature=self._plan_signature,
                    )
                    # This copy was frozen from the live database, so its
                    # windows are not the caller's.
                    contexts = frozen_semantic_contexts(pinned)
                elif self._semantic_contexts is not None:
                    # The windows depend only on the frozen snapshot, which a
                    # run never changes; voice references and identities stay
                    # fresh for every context, as the job's guard requires.
                    contexts = self._semantic_contexts
                else:
                    contexts = frozen_semantic_contexts(pinned)
                self.performance_states[revision_id] = (pinned, contexts)
            pinned, contexts = self.performance_states[revision_id]
            if pinned.get("_performance_error"):
                raise ValueError(pinned["_performance_error"])
            review_ids = (pinned.get("performance_snapshot") or {}).get("review_segment_ids")
            if review_ids and segment.id in review_ids:
                # Only this segment's speaker plan entry no longer fits; the
                # rest of the revision keeps its frozen performance.
                from .performance_validity import REVIEW_MESSAGE

                return {
                    **identity,
                    "performance_request_hash": "unavailable",
                    "performance_error": REVIEW_MESSAGE,
                }
            text = segment.optimized_text or segment.text
            prepared = segment_performance_settings(
                settings,
                pinned,
                segment.id,
                text,
                contexts=contexts,
                _service_config_cache=self._service_config_cache,
            )
            if settings.get("casting_enabled"):
                from ..cast.generation_cast_runtime import (
                    segment_render_parts,
                    validate_retained_cast_resolution,
                )

                def validate_binding(binding, base, resolved):
                    if (
                        PROJECT_SPEECH_INPUT_KEY in resolved
                        or PROJECT_SPEECH_BINDING_KEY in resolved
                    ):
                        validate_retained_cast_resolution(
                            self.session,
                            self._session_ids_by_revision[segment.plan_revision_id],
                            binding,
                            base,
                            resolved,
                            self._service_config_cache,
                            _pending_proof=self._pending_proof,
                            _pending_revision_id=segment.plan_revision_id,
                            _proofs=self._retained_proofs,
                            _registry=self._registry,
                        )

                parts = segment_render_parts(
                    prepared,
                    pinned,
                    segment.id,
                    text,
                    _settings_copy=self._copy_inspection_settings,
                    _validate_binding=validate_binding,
                    _service_config_cache=self._service_config_cache,
                    # The pinned snapshot is shared by every segment; only read it.
                    _read_only_controls=True,
                    _validated_controls=self._validated_controls,
                    _parsed_markup=self._parsed_markup,
                )
                requests = []
                has_source_identity = False
                has_live_material = False
                complete_live_material = True
                has_legacy_source = False
                complete_legacy_source = True
                unknown_voice = False
                from ..cast.generation_speech_inputs import retained_generation_input
                from ..cast.speech_inputs import speech_input_adapter

                for part in parts:
                    part_settings = part["settings"]
                    references = self._references_for_settings(part_settings)
                    source_reference = source_reference_identity(part_settings)
                    has_source_identity = has_source_identity or source_reference is not None
                    alternate_references = (
                        [source_reference] if source_reference is not None else references
                    )
                    live_references = alternate_references
                    retained = retained_generation_input(part_settings)
                    if retained is None and self._library_closed:
                        unknown_voice = True
                    if (
                        retained is None
                        and self._live_cast_material
                        and speech_input_adapter(part_settings)[0] == "audio_cpp"
                    ):
                        live_material = self._live_cast_material_references(part_settings)
                        if live_material is None:
                            complete_live_material = False
                        else:
                            live_references = live_material
                            has_live_material = has_live_material or bool(live_material)
                    primary_items = sorted({stable_hash(item) for item in references})
                    legacy_items = primary_items
                    if retained is not None and PROJECT_SPEECH_SOURCE_KEY in part_settings:
                        legacy_source = source_cast_reference_hashes(part_settings)
                        if legacy_source is None:
                            complete_legacy_source = False
                        else:
                            legacy_items = legacy_source
                            has_legacy_source = True
                    material = self._memoized_material_settings(part_settings)
                    requests.append(
                        {
                            "range": [part["start"], part["end"]],
                            "settings": material,
                            "held_before": self._as_held_before(segment, part_settings, material),
                            "references": primary_items,
                            "source_references": sorted(
                                {stable_hash(item) for item in alternate_references}
                            ),
                            "live_references": sorted(
                                {stable_hash(item) for item in live_references}
                            ),
                            "legacy_references": legacy_items,
                            "request": compile_performance(
                                part["text"], part_settings, None, self._service_config_cache
                            ).fingerprint,
                        }
                    )
                # Base narrator settings/references are not audible when every
                # part has a cast binding. Hash the actual resolved requests.
                part_settings = [part["settings"] for part in requests]
                held_before = [part["held_before"] for part in requests]
                rvc_material = self.conversion
                identity = {
                    "schema_version": IDENTITY_VERSION,
                    "settings_hash": stable_hash(
                        {
                            "parts": part_settings,
                            "rvc": rvc_material,
                        }
                    ),
                    "voice_reference_hash": (
                        UNKNOWN_VOICE_REFERENCE
                        if unknown_voice
                        else stable_hash([part["references"] for part in requests])
                    ),
                    **(
                        {
                            "source_voice_reference_hash": stable_hash(
                                [
                                    part["live_references"]
                                    if complete_live_material and has_live_material
                                    else part["source_references"]
                                    for part in requests
                                ]
                            )
                        }
                        if has_source_identity or (complete_live_material and has_live_material)
                        else {}
                    ),
                    **(
                        {
                            "legacy_voice_reference_hash": stable_hash(
                                [part["legacy_references"] for part in requests]
                            )
                        }
                        if complete_legacy_source and has_legacy_source
                        else {}
                    ),
                    "performance_request_hash": stable_hash(
                        {
                            "render_silence_policy": "assembly-v1",
                            "parts": [
                                {"range": part["range"], "request": part["request"]}
                                for part in requests
                            ],
                        }
                    ),
                }
                identity["legacy_settings_hashes"] = _legacy_hashes(
                    part_settings,
                    held_before,
                    lambda parts: stable_hash({"parts": parts, "rvc": rvc_material}),
                )
                return identity
            compiled = compile_performance(text, prepared, None, self._service_config_cache)
            baseline_settings = dict(settings)
            for key in (
                "_performance",
                "_semantic_context",
                "generation_prompt",
                "openai_audio_instructions",
            ):
                baseline_settings.pop(key, None)
            baseline = compile_performance(
                text, baseline_settings, None, self._service_config_cache
            )
        except (ValueError, AccessDenied, WorkspaceNotFound) as error:
            # A failure after a clean freeze belongs to its block, as the job's
            # own per-block check (a fresh context per block) sees it; a failed
            # freeze belongs to the whole revision.
            state = self.performance_states.get(revision_id)
            frozen_cleanly = state is not None and not state[0].get("_performance_error")
            if not frozen_cleanly:
                self.performance_states[revision_id] = ({"_performance_error": str(error)}, {})
            return {
                **identity,
                "performance_request_hash": "unavailable",
                "performance_error": str(error),
            }
        if compiled.fingerprint == baseline.fingerprint:
            return identity
        return {**identity, "performance_request_hash": compiled.fingerprint}

    def _segment_references_apply(self) -> bool:
        if self._uses_segment_references is None:
            from ..cast.project_segment_speech import uses_segment_speech_references

            self._uses_segment_references = uses_segment_speech_references(self.settings)
        return self._uses_segment_references

    def for_segment(self, segment: GenerationSegment) -> dict[str, Any]:
        raise_if_abandoned()
        if self._cast_segment_ids is not None and segment.id not in self._cast_segment_ids:
            raise RuntimeError("Segment is outside the cast scope of this audio identity context.")
        self._ensure_segment_workspace(segment)
        from ..cast.generation_cast_runtime import (
            apply_resolved_binding,
            cast_resolution_key,
            cast_snapshot_version,
            lookup_cast_resolution,
            resolve_binding,
            resolve_project_cast_binding,
            segment_cast_snapshot,
            segment_voice_binding,
            validate_retained_cast_resolution,
        )
        from ..cast.generation_rendering import _canonical_segment_slot, is_strict_single_voice
        from ..cast.project_segment_speech import (
            SegmentSpeechReferenceIndex,
            has_selected_voice_override,
        )

        strict_single_voice = is_strict_single_voice(self.settings)
        binding = None if strict_single_voice else segment_voice_binding(segment, self.snapshot)
        frozen = (
            segment_cast_snapshot(
                self.snapshot.get("generation_control_snapshot") or {}, segment.id
            )
            if not strict_single_voice
            else {}
        )
        entry = (frozen.get("segments") or {}).get(segment.id) or {}
        slot_key = _canonical_segment_slot(segment.id)
        saved_references = None
        saved_segment = None
        if not strict_single_voice and not has_selected_voice_override(self.snapshot):
            if "voice_binding" in entry:
                # A frozen choice, including inheritance, outranks mutable
                # legacy columns and today's saved selection.
                binding = deepcopy(entry["voice_binding"])
            elif self._segment_references_apply():
                if self._segment_references is None:
                    self._segment_references = SegmentSpeechReferenceIndex(self.session)
                saved_references = self._segment_references.for_revision(
                    self._session_ids_by_revision[segment.plan_revision_id],
                    segment.plan_revision_id,
                )
                saved_segment = saved_references.get(slot_key) if slot_key is not None else None
                if saved_segment is not None:
                    binding = deepcopy(saved_segment.selector)
        recorded_resolution = None
        if binding and entry.get("voice_binding") == binding:
            recorded_resolution = lookup_cast_resolution(frozen, binding, slot_key)
        language = str(segment.language or "").strip()
        if language.casefold() in {"auto", "und", "unknown"}:
            language = ""
        voice = str(segment.voice or "").strip()
        reference_key = recorded_resolution
        if reference_key is None and saved_segment is not None:
            reference_key = {
                "selector": saved_segment.selector_hash,
                "binding": saved_segment.binding,
                "pin": saved_segment.pin,
            }
        session_id = self._session_ids_by_revision[segment.plan_revision_id]
        key = (
            session_id,
            language,
            voice,
            segment.voice_id or "",
            stable_hash(
                {
                    "reference": reference_key,
                    "base": (entry.get("controls") or {}).get("_base_voice_settings"),
                }
            ),
        )
        if key in self.cache:
            return self._with_performance(
                segment, self.cache[key], self.effective_settings_cache[key]
            )
        root_settings = {**self.settings, **self.selected_tts}
        controls = entry.get("controls", frozen.get("controls") or {})
        apply_base_voice_settings(root_settings, controls)
        root_error = None
        selected_voice_override = any(
            self.selected_tts.get(name) for name in ("voice", "speaker", "voice_id")
        )
        if strict_single_voice or (
            not binding
            and not selected_voice_override
            and not root_settings.get("casting_enabled")
            and not root_settings.get("performance_enabled")
        ):
            root_settings, root_error = self._current_narrator_settings(session_id, root_settings)
        settings = deepcopy(root_settings)
        if language:
            settings.update(language=language, target_language=language)
        if voice and not strict_single_voice and "voice_binding" not in entry:
            settings.update(voice=voice, speaker=voice)
        if self.selected_tts:
            # These overrides have precedence over persistent segment choices.
            from ..settings.settings_policy import adapt_runtime_settings

            settings = adapt_runtime_settings(
                "tts", {**settings, **self.selected_tts}, self._service_config_cache
            )
            language = str(
                self.selected_tts.get("language") or self.selected_tts.get("target_language") or ""
            ).strip()
            voice = str(
                self.selected_tts.get("voice") or self.selected_tts.get("speaker") or ""
            ).strip()
            if language:
                settings.update(language=language, target_language=language)
            if voice:
                settings.update(voice=voice, speaker=voice)
        binding_error = root_error
        if binding:
            try:
                session_id = self._session_ids_by_revision[segment.plan_revision_id]
                if entry.get("voice_binding") == binding:
                    resolutions = frozen.get("resolved_bindings") or {}
                    version = cast_snapshot_version(frozen)
                    if recorded_resolution is None:
                        raise ValueError(
                            "The cast assignment is absent from this run snapshot. Start a new generation run."
                        )
                    if (
                        PROJECT_SPEECH_INPUT_KEY in recorded_resolution
                        or PROJECT_SPEECH_BINDING_KEY in recorded_resolution
                    ):
                        validate_retained_cast_resolution(
                            self.session,
                            session_id,
                            binding,
                            settings,
                            recorded_resolution,
                            self._service_config_cache,
                            _pending_proof=self._pending_proof,
                            _pending_revision_id=segment.plan_revision_id,
                            _proofs=self._retained_proofs,
                            _registry=self._registry,
                        )
                    elif binding.get("voice_id"):
                        # Legacy snapshots still depend on the current source;
                        # retained v2 references prove their project-owned graph.
                        from ..db.models import Voice

                        assert self.workspace_id is not None
                        require_current_voice_library_read(self.session, self.workspace_id)
                        if (
                            self.session.scalar(
                                select(Voice.id).where(
                                    Voice.id == binding["voice_id"],
                                    Voice.workspace_id == self.workspace_id,
                                )
                            )
                            is None
                        ):
                            raise ValueError("Managed cast voice is unavailable.")
                else:
                    version = 2
                    resolved = resolve_project_cast_binding(
                        self.session,
                        session_id,
                        binding,
                        settings,
                        slot_key,
                        self._service_config_cache,
                        _proofs=self._retained_proofs,
                        _registry=self._registry,
                        _saved_references=saved_references,
                    )
                    if resolved is None:
                        resolved = resolve_binding(
                            self.session,
                            binding,
                            settings,
                            self._service_config_cache,
                            self._registry,
                            workspace_id=self.workspace_id,
                        )
                    resolutions = {
                        cast_resolution_key(binding, slot_key, schema_version=version): resolved
                    }
                settings = apply_resolved_binding(
                    binding,
                    settings,
                    resolutions,
                    slot_key=slot_key,
                    schema_version=version,
                    _service_config_cache=self._service_config_cache,
                )
            except (ValueError, AccessDenied, WorkspaceNotFound) as error:
                # Keep history inspectable when a managed voice is unavailable.
                # The generation boundary independently rejects the binding.
                binding_error = str(error)
        selected_voice = str(settings.get("voice") or settings.get("speaker") or "").strip()
        from ..voices.voice_library import resolve_audio_cpp_voice_reference

        settings_hash_key = stable_hash(settings)
        service_id = self._service_id_cache.get(settings_hash_key)
        if service_id is None:
            service_id = self._registry.service_id_for_settings(settings)
            self._service_id_cache[settings_hash_key] = service_id
        from ..cast.generation_speech_inputs import retained_generation_input

        retained = retained_generation_input(settings)
        references = []
        if root_error is not None:
            references = [{"unavailable": True}]
        elif retained is not None:
            references = (
                [{"retained_content_hash": retained.pin["content_hash"]}] if retained.pin else []
            )
        elif service_id != "audio_cpp":
            self._ensure_voice_references()
            references = self.voices.get(voice_key(selected_voice), [])
            if segment.voice_id and not strict_single_voice:
                references = [*references, *self.voices.get(voice_key(segment.voice_id), [])]
            if self._library_closed:
                references = None
        if service_id == "audio_cpp" and root_error is None:
            if (
                retained is None
                and "audio_cpp_voice_ref" not in settings
                and not settings.get("casting_enabled")
            ):
                # Request-scoped: same session/settings snapshot within one
                # inspection, keyed on the complete effective settings.
                cached = self._voice_reference_cache.get(settings_hash_key, ...)
                if cached is ...:
                    try:
                        assert self.workspace_id is not None
                        require_current_voice_library_read(self.session, self.workspace_id)
                        reference = resolve_audio_cpp_voice_reference(
                            self.session,
                            self.paths,
                            settings,
                            self._service_config_cache,
                            workspace_id=self.workspace_id,
                        )
                    except (AccessDenied, WorkspaceNotFound):
                        cached = None
                    except ValueError:
                        cached = [{"unavailable": True}]
                    else:
                        cached = []
                        if reference is not None:
                            content_hash, _path, artifact, sample = reference
                            cached = [
                                audio_cpp_reference_identity(
                                    sample.id,
                                    artifact.id,
                                    content_hash,
                                    sample.transcript,
                                    sample.transcript_reviewed,
                                )
                            ]
                    self._voice_reference_cache[settings_hash_key] = cached
                references = cached
        if references is None:
            voice_hash = UNKNOWN_VOICE_REFERENCE
        else:
            voice_hash = voice_reference_hash(references)
        material = self._memoized_material_settings(settings)
        rvc_material = self.conversion
        identity = {
            "schema_version": IDENTITY_VERSION,
            "settings_hash": stable_hash({"tts": material, "rvc": rvc_material}),
            "voice_reference_hash": voice_hash,
        }
        identity["legacy_settings_hashes"] = _legacy_hashes(
            [material],
            [self._as_held_before(segment, settings, material)],
            lambda parts: stable_hash({"tts": parts[0], "rvc": rvc_material}),
        )
        source_hash = source_voice_reference_hash(settings)
        if source_hash is not None:
            identity["source_voice_reference_hash"] = source_hash
        if binding_error:
            identity.update(performance_request_hash="unavailable", performance_error=binding_error)
        self.cache[key] = identity
        self.effective_settings_cache[key] = settings
        return self._with_performance(segment, identity, settings)


def take_reuse_reason(
    segment: GenerationSegment,
    take: AudioTake | None,
    artifact: Artifact | None,
    expected: dict[str, Any],
    pronunciations: PronunciationMarks | None = None,
) -> str:
    """Why this take cannot be kept, or ``reusable``.

    ``pronunciations`` is for the readers that offer a new recording. A run does not ask
    it about its own takes: a name corrected meanwhile must not make it speak them twice.
    """
    if take is None or artifact is None:
        return "audio_unavailable"
    reason = stored_take_reuse_reason(
        segment.status,
        take.status,
        artifact.state,
        artifact.metadata_json,
        expected,
    )
    if (
        reason == "reusable"
        and pronunciations is not None
        and pronunciations.changed(segment, artifact.metadata_json)
    ):
        return PRONUNCIATION_CHANGED
    return reason


def reuse_identity_basis(
    selected_run: Any, current_snapshot: Mapping[str, Any] | None
) -> tuple[dict[str, Any], str]:
    """Return the settings snapshot an expected audio identity is built from.

    The segment rows and the revision review counters ask the same question:
    reusable against which settings? A selected run answers with the snapshot it
    froze at start, so a run review agrees with its own rows; without one, both
    use the session's current settings. One helper keeps the two from drifting
    apart again.
    """
    if selected_run is not None:
        frozen = getattr(selected_run, "settings_snapshot_json", None)
        if isinstance(frozen, Mapping):
            return dict(frozen), "selected_run"
    return dict(current_snapshot or {}), "current_settings"


def frozen_by_run(snapshot: Mapping[str, Any], scope: frozenset[str] | None, segment) -> bool:
    """Whether the selected run's snapshot speaks for this block.

    False only for a block of the revision that snapshot froze which its
    scope leaves out. A block of another revision is judged under the run's
    settings as before.
    """
    if scope is None or segment.id in scope:
        return True
    # The frozen revision, read as ``AudioIdentityContext._with_performance``
    # reads it: a snapshot frozen for another revision is re-frozen live there.
    pinned = next((snapshot[key] for key in PLAN_FREEZES if snapshot.get(key)), {})
    frozen_revision = pinned.get("plan_revision_id") if isinstance(pinned, Mapping) else None
    return frozen_revision != segment.plan_revision_id


def _legacy_hashes(
    materials: list[dict[str, Any]],
    held_before: list[dict[str, Any]],
    digest: Callable[[list[dict[str, Any]]], str],
) -> list[str]:
    """Hashes a recording made with these settings may carry from earlier.

    ``held_before`` is the materials as 0.22.2 wrote them (``_as_held_before``).
    Takes stamped before ``timing_context_enabled`` was left out still hash it.
    """
    forms = [materials] if held_before == materials else [materials, held_before]
    hashes = [digest(held_before)] if len(forms) > 1 else []
    for form in forms:
        if not any("timing_context_enabled" in part for part in form):
            hashes.extend(
                digest([{**part, "timing_context_enabled": value} for part in form])
                for value in (True, False)
            )
    return hashes


def settings_hash_matches(expected: dict[str, Any], stored_hash: Any) -> bool:
    """Accept the pre-fix hash that still covered ``timing_context_enabled``."""
    if type(stored_hash) is not str:
        return False
    if stored_hash == expected.get("settings_hash"):
        return True
    return stored_hash in (expected.get("legacy_settings_hashes") or ())


def identity_matches(stored: Any, expected: dict[str, Any]) -> bool:
    """Compare two identities, accepting a pre-fix settings hash on either side."""
    if not isinstance(stored, dict):
        return False
    stored_hash = stored.get("settings_hash")
    expected_hash = expected.get("settings_hash")
    if type(stored_hash) is not str or type(expected_hash) is not str:
        return False
    hashes_match = (
        stored_hash == expected_hash
        or stored_hash in (expected.get("legacy_settings_hashes") or ())
        or expected_hash in (stored.get("legacy_settings_hashes") or ())
    )
    if not hashes_match:
        return False
    ignored = {"settings_hash", "legacy_settings_hashes"}
    if UNKNOWN_VOICE_REFERENCE in (
        stored.get("voice_reference_hash"),
        expected.get("voice_reference_hash"),
    ):
        ignored.update(_VOICE_HASHES)
    return {key: value for key, value in stored.items() if key not in ignored} == {
        key: value for key, value in expected.items() if key not in ignored
    }


def identity_for_storage(identity: dict[str, Any]) -> dict[str, Any]:
    """Strip the comparison-only legacy hashes before an identity is persisted."""
    return {key: value for key, value in identity.items() if key != "legacy_settings_hashes"}


def stored_take_reuse_reason(
    segment_status: str | None,
    take_status: str | None,
    artifact_state: str | None,
    artifact_metadata: Any,
    expected: dict[str, Any],
) -> str:
    """``take_reuse_reason`` over plain column values, for callers that load columns only."""
    if artifact_state == "deleted":
        return "audio_unavailable"
    if segment_status != "completed" or take_status != "completed":
        return "not_completed"
    if expected.get("performance_error"):
        return "audio_identity_unknown"
    actual = (artifact_metadata or {}).get(IDENTITY_KEY)
    if not isinstance(actual, dict) or actual.get("schema_version") != IDENTITY_VERSION:
        return "audio_identity_unknown"
    if not settings_hash_matches(expected, actual.get("settings_hash")):
        return "generation_settings_changed"
    if not same_voice_reference(actual, expected):
        return "voice_reference_changed"
    if actual.get("performance_request_hash") != expected.get("performance_request_hash"):
        return "performance_changed"
    return "reusable"


def plan_audio_identities(
    session: Session,
    revision_id: str,
    snapshot: dict[str, Any],
    *,
    segment_ids: Collection[str] | None = None,
    _pending_proof: PendingSpeechProof | None = None,
    _semantic_contexts: dict[str, dict[str, str]] | None = None,
    _parsed_markup: ParsedMarkupMemo | None = None,
) -> dict[str, dict[str, Any]]:
    """One identity per non-removed block, taken in the block's ordinal order.

    A block whose performance fails to compile after the revision froze cleanly
    keeps that failure to itself, as the job's own per-block check (a fresh
    context per block) sees it; only a freeze that fails marks every block of
    the revision unavailable. A pass over some blocks therefore agrees with a
    pass over all of them restricted to those blocks.
    """
    query = select(GenerationSegment).where(
        GenerationSegment.plan_revision_id == revision_id,
        GenerationSegment.removed.is_(False),
    )
    if segment_ids is not None:
        query = query.where(GenerationSegment.id.in_(segment_ids))
    query = query.order_by(GenerationSegment.ordinal)
    context = AudioIdentityContext(
        session,
        snapshot,
        _pending_proof=_pending_proof,
        _live_cast_material=False,
        _semantic_contexts=_semantic_contexts,
        _parsed_markup=_parsed_markup,
    )
    return {segment.id: context.for_segment(segment) for segment in session.scalars(query)}
