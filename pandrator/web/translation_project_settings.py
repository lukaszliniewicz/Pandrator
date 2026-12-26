"""Change one settings section in every language of a translation project."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from .access.contracts import ProjectAction
from .access.generation_resource_policy import require_generation_resource_access
from .credentials import contains_inline_secret
from .models import SessionSetting, TranslationProject, TranslationProjectBranch
from .workspace_settings import WorkspaceSettingsService

TTS_REFUSAL = (
    "Voice (tts) settings cannot be changed for all languages at once, because "
    "saving a project voice copies files and cannot be undone as one step. "
    "Change them in each language project."
)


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
    if section == "tts":
        raise ValueError(TTS_REFUSAL)
    if any(contains_inline_secret(value) for value in (patch, *exceptions.values())):
        raise ValueError("API keys and other credentials must be saved in provider settings.")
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
        raise ValueError(f"Exceptions name languages that are not being changed: {', '.join(unused)}.")
    if expected_revisions is not None and set(expected_revisions) != set(targets):
        raise ValueError("expected_revisions must name every language being changed, and no other.")

    results = []
    for language in targets:
        session_id = branches[language].session_id
        value = {**patch, **exceptions.get(language, {})}
        require_generation_resource_access(session, "session", session_id, ProjectAction.EDIT)
        before = workspace_settings.get_in_session(session, session_id, section)
        revision = before["revision"]
        if expected_revisions is not None and expected_revisions[language] != revision:
            from .settings_policy import RevisionConflict

            raise RevisionConflict(
                f"The {section} settings of {language} changed: revision {revision}, "
                f"not {expected_revisions[language]}. Read them and try again."
            )
        record = session.get(SessionSetting, (session_id, section))
        stored = dict(record.value_json or {}) if record is not None else {}
        after = before
        if not value or all(key in stored and stored[key] == item for key, item in value.items()):
            pass
        else:
            after = workspace_settings.patch(
                session_id, section, revision, dict(value), db_session=session
            )
        changed = {
            key: after["effective"].get(key)
            for key in value
            if before["effective"].get(key) != after["effective"].get(key)
        }
        results.append(
            {
                "language": language,
                "session_id": session_id,
                "revision": after["revision"],
                "changed": changed,
                "already_set": sorted(set(value) - set(changed)),
            }
        )
    return {"project_id": project_id, "section": section, "languages": results}
