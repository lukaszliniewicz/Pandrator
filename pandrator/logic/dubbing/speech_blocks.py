"""Speech-block generation for Pandrator-native dubbing."""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from itertools import pairwise
from pathlib import Path
from typing import Any, cast

from pandrator.logic.speaker_labels import strip_matching_speaker_label

from .models import SpeechBlock, SubtitleSegment
from .natural_boundaries import (
    CONJUNCTIONS,
    MIN_NATURAL_FRAGMENT_CHARS,
    classify_boundary,
    conjunction_split_positions,
    conjunction_tiers,
    natural_split_candidates,
    period_is_non_boundary,
    resolve_speech_language,
)
from .pause_policy import MAX_CONTINUATION_SPAN_MS, may_bridge_unfinished_pause
from .srt_utils import parse_srt
from .text_units import clean_text, fragment_separator

logger = logging.getLogger(__name__)

try:
    from sentence_splitter import SentenceSplitter
except Exception:  # noqa: BLE001  # pragma: no cover - optional runtime dependency
    SentenceSplitter = None


SENTENCE_SPLITTER_LANGUAGES = {
    "en",
    "es",
    "fr",
    "de",
    "it",
    "pt",
    "pl",
    "tr",
    "ru",
    "nl",
    "cs",
    "hu",
    "ca",
    "da",
    "fi",
    "el",
    "is",
    "lv",
    "lt",
    "no",
    "ro",
    "sk",
    "sl",
    "sv",
}

# CONJUNCTIONS is the shared language-aware table from natural_boundaries.
# It is re-exported here for backward compatibility.

_FALLBACK_SENTENCE_RE = re.compile(r"(?<=[.!?\u3002\uff01\uff1f\u0964\u0965])\s+")
_SPEAKER_PREFIX_RE = re.compile(r"^\[(?P<speaker>SPEAKER[^\]]*)\]:\s*", re.IGNORECASE)
_TERMINAL_SENTENCE_RE = re.compile(
    r"[.!?\u2026\u3002\uff01\uff1f\u0964\u0965][\"'\u201d\u2019)\]}]*$"
)
SAME_SPEAKER_OVERLAP_TOLERANCE_MS = 120


class UnsplittableSpeechBlockError(ValueError):
    """Text cannot fit the engine cap at any natural boundary.

    Raised instead of emitting an over-limit block or cutting mid-word.
    ``details`` carries the failing cue references, variant lengths, and
    the configured cap so callers can suggest raising
    ``speech_block_max_chars`` or shortening the sentence.
    """

    def __init__(self, message: str, *, details: dict[str, object] | None = None):
        super().__init__(message)
        self.details: dict[str, object] = dict(details or {})


def _event(
    action: str,
    reason_code: str,
    summary: str,
    *,
    measurements: dict[str, object] | None = None,
    source_references: list[int] | None = None,
) -> dict[str, object]:
    """Build one compact, factual provenance event.

    Measurements are intentionally kept as raw values.  Consumers can render
    a human explanation from the stable action/reason code without treating
    generated prose as an authoritative decision record.
    """

    return {
        "action": action,
        "reason_code": reason_code,
        "summary": summary,
        "measurements": dict(measurements or {}),
        "source_references": list(source_references or []),
    }


def _boundary(
    action: str,
    reason_code: str,
    summary: str,
    *,
    measurements: dict[str, object] | None = None,
    source_references: list[int] | None = None,
) -> dict[str, object]:
    return _event(
        action,
        reason_code,
        summary,
        measurements=measurements,
        source_references=source_references,
    )


@dataclass
class _SpeechPart:
    text: str
    optimized_text: str
    subtitles: list[int]
    start_ms: int
    end_ms: int
    speaker: str = ""
    speaker_key: str = ""
    # A span is ``(start, end, cue_index)`` in the corresponding canonical
    # text variant.  Keeping both maps lets reviewed display and TTS text be
    # partitioned independently without duplicating either one.
    text_spans: list[tuple[int, int, int]] = field(default_factory=list)
    optimized_spans: list[tuple[int, int, int]] = field(default_factory=list)
    timings: dict[int, tuple[int, int]] = field(default_factory=dict)
    cue_texts: dict[int, tuple[str, str]] = field(default_factory=dict)
    formation_events: list[dict[str, object]] = field(default_factory=list)
    boundary_before: dict[str, object] = field(default_factory=dict)
    risk_flags: list[str] = field(default_factory=list)
    turn_id: str = ""


def _check_split_validity(
    text: str, split_index: int, max_chars: int, min_chars: int
) -> bool:
    if split_index <= 0 or split_index >= len(text):
        return False
    first = text[:split_index].strip()
    second = text[split_index:].strip()
    return bool(
        first
        and second
        and min_chars <= len(first) <= max_chars
        and len(second) >= min_chars
    )


def _split_further(
    text: str, language_code: str, max_chars: int, min_chars: int
) -> list[str]:
    """Suggest only complete natural fragments, never arbitrary word cuts.

    An unsplittable sentence stays whole here. The public planner then
    reports the hard-cap conflict rather than sending over-limit text to TTS.
    """
    text = str(text or "").strip()
    if not text:
        return []
    if len(text) <= max_chars:
        return [text]
    maximum_parts = 1 + len(natural_split_candidates(text, language_code))
    for count in range(_minimum_part_count(text, max_chars), maximum_parts + 1):
        parts = _partition_variant_exact(
            text, [], part_count=count, min_chars=min_chars,
            max_chars=max_chars, language_code=language_code,
        )
        if parts is not None:
            return [part[0] for part in parts]
    return [text]


def _split_subtitle_text(
    text: str, language_code: str, min_chars: int, max_chars: int
) -> list[str]:
    # SRT line breaks are presentation metadata, not pauses or literal input
    # for a speech engine.  Keep speech-block text canonical and single-line.
    text = clean_text(text)
    if not text:
        return []
    if len(text) <= max_chars:
        return [text]
    language_code = resolve_speech_language(language_code)

    if SentenceSplitter is not None and language_code in SENTENCE_SPLITTER_LANGUAGES:
        try:
            splitter = SentenceSplitter(language=language_code)
            sentences = [
                sentence.strip()
                for sentence in splitter.split(text=text)
                if sentence.strip()
            ]
        except Exception as error:  # noqa: BLE001 - third-party splitter boundary
            logger.warning(
                "Could not initialize SentenceSplitter for %s: %s", language_code, error
            )
            sentences = []
    else:
        sentences = []

    if not sentences:
        sentences = [
            part.strip() for part in _FALLBACK_SENTENCE_RE.split(text) if part.strip()
        ]
    if not sentences:
        sentences = [text]

    parts: list[str] = []
    for sentence in sentences:
        if len(sentence) <= max_chars:
            parts.append(sentence)
        else:
            parts.extend(_split_further(sentence, language_code, max_chars, min_chars))
    return [part for part in parts if part]


