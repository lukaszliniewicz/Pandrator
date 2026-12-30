"""Resolve the exact media artifact associated with a subtitle artifact."""

from __future__ import annotations

from sqlalchemy import literal, select
from sqlalchemy.orm import Session, defer

from ..artifacts.source_resolution import (
    PrimarySourceResolution,
    classify_source,
    resolve_media_source,
)
from ..db.models import Artifact, ArtifactEdge, SessionSource, SourceAsset


def _media_identity(artifact: Artifact) -> tuple[str, str] | None:
    """Return the immutable edit identity carried by a rendered artifact."""

    metadata = artifact.metadata_json if isinstance(artifact.metadata_json, dict) else {}
    revision_id = str(
        metadata.get("media_edit_revision_id") or metadata.get("revision_id") or ""
    ).strip()
    content_hash = str(metadata.get("content_hash") or "").strip()
    if not revision_id or not content_hash:
        return None
    return revision_id, content_hash


def _is_media_artifact(artifact: Artifact, original_filename: str | None) -> bool:
    if artifact.role == "media_edit_media":
        return True
    name = str(original_filename or artifact.relative_path or "")
    return classify_source(
        name=name,
        kind=str(artifact.kind or ""),
        mime_type=str(artifact.mime_type or ""),
    ) in {"audio", "video"}


def artifact_accessible_in_session(
    session: Session,
    session_id: str,
    artifact: Artifact,
) -> bool:
    if artifact.state == "deleted":
        return False
    return artifact.session_id == session_id or bool(
        _attached_files(session, session_id, [artifact.id])
    )


def _attached_files(session: Session, session_id: str, artifact_ids: list[str]) -> set[str]:
    """Which of these files the project uses as a current source."""
    return {
        str(artifact_id)
        for artifact_id in session.scalars(
            select(SourceAsset.artifact_id)
            .join(SessionSource, SessionSource.source_asset_id == SourceAsset.id)
            .where(
                SessionSource.session_id == session_id,
                SessionSource.is_current.is_(True),
                SourceAsset.artifact_id.in_(artifact_ids),
            )
        )
    }


def _lineage_artifacts(
    session: Session,
    session_id: str,
    source: Artifact,
) -> tuple[list[Artifact], list[Artifact]]:
    """Walk accessible subtitle provenance and collect explicit media."""

    # A version's metadata holds the whole text of the film. The pointers are read
    # inside the database, so that a file of twenty versions does not load twenty.
    named_source = Artifact.metadata_json["source_artifact_id"].as_string()
    named_media = Artifact.metadata_json["source_media_artifact_id"].as_string()
    original_filename = Artifact.metadata_json["original_filename"].as_string()
    ancestry = select(literal(source.id).label("id")).cte("ancestry", recursive=True)
    ancestry = ancestry.union(
        select(ArtifactEdge.parent_artifact_id).join(
            ancestry, ArtifactEdge.child_artifact_id == ancestry.c.id
        ),
        *(
            select(named).join(ancestry, Artifact.id == ancestry.c.id).where(named.is_not(None))
            for named in (named_source, named_media)
        ),
    )
    loaded: dict[str, Artifact] = {}
    named_by: dict[str, set[str]] = {}
    filenames: dict[str, str | None] = {}
    for artifact, named, media, filename in session.execute(
        select(Artifact, named_source, named_media, original_filename)
        .join(ancestry, Artifact.id == ancestry.c.id)
        .options(defer(Artifact.metadata_json))
    ):
        loaded[artifact.id] = artifact
        filenames[artifact.id] = filename
        # Correction and translation artifacts persist these pointers even
        # when an older database did not retain the corresponding edge.
        named_by[artifact.id] = {
            str(value).strip() for value in (named, media) if str(value or "").strip()
        }
    for child_id, parent_id in session.execute(
        select(ArtifactEdge.child_artifact_id, ArtifactEdge.parent_artifact_id).where(
            ArtifactEdge.child_artifact_id.in_(loaded)
        )
    ):
        named_by[child_id].add(parent_id)
    of_others = [item.id for item in loaded.values() if item.session_id != session_id]
    attached = _attached_files(session, session_id, of_others)

    artifacts_by_id = {source.id: source}
    pending = [source.id]
    explicit_media: dict[str, Artifact] = {}
    while pending:
        child_id = pending.pop()
        for related_id in named_by.get(child_id, ()):
            if related_id in artifacts_by_id:
                continue
            related = loaded.get(related_id)
            if (
                related is None
                or related.state == "deleted"
                or (related.session_id != session_id and related.id not in attached)
            ):
                if related is None:
                    problem = "does not exist"
                elif related.state == "deleted":
                    problem = "is deleted"
                else:
                    problem = "is neither owned by nor attached to this session"
                raise ValueError(
                    f"Subtitle provenance is unavailable: artifact {child_id} "
                    f"declares parent {related_id}, which {problem}. Use a "
                    "subtitle artifact produced in this session (for example "
                    "its latest correction or media-edit subtitles) instead."
                )
            artifacts_by_id[related.id] = related
            pending.append(related.id)
            if _is_media_artifact(related, filenames[related.id]):
                explicit_media[related.id] = related

    ancestors = list(artifacts_by_id.values())
    cut_ancestors = [artifact for artifact in ancestors if artifact.role == "media_edit_subtitles"]
    return cut_ancestors, list(explicit_media.values())


def is_cut_derived(session: Session, session_id: str, artifact: Artifact) -> bool:
    """Whether a subtitle artifact descends from a cut media edit."""

    cut_ancestors, _explicit_media = _lineage_artifacts(session, session_id, artifact)
    return bool(cut_ancestors)


def resolve_subtitle_media(
    session: Session,
    session_id: str,
    source: Artifact,
    *,
    fallback_cache: dict[str, PrimarySourceResolution] | None = None,
) -> Artifact:
    """Resolve media without allowing a cut subtitle to drift to another edit.

    The optional caller-owned cache is valid only for the supplied read snapshot.
    """

    cut_ancestors, explicit_media = _lineage_artifacts(session, session_id, source)
    if cut_ancestors:
        identities = {
            identity
            for artifact in cut_ancestors
            if (identity := _media_identity(artifact)) is not None
        }
        if any(_media_identity(artifact) is None for artifact in cut_ancestors):
            raise ValueError(
                "A cut-derived subtitle requires a matching rendered edit; "
                "its immutable edit identity is missing."
            )
        if len(identities) != 1:
            raise ValueError(
                "A cut-derived subtitle requires a matching rendered edit; "
                "its immutable edit identity is ambiguous."
            )
        identity = next(iter(identities))
        candidates = list(
            session.scalars(
                select(Artifact)
                .where(
                    Artifact.session_id == session_id,
                    Artifact.role == "media_edit_media",
                    Artifact.state != "deleted",
                )
                .order_by(Artifact.created_at.desc(), Artifact.id.desc())
            ).all()
        )
        matching = next(
            (item for item in candidates if _media_identity(item) == identity),
            None,
        )
        if matching is None:
            raise ValueError(
                "A cut-derived subtitle requires a matching rendered edit; "
                "no available media matches its immutable identity."
            )
        return matching

    if explicit_media:
        return max(
            explicit_media,
            key=lambda item: (item.created_at, item.id),
        )

    primary = fallback_cache.get(session_id) if fallback_cache is not None else None
    if primary is None:
        primary = resolve_media_source(session, session_id)
        if fallback_cache is not None:
            fallback_cache[session_id] = primary
    media = primary.artifact
    if media is None or not primary.has_audio:
        raise ValueError("Attach a managed audio or video recording to this subtitle source.")
    return media
