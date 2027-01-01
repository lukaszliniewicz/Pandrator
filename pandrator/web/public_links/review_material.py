"""What a link for reviewing a translation shows besides it: the original and the video.

Whoever makes the link decides about both, and the files are fixed then. A later change
of the project shows no other text through the link and opens no other file.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, aliased

from pandrator.runtime import DataPaths

from ..access.artifact_policy import (
    ArtifactContent,
    ArtifactNotFound,
    require_artifact_content_access,
)
from ..access.contracts import AccessContext
from ..artifacts.source_resolution import classify_source
from ..artifacts.video_previews import PREVIEW_ROLE
from ..db.models import Artifact, ArtifactEdge, Segment
from ..db.temporal_overlap import overlap_indexes
from ..subtitles.subtitle_media import resolve_subtitle_media
from ..subtitles.subtitle_review import translation_sources
from .contracts import PublicLinkError
from .models import ProjectLink

ORIGINAL_ROLES = frozenset({"correction", "transcription", "media_edit_subtitles"})


def _original(session: Session, artifact_id: str | None, session_id: str | None) -> Artifact | None:
    artifact = session.get(Artifact, artifact_id) if artifact_id else None
    if (
        artifact is None
        or artifact.state == "deleted"
        or artifact.role not in ORIGINAL_ROLES
        or artifact.session_id != session_id
    ):
        return None
    return artifact


def _captions(original: Artifact):
    """The captions of the version that this file holds, which nobody changes."""
    revision_id = str((original.metadata_json or {}).get("revision_id") or "")
    return select(Segment.start_ms, Segment.end_ms, Segment.text).where(
        Segment.revision_id == revision_id
    )


def original_of(session: Session, translation: Artifact) -> str:
    """The captions that this version of the translation was made from."""
    versions = session.execute(
        select(Artifact.id, Artifact.role).where(
            Artifact.session_id == translation.session_id,
            Artifact.role.in_({"translation", *ORIGINAL_ROLES}),
        )
    ).all()
    source_id = translation_sources(session, versions).get(translation.id)
    original = _original(session, source_id, translation.session_id)
    if original is None or not session.scalar(
        select(_captions(original).where(Segment.end_ms > Segment.start_ms).exists())
    ):
        raise PublicLinkError(
            "original_text_unavailable",
            message="The captions that this translation was made from are not there any more. "
            "Untick “Show the original text” to make the link without them.",
        )
    return original.id


def _no_video() -> PublicLinkError:
    return PublicLinkError(
        "project_has_no_video",
        message="There is no video for this translation. "
        "Untick “Let them play the video” to make the link without it.",
    )


def video_of(session: Session, translation: Artifact) -> str:
    """The video on whose clock this version of the translation runs."""
    try:
        media = resolve_subtitle_media(session, str(translation.session_id), translation)
    except ValueError:
        raise _no_video() from None
    name = str((media.metadata_json or {}).get("original_filename") or media.relative_path)
    if (
        classify_source(name=name, kind=media.kind or "", mime_type=media.mime_type or "")
        != "video"
    ):
        raise _no_video()
    return media.id


def _said_during(
    passage: tuple[int, int], captions: Sequence[Any], indexes: list[int]
) -> list[int]:
    """Without a neighbour that only touches the passage, since times move a little."""
    start, end = passage

    def shared(index: int) -> bool:
        caption = captions[index]
        together = min(end, caption.end_ms) - max(start, caption.start_ms)
        return 2 * together >= min(end - start, caption.end_ms - caption.start_ms)

    return [index for index in indexes if shared(index)] or indexes


def original_texts(
    session: Session, link: ProjectLink, rows: list[dict[str, Any]]
) -> list[str | None] | None:
    """What is said during each passage, or None when the original is no longer there."""
    original = _original(session, link.original_artifact_id, link.target_session_id)
    if original is None:
        return None
    bounds = [(row["start_ms"] or 0, row["end_ms"] or 0) for row in rows]
    captions = session.execute(
        _captions(original)
        .where(
            Segment.start_ms < max((end for _start, end in bounds), default=0),
            Segment.end_ms > min((start for start, _end in bounds), default=0),
        )
        .order_by(Segment.ordinal)
    ).all()
    at_once = overlap_indexes([(start or 0, end or 0) for start, end, _text in captions], bounds)
    return [
        " ".join(
            " ".join(captions[index].text.split())
            for index in _said_during(bound, captions, indexes)
        )
        or None
        for bound, indexes in zip(bounds, at_once, strict=True)
    ]


def playable_files(session: Session, link: ProjectLink) -> list[str]:
    """Everything the link opens: copies made for browsers, newest first, and the video."""
    if link.mode != "review_translation" or not link.video_artifact_id:
        return []
    recording = aliased(Artifact)
    copies = session.scalars(
        select(Artifact.id)
        .join(ArtifactEdge, ArtifactEdge.child_artifact_id == Artifact.id)
        .where(
            ArtifactEdge.parent_artifact_id == link.video_artifact_id,
            Artifact.role == PREVIEW_ROLE,
            # Stored with the recording, which may be one of another project.
            Artifact.project_id
            == select(recording.project_id)
            .where(recording.id == link.video_artifact_id)
            .scalar_subquery(),
            Artifact.state == "current",
        )
        .order_by(Artifact.created_at.desc(), Artifact.id.desc())
    )
    return [*copies, link.video_artifact_id]


def video_to_play(
    session: Session, access: AccessContext, link: ProjectLink, paths: DataPaths
) -> ArtifactContent | None:
    """The first of these files that the visitor may have now and that is there."""
    for artifact_id in playable_files(session, link):
        try:
            content = require_artifact_content_access(session, access, artifact_id)
        except ArtifactNotFound:
            continue
        if content.state != "deleted" and paths.managed_path(content.relative_path).is_file():
            return content
    return None
