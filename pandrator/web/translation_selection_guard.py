"""Publication-time checks that a branch still selects a captured translation."""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from .models import TranslationProjectBranch


class TranslationMoved(Exception):
    """The branch's selected translation moved after the refresh preview."""

    code = "translation_moved"

    def __init__(self, selected_translation: dict[str, Any] | None) -> None:
        self.details = {"selected_translation": selected_translation}
        super().__init__(
            "The branch's selected translation moved after the refresh preview."
        )


def require_selected_translation(
    session: Session,
    branch_id: str,
    expected_translation_id: str,
) -> None:
    """Raise TranslationMoved unless the branch still selects the pinned artifact.

    Called inside the writer transaction that publishes a refresh output, so a
    concurrent selection change cannot commit an output for the wrong revision.
    """
    from .translation_projects import (
        selected_translation_artifact,
        selected_translation_payload,
    )

    branch = session.get(TranslationProjectBranch, branch_id)
    if branch is None:
        raise TranslationMoved(None)
    translation = selected_translation_artifact(session, branch)
    if translation is None or translation.id != expected_translation_id:
        raise TranslationMoved(selected_translation_payload(session, translation))