def _canonical_cue_text(value: object) -> tuple[str, str]:
    """Return canonical spoken text plus any inline speaker label."""

    text = clean_text(value)
    speaker_match = _SPEAKER_PREFIX_RE.match(text)
    if speaker_match is None:
        return text, ""
    return text[speaker_match.end() :].strip(), speaker_match.group("speaker").strip()


def _subtitle_to_part(
    subtitle: SubtitleSegment,
    optimized_subtitle: SubtitleSegment | None,
    speaker_override: str = "",
    speaker_metadata_expected: bool = False,
    turn_id: str = "",
) -> _SpeechPart | None:
    display_text, inline_speaker = _canonical_cue_text(subtitle.text)
    optimized_text, optimized_inline_speaker = _canonical_cue_text(
        optimized_subtitle.text if optimized_subtitle is not None else subtitle.text
    )
    if not display_text or not optimized_text:
        return None
    speaker = str(
        speaker_override
        or subtitle.speaker
        or (optimized_subtitle.speaker if optimized_subtitle is not None else "")
        or inline_speaker
        or optimized_inline_speaker
        or ""
    ).strip()
    if speaker:
        # A stored speaker is metadata; a matching label in the file text is
        # not spoken again (files made by versions up to 0.21.0 carry one).
        # Anything else stays a word of the caption.
        display_text = strip_matching_speaker_label(display_text, speaker)
        optimized_text = strip_matching_speaker_label(optimized_text, speaker)
        if not display_text or not optimized_text:
            return None
    return _SpeechPart(
        text=display_text,
        optimized_text=optimized_text,
        subtitles=[subtitle.index],
        start_ms=subtitle.start_ms,
        end_ms=subtitle.end_ms,
        speaker=speaker,
        turn_id=turn_id,
        speaker_key=(
            speaker.casefold()
            if speaker
            else f"unknown-cue:{subtitle.index}"
            if speaker_metadata_expected
            else ""
        ),
        text_spans=[(0, len(display_text), subtitle.index)],
        optimized_spans=[(0, len(optimized_text), subtitle.index)],
        timings={subtitle.index: (subtitle.start_ms, subtitle.end_ms)},
        cue_texts={subtitle.index: (display_text, optimized_text)},
        boundary_before=_boundary(
            "keep_boundary",
            "cue_boundary",
            "Subtitle cue boundary retained.",
            measurements={
                "gap_ms": None,
                "speaker": speaker or None,
            },
            source_references=[subtitle.index],
        ),
        risk_flags=(
            ["speaker_unknown"] if speaker_metadata_expected and not speaker else []
        ),
    )


def _should_merge_parts(
    previous: _SpeechPart,
    current: _SpeechPart,
    max_chars: int,
    merge_threshold: int,
    max_internal_gap_ms: int,
) -> bool:
    if previous.turn_id != current.turn_id:
        return False
    if not (
        _sentence_is_complete(previous.text, current.start_ms - previous.end_ms)
        and _sentence_is_complete(current.text)
    ):
        return False
    # A rescued phrase already spans a notable source hesitation. Do not then
    # pack another complete thought into it merely because characters fit.
    if "hesitation_bridged" in {*previous.risk_flags, *current.risk_flags}:
        return False
    display_length = len(previous.text) + len(current.text) + len(fragment_separator(previous.text, current.text))
    speech_length = len(previous.optimized_text) + len(current.optimized_text) + len(fragment_separator(previous.optimized_text, current.optimized_text))
    if max(display_length, speech_length) > max_chars:
        return False

    if previous.speaker_key != current.speaker_key:
        return False
    # Keep a natural sentence break once packing would approach the hard cap.
    # Very short complete utterances may still share a useful-sized block.
    if max(display_length, speech_length) > max_chars * 0.8 and min(
        len(previous.optimized_text), len(current.optimized_text)
    ) >= min(32, max_chars * 0.25):
        return False

    gap_ms = current.start_ms - previous.end_ms
    # The merge threshold is a user-facing timing rule, so sentence-final
    # punctuation must not silently override it. Punctuation remains in the
    # combined text for TTS prosody; speaker, gap, and capacity are the hard
    # block boundaries.
    return not (
        gap_ms < -SAME_SPEAKER_OVERLAP_TOLERANCE_MS
        or gap_ms > merge_threshold
        or gap_ms > max_internal_gap_ms
    )


# A Japanese quotation may end a sentence without 。 when a pause follows it.
_QUOTATION_ENDS = ("」", "』")
QUOTATION_PAUSE_MS = 400


def _sentence_is_complete(text: str, pause_after_ms: int | None = None) -> bool:
    value = str(text or "")
    if classify_boundary(value, "") == 0:
        return True
    return (
        pause_after_ms is not None
        and pause_after_ms >= QUOTATION_PAUSE_MS
        and value.rstrip().endswith(_QUOTATION_ENDS)
    )


