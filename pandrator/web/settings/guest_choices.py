"""Voices, casts and recognisers that a guest with a project link asks for.

For anyone but a guest, and in a job, these functions return at once. The rules
are in ``project_choices``; ``guest_run_choices`` applies them to the settings
of a run, and ``workspace_settings`` to those that are saved.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from sqlalchemy.orm import Session

from pandrator.logic.dubbing.stt_backends import normalize_stt_backend
from pandrator.logic.dubbing.stt_provider_profiles import CLOUD_STT_ENGINE_IDS
from pandrator.logic.tts_service_identity import normalize_service_id

from ..cast.generation_control_schemas import CastSettings
from ..cast.generation_controls import get_generation_controls, iter_cast_voice_bindings
from ..db.database import Database
from .project_choices import (
    SERVICES_STAY,
    ProjectChoiceDenied,
    guest_is_asking,
    markup_voices,
    require_project_voices,
    same_speech_route,
)
from .settings_policy import SETTING_SECTIONS
from .workspace_settings import WorkspaceSettingsService


def resolved_sections(
    database: Database, session: Session, session_id: str, sections: Iterable[str]
) -> dict[str, dict[str, Any]]:
    """What the project's settings come to in these sections, whoever asks."""
    wanted = set(sections)
    resolved, _digest = WorkspaceSettingsService(database).resolve_in_session(
        session,
        session_id,
        [section for section in SETTING_SECTIONS if section in wanted],
        _check_host_fields=False,
    )
    return resolved


def require_voices(
    session: Session, session_id: str, tts: Mapping[str, Any], voices: Iterable[Any]
) -> None:
    """Refuse a voice that is not among those the project has or its model speaks with."""
    require_project_voices(
        session,
        session_id,
        tts,
        voices,
        cast=get_generation_controls(session, session_id)["cast"],
    )


def require_guest_voices(
    database: Database,
    session: Session,
    session_id: str,
    choices: Iterable[Mapping[str, Any]],
) -> None:
    """Refuse a voice for a passage that is neither the project's nor its model's."""
    if not guest_is_asking():
        return
    voices = [
        (key, value, "") if key == "voice" else (key, "", value)
        for choice in choices
        for key in ("voice", "voice_id")
        if (value := str(choice.get(key) or "").strip())
    ]
    if voices:
        tts = resolved_sections(database, session, session_id, ("tts",))["tts"]
        require_voices(session, session_id, tts, voices)


def require_guest_markup(
    database: Database, session: Session, session_id: str, *changes: tuple[Any, ...]
) -> None:
    """Refuse speech markup that names another voice; each change is the new one, then the old."""
    if not guest_is_asking():
        return
    voices = [
        voice
        for markup, *former in changes
        for voice in markup_voices(markup)
        if all(voice not in markup_voices(old) for old in former)
    ]
    if voices:
        tts = resolved_sections(database, session, session_id, ("tts",))["tts"]
        require_voices(session, session_id, tts, voices)


def require_guest_cast(
    database: Database, session: Session, session_id: str, cast: Mapping[str, Any]
) -> None:
    """Refuse a cast that speaks through another service, model or voice."""
    if not guest_is_asking():
        return
    held = [
        binding
        for _slot, binding in iter_cast_voice_bindings(
            CastSettings.model_validate(get_generation_controls(session, session_id)["cast"])
        )
    ]
    changed = [
        (slot, binding)
        for slot, binding in iter_cast_voice_bindings(CastSettings.model_validate(cast))
        if binding not in held
    ]
    if not changed:
        return
    tts = resolved_sections(database, session, session_id, ("tts",))["tts"]
    services = {normalize_service_id(item.service or "") for item in held}
    models = {str(tts.get("model") or tts.get("xtts_model") or ""), *(item.model for item in held)}
    refused = [
        slot
        for slot, binding in changed
        if (
            binding.service
            and normalize_service_id(binding.service) not in services
            and not same_speech_route({"service": binding.service}, tts)
        )
        or (binding.model and binding.model not in models)
    ]
    if refused:
        raise ProjectChoiceDenied(SERVICES_STAY, refused)
    require_voices(
        session,
        session_id,
        tts,
        [(slot, binding.voice or "", binding.voice_id or "") for slot, binding in changed],
    )


def guest_recognisers(
    database: Database, session: Session, session_id: str, routes: Iterable[str]
) -> set[str]:
    """Those of ``routes`` that a guest may use for a second hearing."""
    chosen = normalize_stt_backend(
        resolved_sections(database, session, session_id, ("stt",))["stt"].get("stt_engine")
    )
    # A language model that listens is no engine of the project, whatever it is.
    engines = {route for route in routes if route != "audio_llm"}
    if chosen == "auto":
        # It takes an engine on this computer, whichever is ready.
        return engines - set(CLOUD_STT_ENGINE_IDS)
    return {route for route in engines if normalize_stt_backend(route) == chosen}


def require_guest_recognition(
    database: Database, session: Session, session_id: str, values: Mapping[str, Any]
) -> None:
    """Refuse a second hearing by an engine that is not the project's."""
    if not guest_is_asking():
        return
    routes = [str(item) for item in values.get("routes") or ()]
    refused = set(routes) - guest_recognisers(database, session, session_id, routes)
    if refused or values.get("audio_model_ids"):
        raise ProjectChoiceDenied(SERVICES_STAY, ["routes" if refused else "audio_model_ids"])


__all__ = [
    "guest_recognisers",
    "require_guest_cast",
    "require_guest_markup",
    "require_guest_recognition",
    "require_guest_voices",
    "require_voices",
    "resolved_sections",
]
