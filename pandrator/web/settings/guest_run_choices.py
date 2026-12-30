"""What a guest with a project link may ask of one run, stage or preview.

Settings that are sent with a request are compared with what the project comes
to without them, by the rules of ``project_choices``.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..db.database import Database
from ..workflow.workflow_resolution import STAGE_SETTING_SECTIONS
from .guest_choices import require_voices, resolved_sections
from .project_choices import (
    SERVICES_STAY,
    VOICES_STAY,
    ProjectChoiceDenied,
    guest_is_asking,
    refused_choices,
    speech_route,
)
from .settings_policy import SETTING_SECTIONS
from .workflow_stage_types import stage_settings_from_input


def _parts(
    value: Mapping[str, Any], flat_sections: tuple[str, ...]
) -> list[tuple[Mapping[str, Any], tuple[str, ...], bool]]:
    """A run's settings by the sections they belong to: named, of a stage, or loose."""
    parts: list[tuple[Mapping[str, Any], tuple[str, ...], bool]] = []
    loose: dict[str, Any] = {}
    for key, item in value.items():
        if key in SETTING_SECTIONS and isinstance(item, Mapping):
            parts.append((item, (key,), False))
        elif key == "stage_settings" and isinstance(item, Mapping):
            parts.extend(
                (settings, tuple(STAGE_SETTING_SECTIONS.get(str(stage), ())), True)
                for stage, settings in stage_settings_from_input(item).items()
                if isinstance(settings, Mapping)
            )
        else:
            loose[key] = item
    if loose:
        parts.append((loose, flat_sections, True))
    return parts


def require_guest_run_choices(
    database: Database,
    session_id: str | None,
    *values: Any,
    flat_sections: tuple[str, ...] = (),
) -> None:
    """Refuse settings of a run or a stage that change a service, a model or a voice."""
    if session_id is None or not guest_is_asking():
        return
    parts = [
        part
        for value in values
        if isinstance(value, Mapping)
        for part in _parts(value, flat_sections)
        if part[0]
    ]
    sections = {section for _settings, names, _loose in parts for section in names}
    if not parts:
        return
    with database.snapshot_session() as session:
        try:
            resolved = (
                resolved_sections(database, session, session_id, sections) if sections else {}
            )
        except KeyError:
            return  # The route reports an unknown project.
        named: list[tuple[str, str, str]] = []
        for settings, names, loose in parts:
            held = {name: resolved[name] for name in names}
            tts = held.get("tts", {})
            refused, voices = refused_choices(
                settings,
                held,
                # ``_flat_speech_values``: beside a stage's other settings an empty
                # model of audio.cpp leaves the project's in place.
                keeps_unset_model=loose and speech_route(tts) == "audio_cpp",
            )
            if refused:
                only_voices = names == ("rvc",) or all(
                    name.rpartition(".")[2] == "rvc_model" for name in refused
                )
                raise ProjectChoiceDenied(VOICES_STAY if only_voices else SERVICES_STAY, refused)
            named.extend(voices)
        if named:
            require_voices(session, session_id, resolved["tts"], named)


__all__ = ["require_guest_run_choices"]
