"""The speech model of a project that names none, for the audio.cpp the Manager runs.

The built-in default is one fixed model that few people have installed. When
work that needs a model is started, the Manager is asked what is installed, and
the answer is kept beside the project's settings, so that every later read
resolves the model the narration was made with.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from pandrator.logic.preset_voice_metadata import preferred_preset_voice
from pandrator.logic.tts_provider_profiles import (
    AUDIO_CPP_MODEL_DEFAULT_VOICES,
    AUDIO_CPP_MODEL_PRESETS,
)
from pandrator.logic.tts_service_catalogue import (
    AUDIO_CPP_DEFAULT_MODEL,
    _audio_cpp_model_metadata,
)

from ..access.contracts import AccessContext, ProjectAction
from ..access.current_session_policy import require_current_session_access
from ..access.session_policy import visible_session_ids_statement
from ..accounts.execution_actor import UserActor, current_execution_actor
from ..cast.generation_control_schemas import CastSettings
from ..cast.generation_controls import get_generation_controls, iter_cast_voice_bindings
from ..credentials.managed_services import (
    binding_for_provider,
    configured_tts_provider_ids,
    effective_tts_connection_mode,
)
from ..credentials.manager_proxy import ManagerProxyError
from ..db.database import Database
from ..db.models import (
    GenerationPlan,
    GenerationRun,
    GenerationSegment,
    Project,
    SessionRecord,
    SessionSetting,
)
from ..ownership.credential_identity import credential_namespace
from ..ownership.settings_identity import settings_workspace_id
from .tts_catalogue_projection import _speaks, normalize_service_id

# Not a settings section: people do not choose it, and no settings page shows it.
SECTION = "_installed_speech_model"
# How many of the latest narrations are looked through, and how many are enough.
_RECENT_RUNS = 50
_USED_MODELS = 5


class SpeechVoiceNotChosen(ValueError):
    """Nothing says which installed speech model a project should use."""

    code = "speech_voice_not_chosen"

    def __init__(self, session_id: str | None, installed: Sequence[str]) -> None:
        super().__init__(
            "Choose a voice first. Open Voice and audio, pick a speech model and a voice, and save."
            if installed
            else "Choose a voice first. No speech model is installed for audio.cpp yet. "
            "Install one in Pandrator Manager, or choose another speech service in "
            "Voice and audio."
        )
        self.details = {"settings_url": f"/sessions/{session_id}/voice"} if session_id else {}


class ManagerInventory(Protocol):
    @property
    def configured(self) -> bool: ...

    def inventory(self) -> dict[str, Any]: ...


class SpeechSettings(Protocol):
    database: Database

    def speech_settings_without_model(
        self, session: Session, session_id: str, run_override: dict[str, Any] | None
    ) -> dict[str, Any] | None: ...


@dataclass(frozen=True, slots=True)
class UsedModel:
    model: str
    voice: str = ""
    language: str = ""


def names_no_model(tts: Mapping[str, Any], service: Mapping[str, Any]) -> bool:
    """Whether only the built-in default answers for the managed audio.cpp.

    Another default in the service's record is somebody's choice and stays.
    """
    return (
        normalize_service_id(service.get("id")) == "audio_cpp"
        and not str(tts.get("model") or "").strip()
        and not str(tts.get("xtts_model") or "").strip()
        and str(service.get("default_model") or "") in {"", AUDIO_CPP_DEFAULT_MODEL}
        and effective_tts_connection_mode(
            service,
            configured_provider_ids=configured_tts_provider_ids(tts),
            manager_configured=True,
        )
        == "managed_local"
    )


def _base_language(value: object) -> str:
    return str(value or "").strip().lower().replace("_", "-").split("-", 1)[0]


def _voice_for(used: UsedModel, tts: Mapping[str, Any], service: Mapping[str, Any]) -> str:
    """The voice to speak with: the one last used, or the model's own for the language.

    Empty where the service's record decides, as it does for a chosen model.
    """
    language = str(tts.get("language") or tts.get("target_language") or "")
    presets = AUDIO_CPP_MODEL_PRESETS.get(used.model) or []
    # A recording speaks every language of its model; a ready-made voice often only one.
    if used.voice and (
        used.voice not in presets or _base_language(used.language) == _base_language(language)
    ):
        return used.voice
    standard = AUDIO_CPP_MODEL_DEFAULT_VOICES.get(used.model)
    if (service.get("default_voices_by_language") or {}).get(used.model) or (
        service.get("default_voices") or {}
    ).get(used.model) != standard:
        return ""
    family = str(_audio_cpp_model_metadata(used.model, {}).get("family") or "")
    preferred = preferred_preset_voice(family, language)
    return preferred if preferred in presets else ""


def kept_speech_model(
    session: Session, session_id: str, tts: Mapping[str, Any], service: Mapping[str, Any]
) -> dict[str, str]:
    """The model and voice kept for a project, where its settings name no model."""
    if not names_no_model(tts, service):
        return {}
    row = session.get(SessionSetting, (session_id, SECTION))
    value = row.value_json if row is not None and isinstance(row.value_json, dict) else {}
    used = UsedModel(*(str(value.get(key) or "") for key in ("model", "voice", "language")))
    if not used.model:
        return {}
    voice = "" if tts.get("voice") or tts.get("speaker") else _voice_for(used, tts, service)
    return {"model": used.model, **({"voice": voice} if voice else {})}


def installed_speech_models(manager: ManagerInventory) -> list[str] | None:
    """The speech models on disk, or None when the Manager cannot say."""
    if not manager.configured:
        return None
    try:
        inventory = manager.inventory()
    except ManagerProxyError:
        return None
    binding = binding_for_provider("audio_cpp")
    for item in inventory.get("components") or []:
        if binding and (item.get("definition") or {}).get("id") == binding.component_id:
            models = (item.get("inspection") or {}).get("installed_model_ids")
            return (
                [str(model) for model in models if _speaks(str(model))]
                if (isinstance(models, list))
                else None
            )
    return None


def choose_installed_model(
    installed: Sequence[str],
    *,
    kept: str = "",
    default_has_voice: bool = False,
    last_used: Callable[[], Sequence[UsedModel]] = tuple,
    session_id: str | None = None,
) -> UsedModel:
    """Decide between the installed models, or refuse.

    What works stays: the model this project was narrated with, then the
    built-in default where it is installed and has a voice to speak with.
    """
    if kept and kept in installed:
        return UsedModel(kept)
    if default_has_voice and AUDIO_CPP_DEFAULT_MODEL in installed:
        return UsedModel(AUDIO_CPP_DEFAULT_MODEL)
    if len(installed) == 1:
        return UsedModel(installed[0])
    for used in last_used() if installed else ():
        if used.model in installed:
            return used
    raise SpeechVoiceNotChosen(session_id, installed)


def last_used_models(
    session: Session, workspace_id: str, session_id: str | None = None
) -> list[UsedModel]:
    """What the latest narrations were made with: this project's first, then the workspace's.

    Only finished ones count, and only those of projects the caller may see.
    """
    in_workspace = (
        select(GenerationRun.id)
        .join(SessionRecord, SessionRecord.id == GenerationRun.session_id)
        .join(Project, Project.id == SessionRecord.project_id)
        .where(
            Project.workspace_id == workspace_id,
            GenerationRun.operation != "rvc",
            GenerationRun.status == "completed",
        )
        .order_by(GenerationRun.created_at.desc())
        .limit(_RECENT_RUNS)
    )
    actor = current_execution_actor.get()
    if type(actor) is UserActor:
        in_workspace = in_workspace.where(
            GenerationRun.session_id.in_(
                visible_session_ids_statement(session, AccessContext(actor))
            )
        )
    run_ids: list[str] = []
    if session_id:
        run_ids.extend(session.scalars(in_workspace.where(GenerationRun.session_id == session_id)))
    run_ids.extend(session.scalars(in_workspace))
    used: list[UsedModel] = []
    tts = GenerationRun.settings_snapshot_json["tts"]
    for run_id in dict.fromkeys(run_ids):
        # A snapshot is large: read these few values, one run at a time.
        service, xtts_model, model, voice, language = session.execute(
            select(
                tts["service"].as_string(),
                tts["xtts_model"].as_string(),
                tts["model"].as_string(),
                tts["voice"].as_string(),
                tts["language"].as_string(),
            ).where(GenerationRun.id == run_id)
        ).one()
        if normalize_service_id(service) == "audio_cpp" and (model or xtts_model):
            used.append(UsedModel(str(xtts_model or model), voice or "", language or ""))
            if len(used) == _USED_MODELS:
                break
    return used


def _project_has_voice(session: Session, session_id: str, tts: Mapping[str, Any]) -> bool:
    """Whether anything in the project gives the default model a voice to speak with."""
    if tts.get("voice") or tts.get("speaker") or tts.get("audio_cpp_voice_ref"):
        return True
    cast = CastSettings.model_validate(get_generation_controls(session, session_id)["cast"])
    if any(item.voice or item.voice_id for _slot, item in iter_cast_voice_bindings(cast)):
        return True
    return (
        session.scalar(
            select(GenerationSegment.id)
            .join(
                GenerationPlan,
                GenerationPlan.active_revision_id == GenerationSegment.plan_revision_id,
            )
            .where(
                GenerationPlan.session_id == session_id,
                GenerationSegment.removed.is_(False),
                or_(GenerationSegment.voice_id.is_not(None), GenerationSegment.voice.is_not(None)),
            )
            .limit(1)
        )
        is not None
    )


def keep_installed_model(
    settings: SpeechSettings,
    manager: ManagerInventory | None,
    session_id: str,
    *,
    run_override: dict[str, Any] | None = None,
    required: bool = True,
) -> None:
    """Settle which installed model speaks for a project that names none.

    Call it before work is queued and outside any transaction: it asks the
    Manager. A project with a model of its own, another speech service or a
    server of one's own is left alone, as is everything when the Manager does
    not answer. ``required`` refuses when nothing decides between the models.
    """
    if manager is None or not manager.configured:
        return
    with settings.database.snapshot_session() as session:
        require_current_session_access(session, session_id, ProjectAction.RUN)
        workspace_id = settings_workspace_id(session, session_id=session_id)
        if not credential_namespace(session, workspace_id).legacy_host_access:
            # Only the owner's own workspace may use the managed services.
            return
        tts = settings.speech_settings_without_model(session, session_id, run_override)
        if tts is None:
            return
    installed = installed_speech_models(manager)
    if installed is None:
        return
    with settings.database.snapshot_session() as session:
        row = session.get(SessionSetting, (session_id, SECTION))
        kept = str((row.value_json or {}).get("model") or "") if row is not None else ""
        try:
            chosen = choose_installed_model(
                installed,
                kept=kept,
                default_has_voice=_project_has_voice(session, session_id, tts),
                last_used=lambda: last_used_models(session, workspace_id, session_id),
                session_id=session_id,
            )
        except SpeechVoiceNotChosen:
            if required:
                raise
            return
    if chosen.model == (kept or AUDIO_CPP_DEFAULT_MODEL) and not chosen.voice:
        return
    value = {"model": chosen.model, "voice": chosen.voice, "language": chosen.language}
    with settings.database.immediate_session() as session:
        require_current_session_access(session, session_id, ProjectAction.RUN)
        row = session.get(SessionSetting, (session_id, SECTION))
        if row is None:
            session.add(SessionSetting(session_id=session_id, section=SECTION, value_json=value))
        elif row.value_json != value:
            row.value_json = value
            row.revision += 1
