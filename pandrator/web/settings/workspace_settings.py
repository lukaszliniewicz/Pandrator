"""Revisioned session settings and coherent effective-settings resolution."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from pandrator.logic.preset_voice_metadata import language_default_voice
from pandrator.logic.tts_provider_switch import (
    normalize_tts_model_aliases,
    normalize_tts_voice_aliases,
    prepare_tts_provider_switch,
)

from ..access.assembly_input_policy import require_assembly_cover
from ..access.contracts import AccessDenied, ProjectAction
from ..access.current_session_policy import require_current_session_access
from ..access.workspace_policy import actor_manages_workspace
from ..accounts.execution_actor import current_execution_actor
from ..artifacts.source_resolution import classify_source, resolve_media_source
from ..cast.generation_controls import get_generation_controls
from ..db.database import Database
from ..db.models import (
    Artifact,
    GenerationPlan,
    GenerationPlanRevision,
    GenerationRun,
    OutcomePlan,
    SessionRecord,
    SessionSetting,
    SessionSettingHistory,
    WorkspaceSetting,
    WorkspaceSettingHistory,
    utcnow,
)
from ..ownership.settings_identity import settings_workspace_id, workspace_setting_in_workspace
from ..providers.installed_speech_model import kept_speech_model, names_no_model
from .connection_fields import (
    FieldPath,
    ReachFields,
    actor_is_trusted,
    actor_may_configure_connections,
    inherited_connection_paths,
    lookup,
    reach_fields,
    require_stored_reach,
    same_value,
)
from .host_field_trust import host_workspace_trusted, require_trusted_host_fields
from .project_choices import (
    guest_is_asking,
    require_kept_choices,
    require_project_voices,
    require_same_choices,
)
from .project_settings_policy import validate_project_speech_preferences
from .setting_values import check_setting_values, unlisted_settings
from .settings_policy import (
    BUILTIN_DEFAULTS,
    CHAPTER_PAUSE_MARKER,
    RUNTIME_SETTING_ALIASES,
    SETTING_SECTIONS,
    RevisionConflict,
    _merge,
    _secret_free,
    audio_builtin_defaults,
    clamp_mix_levels,
    legacy_xtts_vocabulary,
    normalize_stt_engine_aliases,
    normalize_subtitle_limit_override,
    output_builtin_defaults,
    split_legacy_stt_settings,
    stable_hash,
    validate_audio_pause_settings,
    validate_dialogue_flow_setting,
    validate_output_settings,
    validate_stt_replacement,
    validate_stt_settings,
    validate_trailing_breath_setting,
    validate_tts_retry_settings,
    validate_voiceover_repair_settings,
    without_chapter_pause_marker,
    without_cleared_switches,
    without_empty_format,
    without_single_work_details,
    without_stale_switches,
)
from .source_narration_settings import validate_source_narration_settings


def _settings_conflict(section: str, current: int, expected: int) -> RevisionConflict:
    """Each section has a revision of its own, which is easily taken for the project's."""
    return RevisionConflict(
        f"The project's {section} settings are at revision {current}, not {expected}. "
        "Read them again before you change them."
    )


def _session_workspace_id(
    session: Session, session_id: str, *, workspace_id: str | None = None
) -> str:
    try:
        return settings_workspace_id(session, session_id=session_id, workspace_id=workspace_id)
    except ValueError as error:
        if session.scalar(select(SessionRecord.id).where(SessionRecord.id == session_id)) is None:
            raise KeyError(session_id) from error
        raise


def _inherited_fields(value: Any, resolved: Any, paths: tuple[FieldPath, ...]) -> set[FieldPath]:
    """The fields to leave out of ``value`` so that they inherit again.

    Layers replace a list whole when they merge, so an inherited entry inside a
    list goes only with its whole list, and only when the list repeats the
    resolved one exactly, types included; a list the actor changed keeps its
    entries.
    """
    dropped: set[FieldPath] = set()
    for path in paths:
        index = next((i for i, part in enumerate(path) if isinstance(part, int)), None)
        if index is None:
            dropped.add(path)
        elif index and same_value(lookup(value, path[:index]), lookup(resolved, path[:index])):
            dropped.add(path[:index])
    return dropped


def _without(value: Any, dropped: set[FieldPath], path: FieldPath = ()) -> Any:
    """Copy a settings value without the fields at exactly the ``dropped`` paths."""
    if isinstance(value, Mapping):
        return {
            key: _without(item, dropped, (*path, str(key)))
            for key, item in value.items()
            if (*path, str(key)) not in dropped
        }
    if isinstance(value, list):
        return [_without(item, dropped, (*path, index)) for index, item in enumerate(value)]
    return value


def migrate_legacy_subtitle_settings(
    session: Session,
    legacy: dict[str, Any],
    *,
    session_id: str | None = None,
    workspace_id: str | None = None,
) -> None:
    """Move recognized flat fields atomically; canonical section values win."""
    if not legacy:
        return
    try:
        actual_workspace_id = (
            _session_workspace_id(session, session_id, workspace_id=workspace_id)
            if session_id is not None
            else settings_workspace_id(session, workspace_id=workspace_id)
        )
    except Exception:
        session.rollback()
        raise
    record = (
        session.get(SessionSetting, (session_id, "subtitles"))
        if session_id is not None
        else workspace_setting_in_workspace(session, actual_workspace_id, "defaults.subtitles")
    )
    stored = dict(record.value_json or {}) if record else {}
    migrated = {**legacy, **stored}
    if migrated == stored:
        return
    if record is None:
        record = (
            SessionSetting(
                session_id=session_id, section="subtitles", value_json=migrated, revision=1
            )
            if session_id is not None
            else WorkspaceSetting(
                workspace_id=actual_workspace_id,
                key="defaults.subtitles",
                value_json=migrated,
                revision=1,
            )
        )
        session.add(record)
    else:
        history = (
            SessionSettingHistory(
                session_id=session_id,
                section="subtitles",
                value_json=stored,
                revision=record.revision,
            )
            if session_id is not None
            else WorkspaceSettingHistory(
                workspace_id=actual_workspace_id,
                key="defaults.subtitles",
                value_json=stored,
                revision=record.revision,
            )
        )
        session.add(history)
        record.value_json = migrated
        record.revision += 1
        record.updated_at = utcnow()
    session.flush()


