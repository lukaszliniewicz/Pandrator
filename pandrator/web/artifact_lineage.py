"""Ancestry walks shared by fork validation and dispatch admission."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import Artifact, ArtifactEdge, DocumentRevision


def artifact_ancestor_ids(session: Session, artifact_id: str) -> set[str]:
    """Return the artifact and every artifact it descends from.

    Ancestry follows registered parent edges and the ``source_artifact_id``
    recorded in an artifact's metadata. The walk is iterative and visits each
    artifact once, so a cycle cannot keep it running.
    """

    ancestors: set[str] = set()
    frontier = [str(artifact_id)]
    while frontier:
        child_id = frontier.pop()
        if child_id in ancestors:
            continue
        ancestors.add(child_id)
        frontier.extend(
            session.scalars(
                select(ArtifactEdge.parent_artifact_id).where(
                    ArtifactEdge.child_artifact_id == child_id
                )
            ).all()
        )
        item = session.get(Artifact, child_id)
        source_id = (item.metadata_json or {}).get("source_artifact_id") if item else None
        if source_id:
            frontier.append(str(source_id))
    return ancestors


# Metadata pointers some derived artifacts carry instead of (or besides) an
# edge to their parent.
_METADATA_PARENTS = ("source_artifact_id", "original_parent_id")


def translation_lineage(session: Session, artifact_id: str) -> tuple[str, int | None] | None:
    """Return ``(artifact_id, revision_number)`` of the source translation.

    Walks artifact parents (edges, then the metadata pointers derived
    subtitle artifacts carry) until a translation artifact is found. The
    revision number is that artifact's document revision number, when it
    has a materialized revision.
    """
    pending = [artifact_id]
    seen: set[str] = set()
    while pending and len(seen) < 64:
        current_id = pending.pop(0)
        if current_id in seen:
            continue
        seen.add(current_id)
        current = session.get(Artifact, current_id)
        if current is None:
            continue
        if current.role == "translation":
            revision_id = str((current.metadata_json or {}).get("revision_id") or "")
            revision = session.get(DocumentRevision, revision_id) if revision_id else None
            return current.id, revision.revision_number if revision is not None else None
        parents = list(
            session.scalars(
                select(ArtifactEdge.parent_artifact_id).where(
                    ArtifactEdge.child_artifact_id == current.id
                )
            ).all()
        )
        metadata = current.metadata_json or {}
        for key in _METADATA_PARENTS:
            value = metadata.get(key)
            if isinstance(value, str) and value:
                parents.append(value)
        pending.extend(parent for parent in parents if parent not in seen)
    return None
