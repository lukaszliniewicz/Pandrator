"""A short list of speech blocks for reviewing a plan, with its doubtful places."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from pandrator.logic.dubbing.speech_blocks import _sentence_is_complete
from pandrator.logic.dubbing.text_units import contains_cjk

# A cut inside a sentence: the next block starts this soon, with the same speaker.
CUT_GAP_MS = 1500
# A pause between two captions inside one block.
LONG_PAUSE_MS = 1200
# A very short block, next to one of the same speaker closer than the gap below.
SHORT_DURATION_MS = 1200
SHORT_CHARS = 12
SHORT_CHARS_CJK = 4
SHORT_NEIGHBOUR_GAP_MS = 1000

REVIEW_PAGE_LIMIT = 200

_REASONS = {
    "document_start": "first block",
    "utterance_turn_boundary": "new turn",
    "speaker_boundary": "new speaker",
    "complete_utterance_boundary": "new sentence",
    "internal_gap_limit": "long pause",
    "continuation_gap_limit": "pause too long to join",
    "continuation_span_limit": "phrase too long to join",
    "overlap_boundary": "captions overlap",
    "unfinished_boundary": "cut in an unfinished sentence",
    "capacity_split": "block length limit",
    "cue_boundary": "caption boundary",
    "annotated_cue_boundary": "caption boundary",
    "verified_passage_boundary": "passage boundary",
    "proportional_boundary": "estimated timing",
    "user_locked_boundary": "kept by an edit",
}


def _reason(provenance: dict[str, Any]) -> str:
    boundary = provenance.get("boundary_before") or {}
    code = str(boundary.get("reason_code") or boundary.get("reason") or "")
    if code.startswith("manual"):
        return "edited by hand"
    return _REASONS.get(code) or str(boundary.get("summary") or code or "not recorded")


def _cues(provenance: dict[str, Any]) -> list[tuple[int, int]]:
    return sorted(
        (int(cue["start_ms"]), int(cue["end_ms"]))
        for cue in provenance.get("source_cues") or []
        if isinstance(cue, dict)
        and cue.get("start_ms") is not None
        and cue.get("end_ms") is not None
    )


def _is_short(text: str, start_ms: int | None, end_ms: int | None) -> bool:
    limit = SHORT_CHARS_CJK if contains_cjk(text) else SHORT_CHARS
    if len(text.strip()) < limit:
        return True
    return (
        start_ms is not None
        and end_ms is not None
        and end_ms - start_ms < SHORT_DURATION_MS
    )


def _gap(before: dict[str, Any], after: dict[str, Any]) -> int | None:
    if before["end_ms"] is None or after["start_ms"] is None:
        return None
    return after["start_ms"] - before["end_ms"]


def review_blocks(rows: Sequence[Any]) -> list[dict[str, Any]]:
    """Describe a revision's blocks in order; ``rows`` are those not removed."""
    blocks: list[dict[str, Any]] = []
    speakers: list[str] = []
    flags: list[list[str]] = []
    for row in rows:
        provenance = row.speech_block_provenance_json or {}
        cues = _cues(provenance)
        inside = None
        if cues:
            inside = 0
            reached = cues[0][1]
            for start, end in cues[1:]:
                inside = max(inside, start - reached)
                reached = max(reached, end)
        blocks.append(
            {
                "ordinal": row.ordinal,
                "id": row.id,
                "revision": row.revision,
                "start_ms": cues[0][0] if cues else None,
                "end_ms": max(end for _start, end in cues) if cues else None,
                "text": row.text,
                "pause_before_ms": None,
                "longest_pause_inside_ms": inside,
                "pause_after_ms": None,
                "starts_because": _reason(provenance),
                "doubts": [],
            }
        )
        speakers.append(str(row.speaker or "").strip().casefold())
        flags.append([str(value) for value in provenance.get("risk_flags") or []])
    for index in range(1, len(blocks)):
        gap = _gap(blocks[index - 1], blocks[index])
        blocks[index - 1]["pause_after_ms"] = blocks[index]["pause_before_ms"] = gap

    def neighbour(index: int, other: int, within_ms: int) -> bool:
        if not 0 <= other < len(blocks) or speakers[other] != speakers[index]:
            return False
        gap = blocks[index]["pause_before_ms" if other < index else "pause_after_ms"]
        return gap is not None and gap <= within_ms

    for index, block in enumerate(blocks):
        doubts = block["doubts"]
        if neighbour(index, index - 1, CUT_GAP_MS):
            previous = blocks[index - 1]
            if not _sentence_is_complete(previous["text"], previous["pause_after_ms"]):
                doubts.append("cut_inside_sentence")
        if (block["longest_pause_inside_ms"] or 0) >= LONG_PAUSE_MS:
            doubts.append("long_pause_inside")
        if _is_short(block["text"], block["start_ms"], block["end_ms"]) and (
            neighbour(index, index - 1, SHORT_NEIGHBOUR_GAP_MS)
            or neighbour(index, index + 1, SHORT_NEIGHBOUR_GAP_MS)
        ):
            doubts.append("very_short")
        doubts.extend(value for value in flags[index] if value not in doubts)
    return blocks
