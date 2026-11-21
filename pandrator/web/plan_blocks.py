"""Creation of generation-plan block rows.

This module owns how block rows are created: the persisted, user-visible
values a block carries into a new revision, and the rows one revision needs.
A new revision is described as a sequence of :data:`RevisionItem` values, so
the code that writes it is told which blocks it carries over untouched and
which it creates.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Sequence

from sqlalchemy.orm import Session

from .models import GenerationSegment


@dataclass(frozen=True)
class KeptBlock:
    """A block of an existing revision that a new revision carries over untouched."""

    source: GenerationSegment


@dataclass(frozen=True)
class NewBlock:
    """A block that a new revision creates."""

    values: dict[str, Any]
    block_id: str | None = None   # an ID already handed to a caller


RevisionItem = KeptBlock | NewBlock


def block_values(segment: GenerationSegment) -> dict[str, Any]:
    """Return the persisted, user-visible fields for a new plan segment."""

    return {
        "ordinal": segment.ordinal,
        "source_segment_ids_json": list(segment.source_segment_ids_json or []),
        "speech_block_provenance_json": deepcopy(
            segment.speech_block_provenance_json or {}
        ),
        "alignment_group": segment.alignment_group,
        "node_kind": segment.node_kind,
        "paragraph_break_after": segment.paragraph_break_after,
        "speaker": segment.speaker,
        "text": segment.text,
        "optimized_text": segment.optimized_text,
        "speech_plan_json": deepcopy(segment.speech_plan_json or {}),
        "optimization_status": segment.optimization_status,
        "optimization_source_hash": segment.optimization_source_hash,
        "optimization_reviewed": segment.optimization_reviewed,
        "optimization_model": segment.optimization_model,
        "voice_id": segment.voice_id,
        "voice": segment.voice,
        "language": segment.language,
        "silence_after_ms": segment.silence_after_ms,
        "marked": segment.marked,
        "removed": segment.removed,
        "status": segment.status,
        "revision": 1,
    }


def add_blocks(
    session: Session,
    revision_id: str,
    rows: Sequence[tuple[dict[str, Any], str | None]],
) -> list[GenerationSegment]:
    """Add one block row per values and optional preset ID, in order.

    The caller flushes: one flush for the whole revision is what keeps a
    large edit cheap.
    """

    segments: list[GenerationSegment] = []
    for values, block_id in rows:
        segment = GenerationSegment(plan_revision_id=revision_id, **values)
        if block_id is not None:
            segment.id = block_id
        session.add(segment)
        segments.append(segment)
    return segments
