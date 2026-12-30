"""Caller-transaction subtitle document persistence and pure speaker helpers."""

from __future__ import annotations

import hashlib
import json
from bisect import bisect_left
from dataclasses import replace
from itertools import accumulate
from typing import Any

from sqlalchemy.orm import Session

from pandrator.logic.dubbing.srt_utils import split_speaker_label

from ..db.models import Artifact, Document, DocumentRevision, Segment, SegmentLineage
from ..db.temporal_overlap import overlap_indexes
from .logical_passages import attach_passages, passage_review_metadata


def _structured_speaker(segment: Any) -> str:
    speaker = str(getattr(segment, "speaker", None) or "").strip()
    if speaker:
        return speaker
    legacy_speaker, _text = split_speaker_label(str(getattr(segment, "text", "") or ""))
    return str(legacy_speaker or "").strip()


class SpeakerTimes:
    """Who speaks when, for finding the main speaker of many captions."""

    def __init__(self, candidates: list[Any]) -> None:
        entries: list[tuple[int, int, int, str]] = []
        for order, candidate in enumerate(candidates):
            speaker = _structured_speaker(candidate)
            start_ms = getattr(candidate, "start_ms", None)
            end_ms = getattr(candidate, "end_ms", None)
            if speaker and start_ms is not None and end_ms is not None:
                entries.append((int(start_ms), int(end_ms), order, speaker))
        self.entries = sorted(entries, key=lambda item: item[0])
        self.starts = [start for start, _end, _order, _speaker in self.entries]
        # The latest end up to here only rises, so it can be searched like the starts.
        self.latest_ends = list(accumulate((entry[1] for entry in self.entries), max))

    def dominant(self, start_ms: int, end_ms: int) -> str:
        """Whoever speaks longest in this time, the first of them if two are equal."""
        right = bisect_left(self.starts, end_ms)
        left = bisect_left(self.latest_ends, start_ms + 1, 0, right)
        spoken: dict[str, tuple[str, int, int]] = {}
        for start, end, order, speaker in sorted(
            self.entries[left:right], key=lambda entry: entry[2]
        ):
            overlap = min(end_ms, end) - max(start_ms, start)
            if overlap <= 0:
                continue
            key = speaker.casefold()
            name, total, first = spoken.get(key, (speaker, 0, order))
            spoken[key] = (name, total + overlap, first)
        if not spoken:
            return ""
        return max(spoken.values(), key=lambda value: (value[1], -value[2]))[0]


def _hash_segments(segments) -> str:
    payload = [
        {
            "start_ms": segment.start_ms,
            "end_ms": segment.end_ms,
            "text": segment.text,
            "speaker": _structured_speaker(segment) or None,
        }
        for segment in segments
    ]
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()


def store_srt_document_in_session(
    session: Session,
    session_id: str,
    artifact: Artifact,
    managed: Artifact,
    stage: str,
    segments,
    parents: list[Segment],
    parent_file_segments: list[Any],
    *,
    language: str | None = None,
    speaker_overrides: dict[int, str] | None = None,
    logical_passages: list[dict[str, Any]] | None = None,
    parent_artifact: Artifact | None = None,
) -> tuple[str, str]:
    speaker_candidates: list[Any] = parents or parent_file_segments
    speaker_times = SpeakerTimes(speaker_candidates)
    resolved_segments = []
    speaker_sources: list[str] = []
    for item in segments:
        reviewed_speaker = str((speaker_overrides or {}).get(item.index) or "").strip()
        inherited_speaker = str(
            item.speaker or speaker_times.dominant(item.start_ms, item.end_ms) or ""
        ).strip()
        resolved_segments.append(
            replace(
                item,
                speaker=reviewed_speaker or inherited_speaker,
            )
        )
        speaker_sources.append("model_reviewed" if reviewed_speaker else "timing_inherited")
    document = Document(session_id=session_id, stage=stage, language=language)
    session.add(document)
    session.flush()
    revision = DocumentRevision(
        document_id=document.id,
        revision_number=1,
        content_hash=_hash_segments(resolved_segments),
    )
    session.add(revision)
    session.flush()
    child_records: list[Segment] = []
    speech_markup = (artifact.metadata_json or {}).get("speech_markup") or {}
    speech_metadata: dict[int, dict[str, str]] = {}
    if speech_markup:
        from ..cast.generation_cast_runtime import remap_markup
        from ..cast.generation_controls import get_generation_controls

        characters = get_generation_controls(session, session_id)["characters"]
        for ordinal, item in enumerate(resolved_segments):
            cue_markup = speech_markup.get(str(ordinal + 1))
            if cue_markup:
                speech_metadata[ordinal] = {
                    "speech_xml": remap_markup(cue_markup, str(ordinal + 1), item.text, characters)
                }
    passage_indexes = (
        overlap_indexes(
            [(row["start_ms"], row["end_ms"]) for row in logical_passages],
            [(int(item.start_ms), int(item.end_ms)) for item in resolved_segments],
        )
        if logical_passages is not None
        else []
    )
    for ordinal, item in enumerate(resolved_segments):
        child = Segment(
            revision_id=revision.id,
            ordinal=ordinal,
            start_ms=item.start_ms,
            end_ms=item.end_ms,
            text=item.text,
            speaker=item.speaker or None,
            metadata_json={
                "speaker_source": speaker_sources[ordinal],
                **speech_metadata.get(ordinal, {}),
                **(
                    passage_review_metadata(
                        [logical_passages[index] for index in passage_indexes[ordinal]]
                    )
                    if logical_passages is not None
                    else {}
                ),
            },
        )
        session.add(child)
        child_records.append(child)
    session.flush()
    document.active_revision_id = revision.id

    def _bounds(record: Any) -> tuple[int, int]:
        if record.start_ms is None or record.end_ms is None:
            return (0, 0)
        return (int(record.start_ms), int(record.end_ms))

    lineage_indexes = overlap_indexes(
        [_bounds(parent) for parent in parents],
        [_bounds(child) for child in child_records],
    )
    for child, parent_indexes in zip(child_records, lineage_indexes, strict=True):
        for sequence, index in enumerate(parent_indexes):
            session.add(
                SegmentLineage(
                    parent_segment_id=parents[index].id,
                    child_segment_id=child.id,
                    relation="temporal_overlap",
                    sequence=sequence,
                )
            )

    speakers = {child.speaker.casefold(): child.speaker for child in child_records if child.speaker}
    managed.metadata_json = {
        **(managed.metadata_json or {}),
        "document_id": document.id,
        "revision_id": revision.id,
        "stage": stage,
        "language": language,
        "has_speaker_metadata": bool(speakers),
        "speaker_count": len(speakers),
        "speaker_reviewed_by_model": any(source == "model_reviewed" for source in speaker_sources),
    }
    if logical_passages is not None and parent_artifact is not None:
        attach_passages(managed, logical_passages, source=parent_artifact)
        managed.metadata_json = {
            **managed.metadata_json,
            "uncertain_segment_count": sum(
                child.metadata_json.get("review_state") == "uncertain" for child in child_records
            ),
        }
    return document.id, revision.id