def _repair_diarization_flicker(
    parts: list[_SpeechPart],
    continuation_threshold_ms: int,
) -> list[_SpeechPart]:
    """Repair high-confidence local speaker-ID flicker within one sentence.

    Chunk-local diarization can alternate two speaker IDs across a series of
    tiny, non-overlapping fragments even though the text is one continuous
    sentence.  A normal speaker hand-off remains a hard boundary: repair is
    limited to short runs with at least three ID changes before the first
    sentence ending.  This catches the observed MOSS seam artifact without
    merging an ordinary A/B exchange or simultaneous speech.
    """

    repaired = list(parts)
    start = 0
    while start < len(repaired):
        end = start + 1
        while end < len(repaired):
            previous = repaired[end - 1]
            current = repaired[end]
            gap_ms = current.start_ms - previous.end_ms
            if _sentence_is_complete(previous.text, gap_ms):
                break
            if (
                gap_ms < -SAME_SPEAKER_OVERLAP_TOLERANCE_MS
                or gap_ms > continuation_threshold_ms
            ):
                break
            if previous.turn_id != current.turn_id:
                break
            if current.end_ms - repaired[start].start_ms > 30_000:
                break
            end += 1

        run = repaired[start:end]
        speaker_keys = [part.speaker_key for part in run]
        distinct_speakers = set(speaker_keys)
        transitions = sum(left != right for left, right in pairwise(speaker_keys))
        short_fragments = sum(len(part.text) <= 40 for part in run)
        has_opaque_speaker = any(
            not key or key.startswith("unknown-cue:") for key in speaker_keys
        )
        if (
            len(run) >= 4
            and transitions >= 3
            and len(distinct_speakers) == 2
            and short_fragments * 2 >= len(run)
            and not has_opaque_speaker
        ):
            anchor = run[0]
            references = sorted(
                {subtitle for item in run for subtitle in item.subtitles}
            )
            repair_event = _event(
                "repair_diarization_flicker",
                "diarization_flicker_repaired",
                "Diarization speaker flicker repaired.",
                measurements={
                    "cue_count": len(run),
                    "speaker_transition_count": transitions,
                    "distinct_speaker_count": len(distinct_speakers),
                    "continuation_threshold_ms": continuation_threshold_ms,
                },
                source_references=references,
            )
            repaired[start:end] = [
                _SpeechPart(
                    text=part.text,
                    optimized_text=part.optimized_text,
                    subtitles=list(part.subtitles),
                    start_ms=part.start_ms,
                    end_ms=part.end_ms,
                    speaker=anchor.speaker,
                    turn_id=part.turn_id,
                    speaker_key=anchor.speaker_key,
                    text_spans=list(part.text_spans),
                    optimized_spans=list(part.optimized_spans),
                    timings=dict(part.timings),
                    cue_texts=dict(part.cue_texts),
                    formation_events=[*part.formation_events, repair_event],
                    boundary_before=dict(part.boundary_before),
                    risk_flags=[*part.risk_flags, "diarization_flicker_repaired"],
                )
                for part in run
            ]
            logger.info(
                "Repaired diarization flicker across subtitle cues %s.",
                sorted({subtitle for part in run for subtitle in part.subtitles}),
            )
        start = end
    return repaired


def _pack_complete_utterances(
    sized_parts: list[_SpeechPart],
    *,
    max_chars: int,
    merge_threshold: int,
    maximum_internal_gap: int,
) -> list[_SpeechPart]:
    """Legacy packing: combine nearby complete utterances while they fit.

    Retained only for ``generation_mode="legacy"``. Passage-first planning
    never calls this: adjacent timed passages stay independent.
    """

    merged_parts: list[_SpeechPart] = []
    for part in sized_parts:
        if merged_parts and _should_merge_parts(
            merged_parts[-1],
            part,
            max_chars=max_chars,
            merge_threshold=merge_threshold,
            max_internal_gap_ms=maximum_internal_gap,
        ):
            previous = merged_parts[-1]
            gap_ms = part.start_ms - previous.end_ms
            combined = _combine_parts(previous, part)
            combined.formation_events.append(
                _event(
                    "pack_complete_utterances",
                    "nearby_complete_utterances_packed",
                    "Nearby complete utterances packed into one speech block.",
                    measurements={
                        "gap_ms": gap_ms,
                        "merge_threshold_ms": merge_threshold,
                        "display_length": len(combined.text),
                        "speech_length": len(combined.optimized_text),
                        "max_chars": max_chars,
                    },
                    source_references=sorted({*previous.subtitles, *part.subtitles}),
                )
            )
            merged_parts[-1] = combined
        else:
            merged_parts.append(part)
    return merged_parts


def _join_variant(
    previous_text: str,
    previous_spans: list[tuple[int, int, int]],
    current_text: str,
    current_spans: list[tuple[int, int, int]],
) -> tuple[str, list[tuple[int, int, int]]]:
    separator = fragment_separator(previous_text, current_text)
    offset = len(previous_text) + len(separator)
    return (
        f"{previous_text}{separator}{current_text}".strip(),
        [
            *previous_spans,
            *[
                (start + offset, end + offset, subtitle)
                for start, end, subtitle in current_spans
            ],
        ],
    )


def _combine_parts(previous: _SpeechPart, current: _SpeechPart) -> _SpeechPart:
    if previous.turn_id != current.turn_id:
        raise ValueError("Cannot combine speech parts across an utterance turn boundary.")
    text, text_spans = _join_variant(
        previous.text,
        previous.text_spans,
        current.text,
        current.text_spans,
    )
    optimized_text, optimized_spans = _join_variant(
        previous.optimized_text,
        previous.optimized_spans,
        current.optimized_text,
        current.optimized_spans,
    )
    return _SpeechPart(
        text=text,
        optimized_text=optimized_text,
        subtitles=sorted(set(previous.subtitles + current.subtitles)),
        start_ms=previous.start_ms,
        end_ms=max(previous.end_ms, current.end_ms),
        speaker=previous.speaker,
        turn_id=previous.turn_id,
        speaker_key=previous.speaker_key,
        text_spans=text_spans,
        optimized_spans=optimized_spans,
        timings={**previous.timings, **current.timings},
        cue_texts={**previous.cue_texts, **current.cue_texts},
        formation_events=[*previous.formation_events, *current.formation_events],
        boundary_before=dict(previous.boundary_before),
        risk_flags=sorted({*previous.risk_flags, *current.risk_flags}),
    )