def subtitle_settings_provenance(
    snapshot: dict[str, Any],
    *,
    structured: dict[str, Any] | None = None,
    flat: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Trace only finalizer settings through the actual resolution layers."""
    aliases = RUNTIME_SETTING_ALIASES["subtitles"]
    allowed = set(aliases)
    fields: dict[str, dict[str, Any]] = {}
    for origin, values in (
        ("builtin", snapshot.get("builtin")),
        ("global", snapshot.get("global")),
        ("session_context", snapshot.get("session_context")),
        ("session_override", snapshot.get("override")),
    ):
        for key, value in (values or {}).items():
            if key in allowed:
                fields[key] = {"origin": origin, "supplied": value}
    explicit = {**(snapshot.get("global") or {}), **(snapshot.get("override") or {})}
    if "language_defaults" not in explicit:
        causes = [
            {"field": key, "origin": fields[key]["origin"]}
            for key in ("max_chars_per_line", "max_cps")
            if key in explicit
            and explicit[key] is not None
            and explicit[key] != BUILTIN_DEFAULTS["subtitles"][key]
        ]
        if causes:
            fields["language_defaults"] = {
                "origin": "derived_from_custom_limits",
                "supplied": False,
                "causes": causes,
            }
    for origin, values, runtime in (
        ("structured_run_override", structured or {}, False),
        ("flat_run_override", flat or {}, True),
    ):
        mapped = {key: aliases[key] if runtime else key for key in allowed}
        for key, alias in mapped.items():
            if alias in values:
                fields[key] = {"origin": origin, "supplied": values[alias]}
        flag = "subtitle_language_defaults" if runtime else "language_defaults"
        causes = [
            {"field": key, "origin": origin}
            for key in ("max_chars_per_line", "max_cps")
            if values.get((aliases[key] if runtime else key)) not in (None, "")
        ]
        if flag not in values and causes:
            fields["language_defaults"] = {
                "origin": "derived_from_custom_limits",
                "supplied": False,
                "causes": causes,
            }
    return {"fields": fields}


def settings_provenance(
    snapshot: dict[str, Any],
    keys: Iterable[str],
    run_override: dict[str, Any] | None = None,
    effective: dict[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    """Report each key's effective value and the highest layer that supplied it.

    ``snapshot`` is a layered section snapshot as returned by ``get_in_session``.
    The origin is the last layer that supplies the key, from the built-in
    defaults up to the run override: ``builtin``, ``global``, ``service``,
    ``provider``, ``session_context``, ``session_override``, ``run_override``.
    Only ``tts`` and ``stt`` have the service-connection and provider-default
    layers; every other section reports them as empty dicts. A value the
    resolver changed afterwards, such as the voiceover clamps, reports
    ``clamped`` so a caller never mistakes a rewritten value for the one
    somebody chose. A key no layer supplies but the effective section carries,
    such as the automatic subtitle profile, reports ``derived``.

    Pass ``effective`` when the caller already holds the resolved section, so the
    reported value is the one the run really uses. Without it the helper merges
    the run override over the snapshot itself, which is only right when the
    resolver had nothing further to say about the value.
    """

    layers = (
        ("builtin", snapshot.get("builtin")),
        ("global", snapshot.get("global")),
        ("service", snapshot.get("service")),
        ("provider", snapshot.get("provider")),
        ("session_context", snapshot.get("session_context")),
        ("session_override", snapshot.get("override")),
        ("run_override", run_override),
    )
    resolved_effective: dict[str, Any]
    if effective is None:
        # resolve_in_session merges the run override over the resolved section,
        # so the effective value here must include it to describe the planned run.
        resolved_effective = deepcopy(snapshot.get("effective") or {})
        for key, value in (run_override or {}).items():
            resolved_effective[key] = deepcopy(value)
    else:
        resolved_effective = dict(effective)
    fields: dict[str, dict[str, Any]] = {}
    for key in keys:
        origin: str | None = None
        supplied: Any = None
        for name, values in layers:
            if isinstance(values, dict) and key in values:
                origin, supplied = name, values[key]
        value = resolved_effective.get(key)
        if origin is None:
            # A layer-less key can only come from the resolver itself, which
            # adds it to the effective section after the layers are merged.
            normalized = "derived" if key in resolved_effective else "builtin"
        else:
            normalized = "clamped" if value != supplied else origin
        fields[key] = {
            "effective": value,
            "origin": normalized,
        }
    return fields


# The service connection and the provider defaults are the two layers the run
# resolver merges between ``global`` and ``session_context``, for ``tts`` and
# ``stt`` only. ``provider_configs`` is the connection catalogue rather than a
# setting, so the exposed layer leaves it out and the read stays small.
_HIDDEN_LAYER_CATALOGUE_KEYS = frozenset({"provider_configs"})

# The keys that decide which voice route a run takes, reported with their origin
# by the tts settings read, branch readiness and plans.
TTS_ROUTE_KEYS = ("service", "model", "voice", "language")
# Origins that mean "nobody chose this for the session".
INHERITED_SETTING_ORIGINS = frozenset({"builtin", "global", "service", "provider"})


def inherited_tts_route_warning(
    route: Mapping[str, Any],
    origins: Mapping[str, str],
    *,
    language_support: str | None,
    language: str = "",
) -> str | None:
    """Name an inherited voice route that is not verified for its language.

    Warnings never block; an ``unsupported`` decision still stops generation.
    """
    if language_support != "unverified":
        return None
    origin = next(
        (
            str(origins.get(key) or "")
            for key in ("service", "voice")
            if origins.get(key) in INHERITED_SETTING_ORIGINS
        ),
        "",
    )
    if not origin:
        return None
    names = "/".join(str(route.get(key) or "") for key in ("service", "model", "voice"))
    source = "built-in defaults" if origin == "builtin" else f"{origin} settings"
    return (
        f"The speech route {names} was inherited from the {source} and is "
        f"not verified for {language or 'this language'}. Choose a voice for this "
        "language, or confirm this one."
    )


def _setting_layer(value: Mapping[str, Any] | None) -> dict[str, Any]:
    """Copy one hidden layer without its provider catalogue."""
    return {
        key: deepcopy(item)
        for key, item in (value or {}).items()
        if str(key) not in _HIDDEN_LAYER_CATALOGUE_KEYS
    }


_VIDEO_FILE_OUTPUT_KEYS = frozenset(
    {
        "subtitle_mode",
        "video_transcode",
        "video_tail_extension_policy",
        "burn_video_encoder",
        "burn_video_resolution",
        "burn_video_quality",
        "burn_video_speed",
        "burn_audio_codec",
        "burn_audio_bitrate",
    }
)
_SOURCE_AUDIO_OUTPUT_KEYS = frozenset(
    {
        "audio_mode",
        "mix_source_gain_db",
        "mix_voice_gain_db",
        "mix_voice_lufs",
        "mix_ducking",
        "mix_attack_ms",
        "mix_release_ms",
    }
)


def _output_keys_without_use(context: Mapping[str, Any], export_mode: object) -> frozenset[str]:
    """The project's own output choices that its recording and target leave unused."""

    renders_video = (
        bool(context["has_source_video"]) and str(export_mode or "media").lower() == "media"
    )
    unused = frozenset({"format", "bitrate"}) if renders_video else _VIDEO_FILE_OUTPUT_KEYS
    if not context["has_source_audio"]:
        unused |= _SOURCE_AUDIO_OUTPUT_KEYS
    return unused


def _stt_provider_record(connection_value: Mapping[str, Any], engine: str) -> dict[str, Any] | None:
    selected = next(
        (
            item
            for item in connection_value.get("provider_configs") or []
            if isinstance(item, Mapping)
            and str(item.get("id") or "").strip().lower().replace("-", "_") == engine
        ),
        None,
    )
    return dict(selected) if isinstance(selected, Mapping) else None


def stt_provider_defaults(
    connection_value: Mapping[str, Any], seed: Mapping[str, Any]
) -> dict[str, Any]:
    """The defaults of the speech connection ``seed`` selects, as a session merges them."""

    return _selected_service("stt", seed, connection_value)[1]


def _selected_service(
    section: str,
    seed: Mapping[str, Any],
    connection_value: Mapping[str, Any],
    *,
    cache: dict | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Return the route's service record and the defaults that record supplies.

    This is the one place that reads the service connection layers for ``tts``
    and ``stt``. ``resolve_in_session`` merges the returned defaults as the
    ``provider`` layer and the read exposes the ``service`` layer beside it, so
    the two can never choose different providers. Pass the caller's
    request-local ``cache`` so one request builds the provider catalogue once.
    """
    selected: dict[str, Any] | None
    if section == "tts":
        from pandrator.logic import tts_handler

        selected = tts_handler.get_service_config(
            dict(seed), str(seed.get("service") or "XTTS"), _cache=cache
        )
    elif section == "stt":
        engine = (
            str(seed.get("stt_engine") or seed.get("stt_backend") or "whisper")
            .strip()
            .lower()
            .replace("-", "_")
        )
        selected = _stt_provider_record(connection_value, engine)
    else:
        return None, {}
    defaults = selected.get("settings") if isinstance(selected, Mapping) else None
    return (
        dict(selected) if isinstance(selected, Mapping) else None,
        dict(defaults) if isinstance(defaults, Mapping) else {},
    )


def _speech_layers(
    section: str,
    *,
    builtin: Mapping[str, Any],
    global_value: Mapping[str, Any],
    connection_value: Mapping[str, Any],
    session_context: Mapping[str, Any],
    override_value: Mapping[str, Any],
    run_override: Mapping[str, Any] | None = None,
    cache: dict | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """The layers of ``tts`` or ``stt`` settings, and the service they select.

    Lowest first: built in, workspace, service connection, provider defaults,
    workflow, project, run. The settings a page reads and the ones a run
    resolves are both built here.
    """
    layers: list[dict[str, Any]] = [
        dict(layer or {})
        for layer in (
            builtin,
            global_value,
            connection_value,
            {},
            session_context,
            override_value,
            run_override,
        )
    ]
    if section == "tts":
        # The model has two names, kept in step per layer. The voice's two are
        # left as stored: synthesis settles them after the merge.
        layers = [layers[0], *(normalize_tts_model_aliases(layer) for layer in layers[1:])]
    selected, provider_defaults = _selected_service(
        section, _merge(*layers), connection_value, cache=cache
    )
    layers[3] = (
        normalize_tts_model_aliases(provider_defaults) if section == "tts" else provider_defaults
    )
    if section == "tts":
        for above in range(1, len(layers)):
            layers[:above] = [
                without_cleared_switches(below, layers[above]) for below in layers[:above]
            ]
    return layers, selected


def _connection_value(session: Session, workspace_id: str, section: str) -> dict[str, Any]:
    row = workspace_setting_in_workspace(session, workspace_id, f"services.{section}")
    return dict(row.value_json) if row is not None and isinstance(row.value_json, dict) else {}


def branch_settings_hash(snapshot: Mapping[str, Any]) -> str:
    """The hash of a section as translation branches record it.

    For speech it still covers what it did up to 0.22.2, so that no branch
    looks changed after an update: no saved defaults of the speech service,
    and the XTTS values as settings held them then.
    """
    if snapshot["section"] != "tts":
        return stable_hash(snapshot["effective"])
    layers = [
        dict(snapshot.get(name) or {})
        for name in ("builtin", "global", "session_context", "override")
    ]
    # Only the built-in values were written differently then; a stored empty
    # value was hashed as it is.
    layers[0] = legacy_xtts_vocabulary(layers[0])
    for layer in (layers[1], layers[3]):
        if "voice" in layer:
            layer["speaker"] = layer["voice"]
        elif "speaker" in layer:
            layer["voice"] = layer["speaker"]
    return stable_hash(_merge(*layers))


def _tts_service_defaults(
    effective: Mapping[str, Any], selected: Mapping[str, Any] | None
) -> dict[str, str]:
    """Return the model and voice a selected TTS service supplies by default.

    ``resolve_in_session`` fills these after the layers are merged, so a caller
    that only merges the layers reports no model or voice at all. The resolver
    logic lives here so the resolved section and the reported route cannot
    drift apart. A value the layers already supply is returned unchanged; the
    default only answers a key nobody set.
    """
    if not isinstance(selected, Mapping):
        return {}
    from pandrator.logic import tts_handler

    selected_id = str(selected.get("id") or "").lower()
    if selected_id == "kobold_qwen":
        model = tts_handler.resolve_kobold_qwen_model(
            dict(effective), fallback=str(selected.get("default_model") or "")
        )
    else:
        model = str(effective.get("model") or selected.get("default_model") or "")
    default_voices = selected.get("default_voices")
    if not isinstance(default_voices, dict):
        default_voices = {}
    language_defaults = selected.get("default_voices_by_language")
    if not isinstance(language_defaults, dict):
        language_defaults = {}
    model_language_defaults = language_defaults.get(model)
    if not isinstance(model_language_defaults, dict):
        model_language_defaults = {}
    language = (
        str(effective.get("language") or effective.get("target_language") or "").strip().lower()
    )
    if selected_id == "kokoro":
        language = tts_handler.normalize_kokoro_language_code(language)
    voice = str(
        effective.get("voice")
        or language_default_voice(model_language_defaults, language)
        or default_voices.get(model)
        or selected.get("default_voice")
        or ""
    )
    return {"model": model, "voice": voice}


@dataclass(slots=True)
class _SettingsReadContext:
    session_id: str
    workspace_id: str
    session_record: SessionRecord
    workspace_defaults: dict[str, WorkspaceSetting]
    session_overrides: dict[str, SessionSetting]
    outcome_value: dict[str, Any]
    generation_input: str | None = None


def _has_current_translation(session: Session, session_id: str) -> bool:
    return (
        session.scalar(
            select(Artifact.id)
            .where(
                Artifact.session_id == session_id,
                Artifact.role == "translation",
                Artifact.state == "current",
            )
            .limit(1)
        )
        is not None
    )


class WorkspaceSettingsService:
    def __init__(self, database: Database):
        self.database = database

    def _require_section_reach(
        self, session: Session, session_id: str, section: str, value: Any
    ) -> dict[str, Any]:
        """Refuse new connection and host fields the actor may not store.

        A submitted field counts only when it differs, types included, both
        from what this session resolves for it and from what its override
        already stores, so a value an authorised actor stored may be
        resubmitted unchanged, as a patch of other fields does. A connection
        field that only repeats the resolved value and is not already in the
        stored override is not persisted for an actor who may not set
        connection fields; it is stripped from ``value`` silently, in place
        (inside a list, with its whole list when that repeats the resolved one).
        Returns the stored override.
        """
        record = session.get(SessionSetting, (session_id, section))
        stored = record.value_json if record is not None else None
        stored = dict(stored) if isinstance(stored, dict) else {}
        if reach_fields(value) and not actor_is_trusted():
            resolved, _digest = self.resolve_in_session(
                session, session_id, [section], _check_host_fields=False
            )
            against_resolved = reach_fields(value, resolved.get(section, {}))
            against_stored = reach_fields(value, stored)
            require_stored_reach(
                ReachFields(
                    connection=tuple(
                        path
                        for path in against_resolved.connection
                        if path in against_stored.connection
                    ),
                    host=tuple(
                        path for path in against_resolved.host if path in against_stored.host
                    ),
                ),
                host_workspace_trusted=lambda: host_workspace_trusted(
                    session, _session_workspace_id(session, session_id)
                ),
                manages_workspace=lambda: actor_manages_workspace(
                    session,
                    current_execution_actor.get(),
                    _session_workspace_id(session, session_id),
                ),
                where=f"session_settings.{section}",
            )
            inherited = inherited_connection_paths(value, resolved.get(section, {}), stored)
            if (
                inherited
                and isinstance(value, dict)
                and not (
                    actor_may_configure_connections()
                    and actor_manages_workspace(
                        session,
                        current_execution_actor.get(),
                        _session_workspace_id(session, session_id),
                    )
                )
            ):
                stripped = _without(
                    value, _inherited_fields(value, resolved.get(section, {}), inherited)
                )
                value.clear()
                value.update(stripped)
        return stored

    @staticmethod
    def _validate_section(section: str) -> str:
        normalized = str(section or "").strip().lower()
        if normalized not in SETTING_SECTIONS:
            raise ValueError(f"Unknown settings section: {section}")
        return normalized

    @staticmethod
    def _output_context(session, session_record: SessionRecord) -> dict[str, Any]:
        source = resolve_media_source(session, session_record.id)
        workflow_kind = session_record.workflow_kind
        source_artifact = source.artifact
        source_name = source.name
        source_kind = source.kind
        source_mime_type = source.mime_type
        source_resolution = source.resolution
        if workflow_kind == "media_edit":
            edited_media = session.scalar(
                select(Artifact)
                .where(
                    Artifact.session_id == session_record.id,
                    Artifact.role == "media_edit_media",
                    Artifact.state == "current",
                )
                .order_by(Artifact.created_at.desc(), Artifact.id.desc())
            )
            if edited_media is not None:
                source_artifact = edited_media
                source_name = str(
                    (edited_media.metadata_json or {}).get("original_filename")
                    or Path(edited_media.relative_path).name
                )
                source_kind = str(edited_media.kind or "video")
                source_mime_type = str(edited_media.mime_type or "")
                source_resolution = "derived_media_edit"
        source_profile = classify_source(
            name=source_name,
            kind=source_kind,
            mime_type=source_mime_type,
        )
        has_source_video = source_profile == "video"
        has_source_audio = source_profile in {"video", "audio"}
        available_subtitle_roles = set(
            session.scalars(
                select(Artifact.role).where(
                    Artifact.session_id == session_record.id,
                    Artifact.state == "current",
                    Artifact.role.in_(
                        (
                            "media_edit_subtitles",
                            "transcription",
                            "correction",
                            "translation",
                        )
                    ),
                )
            ).all()
        )
        subtitle_selection = next(
            (
                selection
                for role, selection in (
                    ("translation", "translation"),
                    # The corrected subtitle is the source track, not a
                    # selection of its own.
                    ("correction", "source"),
                    ("media_edit_subtitles", "source"),
                    ("transcription", "source"),
                )
                if role in available_subtitle_roles
            ),
            "",
        )
        has_generated_voiceover = (
            session.scalar(
                select(GenerationRun.id)
                .where(
                    GenerationRun.session_id == session_record.id,
                    GenerationRun.status == "completed",
                )
                .limit(1)
            )
            is not None
        )
        if not has_generated_voiceover:
            has_generated_voiceover = (
                session.scalar(
                    select(Artifact.id)
                    .where(
                        Artifact.session_id == session_record.id,
                        Artifact.state == "current",
                        Artifact.role.in_(("assembled_audio", "dubbing_audio")),
                    )
                    .limit(1)
                )
                is not None
            )
        if workflow_kind == "audiobook":
            applicable_groups = ["audiobook_audio", "audiobook_metadata", "cover"]
        elif workflow_kind == "subtitles":
            applicable_groups = ["export_target", "subtitle_document"]
        else:
            applicable_groups = ["export_target", "subtitle_document"]
            if has_source_video:
                applicable_groups.extend(["video_audio", "video_subtitles", "mix"])
            elif has_source_audio:
                applicable_groups.extend(["standalone_audio", "mix"])
            else:
                applicable_groups.append("standalone_audio")
        subtitle_tracks: list[dict[str, Any]] = []
        subtitle_display_revision = None
        if workflow_kind != "audiobook" and (
            available_subtitle_roles or source_profile == "subtitles" or has_generated_voiceover
        ):
            from ..subtitles.export_subtitle_selection import capture_subtitle_track_snapshot

            subtitle_tracks = capture_subtitle_track_snapshot(session, session_record.id)["tracks"]
            if subtitle_tracks:
                display_revision = session.scalar(
                    select(GenerationPlanRevision)
                    .join(
                        GenerationPlan,
                        GenerationPlan.active_revision_id == GenerationPlanRevision.id,
                    )
                    .where(GenerationPlan.session_id == session_record.id)
                )
                if display_revision is not None:
                    display_id = str(
                        (display_revision.settings_json or {}).get("_source_artifact_id") or ""
                    )
                    pinned_ids = {item["artifact_id"] for item in subtitle_tracks}
                    if display_id not in pinned_ids and display_id:
                        speech_source = session.get(Artifact, display_id)
                        if speech_source is not None and speech_source.role == "tts_optimized":
                            display_id = str(
                                (speech_source.metadata_json or {}).get("source_artifact_id") or ""
                            )
                    if display_id in pinned_ids:
                        subtitle_display_revision = {
                            "revision_id": display_revision.id,
                            "artifact_id": display_id,
                        }
        return {
            "workflow_kind": workflow_kind,
            "source_profile": source_profile,
            "source_name": source_name,
            "source_kind": source_kind,
            "source_mime_type": source_mime_type,
            "source_artifact_id": source_artifact.id if source_artifact else None,
            "source_content_hash": source_artifact.content_hash if source_artifact else None,
            "source_revision_id": (source_artifact.metadata_json or {}).get("revision_id")
            if source_artifact
            else None,
            "source_resolution": source_resolution,
            "has_source_video": has_source_video,
            "has_source_audio": has_source_audio,
            "has_generated_voiceover": has_generated_voiceover,
            "subtitle_tracks": subtitle_tracks,
            "subtitle_display_revision": subtitle_display_revision,
            "subtitle_selection": subtitle_selection or None,
            "applicable_groups": applicable_groups,
        }

    @staticmethod
    def _tts_route(
        *,
        effective: Mapping[str, Any],
        global_value: dict[str, Any],
        service_layer: dict[str, Any],
        provider_layer: dict[str, Any],
        session_context: dict[str, Any],
        override_value: dict[str, Any],
        selected: Mapping[str, Any] | None,
        kept_model: Callable[[dict[str, Any]], dict[str, str]],
        service_config_cache: dict | None = None,
    ) -> dict[str, Any]:
        """Report the voice route this session resolves, with each origin.

        This is the session's route: a run override can still change it, and the
        plan and receipt routes are read from the resolved section, which does
        include one.
        """
        from pandrator.logic.tts_language_preflight import (
            tts_language_support_decision,
        )

        route_effective = deepcopy(dict(effective))
        # The resolver fills a model and voice the selected service supplies by
        # default after its layers are merged. Report those same defaults here,
        # so the route a caller reads is the route a run would use. Only a key
        # no layer supplies is filled, and it is reported as provider-supplied.
        service_defaults = {
            key: value
            for key, value in _tts_service_defaults(
                {**route_effective, **kept_model(route_effective)}, selected
            ).items()
            if value and not route_effective.get(key)
        }
        route_effective.update(service_defaults)
        origins = settings_provenance(
            {
                "builtin": BUILTIN_DEFAULTS["tts"],
                "global": normalize_tts_voice_aliases(global_value),
                "service": service_layer,
                "provider": _merge(provider_layer, service_defaults),
                "session_context": session_context,
                "override": normalize_tts_voice_aliases(override_value),
                "effective": route_effective,
            },
            TTS_ROUTE_KEYS,
        )
        support = tts_language_support_decision(
            route_effective,
            endpoint=dict(selected) if selected is not None else None,
            _service_config_cache=service_config_cache,
        )
        return {
            **{key: route_effective.get(key) for key in TTS_ROUTE_KEYS},
            "origin": {key: field["origin"] for key, field in origins.items()},
            "language_support": support["decision"],
            "language_support_language": support["language"],
        }

    def get(self, session_id: str, section: str) -> dict[str, Any]:
        section = self._validate_section(section)
        with self.database.snapshot_session() as session:
            return self.get_in_session(session, session_id, section)

    @classmethod
    def get_in_session(
        cls,
        session: Session,
        session_id: str,
        section: str,
    ) -> dict[str, Any]:
        """Return the complete settings representation from one transaction."""

        section = cls._validate_section(section)
        require_current_session_access(session, session_id)
        actual_workspace_id = _session_workspace_id(session, session_id)
        return cls._get_in_workspace(
            session,
            session_id,
            section,
            actual_workspace_id,
            _service_config_cache={},
        )

    @classmethod
    def _prepare_read_context(
        cls,
        session: Session,
        session_id: str,
        workspace_id: str,
        sections: list[str],
    ) -> _SettingsReadContext:
        """Read session-wide rows once for a multi-section resolution."""
        # The public resolve API accepts case/whitespace variants, while the
        # stored keys always use canonical section names. Normalize only the
        # bulk-read keys; preserve caller-facing response keys in resolve().
        canonical_sections = [cls._validate_section(section) for section in sections]
        keys = {f"defaults.{section}" for section in canonical_sections}
        override_sections = set(canonical_sections)
        if "subtitles" in override_sections:
            keys.update({"defaults.stt", "defaults.translation"})
            override_sections.update({"stt", "translation"})
        with session.no_autoflush:
            default_records = session.scalars(
                select(WorkspaceSetting)
                .where(
                    WorkspaceSetting.workspace_id == workspace_id,
                    WorkspaceSetting.key.in_(keys),
                )
                .execution_options(populate_existing=True)
            ).all()
        override_records = session.scalars(
            select(SessionSetting).where(
                SessionSetting.session_id == session_id,
                SessionSetting.section.in_(override_sections),
            )
        ).all()
        session_record = session.get(SessionRecord, session_id)
        if session_record is None:
            raise KeyError(session_id)
        outcome = session.get(OutcomePlan, session_id)
        outcome_value = (
            outcome.value_json if outcome and isinstance(outcome.value_json, dict) else {}
        )
        return _SettingsReadContext(
            session_id=session_id,
            workspace_id=workspace_id,
            session_record=session_record,
            workspace_defaults={
                record.key.removeprefix("defaults."): record for record in default_records
            },
            session_overrides={record.section: record for record in override_records},
            outcome_value=outcome_value,
        )

    @classmethod
    def _get_in_workspace(
        cls,
        session: Session,
        session_id: str,
        section: str,
        workspace_id: str,
        *,
        _read_context: _SettingsReadContext | None = None,
        _service_config_cache: dict | None = None,
    ) -> dict[str, Any]:
        """Resolve one section inside an already validated workspace."""
        section = cls._validate_section(section)
        if _read_context is not None and (
            _read_context.session_id != session_id or _read_context.workspace_id != workspace_id
        ):
            raise ValueError(
                "Settings read context does not match the requested session and workspace."
            )
        session_record = (
            _read_context.session_record
            if _read_context is not None
            else session.get(SessionRecord, session_id)
        )
        if session_record is None:
            raise KeyError(session_id)
        read_context = _read_context
        if section == "subtitles" and read_context is None:
            read_context = cls._prepare_read_context(
                session, session_id, workspace_id, ["subtitles"]
            )
        if read_context is None:
            global_record = workspace_setting_in_workspace(
                session, workspace_id, f"defaults.{section}"
            )
            override = session.get(SessionSetting, (session_id, section))
        else:
            global_record = read_context.workspace_defaults.get(section)
            override = read_context.session_overrides.get(section)
        global_value = (
            global_record.value_json
            if global_record and isinstance(global_record.value_json, dict)
            else {}
        )
        override_value = override.value_json if override else {}
        builtin = BUILTIN_DEFAULTS[section]
        if section == "stt":
            global_value, _ = split_legacy_stt_settings(global_value, reject_conflicts=False)
            override_value, _ = split_legacy_stt_settings(override_value, reject_conflicts=False)
        elif section == "audio":
            builtin = audio_builtin_defaults(override_value)
            global_value = without_chapter_pause_marker(global_value)
            override_value = without_chapter_pause_marker(override_value)
        elif section == "output":
            builtin = output_builtin_defaults(session_record.workflow_kind)
            global_value = without_empty_format(
                without_single_work_details(clamp_mix_levels(global_value))
            )
            override_value = without_empty_format(clamp_mix_levels(override_value or {}))
        elif section == "subtitles":
            if read_context is None:
                raise AssertionError("Subtitle read context was not prepared.")
            legacy_global = read_context.workspace_defaults.get("stt")
            legacy_override = read_context.session_overrides.get("stt")
            _, global_subtitles = split_legacy_stt_settings(
                dict(legacy_global.value_json or {}) if legacy_global else {},
                reject_conflicts=False,
            )
            _, override_subtitles = split_legacy_stt_settings(
                dict(legacy_override.value_json or {}) if legacy_override else {},
                reject_conflicts=False,
            )
            global_value = {**global_subtitles, **global_value}
            override_value = {**override_subtitles, **override_value}
        source_language = str(session_record.source_language or "auto")
        target_language = str(session_record.target_language or "")
        if read_context is None:
            outcome = session.get(OutcomePlan, session_id)
            outcome_value = (
                outcome.value_json if outcome and isinstance(outcome.value_json, dict) else {}
            )
        else:
            outcome_value = read_context.outcome_value
        inputs = outcome_value.get("inputs")
        if not isinstance(inputs, dict):
            inputs = {}
        generation_input = str(inputs.get("generation") or "").strip().lower()
        if not generation_input:
            if read_context is not None:
                if read_context.generation_input is None:
                    read_context.generation_input = (
                        "translation" if _has_current_translation(session, session_id) else "source"
                    )
                generation_input = read_context.generation_input
            else:
                generation_input = (
                    "translation" if _has_current_translation(session, session_id) else "source"
                )
        speech_language = (
            target_language
            if generation_input == "translation" and target_language
            else source_language
            if source_language != "auto"
            else ""
        )
        session_context: dict[str, Any] = {}
        output_context: dict[str, Any] = {}
        book_fields: dict[str, Any] = {}
        if section == "text":
            # Before provider-aware budgets existed, an explicitly stored
            # max_sentence_length was the user's manual policy.  Infer that
            # mode only from persisted global/session values; never copy an
            # inherited default into the session context.  An explicit mode
            # always wins, including a value stored in either layer.
            explicit_text = {**global_value, **override_value}
            if (
                "audiobook_chunking" not in explicit_text
                and "max_sentence_length" in explicit_text
                and explicit_text.get("max_sentence_length") is not None
            ):
                from pandrator.logic.audiobook_chunking import _manual_length

                _manual_length(explicit_text["max_sentence_length"])
                session_context = {"audiobook_chunking": "manual"}
        elif section == "stt":
            session_context = {"stt_language": source_language}
        elif section == "translation":
            session_context = {
                "source_language": source_language,
                **({"target_language": target_language} if target_language else {}),
            }
        elif section == "tts" and speech_language:
            session_context = {"language": speech_language}
        elif section == "output":
            output_context = cls._output_context(session, session_record)
            from ..artifacts.epub_source_metadata import (
                book_metadata_for_session,
                session_has_language,
            )

            if session_record.workflow_kind == "audiobook":
                book = book_metadata_for_session(session, session_id)
                explicit = {**global_value, **override_value}
                for output_key, book_key in (
                    ("title", "title"),
                    ("artist", "author"),
                    ("cover_artifact_id", "cover_artifact_id"),
                    ("language", "language"),
                ):
                    if output_key == "language" and session_has_language(session, session_id):
                        continue
                    # A person's empty field stays empty.
                    if output_key in explicit:
                        continue
                    if book.get(book_key):
                        book_fields[output_key] = book[book_key]
                session_context.update(book_fields)
            # A subtitle workspace should produce a portable subtitle file
            # without requiring users to opt out of application-wide media
            # defaults. Session overrides still win when deliberately set.
            if session_record.workflow_kind == "subtitles":
                session_context = {
                    "export_mode": "subtitles",
                    "audio_mode": "preserve",
                    "subtitle_mode": "none",
                    "subtitle_selection": "source",
                }
            elif session_record.workflow_kind == "media_edit":
                session_context = {
                    "export_mode": "media",
                    "audio_mode": "preserve",
                    "subtitle_selection": "source",
                    "subtitle_mode": ("soft" if output_context["has_source_video"] else "none"),
                }
            elif session_record.workflow_kind == "voiceover":
                subtitle_first = bool(
                    output_context["has_source_audio"]
                    and output_context["subtitle_selection"]
                    and not output_context["has_generated_voiceover"]
                )
                session_context = {
                    "export_mode": "media",
                    "audio_mode": (
                        "preserve"
                        if subtitle_first
                        else "mixed"
                        if output_context["has_source_audio"]
                        else "dubbing_only"
                    ),
                    "format": "wav",
                }
                if subtitle_first:
                    session_context.update(
                        {
                            "subtitle_selection": output_context["subtitle_selection"],
                            "subtitle_mode": (
                                "soft" if output_context["has_source_video"] else "none"
                            ),
                        }
                    )
            if speech_language:
                session_context["language"] = speech_language
            # A captured named selector is binding even when it came from
            # workspace defaults. Synthesize a workflow choice only when
            # neither persisted layer supplies one.
            if "subtitle_selection" in global_value or "subtitle_selection" in override_value:
                session_context.pop("subtitle_selection", None)
        applied_override = (
            normalize_tts_voice_aliases(override_value) if section == "tts" else override_value
        )
        if section == "output" and session_record.workflow_kind not in {"audiobook", "subtitles"}:
            unused = _output_keys_without_use(
                output_context,
                {**builtin, **global_value, **session_context, **override_value}.get("export_mode"),
            )
            applied_override = {
                key: item for key, item in override_value.items() if key not in unused
            }
        effective = _merge(
            builtin,
            normalize_tts_voice_aliases(global_value) if section == "tts" else global_value,
            session_context,
            applied_override,
        )
        if section == "subtitles":
            # Old saved custom limits are deliberate; default-valued legacy
            # snapshots may adopt automatic language profiles without a DB rewrite.
            explicit = {**global_value, **override_value}
            if "language_defaults" not in explicit and any(
                key in explicit
                and explicit[key] is not None
                and explicit[key] != BUILTIN_DEFAULTS["subtitles"][key]
                for key in ("max_chars_per_line", "max_cps")
            ):
                effective["language_defaults"] = False
        if section == "audio" and session_record.workflow_kind != "audiobook":
            effective.pop("trailing_breath_removal_enabled", None)
        if section == "output" and session_record.workflow_kind == "subtitles":
            if str(effective.get("export_mode") or "").lower() not in {
                "subtitles",
                "text",
            }:
                effective["export_mode"] = "subtitles"
            effective["audio_mode"] = "preserve"
            effective["subtitle_mode"] = "none"
        elif section == "output" and session_record.workflow_kind == "voiceover":
            if str(effective.get("export_mode") or "").lower() not in {
                "media",
                "audio",
                "subtitles",
                "text",
            }:
                effective["export_mode"] = "media"
            if not output_context["has_source_audio"]:
                effective["audio_mode"] = "dubbing_only"
            elif str(effective.get("audio_mode") or "").lower() not in {
                "preserve",
                "mixed",
                "dubbing_only",
            }:
                effective["audio_mode"] = "mixed"
            if output_context["has_source_video"] and effective["export_mode"] == "media":
                # Video uses a lossless assembly intermediate; the final MP4
                # path encodes new audio as AAC when replacement/mixing occurs.
                effective["format"] = "wav"
            elif str(effective.get("format") or "").lower() not in {
                "wav",
                "mp3",
                "opus",
                "flac",
            }:
                effective["format"] = "wav"
        result = {
            "section": section,
            "workspace_id": workspace_id,
            "builtin": deepcopy(builtin),
            "global": deepcopy(global_value),
            "override": deepcopy(override_value),
            "session_context": session_context,
            "effective": effective,
            "context": output_context,
            "revision": override.revision if override else 0,
            "global_revision": global_record.revision if global_record else 0,
        }
        service_layer: dict[str, Any] = {}
        provider_layer: dict[str, Any] = {}
        selected_service: dict[str, Any] | None = None
        if section in {"tts", "stt"}:
            # The service connection and the provider's saved defaults count
            # here as they do in a run.
            connection_value = _connection_value(session, workspace_id, section)
            layers, selected_service = _speech_layers(
                section,
                builtin=result["builtin"],
                global_value=global_value,
                connection_value=connection_value,
                session_context=session_context,
                override_value=override_value,
                cache=_service_config_cache,
            )
            effective = _merge(*layers)
            if not any("provider_configs" in layer for layer in (global_value, override_value)):
                # The catalogue of connections is not a setting of the project.
                effective.pop("provider_configs", None)
            if section == "tts":
                # The page shows a lone legacy speaker as the voice of its layer.
                paired = _merge(
                    layers[0], *(normalize_tts_voice_aliases(layer) for layer in layers[1:])
                )
                for name in ("voice", "speaker"):
                    if name in paired:
                        effective[name] = paired[name]
            effective = _secret_free(effective)
            result["effective"] = effective
            service_layer = _setting_layer(connection_value)
            provider_layer = _setting_layer(layers[3])
        result["service"] = service_layer
        result["provider"] = provider_layer
        # Origins name the highest layer that supplies each key of the effective
        # section this read returns, including the service and provider layers
        # for tts and stt. Where the session layers resolve a different value
        # than the layer supplies, the helper reports ``clamped``; the resolved
        # route with its exact origins is reported separately as ``tts_route``.
        result["origins"] = {
            key: field["origin"]
            for key, field in settings_provenance(result, list(effective)).items()
        }
        if section == "output" and book_fields:
            for key in book_fields:
                result["origins"][key] = "from the EPUB"
        if section == "tts":
            result["tts_route"] = cls._tts_route(
                effective=effective,
                global_value=global_value,
                service_layer=service_layer,
                provider_layer=provider_layer,
                session_context=session_context,
                override_value=override_value,
                selected=selected_service,
                kept_model=lambda tts: kept_speech_model(
                    session, session_id, tts, selected_service or {}
                ),
                service_config_cache=_service_config_cache,
            )
        if section == "subtitles":
            from ..subtitles.export_subtitles import subtitle_profile
            from .settings_policy import adapt_runtime_settings

            # Translation settings may change the requested language without
            # renaming the session or its project branch. Preview the language
            # the translation workflow will actually use.
            translation = cls._get_in_workspace(
                session,
                session_id,
                "translation",
                workspace_id,
                _read_context=read_context,
            )
            if target_language or any(
                translation[layer].get("target_language") for layer in ("global", "override")
            ):
                target_language = str(translation["effective"].get("target_language") or "")
            target_language_origin = "effective_translation_settings"
            provenance = subtitle_settings_provenance(result)
            runtime = adapt_runtime_settings("subtitles", effective)
            result["subtitle_settings_provenance"] = provenance
            result["subtitle_profiles"] = {
                "source": subtitle_profile(
                    runtime,
                    provenance,
                    language=source_language,
                    language_origin="session_source_language",
                ),
                "target": subtitle_profile(
                    runtime,
                    provenance,
                    language=target_language,
                    language_origin=target_language_origin,
                )
                if target_language
                else None,
            }
            result["subtitle_profile_scope"] = "source_target_alternatives"
            # Resolve previews using the same finalizer as export, even while
            # the settings editor is switching an existing custom session to auto.
            automatic_runtime = {**runtime, "subtitle_language_defaults": True}
            result["subtitle_automatic_profiles"] = {
                "source": subtitle_profile(
                    automatic_runtime,
                    provenance,
                    language=source_language,
                    language_origin="session_source_language",
                ),
                "target": subtitle_profile(
                    automatic_runtime,
                    provenance,
                    language=target_language,
                    language_origin=target_language_origin,
                )
                if target_language
                else None,
            }
        return result

    def update(
        self,
        session_id: str,
        section: str,
        expected_revision: int,
        value: dict[str, Any],
        *,
        db_session: Session | None = None,
    ) -> dict[str, Any]:
        section = self._validate_section(section)
        with (
            nullcontext(db_session) if db_session else self.database.immediate_session() as session
        ):
            self.update_in_session(session, session_id, section, expected_revision, value)
            return self._saved(session, session_id, section, value)

    def _saved(
        self, session: Session, session_id: str, section: str, value: dict[str, Any]
    ) -> dict[str, Any]:
        saved = self.get_in_session(session, session_id, section)
        if unlisted := unlisted_settings(section, value):
            saved["unlisted"] = unlisted
        return saved

    def tts_update_candidate_in_session(
        self,
        session: Session,
        session_id: str,
        expected_revision: int,
        value: dict[str, Any],
        *,
        patch: bool = False,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Resolve a prospective saved selection without writing or reading files."""
        require_current_session_access(session, session_id, ProjectAction.EDIT)
        stored = self._require_section_reach(session, session_id, "tts", value)
        validate_project_speech_preferences(session, session_id, value, stored=stored)
        current = self.get_in_session(session, session_id, "tts")
        if current["revision"] != expected_revision:
            raise _settings_conflict("tts", current["revision"], expected_revision)
        candidate = dict(value)
        if patch:
            candidate = {
                **dict(current["override"] or {}),
                **normalize_tts_voice_aliases(candidate),
            }
        candidate = self._prepare_tts_value(current["effective"], candidate)
        before = self._guest_section(session, session_id, "tts")
        resolved, _digest = self.resolve_in_session(
            session, session_id, ["tts"], _session_tts_override=candidate
        )
        if before is not None:
            self._require_guest_section(session, session_id, "tts", before, resolved["tts"])
            # A model under its other name is hidden by the project's until that is taken away.
            stored_values = current["override"] or {}
            require_same_choices(
                "tts",
                before,
                {
                    key: item
                    for key, item in value.items()
                    if item and item != stored_values.get(key)
                },
            )
        return candidate, resolved["tts"]

    @staticmethod
    def _require_cover(session: Session, value: dict[str, Any], stored: dict[str, Any]) -> None:
        """Refuse a cover that an export could not use, before it is saved."""
        cover = str(value.get("cover_artifact_id") or "").strip()
        if not cover or cover == str(stored.get("cover_artifact_id") or "").strip():
            return
        try:
            require_assembly_cover(session, cover)
        except AccessDenied:
            raise ValueError(
                "The picture for the cover was not found in this project. Add it again."
            ) from None

    def _guest_section(
        self, session: Session, session_id: str, section: str
    ) -> dict[str, Any] | None:
        """What a section resolves to, where a guest is about to change it."""
        if not guest_is_asking():
            return None
        resolved, _digest = self.resolve_in_session(
            session, session_id, [section], _check_host_fields=False
        )
        return resolved[section]

    @staticmethod
    def _require_guest_section(
        session: Session,
        session_id: str,
        section: str,
        before: dict[str, Any],
        after: dict[str, Any],
    ) -> None:
        """Refuse a guest's section that now reaches another service, model or voice."""
        if voices := require_kept_choices(section, before, after):
            require_project_voices(
                session,
                session_id,
                before,
                voices,
                cast=get_generation_controls(session, session_id)["cast"],
            )

    @staticmethod
    def _prepare_tts_value(previous: dict[str, Any], value: dict[str, Any]) -> dict[str, Any]:
        validate_tts_retry_settings(value)
        validate_voiceover_repair_settings(value)
        value = dict(value)
        if "voice_mode_version" not in value and previous.get("voice_mode_version", 0):
            value["voice_mode_version"] = previous["voice_mode_version"]
        return normalize_tts_voice_aliases(prepare_tts_provider_switch(previous, value))

    def patch(
        self,
        session_id: str,
        section: str,
        expected_revision: int,
        value: dict[str, Any],
        *,
        db_session: Session | None = None,
    ) -> dict[str, Any]:
        """Merge top-level fields into one stored session override."""

        section = self._validate_section(section)
        with (
            nullcontext(db_session) if db_session else self.database.immediate_session() as session
        ):
            self.patch_in_session(session, session_id, section, expected_revision, value)
            return self._saved(session, session_id, section, value)

    def patch_in_session(
        self,
        session: Session,
        session_id: str,
        section: str,
        expected_revision: int,
        value: dict[str, Any],
    ) -> dict[str, Any]:
        """Shallow-merge submitted fields with the existing stored override.

        Inherited defaults are deliberately excluded: only the persisted
        override participates in this merge.  Nested values are replaced as
        whole fields, and ``None`` remains a literal stored value.
        """

        section = self._validate_section(section)
        require_current_session_access(session, session_id, ProjectAction.EDIT)
        stored = self._require_section_reach(session, session_id, section, value)
        if section == "tts":
            validate_project_speech_preferences(session, session_id, value, stored=stored)
        try:
            _workspace_id = _session_workspace_id(session, session_id)
        except Exception:
            session.rollback()
            raise
        session_record = session.get(SessionRecord, session_id)
        if session_record is None:
            raise KeyError(session_id)
        record = session.get(SessionSetting, (session_id, section))
        current_revision = record.revision if record is not None else 0
        if current_revision != expected_revision:
            raise _settings_conflict(section, current_revision, expected_revision)
        existing = record.value_json if record is not None else {}
        if section == "output" and isinstance(existing, dict):
            existing = clamp_mix_levels(existing)
        if section == "tts":
            # Normalize the submitted layer before merging: a speaker-only
            # patch must win over the previously stored voice alias.
            value = normalize_tts_voice_aliases(value)
        elif section == "stt":
            # Canonicalize the submitted alias before merging, so it replaces
            # an older stt_engine value instead of being shadowed by it.
            value, submitted_subtitles = split_legacy_stt_settings(value)
            validate_stt_settings(value)
            # Keep recognized aliases until the write migrates them in the same
            # transaction. Unknown old fields remain in the merged override.
            value.update(
                {
                    RUNTIME_SETTING_ALIASES["subtitles"][key]: item
                    for key, item in submitted_subtitles.items()
                }
            )
            existing = normalize_stt_engine_aliases(
                existing if isinstance(existing, dict) else {},
                reject_conflicts=False,
            )
        merged = {
            **(existing if isinstance(existing, dict) else {}),
            **dict(value),
        }
        return self.update_in_session(
            session,
            session_id,
            section,
            expected_revision,
            merged,
            _stt_fields_validated=section == "stt",
        )

    def update_in_session(
        self,
        session: Session,
        session_id: str,
        section: str,
        expected_revision: int,
        value: dict[str, Any],
        *,
        _stt_fields_validated: bool = False,
    ) -> dict[str, Any]:
        section = self._validate_section(section)
        require_current_session_access(session, session_id, ProjectAction.EDIT)
        stored = self._require_section_reach(session, session_id, section, value)
        if section == "tts":
            value = without_stale_switches(value, stored)
        if section == "output":
            self._require_cover(session, value, stored)
        if section == "tts":
            validate_project_speech_preferences(session, session_id, value, stored=stored)
        try:
            workspace_id = _session_workspace_id(session, session_id)
        except Exception:
            session.rollback()
            raise
        session_record = session.get(SessionRecord, session_id)
        if session_record is None:
            raise KeyError(session_id)
        before = self._guest_section(session, session_id, section)
        value = dict(value)
        if session_record.status == "purging":
            raise RevisionConflict(
                "Session deletion has started; its settings can no longer change."
            )
        if section == "translation":
            value.pop("source_artifact_id", None)
        if section == "audio":
            value = without_chapter_pause_marker(value)
            validate_audio_pause_settings(value)
            if session_record.workflow_kind != "audiobook":
                value.pop("trailing_breath_removal_enabled", None)
        if section == "text":
            validate_dialogue_flow_setting(value)
            from pandrator.logic.audiobook_chunking import (
                validate_audiobook_chunking_settings,
            )

            validate_audiobook_chunking_settings(value)
        if section == "stt":
            value, incoming_subtitles = split_legacy_stt_settings(
                value,
                reject_conflicts=not _stt_fields_validated,
            )
            stored = session.get(SessionSetting, (session_id, section))
            previous_stt, previous_subtitles = split_legacy_stt_settings(
                dict(stored.value_json or {}) if stored else {},
                reject_conflicts=False,
            )
            if not _stt_fields_validated:
                validate_stt_replacement(value, previous_stt)
            migrate_legacy_subtitle_settings(
                session,
                {**previous_subtitles, **incoming_subtitles},
                session_id=session_id,
                workspace_id=workspace_id,
            )
        if section == "tts":
            previous = self._get_in_workspace(
                session,
                session_id,
                section,
                workspace_id,
                _service_config_cache={},
            )["effective"]
            value = self._prepare_tts_value(previous, value)
        if section == "output":
            validate_output_settings(value)
        if section == "source_cleaning":
            validate_source_narration_settings(value)
        if section == "source_passages":
            from pandrator.logic.dubbing.source_passage_settings import (
                SOURCE_PASSAGE_DEFAULTS,
                normalize_source_passage_settings,
            )

            unknown = set(value) - set(SOURCE_PASSAGE_DEFAULTS)
            if unknown:
                raise ValueError(f"Unknown source_passages keys: {sorted(unknown)}")
            # PUT replaces the override, including {} to restore inheritance.
            # Validate the effective candidate without storing inherited values.
            snapshot = self._get_in_workspace(session, session_id, section, workspace_id)
            candidate = {
                **snapshot["builtin"],
                **snapshot["global"],
                **snapshot.get("session_context", {}),
                **value,
            }
            try:
                normalize_source_passage_settings(candidate)
            except TypeError as error:
                raise ValueError(str(error)) from error
        # After the checks above, which say more about their settings.
        check_setting_values(section, value, stored)
        if section == "output" and session_record.workflow_kind != "audiobook":
            for key in (
                "title",
                "artist",
                "album",
                "genre",
                "cover_artifact_id",
            ):
                value.pop(key, None)
            if session_record.workflow_kind == "subtitles":
                allowed = {
                    "export_mode",
                    "subtitle_text_source",
                    "subtitle_selection",
                    "subtitle_format",
                    "language",
                }
                value = {key: item for key, item in value.items() if key in allowed}
            # A choice for a video is kept while there is none: the new-project
            # dialog saves before the recording arrives, and a person may look
            # at another target. It is left out where the settings are read.
        record = session.get(
            SessionSetting,
            (session_id, section),
        )
        stored_value = value
        if (
            section == "audio"
            and record is not None
            and isinstance(record.value_json, dict)
            and CHAPTER_PAUSE_MARKER in record.value_json
        ):
            # A replaced or cleared section is still that of the same project.
            stored_value = {
                **value,
                CHAPTER_PAUSE_MARKER: record.value_json[CHAPTER_PAUSE_MARKER],
            }
        if record is None:
            if expected_revision != 0:
                raise _settings_conflict(section, 0, expected_revision)
            record = SessionSetting(
                session_id=session_id,
                section=section,
                value_json=stored_value,
                revision=1,
            )
            session.add(record)
        else:
            if expected_revision != record.revision:
                raise _settings_conflict(section, record.revision, expected_revision)
            session.add(
                SessionSettingHistory(
                    session_id=session_id,
                    section=section,
                    value_json=record.value_json,
                    revision=record.revision,
                )
            )
            record.value_json = stored_value
            record.revision += 1
            record.updated_at = utcnow()
        session.flush()
        if before is not None:
            after = self._guest_section(session, session_id, section) or {}
            self._require_guest_section(session, session_id, section, before, after)
        try:
            resolved_workspace_id = _session_workspace_id(session, session_id)
            if resolved_workspace_id != workspace_id:
                raise ValueError("The session workspace changed during settings update.")
        except Exception:
            session.rollback()
            raise
        return {
            "section": section,
            "override": deepcopy(value),
            "revision": record.revision,
        }

    def resolve(
        self,
        session_id: str,
        sections: list[str] | None = None,
        run_override: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], str]:
        with self.database.snapshot_session() as session:
            return self.resolve_in_session(session, session_id, sections, run_override)

    def speech_settings_without_model(
        self, session: Session, session_id: str, run_override: dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        """The speech settings, where nobody chose a model for the managed audio.cpp."""
        snapshot = self.get_in_session(session, session_id, "tts")
        layers, selected = _speech_layers(
            "tts",
            builtin=snapshot["builtin"],
            global_value=snapshot["global"],
            connection_value=_connection_value(session, snapshot["workspace_id"], "tts"),
            session_context=snapshot["session_context"],
            override_value=snapshot["override"],
            run_override=run_override,
        )
        tts = _merge(*layers)
        if selected is None or not names_no_model(tts, selected):
            return None
        voice = _tts_service_defaults(tts, selected)["voice"]
        return {**tts, **({"voice": voice} if voice else {})}

    def resolve_in_session(
        self,
        session: Session,
        session_id: str,
        sections: list[str] | None = None,
        run_override: dict[str, Any] | None = None,
        *,
        _session_tts_override: dict[str, Any] | None = None,
        _check_host_fields: bool = True,
    ) -> tuple[dict[str, Any], str]:
        """Resolve sections and service connections from the caller's snapshot.

        Refuses a resolution that would use an untrusted host executable or
        file path (``host_field_trust``). Settings checks that compare a
        submitted value with this resolution pass ``_check_host_fields=False``
        so a refused stored value can still be cleared.
        """
        require_current_session_access(session, session_id)
        workspace_id = _session_workspace_id(session, session_id)
        requested = sections or list(SETTING_SECTIONS)
        override = run_override or {}
        # One request-local catalogue cache: the read resolves the service
        # connection layers and the merge below picks the same provider, so the
        # provider catalogue is built once per request, not twice.
        service_config_cache: dict = {}
        read_context = (
            self._prepare_read_context(session, session_id, workspace_id, requested)
            if len(requested) > 1
            else None
        )
        snapshots = {
            section: self._get_in_workspace(
                session,
                session_id,
                section,
                workspace_id,
                _read_context=read_context,
                _service_config_cache=service_config_cache,
            )
            for section in requested
        }
        if _session_tts_override is not None and "tts" in snapshots:
            candidate = normalize_tts_voice_aliases(_session_tts_override)
            current_tts = snapshots["tts"]
            current_tts["override"] = candidate
            current_tts["effective"] = _merge(
                current_tts["builtin"],
                current_tts["global"],
                current_tts.get("session_context", {}),
                candidate,
            )
            # The layers no longer describe the candidate, so its origin report
            # is dropped rather than left naming the stored selection.
            current_tts.pop("origins", None)
            current_tts.pop("tts_route", None)
        resolved = {
            section: _merge(
                snapshots[section]["effective"],
                normalize_subtitle_limit_override(override.get(section, {}))
                if section == "subtitles"
                else override.get(section, {}),
            )
            for section in requested
        }
        if "source_artifact_id" not in override.get("translation", {}):
            # Kept by older versions. The input chosen on the card decides.
            resolved.get("translation", {}).pop("source_artifact_id", None)
        for section, values in resolved.items():
            if self._validate_section(section) == "audio":
                validate_trailing_breath_setting(values)
                values.pop(CHAPTER_PAUSE_MARKER, None)
                if "trailing_breath_removal_enabled" not in snapshots[section]["effective"]:
                    values.pop("trailing_breath_removal_enabled", None)
        # What the stored layers alone resolve to, for the host-field check.
        stored_baseline = {section: snapshots[section]["effective"] for section in requested}
        for section in ("tts", "stt"):
            if section not in resolved:
                continue
            snapshot = snapshots[section]
            layers, selected = _speech_layers(
                section,
                builtin=snapshot["builtin"],
                global_value=snapshot["global"],
                connection_value=_connection_value(session, workspace_id, section),
                session_context=snapshot.get("session_context", {}),
                override_value=snapshot["override"],
                run_override=override.get(section),
                cache=service_config_cache,
            )
            resolved[section] = _merge(*layers)
            stored_baseline[section] = _merge(*layers[:-1])
            if section != "tts":
                continue
            if selected:
                resolved["tts"].update(
                    kept_speech_model(session, session_id, resolved["tts"], selected)
                )
                for key, value in _tts_service_defaults(resolved["tts"], selected).items():
                    if value:
                        resolved["tts"][key] = value
                if resolved["tts"].get("model") and "xtts_model" in resolved["tts"]:
                    # A model filled in here replaces the empty one under both names.
                    resolved["tts"]["xtts_model"] = resolved["tts"]["model"]
        if _check_host_fields:
            require_trusted_host_fields(
                session,
                workspace_id,
                resolved=resolved,
                inline={section: override.get(section, {}) for section in requested},
                stored=stored_baseline,
                where="settings_resolution",
            )
        safe = _secret_free(resolved)
        return safe, stable_hash(safe)
