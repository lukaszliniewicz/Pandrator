"""Ask about a voice that a dub takes over from the defaults of another language."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from sqlalchemy.orm import Session

from pandrator.logic.language_capabilities import canonical_language_tag
from pandrator.logic.tts_language_preflight import tts_language_support_decision

from ..db import models as m
from ..generation.workflow_generation_preflight import generation_language_for_source
from ..settings.workspace_settings import (
    INHERITED_SETTING_ORIGINS,
    TTS_ROUTE_KEYS,
    WorkspaceSettingsService,
    settings_provenance,
)


class VoiceNotConfirmed(ValueError):
    """Nobody chose the voice for the language it is about to speak."""

    code = "speech_voice_not_confirmed"

    def __init__(self, route: Mapping[str, Any], language: str) -> None:
        self.details = {
            "route": {key: route.get(key) for key in ("service", "model", "voice")},
            "language": language,
        }
        super().__init__(
            f"The voice was taken over from your defaults, and nobody knows whether "
            f"it speaks {language}. Choose a voice for this project, or keep this one."
        )


def _base(language: object) -> str:
    try:
        tag = canonical_language_tag(str(language or "auto"), allow_auto=True)
    except ValueError:
        return ""
    return "" if tag == "auto" else tag.split("-")[0]


def _spoken_language(session: Session, record: m.SessionRecord, payload: Mapping[str, Any]) -> str:
    """The language a start would speak, also before its text is translated."""
    speech = dict(payload.get("settings") or {})
    source_id = str(payload.get("source_artifact_id") or "")
    source = session.get(m.Artifact, source_id) if source_id else None
    if source is not None and payload.get("_tts_language_preflight_input_selected"):
        return generation_language_for_source(session, record.id, source, speech)
    if "translate" in (record.included_stages_json or []):
        translation = (payload.get("stage_settings") or {}).get("translate") or {}
        return str(translation.get("target_language") or record.target_language or "")
    return str(record.source_language or "")


def _speaks_a_translation(
    session: Session, record: m.SessionRecord, payload: Mapping[str, Any]
) -> bool:
    if "translate" in (record.included_stages_json or []):
        return True
    source_id = str(payload.get("source_artifact_id") or "")
    source = session.get(m.Artifact, source_id) if source_id else None
    return source is not None and source.role == "translation"


def _chosen_for_this_run(run_values: Mapping[str, Any] | None) -> dict[str, Any]:
    """The service and voice a start names itself, whatever is saved."""
    values = dict(run_values or {})
    section = values.pop("tts", None)
    if isinstance(section, Mapping):
        values.update(section)
    chosen = {
        "service": values.get("service") or values.get("tts_service"),
        "voice": values.get("voice") or values.get("speaker"),
    }
    return {key: value for key, value in chosen.items() if str(value or "").strip()}


def refuse_unconfirmed_voice(
    session: Session,
    settings: WorkspaceSettingsService,
    session_id: str,
    payload: Mapping[str, Any],
    run_values: Mapping[str, Any] | None = None,
) -> None:
    """Refuse a dub whose voice was only inherited and may not know the language.

    ``payload`` is the resolved start and ``run_values`` what the caller sent for this
    start only; a service or voice named there was chosen. A narration in the language of its source
    keeps the default voice without a question, and so does a project whose
    voices were cast one by one.
    """
    record = session.get(m.SessionRecord, session_id)
    if record is None:
        return
    language = _base(_spoken_language(session, record, payload))
    if not language or language == _base(record.source_language):
        return
    # A source language left on 'auto' is that of the text itself, so only a
    # translation makes the spoken one differ from it.
    if not _base(record.source_language) and not _speaks_a_translation(session, record, payload):
        return
    snapshot = settings.get_in_session(session, session_id, "tts")
    speech = (payload.get("resolved_settings_snapshot") or {}).get("tts") or {}
    if speech.get("casting_enabled"):
        return
    decision = tts_language_support_decision({**speech, "language": language})
    if decision["decision"] != "unverified":
        return
    origins = settings_provenance(
        snapshot, TTS_ROUTE_KEYS, run_override=_chosen_for_this_run(run_values)
    )
    if any(origins[key]["origin"] in INHERITED_SETTING_ORIGINS for key in ("service", "voice")):
        raise VoiceNotConfirmed(speech, language)