def _break_cost(
    text: str,
    position: int,
    preferred_breaks: set[int],
    conjunction_breaks: frozenset[int] = frozenset(),
    cue_bonus: float = 2.0,
    strong_conjunction_breaks: frozenset[int] = frozenset(),
) -> float:
    """Prefer complete thoughts over subtitle boundaries or balanced packing.

    This is a deterministic multilingual heuristic, not a syntactic parser.
    Conjunction onsets are tiered conservatively: a comma-led onset
    (``…, and …``) carries an explicit author breath mark, while a bare
    onset may merely coordinate a noun phrase (``fish and chips``) and earns
    only a small bonus with substantial text before it.  Source-cue ends
    keep a small bonus unless the caller deprefers them (reviewed
    translations and corrections rewrite the wording, so stale cue seams
    must not attract cuts).  The partitioner still enforces the synthesis
    engine's hard character cap.
    """
    if position >= len(text):
        return 0.0
    before = text[:position].rstrip()
    after = text[position:].lstrip()
    if not before:
        return 30.0
    terminal = before.rstrip('\"\'»”’)]}')
    last = terminal[-1:] or before[-1]
    complete = last in ".!?\u2026\u3002\uff01\uff1f\u0964\u0965"
    if last == "." and period_is_non_boundary(before, after):
        # A decimal point or abbreviation is not a finished thought.
        complete = False
    cost = -24.0 if complete else 6.0
    if last in ";:\u2014\u2013\uff1b\uff1a":
        cost -= 5.0
    elif last in ",\u060c\uff0c\u3001":
        # A comma often introduces an apposition, not a complete thought.
        cost += 10.0
    if position in preferred_breaks:
        cost -= cue_bonus
    if position in strong_conjunction_breaks:
        # A comma-led conjunction onset leads the next clause: a natural
        # breath point that beats a comma yet never outranks a sentence.
        cost -= 8.0
    elif position in conjunction_breaks and len(before) >= MIN_NATURAL_FRAGMENT_CHARS:
        # A bare onset may join a noun phrase, so it earns only a small
        # bonus and only with substantial text behind it.
        cost -= 3.0
    last_word = re.findall(r"[^\W\d_]+", terminal.casefold())
    function_words = {word for words in CONJUNCTIONS.values() for word in words}
    function_words.update({"a", "an", "the", "to", "of", "in", "with", "from", "can", "could", "would", "should", "der", "die", "das", "ein", "eine", "mit", "von", "zu", "w", "z", "na", "do"})
    if not complete and last_word and last_word[-1] in function_words:
        cost += 20.0
    if not complete and after[:1].islower():
        cost += 5.0
    if (
        position < len(text)
        and not text[position].isspace()
        and not complete
        and position not in conjunction_breaks
    ):
        cost += 18.0
    return cost


def _partition_variant_exact(
    text: str,
    spans: list[tuple[int, int, int]],
    *,
    part_count: int,
    min_chars: int,
    max_chars: int,
    language_code: str = "en",
    source_boundaries_only: bool = False,
    prefer_linguistic_boundaries: bool = False,
    deprefer_source_boundaries: bool = False,
) -> list[tuple[str, int, int, list[int]]] | None:
    """Partition one text variant into an exact number of balanced ranges.

    Cue ends, sentence endings, clause punctuation, and conservative
    language-aware conjunction onsets are preferred, and ``min_chars`` is
    enforced strictly whenever a solution exists, so the planner never
    manufactures tiny fragments merely to balance packing. Reviewed wording
    is cut on its own linguistic merits: a source-cue seam is legal only if
    it is also a natural boundary. ``deprefer_source_boundaries`` removes its
    scoring bonus. There is no character-level fallback: unspaced scripts
    use their native punctuation, and a single token longer than the engine
    cap returns ``None`` so the caller raises an actionable error instead of
    cutting mid-word.
    """

    text = str(text or "").strip()
    if not text or part_count < 1:
        return None
    language_code = resolve_speech_language(language_code)
    preferred_breaks = {end for _start, end, _subtitle in spans}
    tiers = (
        {}
        if source_boundaries_only
        else conjunction_tiers(text, language_code=language_code)
    )
    conjunction_breaks = frozenset(tiers)
    strong_conjunction_breaks = frozenset(
        offset for offset, tier in tiers.items() if tier == "comma_led"
    )
    # Existing logical passages are atomic author-reviewed units. Group their
    # original edges, but never invent an internal cut at arbitrary whitespace
    # or at a stale display-cue seam in rewritten speech.
    positions = {0, len(text)}
    if source_boundaries_only:
        positions.update(
            end for end in preferred_breaks
            if classify_boundary(text[:end], text[end:], language_code=language_code)
            is not None
        )
    else:
        positions.update(offset for offset, _kind in natural_split_candidates(text, language_code))

    cue_bonus = 0.0 if deprefer_source_boundaries else 2.0
    break_costs: dict[int, float] = {}

    def solve(candidates: list[int], *, strict_min: bool) -> list[int] | None:
        for position in candidates:
            if position not in break_costs:
                break_costs[position] = _break_cost(
                    text,
                    position,
                    preferred_breaks,
                    conjunction_breaks,
                    cue_bonus,
                    strong_conjunction_breaks,
                )
        target = len(text) / part_count
        states: dict[int, tuple[float, list[int]]] = {0: (0.0, [0])}
        for part_index in range(part_count):
            next_states: dict[int, tuple[float, list[int]]] = {}
            parts_left = part_count - part_index - 1
            for start, (base_cost, path) in states.items():
                for end in candidates:
                    if end <= start:
                        continue
                    if parts_left and end >= len(text):
                        break
                    if not parts_left and end != len(text):
                        continue
                    segment = text[start:end].strip()
                    if not segment or len(segment) > max_chars:
                        if len(segment) > max_chars:
                            break
                        continue
                    if (
                        part_count > 1
                        and not source_boundaries_only
                        and len(segment) < min(
                            4 if language_code in {"zh-cn", "ja", "ko"} else 10,
                            max_chars,
                        )
                    ):
                        continue
                    if strict_min and len(segment) < min_chars:
                        continue
                    remaining = text[end:].strip()
                    if parts_left and len(remaining) < parts_left:
                        continue
                    balance_cost = (
                        (len(segment) - target) / max(target, 1.0)
                    ) ** 2 * 12.0
                    shortfall = max(0, min_chars - len(segment))
                    quality_cost = balance_cost + (shortfall * shortfall * 0.3)
                    quality_cost += break_costs[end]
                    total = base_cost + quality_cost
                    existing = next_states.get(end)
                    if existing is None or total < existing[0]:
                        next_states[end] = (total, [*path, end])
            states = next_states
            if not states:
                return None
        result = states.get(len(text))
        return result[1] if result is not None else None

    def attempt(candidate_positions: list[int]) -> list[int] | None:
        return solve(candidate_positions, strict_min=True) or solve(
            candidate_positions, strict_min=False
        )

    candidates = sorted(
        position for position in positions if 0 <= position <= len(text)
    )
    # Linguistic boundaries are mandatory for new cuts, not merely a first
    # attempt before falling back to words. In atomic-passage mode the candidate
    # set must also stay restricted when a reviewed speech variant is supplied.
    boundaries = attempt(candidates)
    if boundaries is None:
        return None

    result: list[tuple[str, int, int, list[int]]] = []
    for start, end in pairwise(boundaries):
        value = text[start:end].strip()
        references = sorted(
            {
                subtitle
                for span_start, span_end, subtitle in spans
                if span_start < end and span_end > start
            }
        )
        result.append((value, start, end, references))
    return result


