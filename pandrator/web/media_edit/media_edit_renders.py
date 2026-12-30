"""Which revision of an edit a finished render belongs to.

A render names the revision it was made from, and everything that looks for the
current render asks for the active one. A revision that only changes the
instructions has the same cuts, so the render is handed over to it.
"""

from __future__ import annotations

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from ..artifacts.artifacts import ArtifactService
from ..db.models import Artifact, MediaEditPlan, MediaEditPlanRevision, TranslationProject
from ..settings.workflow_stages import matches_active_media_edit_revision

_ROLES = ("media_edit_media", "media_edit_subtitles", "media_edit_word_timestamps")


def _cues_of(revision: MediaEditPlanRevision) -> str:
    return revision.cues_revision_id or revision.id


def same_render(one: MediaEditPlanRevision, other: MediaEditPlanRevision) -> bool:
    """Whether both revisions give the same picture, sound and captions."""

    return (
        one.source_media_artifact_id == other.source_media_artifact_id
        and one.keep_ranges_json == other.keep_ranges_json
        and (_cues_of(one) == _cues_of(other) or one.cues == other.cues)
    )


def _belongs_to(artifact: Artifact, revision: MediaEditPlanRevision) -> bool:
    if artifact.role == "media_edit_word_timestamps":
        return (artifact.metadata_json or {}).get("media_edit_revision_id") == revision.id
    return matches_active_media_edit_revision(artifact, revision)


def _assign(
    artifact: Artifact, previous: MediaEditPlanRevision, revision: MediaEditPlanRevision
) -> None:
    metadata = dict(artifact.metadata_json or {})
    if metadata.get("revision_id") == previous.id:
        metadata["revision_id"] = revision.id
    artifact.metadata_json = {
        **metadata,
        "plan_id": revision.plan_id,
        "media_edit_revision_id": revision.id,
        "revision": revision.revision_number,
        "content_hash": revision.content_hash,
    }


def _current(session: Session, session_id: str) -> list[Artifact]:
    return list(
        session.scalars(
            select(Artifact).where(
                Artifact.session_id == session_id,
                Artifact.role.in_(_ROLES),
                Artifact.state == "current",
            )
        ).all()
    )


def _hand_over(
    session: Session,
    session_id: str,
    previous: MediaEditPlanRevision,
    revision: MediaEditPlanRevision,
) -> None:
    for artifact in _current(session, session_id):
        if _belongs_to(artifact, previous):
            _assign(artifact, previous, revision)
    # The project of languages is compared with the edit in the same way.
    session.execute(
        update(TranslationProject)
        .where(
            TranslationProject.source_session_id == session_id,
            TranslationProject.source_media_edit_revision_id == previous.id,
            TranslationProject.source_media_edit_content_hash == previous.content_hash,
        )
        .values(
            source_media_edit_revision_id=revision.id,
            source_media_edit_content_hash=revision.content_hash,
        )
    )


def _bring_back(session: Session, session_id: str, revision: MediaEditPlanRevision) -> None:
    """Take the last render up again when its cuts have come back."""

    newest: dict[str, Artifact] = {}
    for role in _ROLES:
        artifact = session.scalar(
            select(Artifact)
            .where(Artifact.session_id == session_id, Artifact.role == role)
            .order_by(Artifact.created_at.desc(), Artifact.id.desc())
            .limit(1)
        )
        if artifact is not None:
            newest[role] = artifact
    media, subtitles = newest.get("media_edit_media"), newest.get("media_edit_subtitles")
    if media is None or subtitles is None:
        return
    metadata = media.metadata_json or {}
    made_from = session.get(
        MediaEditPlanRevision,
        str(metadata.get("media_edit_revision_id") or metadata.get("revision_id") or ""),
    )
    if (
        made_from is None
        or made_from.plan_id != revision.plan_id
        or not same_render(made_from, revision)
        or not _belongs_to(subtitles, made_from)
    ):
        return
    for artifact in newest.values():
        if artifact.state == "stale" and _belongs_to(artifact, made_from):
            artifact.state = "current"
            _assign(artifact, made_from, revision)


def settle_renders(session: Session, session_id: str, revision: MediaEditPlanRevision) -> None:
    """Decide what ``revision``, about to become active, does to finished renders.

    With other cuts, another source or other captions, nothing made from an
    older cut may pass for this one: not the media and captions, and not the
    corrections, translations, narration and exports made from them. Their
    files stay.
    """

    plan = session.get(MediaEditPlan, revision.plan_id)
    previous = (
        session.get(MediaEditPlanRevision, plan.active_revision_id)
        if plan is not None and plan.active_revision_id
        else None
    )
    unchanged = previous is not None and same_render(previous, revision)
    if previous is not None and unchanged:
        _hand_over(session, session_id, previous, revision)
    for artifact in _current(session, session_id):
        if artifact.role != "media_edit_word_timestamps" and not _belongs_to(artifact, revision):
            artifact.state = "stale"
            ArtifactService._mark_descendants_stale(session, artifact.id)
    session.flush()
    if not unchanged:
        _bring_back(session, session_id, revision)


def settle_finished_render(session: Session, session_id: str, revision_id: str) -> None:
    """Hand a render over that finished after a revision with the same cuts."""

    rendered = session.get(MediaEditPlanRevision, revision_id)
    plan = session.get(MediaEditPlan, rendered.plan_id) if rendered is not None else None
    active = (
        session.get(MediaEditPlanRevision, plan.active_revision_id)
        if plan is not None and plan.active_revision_id
        else None
    )
    if (
        rendered is not None
        and active is not None
        and active.id != rendered.id
        and same_render(rendered, active)
    ):
        _hand_over(session, session_id, rendered, active)
