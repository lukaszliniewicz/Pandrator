"""Store subtitles made from other subtitles, linked to them.

A translation made here and an approved translation brought in as a file have
the same shape: a revision, its segments, ``temporal_overlap`` lineage to the
source captions and a logical-passage packet attached against the source.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from ..artifacts.artifacts import ArtifactService, PreparedArtifactRegistration
from ..db.models import Artifact, Document, DocumentRevision, Segment, SegmentLineage
from ..db.temporal_overlap import overlap_indexes
from .logical_passages import attach_passages


def source_links(
    source_segments: Sequence[Any], values: Sequence[dict[str, Any]]
) -> list[list[int]]:
    """For each new caption, the source segments on screen at its time."""
    return overlap_indexes(
        [
            (parent.start_ms, parent.end_ms)
            if parent.start_ms is not None and parent.end_ms is not None
            else (0, 0)
            for parent in source_segments
        ],
        [(int(item["start_ms"]), int(item["end_ms"])) for item in values],
    )


def passage_packet(
    rows: list[dict[str, Any]], source: Artifact, content_hash: str | None
) -> dict[str, Any]:
    """Build the passage packet before the writer is taken."""
    transient = Artifact(content_hash=content_hash, metadata_json={"revision_id": "pending"})
    attach_passages(transient, rows, source=source)
    return transient.metadata_json["logical_passages"]


def publish_derived_revision(
    session: Session,
    artifacts: ArtifactService,
    *,
    session_id: str,
    role: str,
    document: Document,
    revision_number: int,
    parent_revision_id: str | None,
    content_hash: str,
    values: Sequence[dict[str, Any]],
    source: Artifact,
    source_segments: Sequence[Any],
    parent_indexes: Sequence[Sequence[int]],
    destination: Path,
    registration: PreparedArtifactRegistration,
    metadata: Callable[[DocumentRevision], dict[str, Any]],
    revision_fields: dict[str, Any] | None = None,
) -> tuple[Artifact, DocumentRevision]:
    """Add the revision, segments, lineage and artifact in the caller's writer."""
    revision = DocumentRevision(
        document_id=document.id,
        parent_revision_id=parent_revision_id,
        revision_number=revision_number,
        content_hash=content_hash,
        **(revision_fields or {}),
    )
    session.add(revision)
    session.flush()
    segments: list[Segment] = []
    for ordinal, item in enumerate(values):
        segment = Segment(
            revision_id=revision.id,
            ordinal=ordinal,
            start_ms=int(item["start_ms"]),
            end_ms=int(item["end_ms"]),
            text=str(item["text"]),
            speaker=str(item.get("speaker") or "").strip() or None,
            metadata_json={
                "review_state": str(item.get("review_state") or "clear"),
                "review_note": str(item.get("review_note") or ""),
                "evidence_ids": list(item.get("evidence_ids") or []),
                "uncertain_source_cue_ids": list(item.get("uncertain_source_cue_ids") or []),
            },
        )
        session.add(segment)
        segments.append(segment)
    session.flush()
    document.active_revision_id = revision.id
    session.add_all(
        [
            SegmentLineage(
                parent_segment_id=source_segments[parent_index].id,
                child_segment_id=child.id,
                relation="temporal_overlap",
                sequence=sequence,
            )
            for child, indexes in zip(segments, parent_indexes, strict=True)
            for sequence, parent_index in enumerate(indexes)
        ]
    )
    stored = metadata(revision)
    if "logical_passages" in stored:
        stored = {
            **stored,
            "logical_passages": {
                **stored["logical_passages"],
                "display_revision_id": revision.id,
            },
        }
    artifact = artifacts.register_in_session(
        session,
        destination,
        _prepared=registration,
        kind="srt",
        role=role,
        session_id=session_id,
        parent_ids=[source.id],
        metadata=stored,
    )
    return artifact, revision