def _minimum_part_count(text: str, max_chars: int) -> int:
    return max(1, (len(str(text or "").strip()) + max_chars - 1) // max_chars)


def _rebase_partition_spans(
    spans: list[tuple[int, int, int]],
    start: int,
    end: int,
    text: str,
) -> list[tuple[int, int, int]]:
    """Clip and rebase spans after the partition text is stripped."""

    selected = str(text or "")[start:end]
    leading = len(selected) - len(selected.lstrip())
    trailing = len(selected.rstrip())
    kept_start = start + leading
    kept_end = start + trailing
    if kept_end <= kept_start:
        return []
    return [
        (
            max(span_start, kept_start) - kept_start,
            min(span_end, kept_end) - kept_start,
            subtitle,
        )
        for span_start, span_end, subtitle in spans
        if span_start < kept_end and span_end > kept_start
    ]


def _partition_break_rule(
    text: str,
    offset: int,
    spans: list[tuple[int, int, int]],
    conjunction_breaks: frozenset[int] = frozenset(),
) -> str:
    if any(end == offset for _start, end, _subtitle in spans):
        return "cue"
    if offset in conjunction_breaks:
        return "conjunction"
    before = str(text or "")[:offset].rstrip()
    if before and before[-1] in ".!?\u2026\u3002\uff01\uff1f\u0964\u0965":
        return "sentence"
    if before and before[-1] in ",;:\u2014\u2013\uff0c\u3001\uff1b\uff1a":
        return "clause"
    if (offset > 0 and str(text or "")[offset - 1].isspace()) or (
        offset < len(str(text or "")) and str(text or "")[offset].isspace()
    ):
        return "whitespace"
    return "hard"


def _split_utterance(
    utterance: _SpeechPart,
    language_code: str,
    min_chars: int,
    max_chars: int,
    *,
    reviewed_speech: bool,
    preserve_source_boundaries: bool = False,
    prefer_linguistic_boundaries: bool = False,
) -> list[_SpeechPart]:
    language_code = resolve_speech_language(language_code)
    # Reviewed translations and corrections rewrite the wording, so stale
    # source-cue seams must not dictate where the new text is cut.  Cut the
    # authored text on its own linguistic boundaries instead.
    prefer_linguistic = prefer_linguistic_boundaries or reviewed_speech
    display_conjunctions = frozenset(
        conjunction_split_positions(utterance.text, language_code)
    )
    speech_conjunctions = frozenset(
        conjunction_split_positions(utterance.optimized_text, language_code)
    )
    def split_with_shared_window() -> list[_SpeechPart]:
        # A capacity limit may require a natural seam inside a passage. These
        # are independent TTS requests, not new measured subtitle timings.
        # Shared source references keep their audio in one alignment window.
        parts = _split_utterance(
            utterance, language_code, min_chars, max_chars,
            reviewed_speech=reviewed_speech,
            prefer_linguistic_boundaries=True,
        )
        for part in parts:
            part.risk_flags.append("shared_passage_timing")
            part.formation_events.append(_event(
                "split_for_natural_speech", "shared_passage_capacity_split",
                "Natural TTS chunks retain their source passage timing envelope; "
                "no internal cue timestamps are inferred.",
                measurements={
                    "source_start_ms": utterance.start_ms,
                    "source_end_ms": utterance.end_ms,
                    "timing_basis": "shared_source_window",
                    "max_chars": max_chars,
                },
                source_references=part.subtitles,
            ))
        return parts

    if preserve_source_boundaries and any(
        end - start > max_chars for start, end, _ref in utterance.optimized_spans
    ):
        return split_with_shared_window()
    # The hard limit protects the text sent to TTS.  When a reviewed speech
    # variant exists, its display subtitle may legitimately be longer; forcing
    # the display copy under the TTS cap would manufacture tiny speech chunks.
    part_count = _minimum_part_count(utterance.optimized_text, max_chars)
    if not reviewed_speech:
        part_count = max(part_count, _minimum_part_count(utterance.text, max_chars))
    # Character/sentence-count hints can demand unnecessary extra fragments.
    # Search only feasible natural partitions, starting with the minimum needed
    # by the engine cap. This also bounds work for a long unpunctuated passage.
    maximum_parts = min(
        1 + len(natural_split_candidates(utterance.text, language_code)),
        1 + len(natural_split_candidates(utterance.optimized_text, language_code)),
    )
    if preserve_source_boundaries:
        maximum_parts = len(utterance.optimized_spans)
    display_parts = None
    speech_parts = None
    while part_count <= maximum_parts:
        display_parts = _partition_variant_exact(
            utterance.text,
            utterance.text_spans,
            part_count=part_count,
            min_chars=min_chars,
            max_chars=(max(len(utterance.text), 1) if reviewed_speech else max_chars),
            language_code=language_code,
            source_boundaries_only=preserve_source_boundaries,
            prefer_linguistic_boundaries=prefer_linguistic,
            deprefer_source_boundaries=reviewed_speech,
        )
        speech_parts = _partition_variant_exact(
            utterance.optimized_text,
            utterance.optimized_spans,
            part_count=part_count,
            min_chars=min_chars,
            max_chars=max_chars,
            language_code=language_code,
            source_boundaries_only=preserve_source_boundaries,
            prefer_linguistic_boundaries=prefer_linguistic,
            deprefer_source_boundaries=reviewed_speech,
        )
        if preserve_source_boundaries and speech_parts is not None:
            # The speech partition chooses whole source references. Project
            # those same groups onto the display variant, never independently
            # choose a different cut for a longer or shorter reviewed variant.
            display_parts = []
            for _text, _start, _end, refs in speech_parts:
                spans = [span for span in utterance.text_spans if span[2] in refs]
                start = display_parts[-1][2] if display_parts else 0
                end = spans[-1][1]
                display_parts.append((utterance.text[start:end].strip(), start, end, refs))
        if display_parts is not None and speech_parts is not None:
            break
        part_count += 1
    if display_parts is None or speech_parts is None:
        if preserve_source_boundaries:
            # A source-passage seam is not automatically a breath boundary.
            # Prefer natural subchunks sharing the real envelope over forcing
            # an awkward cut just to keep passage references disjoint.
            return split_with_shared_window()
        raise UnsplittableSpeechBlockError(
            "Speech text cannot be split into blocks of at most "
            f"{max_chars} characters at a natural boundary "
            f"(subtitle cues {sorted(set(utterance.subtitles))}; "
            f"display length {len(utterance.text)}, "
            f"speech length {len(utterance.optimized_text)}). "
            "Raise speech_block_max_chars, shorten the sentence, or split it "
            "at a clause boundary instead of cutting mid-word.",
            details={
                "subtitles": sorted(set(utterance.subtitles)),
                "display_length": len(utterance.text),
                "speech_length": len(utterance.optimized_text),
                "max_chars": max_chars,
                "min_chars": min_chars,
                "language_code": language_code,
                "part_count": part_count,
            },
        )

    result: list[_SpeechPart] = []
    for part_index, (display, speech) in enumerate(
        zip(display_parts, speech_parts, strict=True)
    ):
        display_text, display_start, display_end, display_refs = display
        speech_text, speech_start, speech_end, speech_refs = speech
        references = sorted({*display_refs, *speech_refs})
        if not references:
            references = list(utterance.subtitles)
        timings = {
            reference: utterance.timings[reference]
            for reference in references
            if reference in utterance.timings
        }
        start_ms = min(
            (value[0] for value in timings.values()), default=utterance.start_ms
        )
        end_ms = max((value[1] for value in timings.values()), default=utterance.end_ms)
        display_spans = _rebase_partition_spans(
            utterance.text_spans,
            display_start,
            display_end,
            utterance.text,
        )
        speech_spans = _rebase_partition_spans(
            utterance.optimized_spans,
            speech_start,
            speech_end,
            utterance.optimized_text,
        )
        display_boundary_offset = display_start if part_index else display_end
        speech_boundary_offset = speech_start if part_index else speech_end
        display_rule = _partition_break_rule(
            utterance.text,
            display_boundary_offset,
            utterance.text_spans,
            display_conjunctions,
        )
        speech_rule = _partition_break_rule(
            utterance.optimized_text,
            speech_boundary_offset,
            utterance.optimized_spans,
            speech_conjunctions,
        )
        break_rule = display_rule if display_rule == speech_rule else "paired"
        split_event = (
            _event(
                "split_capacity",
                "capacity_split",
                "Speech block split at a deterministic capacity boundary.",
                measurements={
                    "display_offset": display_boundary_offset,
                    "speech_offset": speech_boundary_offset,
                    "display_length": len(utterance.text),
                    "speech_length": len(utterance.optimized_text),
                    "block_display_length": len(display_text),
                    "block_speech_length": len(speech_text),
                    "max_chars": max_chars,
                    "part_index": part_index,
                    "part_count": len(display_parts),
                    "display_break_rule": display_rule,
                    "speech_break_rule": speech_rule,
                    "break_rule": break_rule,
                },
                source_references=references,
            )
            if len(display_parts) > 1
            else None
        )
        boundary_before = (
            dict(utterance.boundary_before)
            if part_index == 0
            else _boundary(
                "keep_boundary",
                "capacity_split",
                "Capacity boundary retained between speech blocks.",
                measurements={
                    "display_offset": display_start,
                    "speech_offset": speech_start,
                    "display_break_rule": display_rule,
                    "speech_break_rule": speech_rule,
                    "max_chars": max_chars,
                },
                source_references=references,
            )
        )
        risk_flags = sorted(set(utterance.risk_flags))
        if len(display_parts) > 1:
            if "hard" in {display_rule, speech_rule}:
                risk_flags.append("hard_capacity_split")
            elif "whitespace" in {display_rule, speech_rule}:
                risk_flags.append("whitespace_capacity_split")
        result.append(
            _SpeechPart(
                text=display_text,
                optimized_text=speech_text,
                subtitles=references,
                start_ms=start_ms,
                end_ms=end_ms,
                speaker=utterance.speaker,
                turn_id=utterance.turn_id,
                speaker_key=utterance.speaker_key,
                text_spans=display_spans,
                optimized_spans=speech_spans,
                timings=timings,
                cue_texts=dict(utterance.cue_texts),
                formation_events=[
                    *utterance.formation_events,
                    *([split_event] if split_event is not None else []),
                ],
                boundary_before=boundary_before,
                risk_flags=sorted(set(risk_flags)),
            )
        )
    return result


def _parts_to_blocks(
    parts: list[_SpeechPart],
    *,
    include_optimized_text: bool,
) -> list[SpeechBlock]:
    def pairs(spans: list[tuple[int, int, int]], reference: int) -> list[list[int]]:
        seen: set[tuple[int, int]] = set()
        values: list[list[int]] = []
        for start, end, subtitle in spans:
            if subtitle != reference or end <= start:
                continue
            pair = (int(start), int(end))
            if pair not in seen:
                seen.add(pair)
                values.append([pair[0], pair[1]])
        return values

    def provenance(part: _SpeechPart) -> dict[str, object]:
        references = sorted(set(part.subtitles))
        source_cues = []
        for reference in references:
            display_text, speech_text = part.cue_texts.get(reference, (None, None))
            timing = part.timings.get(reference)
            source_cues.append(
                {
                    "reference": int(reference),
                    "start_ms": int(timing[0]) if timing else None,
                    "end_ms": int(timing[1]) if timing else None,
                    "display_text": display_text,
                    "speech_text": speech_text,
                    "display_spans": pairs(part.text_spans, reference),
                    "speech_spans": pairs(part.optimized_spans, reference),
                }
            )
        boundary = dict(part.boundary_before or {})
        if not boundary:
            boundary = _boundary(
                "keep_boundary",
                "document_start",
                "Speech block starts the document.",
                source_references=references,
            )
        return {
            "schema_version": 1,
            "origin": "automatic",
            "source_reference_namespace": "subtitle_ordinal",
            **({"turn_id": part.turn_id} if part.turn_id else {}),
            "source_cues": source_cues,
            "formation_events": [dict(item) for item in part.formation_events],
            "boundary_before": boundary,
            "risk_flags": sorted({str(value) for value in part.risk_flags}),
        }

    blocks: list[SpeechBlock] = []
    alignment_group_number = 0
    previous_subtitles: set[int] = set()
    for index, part in enumerate(parts, start=1):
        subtitles = sorted(set(part.subtitles))
        current_subtitles = set(subtitles)
        if not blocks or not previous_subtitles.intersection(current_subtitles):
            alignment_group_number += 1
        alignment_group = f"a{alignment_group_number:04d}"
        blocks.append(
            SpeechBlock(
                number=str(index).zfill(4),
                text=re.sub(r"\s+", " ", part.text).strip(),
                subtitles=subtitles,
                speaker=part.speaker,
                alignment_group=alignment_group,
                optimized_text=(
                    re.sub(r"\s+", " ", part.optimized_text).strip()
                    if include_optimized_text
                    else ""
                ),
                provenance=provenance(part),
            )
        )
        previous_subtitles = current_subtitles
    return blocks


def create_speech_blocks(
    srt_content: str,
    target_language: str = "en",
    min_chars: int = 10,
    max_chars: int = 220,
    merge_threshold: int = 1500,
    *,
    continuation_threshold_ms: int | None = None,
    max_internal_gap_ms: int | None = None,
    speaker_by_subtitle: Mapping[int, str] | None = None,
    turn_by_subtitle: Mapping[int, str] | None = None,
    speech_srt_content: str | None = None,
    preserve_source_boundaries: bool = False,
    generation_mode: str = "passage",
) -> list[dict[str, object]]:
    """Create natural, speaker-safe Pandrator/Subdub speech blocks.

    ``merge_threshold`` controls optional packing of complete utterances, but
    only in ``generation_mode="legacy"``. In the default ``"passage"`` mode
    every timed passage stays an independent block: the character cap is a
    maximum, never an encouragement to combine adjacent passages. Overlong
    passages still split at natural boundaries (capacity splits inside one
    source window share that window's timing envelope and are flagged, never
    fabricated as independently anchored passages).
    ``continuation_threshold_ms`` may be larger so an unfinished sentence is
    not stranded merely because a subtitle cue boundary contains a pause.
    ``max_internal_gap_ms`` guards ordinary pauses. A bounded, same-speaker
    hesitation inside an unfinished phrase may use ``continuation_threshold_ms``
    instead; its cumulative exceptional pauses and source span remain bounded.
    When ``speech_srt_content`` is supplied, display and reviewed speech text
    are partitioned together and neither variant is repeated.
    With ``preserve_source_boundaries``, prefer grouping whole timed passages
    at natural speech seams. When the cap makes that impossible, use natural
    internal cuts whose chunks share the original passage timing envelope.
    ``turn_by_subtitle`` adds a separate hard boundary between source
    utterance turns. Turn IDs never participate in speaker identity and are
    copied into each resulting block's provenance.
    No character-proportional cue timestamps are fabricated.
    Capacity cuts fall only on natural boundaries (sentence, clause, or
    conservative conjunction onsets); text that cannot fit the cap at any
    natural boundary raises :class:`UnsplittableSpeechBlockError` instead of
    being cut mid-word.  Reviewed speech variants are cut on their own
    linguistic boundaries rather than redivided by stale cue seams.
    """
    max_chars = max(1, int(max_chars))
    min_chars = max(1, min(int(min_chars), max_chars))
    merge_threshold = max(0, int(merge_threshold))
    from .passage_regroup import normalize_generation_mode

    generation_mode = normalize_generation_mode(generation_mode)
    continuation_threshold = max(
        0,
        int(
            merge_threshold
            if continuation_threshold_ms is None
            else continuation_threshold_ms
        ),
    )
    maximum_internal_gap = max(
        0,
        int(
            continuation_threshold
            if max_internal_gap_ms is None
            else max_internal_gap_ms
        ),
    )
    language_code = resolve_speech_language(target_language)
    subtitles = parse_srt(srt_content)
    optimized_subtitles = (
        parse_srt(speech_srt_content)
        if speech_srt_content is not None else None
    )
    if optimized_subtitles is not None and [item.index for item in subtitles] != [
        item.index for item in optimized_subtitles
    ]:
        raise ValueError(
            "Reviewed speech subtitles must have the same cue indexes as display subtitles."
        )
    speaker_metadata_expected = bool(speaker_by_subtitle) or any(
        subtitle.speaker for subtitle in subtitles
    )
    all_parts = [
        part
        for index, subtitle in enumerate(subtitles)
        if (
            part := _subtitle_to_part(
                subtitle,
                optimized_subtitles[index] if optimized_subtitles is not None else None,
                str((speaker_by_subtitle or {}).get(subtitle.index) or ""),
                speaker_metadata_expected,
                str((turn_by_subtitle or {}).get(subtitle.index) or "").strip(),
            )
        )
        is not None
    ]
    all_parts = _repair_diarization_flicker(
        all_parts,
        continuation_threshold,
    )

    # First reconstruct complete utterances without imposing the TTS size cap.
    # Applying the cap greedily at cue boundaries creates tiny orphan blocks
    # when a sentence happens to cross a long subtitle pause.
    utterances: list[_SpeechPart] = []
    for part in all_parts:
        if not part.text:
            continue
        previous = utterances[-1] if utterances else None
        gap_ms = part.start_ms - previous.end_ms if previous is not None else None
        bridged_pause_ms = sum(
            int(cast(Mapping[str, Any], event.get("measurements", {})).get("gap_ms", 0))
            for event in (previous.formation_events if previous else [])
            if event.get("reason_code") == "unfinished_pause_bridged"
        )
        combined_span_ms = (
            max(previous.end_ms, part.end_ms) - previous.start_ms
            if previous is not None else 0
        )
        bridge_pause = bool(
            previous is not None
            and gap_ms is not None
            and all(
                may_bridge_unfinished_pause(
                    left, right, gap_ms,
                    ordinary_gap_ms=maximum_internal_gap,
                    continuation_gap_ms=continuation_threshold,
                    language_code=language_code,
                    bridged_pause_ms=bridged_pause_ms,
                    combined_span_ms=combined_span_ms,
                )
                for left, right in (
                    (previous.text, part.text),
                    (previous.optimized_text, part.optimized_text),
                )
            )
        )
        within_bridge_span = (
            not bridged_pause_ms or combined_span_ms <= MAX_CONTINUATION_SPAN_MS
        )
        if (
            previous is not None
            and gap_ms is not None
            and previous.turn_id == part.turn_id
            and previous.speaker_key == part.speaker_key
            and not _sentence_is_complete(previous.text, gap_ms)
            and not _sentence_is_complete(previous.optimized_text, gap_ms)
            and -SAME_SPEAKER_OVERLAP_TOLERANCE_MS <= gap_ms <= continuation_threshold
            and (gap_ms <= maximum_internal_gap or bridge_pause)
            and within_bridge_span
            and (
                not preserve_source_boundaries
                or (
                    len(part.optimized_text) <= max_chars
                    and all(
                        end - start <= max_chars
                        for start, end, _ref in previous.optimized_spans
                    )
                )
            )
        ):
            combined = _combine_parts(previous, part)
            combined.formation_events.append(
                _event(
                    "reconstruct_unfinished_same_speaker",
                    "unfinished_same_speaker_reconstructed",
                    "Unfinished same-speaker utterance reconstructed across cues.",
                    measurements={
                        "gap_ms": gap_ms,
                        "continuation_threshold_ms": continuation_threshold,
                        "max_internal_gap_ms": maximum_internal_gap,
                        "previous_end_ms": previous.end_ms,
                        "current_start_ms": part.start_ms,
                    },
                    source_references=sorted({*previous.subtitles, *part.subtitles}),
                )
            )
            if bridge_pause:
                combined.formation_events.append(_event(
                    "bridge_unfinished_pause", "unfinished_pause_bridged",
                    "Source hesitation bridged to keep an unfinished phrase intact.",
                    measurements={
                        "gap_ms": gap_ms,
                        "ordinary_gap_ms": maximum_internal_gap,
                        "continuation_threshold_ms": continuation_threshold,
                        "bridged_pause_total_ms": bridged_pause_ms + gap_ms,
                        "combined_span_ms": combined_span_ms,
                        "timing_basis": "source_passage_windows",
                    },
                    source_references=sorted({*previous.subtitles, *part.subtitles}),
                ))
                combined.risk_flags.append("hesitation_bridged")
            if gap_ms is not None and gap_ms < 0:
                combined.risk_flags.append("timing_overlap")
            utterances[-1] = combined
        else:
            if previous is None:
                part.boundary_before = _boundary(
                    "keep_boundary",
                    "document_start",
                    "Speech block starts the document.",
                    source_references=part.subtitles,
                )
            else:
                previous_refs = sorted(set(previous.subtitles))
                current_refs = sorted(set(part.subtitles))
                if previous.turn_id != part.turn_id:
                    reason_code = "utterance_turn_boundary"
                    summary = "Utterance turn boundary retained."
                elif previous.speaker_key != part.speaker_key:
                    reason_code = "speaker_boundary"
                    summary = "Speaker boundary retained."
                elif gap_ms is not None and not _sentence_is_complete(previous.text, gap_ms):
                    if not within_bridge_span:
                        reason_code = "continuation_span_limit"
                        summary = "Extended hesitation would exceed the bounded phrase window."
                        part.risk_flags.append("continuation_span_exceeded")
                    elif gap_ms > maximum_internal_gap:
                        reason_code = "internal_gap_limit"
                        summary = "Internal gap exceeded the reconstruction limit."
                        part.risk_flags.append("internal_gap_exceeded")
                    elif gap_ms > continuation_threshold:
                        reason_code = "continuation_gap_limit"
                        summary = "Continuation gap exceeded the reconstruction limit."
                        part.risk_flags.append("continuation_gap_exceeded")
                    elif gap_ms < -SAME_SPEAKER_OVERLAP_TOLERANCE_MS:
                        reason_code = "overlap_boundary"
                        summary = "Overlapping cues retained as separate blocks."
                        part.risk_flags.append("timing_overlap")
                    else:
                        reason_code = "unfinished_boundary"
                        summary = "Unfinished utterance boundary retained."
                else:
                    reason_code = "complete_utterance_boundary"
                    summary = "Complete utterance boundary retained."
                if (
                    reason_code in {"internal_gap_limit", "continuation_gap_limit", "continuation_span_limit"}
                    and classify_boundary(previous.optimized_text, part.optimized_text, language_code=language_code) is None
                ):
                    part.risk_flags.append("timing_forced_fragment")
                    summary += " No natural speech seam was found; review this forced boundary."
                part.boundary_before = _boundary(
                    "keep_boundary",
                    reason_code,
                    summary,
                    measurements={
                        "gap_ms": gap_ms,
                        "continuation_threshold_ms": continuation_threshold,
                        "max_internal_gap_ms": maximum_internal_gap,
                        "previous_speaker": previous.speaker or None,
                        "current_speaker": part.speaker or None,
                    },
                    source_references=[*previous_refs, *current_refs],
                )
            utterances.append(part)

    # Split reconstructed utterances at balanced linguistic boundaries.  The
    # splitter observes ``min_chars`` where possible, avoiding the one- or
    # two-word tails produced by a hard greedy capacity cut.
    sized_parts = [
        part
        for utterance in utterances
        for part in _split_utterance(
            utterance,
            language_code,
            min_chars,
            max_chars,
            reviewed_speech=optimized_subtitles is not None,
            preserve_source_boundaries=preserve_source_boundaries,
        )
    ]

    # Finally pack nearby complete utterances when the ordinary timing rule
    # and the TTS size cap permit it. Passage-first planning (the default)
    # deliberately skips this packing: adjacent timed passages stay
    # independent blocks and the character cap remains a maximum. Legacy mode
    # retains the historical packing behavior.
    if generation_mode == "passage":
        merged_parts = sized_parts
    else:
        merged_parts = _pack_complete_utterances(
            sized_parts,
            max_chars=max_chars,
            merge_threshold=merge_threshold,
            maximum_internal_gap=maximum_internal_gap,
        )

    return [
        block.to_dict()
        for block in _parts_to_blocks(
            merged_parts,
            include_optimized_text=optimized_subtitles is not None,
        )
    ]


def _write_json_atomic(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.replace(temp_path, path)
    finally:
        if os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                pass


def generate_speech_blocks_file(
    session_dir: str | os.PathLike[str],
    srt_file: str | os.PathLike[str],
    target_language: str = "en",
    min_chars: int = 10,
    max_chars: int = 220,
    merge_threshold: int = 1500,
    *,
    continuation_threshold_ms: int | None = None,
    max_internal_gap_ms: int | None = None,
    speaker_by_subtitle: Mapping[int, str] | None = None,
    speech_srt_content: str | None = None,
    generation_mode: str = "passage",
) -> str:
    """Generate a speech-block JSON file next to a dubbing run/session."""
    session_path = Path(session_dir)
    srt_path = Path(srt_file)
    with srt_path.open("r", encoding="utf-8-sig") as handle:
        srt_content = handle.read()

    blocks = create_speech_blocks(
        srt_content,
        target_language=target_language,
        min_chars=min_chars,
        max_chars=max_chars,
        merge_threshold=merge_threshold,
        continuation_threshold_ms=continuation_threshold_ms,
        max_internal_gap_ms=max_internal_gap_ms,
        speaker_by_subtitle=speaker_by_subtitle,
        speech_srt_content=speech_srt_content,
        generation_mode=generation_mode,
    )

    output_path = session_path / f"{srt_path.stem}_speech_blocks.json"
    _write_json_atomic(output_path, blocks)
    logger.info("Generated %d speech block(s): %s", len(blocks), output_path)
    return str(output_path)
