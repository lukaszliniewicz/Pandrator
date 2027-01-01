"""Change one settings section in every language of a translation project."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..access.contracts import ProjectAction
from ..access.generation_resource_policy import require_generation_resource_access
from ..credentials.credentials import contains_inline_secret
from ..db.models import SessionSetting, TranslationProject, TranslationProjectBranch
from ..settings.settings_policy import (
    RUNTIME_SETTING_ALIASES,
    RevisionConflict,
    normalize_stt_engine_aliases,
    split_legacy_stt_settings,
)
from ..settings.workspace_settings import WorkspaceSettingsService

TTS_REFUSAL = (
    "Voice (tts) settings cannot be changed for all languages at once, because "
    "saving a project voice copies files and cannot be undone as one step. "
    "Change them in each language project."
)

# What names the one language of a project, or a file of one project.
_OF_ONE_LANGUAGE = ("target_language", "language", "source_language", "source_artifact_id")


def _canonical_stt_layer(value: dict[str, Any]) -> dict[str, Any]:
    """Use one spelling per field, so an exception replaces the common value."""
    layer = normalize_stt_engine_aliases(value)
    if "original_language" in layer and "stt_language" not in layer:
        layer["stt_language"] = layer.pop("original_language")
    return layer


def patch_project_settings(
    session: Session,
    workspace_settings: WorkspaceSettingsService,
    *,
    project_id: str,
    section: str,
    patch: dict[str, Any],
    languages: list[str] | None,
    exceptions: dict[str, dict[str, Any]],
    expected_revisions: dict[str, int] | None,
) -> dict[str, Any]:
    """Merge the common patch, then each language's exception, into every branch.

    The caller owns the transaction: any refusal leaves every language as it was.
    """
    section = workspace_settings._validate_section(section)
    if section == "tts":
        raise ValueError(TTS_REFUSAL)
    if any(contains_inline_secret(value) for value in (patch, *exceptions.values())):
        raise ValueError("API keys and other credentials must be saved in provider settings.")
    if own := next((key for key in _OF_ONE_LANGUAGE if key in patch), None):
        raise ValueError(
            f"{own} belongs to each language of the project and cannot be set for all of them at "
            "once. Leave it out, or change it in the language's own project."
        )
    if fixed := next(
        (name for name, item in exceptions.items() if "target_language" in item), None
    ):
        raise ValueError(
            f"{fixed} keeps its language. To translate into another one, add that language "
            "to the project."
        )
    if session.get(TranslationProject, project_id) is None:
        raise KeyError(project_id)
    branches = {
        branch.target_language: branch
        for branch in session.scalars(
            select(TranslationProjectBranch)
            .where(TranslationProjectBranch.project_id == project_id)
            .order_by(TranslationProjectBranch.target_language)
        )
    }
    targets = list(dict.fromkeys(languages)) if languages is not None else list(branches)
    if not targets:
        raise ValueError("This project has no language to change.")
    if unknown := sorted((set(targets) | set(exceptions)) - set(branches)):
        raise ValueError(
            f"This project has no language {', '.join(unknown)}. It has "
            f"{', '.join(branches) or 'none'}."
        )
    if unused := sorted(set(exceptions) - set(targets)):
        raise ValueError(
            f"Exceptions name languages that are not being changed: {', '.join(unused)}."
        )
    if expected_revisions is not None and set(expected_revisions) != set(targets):
        raise ValueError("expected_revisions must name every language being changed, and no other.")

    results = []
    for language in targets:
        session_id = branches[language].session_id
        layers = (patch, exceptions.get(language, {}))
        if section == "stt":
            layers = tuple(_canonical_stt_layer(layer) for layer in layers)
        value = {**layers[0], **layers[1]}
        require_generation_resource_access(session, "session", session_id, ProjectAction.EDIT)
        before = workspace_settings.get_in_session(session, session_id, section)
        revision = before["revision"]
        if expected_revisions is not None and expected_revisions[language] != revision:
            raise RevisionConflict(
                f"The {section} settings of {language} changed: revision {revision}, "
                f"not {expected_revisions[language]}. Read them and try again."
            )
        record = session.get(SessionSetting, (session_id, section))
        stored = dict(record.value_json or {}) if record is not None else {}
        # Compare what the service will store, not the spelling that was sent.
        wanted, moved = value, {}
        if section == "stt":
            wanted, moved = split_legacy_stt_settings(value)
            stored = split_legacy_stt_settings(stored, reject_conflicts=False)[0]
        # Old flat subtitle fields sent as stt settings move to the subtitles
        # section, where a value already stored there wins.
        newly_moved: list[str] = []
        if moved:
            subtitles = session.get(SessionSetting, (session_id, "subtitles"))
            kept = dict(subtitles.value_json or {}) if subtitles is not None else {}
            newly_moved = [key for key in moved if key not in kept]
        # Only what this changes for the user counts as changed.
        subtitles_before = (
            workspace_settings.get_in_session(session, session_id, "subtitles")["effective"]
            if newly_moved
            else {}
        )
        after = before
        if newly_moved or any(
            key not in stored or stored[key] != item for key, item in wanted.items()
        ):
            after = workspace_settings.patch(
                session_id, section, revision, dict(value), db_session=session
            )
        subtitles_after = (
            workspace_settings.get_in_session(session, session_id, "subtitles")["effective"]
            if newly_moved
            else {}
        )
        changed = {
            **{
                RUNTIME_SETTING_ALIASES["subtitles"][key]: subtitles_after.get(key)
                for key in newly_moved
                if subtitles_before.get(key) != subtitles_after.get(key)
            },
            **{
                key: after["effective"].get(key)
                for key in wanted
                if before["effective"].get(key) != after["effective"].get(key)
            },
        }
        names = set(wanted) | {RUNTIME_SETTING_ALIASES["subtitles"][key] for key in moved}
        results.append(
            {
                "language": language,
                "session_id": session_id,
                "revision": after["revision"],
                "changed": changed,
                "already_set": sorted(names - set(changed)),
            }
        )
    return {"project_id": project_id, "section": section, "languages": results}
