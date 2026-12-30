"""Subtitle files as documents: their cues, their timed words and who speaks them."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from sqlalchemy import select

from pandrator.logic.dubbing.transcript_normalization import load_transcript

from ..artifacts.artifacts import ArtifactService
from ..db.database import Database
from ..db.models import Artifact, Document, DocumentRevision, Segment, TimedWord
from .subtitle_sources import labels_left_in_text
from .workflow_srt_documents import (
    _dominant_speaker,
    _hash_segments,
    _structured_speaker,
    store_srt_document_in_session,
)

logger = logging.getLogger(__name__)


class SubtitleRecords:
    """Keep what a stage has written, and read it again for the next one."""

    def __init__(self, database: Database, artifacts: ArtifactService):
        self.database = database
        self.artifacts = artifacts

    def speaker_map(
        self,
        artifact: Artifact,
        source_path: Path | None = None,
    ) -> dict[int, str]:
        """Resolve cue speakers without exposing them as subtitle text."""

        mapping: dict[int, str] = {}
        with self.database.session() as session:
            managed = session.get(Artifact, artifact.id)
            revision_id = str(
                (
                    (managed.metadata_json if managed is not None else artifact.metadata_json) or {}
                ).get("revision_id")
                or ""
            )
        if revision_id:
            with self.database.session() as session:
                records = list(
                    session.scalars(
                        select(Segment)
                        .where(Segment.revision_id == revision_id)
                        .order_by(Segment.ordinal)
                    ).all()
                )
            for record in records:
                speaker = _structured_speaker(record)
                if speaker:
                    mapping[record.ordinal + 1] = speaker

        try:
            if source_path is None:
                _record, source_path = self.artifacts.resolve(artifact.id)
            if source_path.suffix.lower() == ".srt":
                from pandrator.logic.dubbing.srt_utils import parse_srt

                for segment in parse_srt(
                    source_path.read_text(encoding="utf-8-sig"),
                    infer_speakers=labels_left_in_text(artifact),
                ):
                    if segment.speaker and segment.index not in mapping:
                        mapping[segment.index] = segment.speaker
        except (KeyError, OSError):
            logger.warning("Could not resolve speaker metadata for artifact %s", artifact.id)
        return mapping

    def store_srt_document(
        self,
        session_id: str,
        artifact: Artifact,
        stage: str,
        *,
        language: str | None = None,
        parent_artifact: Artifact | None = None,
        speaker_overrides: dict[int, str] | None = None,
        logical_passages: list[dict[str, Any]] | None = None,
    ) -> tuple[str, str]:
        from pandrator.logic.dubbing.srt_utils import parse_srt

        _record, path = self.artifacts.resolve(artifact.id)
        # What is made from an import with labels in its text has them as well.
        labels_in_text = parent_artifact is not None and labels_left_in_text(parent_artifact)
        segments = parse_srt(path.read_text(encoding="utf-8-sig"), infer_speakers=labels_in_text)
        parent_revision_id = ""
        if parent_artifact:
            with self.database.session() as session:
                managed_parent = session.get(Artifact, parent_artifact.id)
                if managed_parent is not None and managed_parent.session_id is not None:
                    candidate_revision_id = str(
                        (managed_parent.metadata_json or {}).get("revision_id") or ""
                    )
                    if candidate_revision_id:
                        parent_revision_id = (
                            session.scalar(
                                select(DocumentRevision.id)
                                .join(Document, DocumentRevision.document_id == Document.id)
                                .where(
                                    DocumentRevision.id == candidate_revision_id,
                                    Document.session_id == managed_parent.session_id,
                                    Document.session_id.is_not(None),
                                )
                            )
                            or ""
                        )
        parent_file_segments: list[Any] = []
        if parent_artifact and not parent_revision_id:
            try:
                _parent_record, parent_path = self.artifacts.resolve(parent_artifact.id)
                if parent_path.suffix.lower() == ".srt":
                    parent_file_segments = parse_srt(
                        parent_path.read_text(encoding="utf-8-sig"),
                        infer_speakers=labels_in_text,
                    )
            except (KeyError, OSError):
                logger.warning(
                    "Could not load parent subtitle metadata for artifact %s",
                    parent_artifact.id,
                )

        with self.database.session() as session:
            managed = session.get(Artifact, artifact.id)
            if managed is None:
                raise KeyError(artifact.id)
            parents = (
                list(
                    session.scalars(
                        select(Segment)
                        .join(DocumentRevision, Segment.revision_id == DocumentRevision.id)
                        .join(Document, DocumentRevision.document_id == Document.id)
                        .join(Artifact, Document.session_id == Artifact.session_id)
                        .where(
                            Segment.revision_id == parent_revision_id,
                            Artifact.id == parent_artifact.id,
                            Artifact.session_id.is_not(None),
                        )
                        .order_by(Segment.ordinal)
                    ).all()
                )
                if parent_revision_id and parent_artifact is not None
                else []
            )
            return store_srt_document_in_session(
                session,
                session_id,
                artifact,
                managed,
                stage,
                segments,
                parents,
                parent_file_segments,
                language=language,
                speaker_overrides=speaker_overrides,
                logical_passages=logical_passages,
                parent_artifact=parent_artifact,
            )

    def store_timed_words(
        self,
        revision_id: str,
        metadata_path: Path,
        *,
        segment_by_source_cue_id: dict[str, int] | None = None,
        segment_by_word_ordinal: dict[int, int] | None = None,
    ) -> int:
        transcript = load_transcript(metadata_path)
        canonical_words = transcript.words
        words = [
            {
                "text": word.text,
                "start_ms": word.start_ms,
                "end_ms": word.end_ms,
                "speaker": word.speaker or None,
                "confidence": word.confidence,
                "metadata": dict(word.metadata),
            }
            for word in canonical_words
        ]
        with self.database.session() as session:
            segments = list(
                session.scalars(
                    select(Segment)
                    .where(Segment.revision_id == revision_id)
                    .order_by(Segment.ordinal)
                ).all()
            )
            segments_by_ordinal = {segment.ordinal: segment for segment in segments}
            if segment_by_word_ordinal is not None and any(
                target not in segments_by_ordinal for target in segment_by_word_ordinal.values()
            ):
                raise ValueError("Timed-word ownership references an unknown segment ordinal.")
            assigned_speakers: dict[str, list[Any]] = {}
            for ordinal, word in enumerate(words):
                source_cue_id = str(word["metadata"].get("source_cue_id") or "")
                owner = None
                if segment_by_word_ordinal is not None:
                    owner_ordinal = segment_by_word_ordinal.get(ordinal)
                    if owner_ordinal is not None:
                        owner = segments_by_ordinal[owner_ordinal]
                elif segment_by_source_cue_id and source_cue_id:
                    owner_ordinal = segment_by_source_cue_id.get(source_cue_id)
                    owner = next(
                        (segment for segment in segments if segment.ordinal == owner_ordinal),
                        None,
                    )
                if owner is None and segment_by_word_ordinal is None:
                    owner = next(
                        (
                            segment
                            for segment in segments
                            if segment.start_ms is not None
                            and segment.end_ms is not None
                            and min(segment.end_ms, word["end_ms"])
                            > max(segment.start_ms, word["start_ms"])
                        ),
                        None,
                    )
                if owner is not None and word["speaker"]:
                    assigned_speakers.setdefault(owner.id, []).append(canonical_words[ordinal])
                session.add(
                    TimedWord(
                        revision_id=revision_id,
                        segment_id=owner.id if owner else None,
                        ordinal=ordinal,
                        text=word["text"],
                        start_ms=word["start_ms"],
                        end_ms=word["end_ms"],
                        speaker=word["speaker"],
                        confidence=(
                            float(word["confidence"]) if word["confidence"] is not None else None
                        ),
                        metadata_json=word["metadata"],
                    )
                )

            segment_speaker_candidates = [item for item in transcript.segments if item.speaker]
            for segment in segments:
                if segment.start_ms is None or segment.end_ms is None:
                    continue
                if (
                    str((segment.metadata_json or {}).get("speaker_source") or "")
                    == "model_reviewed"
                ):
                    continue
                speaker_candidates = (
                    assigned_speakers.get(segment.id, []) if words else segment_speaker_candidates
                )
                if not speaker_candidates:
                    continue
                speaker = _dominant_speaker(
                    segment.start_ms,
                    segment.end_ms,
                    speaker_candidates,
                )
                if speaker:
                    segment.speaker = speaker
            revision = session.get(DocumentRevision, revision_id)
            if revision is not None:
                revision.content_hash = _hash_segments(segments)
        return len(words)
