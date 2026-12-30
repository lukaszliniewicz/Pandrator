"""Deterministic, delivery-oriented subtitle cue composition.

This module deliberately has no dependency on speech-block generation.  Speech
blocks optimize text for synthesis; finalized subtitles optimize timed text for
reading and export.
"""

from __future__ import annotations

import logging
import re
from bisect import bisect_right
from dataclasses import dataclass, replace
from difflib import SequenceMatcher
from itertools import pairwise, takewhile
from math import ceil
from pathlib import Path
from statistics import median
from typing import Any

from .. import sentence_segmenter
from .cjk_words import layout_units as cjk_layout_units
from .cjk_words import word_boundaries as cjk_word_boundaries
from .languages import normalize_language_code
from .models import SubtitleSegment
from .srt_utils import compose_exact_srt, compose_srt, parse_exact_srt, parse_srt
from .subtitle_integrity import describe_text_difference, subtitle_text_integrity
from .text_units import (
    clean_text,
    contains_cjk,
    display_length,
    infer_cjk_language,
    join_fragments,
    join_words,
    split_words,
    subtitle_units,
    word_separator,
)
from .transcript_normalization import (
    NormalizedTranscript,
    TimedSegment,
    TimedWord,
    load_transcript,
    normalize_transcript,
)

_SPACE_RE = re.compile(r"\s+")
_NO_SPACE_BEFORE = set(",.!?:;%)]}…")
_NO_SPACE_AFTER = set("([{£€$")
_PREFERRED_BEFORE = {
    "and",
    "but",
    "or",
    "because",
    "although",
    "while",
    "if",
    "when",
    "that",
    "for",
    "from",
    "with",
    "without",
    "into",
    "onto",
    "before",
    "after",
    "of",
}
_SENTENCE_END_CHARS = set(".!?\u2026\u3002\uff01\uff1f")
_CLAUSE_PUNCTUATION = set(",;:\u2013\u2014\u3001\uff0c\uff1b\uff1a")
_TRAILING_MARKS = set(
    "\"')]}\u201d\u2019\u00bb\u203a\u300d\u300f\uff09\u3011\uff5d\uff3d\u3009\u300b"
)
_CLAUSE_STARTERS = {
    "and",
    "but",
    "or",
    "because",
    "although",
    "though",
    "while",
    "if",
    "when",
    "so",
    "then",
    "which",
    "who",
    "that",
    "whereas",
    "unless",
    "ale",
    "oraz",
    "lub",
    "poniewaz",
    "poniewa\u017c",
    "chociaz",
    "chocia\u017c",
    "gdy",
    "kiedy",
    "ktory",
    "kt\u00f3ry",
    "ktora",
    "kt\u00f3ra",
    "ktore",
    "kt\u00f3re",
}
_WEAK_CUE_STARTS = {
    "a",
    "an",
    "the",
    "of",
    "to",
    "from",
    "with",
    "without",
    "into",
    "onto",
}
_WEAK_CUE_ENDS = {
    "a",
    "an",
    "the",
    "of",
    "to",
    "for",
    "from",
    "with",
    "without",
    "and",
    "or",
    "but",
    "because",
    "although",
    "though",
    "if",
    "when",
    "that",
}

logger = logging.getLogger(__name__)

# Bounded overlap evidence for the export job summary; flat rows survive the
# work projection's depth limit, nested issue dictionaries do not.
_OVERLAP_ROW_LIMIT = 100


@dataclass(frozen=True)
class SubtitleFinalizationConfig:
    max_chars_per_line: int = 60
    max_lines: int = 2
    min_duration_ms: int = 833
    max_duration_ms: int = 7000
    max_chars_per_second: float = 20.0
    min_gap_ms: int = 80
    phrase_gap_ms: int = 900
    hard_gap_ms: int = 1500
    sentence_boundary_threshold: float = 0.25
    language: str = ""

    def character_count(self, text: str) -> float:
        return display_length(
            clean_text(text),
            cjk=self.language.split("-")[0] in {"ja", "zh", "ko"} or contains_cjk(text),
        )

    @classmethod
    def from_settings(
        cls,
        settings: dict[str, Any] | None,
        *,
        language: str = "",
        text: str = "",
    ) -> SubtitleFinalizationConfig:
        values = dict(settings or {})
        supplied_language = (
            language
            or values.get("subtitle_language")
            or values.get("target_language")
            or values.get("language")
            or values.get("stt_language")
        )
        code = normalize_language_code(str(supplied_language or ""), default="")
        if code in {"", "auto", "und", "unknown"}:
            code = infer_cjk_language(text)
        # Source-preserving caption presets, not delivery-format certification.
        # Japanese translation-only delivery can use custom 13 chars / 4 CPS.
        chars, cps = {"ja": (16, 7.0), "zh": (16, 9.0), "ko": (16, 12.0)}.get(
            code.split("-")[0], (60, 20.0)
        )
        automatic = (
            values.get("subtitle_language_defaults", values.get("language_defaults")) is True
        )

        def value(name: str, default: Any) -> Any:
            configured = values.get(name)
            return default if configured is None or configured == "" else configured

        return cls(
            language=code,
            max_chars_per_line=max(
                8,
                min(100, int(chars if automatic else value("subtitle_max_chars_per_line", chars))),
            ),
            max_lines=max(1, min(3, int(value("subtitle_max_lines", 2)))),
            min_duration_ms=max(250, min(3000, int(value("subtitle_min_duration_ms", 833)))),
            max_duration_ms=max(1000, min(15000, int(value("subtitle_max_duration_ms", 7000)))),
            max_chars_per_second=max(
                1.0, min(40.0, float(cps if automatic else value("subtitle_max_cps", cps)))
            ),
            min_gap_ms=max(0, min(500, int(value("subtitle_min_gap_ms", 80)))),
            phrase_gap_ms=max(100, min(3000, int(value("subtitle_phrase_gap_ms", 900)))),
            hard_gap_ms=max(250, min(5000, int(value("subtitle_hard_gap_ms", 1500)))),
            sentence_boundary_threshold=max(
                0.01,
                min(
                    0.99,
                    float(value("subtitle_sentence_boundary_threshold", 0.25)),
                ),
            ),
        )

    @property
    def max_event_chars(self) -> int:
        by_layout = self.max_chars_per_line * self.max_lines
        by_reading = int(self.max_chars_per_second * (self.max_duration_ms / 1000.0))
        return max(self.max_chars_per_line, min(by_layout, by_reading))


@dataclass(frozen=True)
class TranscriptCompositionResult:
    """Display cues and zero-based canonical-word → stored-segment ordinals.

    Words removed during normalization/deduplication have no owner. Keys follow
    ``NormalizedTranscript.words`` ordering, including stable timestamp ties.
    ``overlaps_clamped`` and ``overlaps_unresolved`` report the cue ends this
    composition moved to remove an overlap and those it could not move.
    """

    segments: list[SubtitleSegment]
    word_segment_ordinals: dict[int, int]
    overlaps_clamped: int = 0
    overlaps_unresolved: int = 0


@dataclass(frozen=True)
class _TimedWord:
    index: int
    text: str
    start_ms: int
    end_ms: int
    speaker: str = ""
    source_segment_id: str = ""
    char_start: int = 0
    char_end: int = 0
    canonical_ordinal: int = -1


@dataclass(frozen=True)
class _ComposedCue:
    cue: SubtitleSegment
    word_ordinals: tuple[int, ...] = ()


@dataclass(frozen=True)
class _BoundaryEvidence:
    probability: float
    gap_ms: int
    sentence_end: bool
    punctuation: bool
    clause_start: bool
    speaker_change: bool
    hard_silence: bool
    weak_start: bool
    weak_end: bool


def _clean_text(text: str) -> str:
    return clean_text(text)


def _line_break_score(words: list[str], index: int) -> tuple[float, int]:
    first = " ".join(words[:index])
    second = " ".join(words[index:])
    score = float(abs(len(first) - len(second)))
    if len(first) > len(second):
        score += 4.0  # prefer a modest bottom-heavy pyramid
    if first.endswith(tuple(".!?,;:")):
        score -= 12.0
    if words[index].lower().strip("“\"'") in _PREFERRED_BEFORE:
        score -= 3.0
    if len(words[:index]) <= 2 or len(words[index:]) <= 2:
        score += 8.0
    return score, index


def _layout_units(text: str, config: SubtitleFinalizationConfig) -> list[str]:
    language = config.language.split("-")[0]
    if language in {"ja", "zh"}:
        return cjk_layout_units(text, language, config.max_chars_per_line)
    units = subtitle_units(text)
    if any(config.character_count(unit.strip()) > config.max_chars_per_line for unit in units):
        units = subtitle_units(text, split_hangul=True)
    return units


_NAME_DOTS = frozenset("・･")


def _katakana(char: str) -> bool:
    # Full-width katakana (with ー and ・) and half-width katakana (with ･).
    return "\u30a1" <= char <= "\u30ff" or "\uff65" <= char <= "\uff9f"


def _poor_cjk_seam(left: str, right: str) -> bool:
    """A line break that splits a dotted name or a number from its counter.

    Breaks such as 「ダグ・ / ウィルソン」, 「ラ / リー・キング」 or 「2014 / 年」
    are used only when no other two-line split fits.
    """
    if not left or not right:
        return False
    if left[-1] in _NAME_DOTS or right[0] in _NAME_DOTS:
        return True
    if _katakana(left[-1]) and _katakana(right[0]):
        # Without a tokenizer the units are single characters, so look at the
        # whole katakana run around the seam, not only at its edges.
        run = "".join(takewhile(_katakana, reversed(left))) + "".join(takewhile(_katakana, right))
        if any(char in _NAME_DOTS for char in run):
            return True
    return left[-1].isdigit() and not right[0].isdigit() and contains_cjk(right[0])


def _wrap_cjk_text(text: str, config: SubtitleFinalizationConfig) -> str:
    units = _layout_units(text, config)

    def join(items):
        return "".join(items).strip(" \t\r\n")

    if config.max_lines == 2:
        candidates = []
        for index in range(1, len(units)):
            left, right = join(units[:index]), join(units[index:])
            a, b = config.character_count(left), config.character_count(right)
            if a <= config.max_chars_per_line and b <= config.max_chars_per_line:
                punctuation_bonus = (
                    2 if left.endswith(tuple(_SENTENCE_END_CHARS | _CLAUSE_PUNCTUATION)) else 0
                )
                if config.language.split("-")[0] in {"ja", "zh"}:
                    last = _last_syntactic_char(left)
                    punctuation_bonus = (
                        8
                        if last in _SENTENCE_END_CHARS
                        else 6
                        if last in _CLAUSE_PUNCTUATION
                        else 0
                    )
                seam_penalty = 20 if _poor_cjk_seam(left, right) else 0
                candidates.append(
                    (
                        abs(a - b) + (1 if a > b else 0) - punctuation_bonus + seam_penalty,
                        index,
                        left,
                        right,
                    )
                )
        if candidates:
            _score, _index, left, right = min(candidates)
            return left + "\n" + right
    lines: list[str] = []
    current = ""
    for unit in units:
        if (
            current
            and config.character_count((current + unit).strip()) > config.max_chars_per_line
            and len(lines) < config.max_lines - 1
        ):
            lines.append(current.rstrip(" \t"))
            current = unit.lstrip(" \t")
        else:
            current += unit
    if current:
        lines.append(current.rstrip(" \t"))
    return "\n".join(lines)


def wrap_subtitle_text(text: str, config: SubtitleFinalizationConfig) -> str:
    cleaned = _clean_text(text)
    if config.character_count(cleaned) <= config.max_chars_per_line or config.max_lines == 1:
        return cleaned
    if contains_cjk(cleaned) or config.language.split("-")[0] in {"ja", "zh", "ko"}:
        return _wrap_cjk_text(cleaned, config)
    words = split_words(cleaned)
    if config.max_lines == 2:
        candidates = [
            index
            for index in range(1, len(words))
            if len(" ".join(words[:index])) <= config.max_chars_per_line
            and len(" ".join(words[index:])) <= config.max_chars_per_line
        ]
        if candidates:
            split = min(candidates, key=lambda index: _line_break_score(words, index))
            return " ".join(words[:split]) + "\n" + " ".join(words[split:])

    lines: list[str] = []
    current: list[str] = []
    for word in words:
        candidate = " ".join((*current, word))
        if current and len(candidate) > config.max_chars_per_line:
            lines.append(" ".join(current))
            current = [word]
        else:
            current.append(word)
    if current:
        lines.append(" ".join(current))
    if len(lines) <= config.max_lines:
        return "\n".join(lines)
    # Never lose subtitle text. Normal finalization splits events before this
    # point; this fallback only handles pathological single-token input.
    retained = lines[: config.max_lines - 1]
    retained.append(" ".join(lines[config.max_lines - 1 :]))
    return "\n".join(retained)


def _fits_layout(text: str, config: SubtitleFinalizationConfig) -> bool:
    lines = wrap_subtitle_text(text, config).splitlines()
    return len(lines) <= config.max_lines and all(
        config.character_count(line) <= config.max_chars_per_line for line in lines
    )


def _split_words_to_capacity(
    text: str,
    config: SubtitleFinalizationConfig,
    *,
    min_chunks: int = 1,
) -> list[str]:
    cleaned = _clean_text(text)
    cjk = contains_cjk(cleaned) or config.language.split("-")[0] in {"ja", "zh", "ko"}
    words = _layout_units(cleaned, config) if cjk else split_words(cleaned)

    def join_words(parts: list[str]) -> str:
        return ("" if cjk else " ").join(parts).strip(" \t\r\n")

    if not words:
        return []

    word_count = len(words)
    minimum_requested = max(1, min(int(min_chunks), word_count))
    prefix_lengths: list[float] = [0]
    for index, word in enumerate(words):
        prefix_lengths.append(
            prefix_lengths[-1]
            + (display_length(word, cjk=True) if cjk else len(word) + (1 if index else 0))
        )

    trailing_widths = (
        [
            display_length(word, cjk=True) - display_length(word.rstrip(" \t"), cjk=True)
            for word in words
        ]
        if cjk
        else []
    )
    max_trailing_width = max(trailing_widths, default=0)

    def range_length(start: int, end: int) -> float:
        if cjk:
            return prefix_lengths[end] - prefix_lengths[start] - trailing_widths[end - 1]
        return prefix_lengths[end] - prefix_lengths[start] - (1 if start else 0)

    def cjk_range_fits(start: int, end: int) -> bool:
        # Units are already grapheme/kinsoku-safe. A numeric greedy line fit
        # avoids re-tokenizing/re-wrapping every overlapping candidate range.
        cursor = start
        for _line in range(config.max_lines):
            boundary = (
                bisect_right(
                    prefix_lengths,
                    prefix_lengths[cursor] + config.max_chars_per_line + max_trailing_width,
                    cursor + 1,
                    end + 1,
                )
                - 1
            )
            while boundary > cursor and range_length(cursor, boundary) > config.max_chars_per_line:
                boundary -= 1
            if boundary <= cursor:
                return False
            if boundary == end:
                return True
            cursor = boundary
        return False

    # Store only feasible contiguous ranges.  Ranges are bounded by the
    # event capacity, so this stays tractable even for large batches.
    feasible_starts: list[list[int]] = [[] for _ in range(word_count + 1)]
    for start in range(word_count):
        for end in range(start + 1, word_count + 1):
            length = range_length(start, end)
            candidate = "" if cjk else join_words(words[start:end])
            fits = cjk_range_fits(start, end) if cjk else _fits_layout(candidate, config)
            if end == start + 1 and (length > config.max_event_chars or not fits):
                # A single overlong token is irreducible.  Retain it as a
                # bounded no-text-loss fallback rather than dropping it.
                feasible_starts[end].append(start)
                continue
            if length > config.max_event_chars:
                break
            if fits:
                feasible_starts[end].append(start)

    minimum_counts = [word_count + 1] * (word_count + 1)
    minimum_counts[0] = 0
    for end in range(1, word_count + 1):
        minimum_counts[end] = min(
            (minimum_counts[start] + 1 for start in feasible_starts[end]),
            default=word_count + 1,
        )
    minimum_count = minimum_counts[word_count]
    target_count = max(minimum_requested, min(minimum_count, word_count))

    def punctuation_preference(boundary: int) -> int:
        if boundary >= word_count:
            return 0
        word = words[boundary - 1].rstrip()
        if word.endswith(tuple(_SENTENCE_END_CHARS)):
            return 3
        if word.endswith(tuple(_CLAUSE_PUNCTUATION)):
            return 1
        return 0

    if cjk:
        # Only Japanese/Chinese gain linguistic word and sentence boundaries.
        # Keep the established Korean/mixed-script packing score unchanged.
        sentence_scores: dict[int, float] = {}
        word_aware = config.language.split("-")[0] in {"ja", "zh"}
        if word_aware and target_count > 1:
            offsets = [0]
            for word in words:
                offsets.append(offsets[-1] + len(word))
            scores = _sentence_boundary_scores(
                cleaned,
                [(end - 1, end + 1) for end in offsets[1:-1]],
                config.sentence_boundary_threshold,
            )
            sentence_scores = dict(enumerate(scores, start=1))
        # A suffix feasibility table permits balanced, punctuation-aware
        # packing without the quadratic cue-count dimension of the word DP.
        feasible_ends: list[list[int]] = [[] for _ in words]
        for end, starts in enumerate(feasible_starts):
            for start in starts:
                feasible_ends[start].append(end)
        suffix_minimum = [word_count + 1] * (word_count + 1)
        suffix_minimum[word_count] = 0
        for start in range(word_count - 1, -1, -1):
            suffix_minimum[start] = 1 + min(suffix_minimum[end] for end in feasible_ends[start])
        chunks: list[str] = []
        cursor = 0
        while cursor < word_count:
            remaining = target_count - len(chunks)
            preferred_length = range_length(cursor, word_count) / remaining
            options = [
                end
                for end in feasible_ends[cursor]
                if suffix_minimum[end] <= remaining - 1 <= word_count - end
            ]
            boundary = min(
                options,
                key=lambda end: (
                    abs(range_length(cursor, end) - preferred_length)
                    - (3.0 if word_aware else 0.75) * punctuation_preference(end)
                    - (8.0 * sentence_scores.get(end, 0.0)),
                    end,
                ),
            )
            chunks.append(join_words(words[cursor:boundary]))
            cursor = boundary
        return chunks

    total_length = prefix_lengths[-1] - (target_count - 1)
    dynamic: list[dict[int, tuple[float, int, tuple[int, ...]]]] = [
        {} for _ in range(target_count + 1)
    ]
    dynamic[0][0] = (0, 0, ())
    for count in range(1, target_count + 1):
        for end in range(1, word_count + 1):
            best: tuple[float, int, tuple[int, ...]] | None = None
            for start in feasible_starts[end]:
                previous = dynamic[count - 1].get(start)
                if previous is None:
                    continue
                length = range_length(start, end)
                deviation = length * target_count - total_length
                candidate = (
                    previous[0] + deviation * deviation,
                    previous[1] + punctuation_preference(end),
                    (*previous[2], end),
                )
                if best is None or (candidate[0], -candidate[1], candidate[2]) < (
                    best[0],
                    -best[1],
                    best[2],
                ):
                    best = candidate
            if best is not None:
                dynamic[count][end] = best

    solution = dynamic[target_count].get(word_count)
    if solution is None:
        # Every individual token is feasible through the fallback above, so
        # this is defensive only for malformed configuration values.
        return words
    boundaries = (0, *solution[2])
    return [join_words(words[start:end]) for start, end in pairwise(boundaries)]


def _split_segment(
    segment: SubtitleSegment,
    config: SubtitleFinalizationConfig,
    *,
    preserve_timing: bool = False,
) -> list[SubtitleSegment]:
    text = _clean_text(segment.text)
    if not text:
        return []
    start_ms = int(segment.start_ms)
    source_end_ms = int(segment.end_ms)
    span_ms = max(1, source_end_ms - start_ms)
    max_duration_ms = max(1, int(config.max_duration_ms))
    duration_chunks = min(
        max(1, ceil(span_ms / max_duration_ms)),
        len(_layout_units(text, config)) if contains_cjk(text) else len(text.split()),
    )
    chunks = _split_words_to_capacity(
        text,
        config,
        min_chunks=duration_chunks,
    )
    if not chunks:
        return []

    # An indivisible word may exceed the nominal maximum. In preservation
    # mode the source envelope takes precedence over presentation limits.
    if preserve_timing:
        max_duration_ms = max(max_duration_ms, span_ms)

    chunk_count = len(chunks)
    max_gap_ms = max(0, int(config.min_gap_ms))
    min_duration_ms = max(1, int(config.min_duration_ms))
    reading_durations = [
        ceil(config.character_count(chunk) / max(float(config.max_chars_per_second), 0.001) * 1000)
        for chunk in chunks
    ]
    minimum_durations = [
        min(max_duration_ms, max(1, min_duration_ms, reading_duration))
        for reading_duration in reading_durations
    ]
    minimum_floor_durations = [min(max_duration_ms, min_duration_ms) for _ in chunks]

    if chunk_count > 1:
        max_gap_for_minimums = max(
            0,
            (span_ms - sum(minimum_durations)) // (chunk_count - 1),
        )
        gap_ms = min(max_gap_ms, max_gap_for_minimums)
    else:
        gap_ms = 0
    available_ms = span_ms - gap_ms * max(0, chunk_count - 1)

    def allocate_durations(
        total_ms: int,
        floors: list[int],
    ) -> list[int]:
        if total_ms < chunk_count:
            return [1] * chunk_count
        durations = [1] * chunk_count
        floor_total = sum(floors)
        if total_ms >= floor_total:
            durations = list(floors)
        remaining = max(0, total_ms - sum(durations))
        capacities = [max(0, max_duration_ms - duration) for duration in durations]
        weights = [max(1, ceil(config.character_count(chunk) * 2)) for chunk in chunks]
        while remaining and any(capacities):
            active = [index for index, capacity in enumerate(capacities) if capacity]
            weight_total = sum(weights[index] for index in active)
            allocations = {
                index: min(
                    capacities[index],
                    (remaining * weights[index]) // weight_total,
                )
                for index in active
            }
            allocated = sum(allocations.values())
            if not allocated:
                index = max(active, key=lambda value: (weights[value], -value))
                allocations[index] = 1
                allocated = 1
            for index, amount in allocations.items():
                durations[index] += amount
                capacities[index] -= amount
            remaining -= allocated
        return durations

    if available_ms >= chunk_count:
        if available_ms >= sum(minimum_durations):
            durations = allocate_durations(available_ms, minimum_durations)
        elif available_ms >= sum(minimum_floor_durations):
            durations = allocate_durations(available_ms, minimum_floor_durations)
        else:
            durations = allocate_durations(available_ms, [1] * chunk_count)
        sequential = True
    else:
        # There is no way to fit one positive millisecond per cue with the
        # requested gap inside this interval.  Keep each cue positive and
        # bounded, allowing overlap as the irreducible fallback.
        durations = [min(max_duration_ms, span_ms)] * chunk_count
        gap_ms = 0
        sequential = False

    cursor = start_ms
    output: list[SubtitleSegment] = []
    for _index, (chunk, duration_ms) in enumerate(zip(chunks, durations, strict=False)):
        if sequential:
            end = min(source_end_ms, cursor + duration_ms)
        else:
            end = min(source_end_ms, start_ms + duration_ms)
        end = max(cursor + 1, end)
        output.append(
            SubtitleSegment(
                index=0,
                start_ms=cursor,
                end_ms=end,
                text=wrap_subtitle_text(chunk, config),
                speaker=segment.speaker,
            )
        )
        if sequential:
            cursor = end + gap_ms
    return output


def _adjust_durations(
    segments: list[SubtitleSegment],
    config: SubtitleFinalizationConfig,
) -> list[SubtitleSegment]:
    # Source order can contain overlapping turns with backwards start times.
    # Order presentation events before considering available trailing space.
    segments = sorted(segments, key=lambda cue: cue.start_ms)
    adjusted: list[SubtitleSegment] = []
    for index, cue in enumerate(segments):
        next_start = segments[index + 1].start_ms if index + 1 < len(segments) else None
        visible_chars = config.character_count(cue.text)
        reading_duration = round((visible_chars / config.max_chars_per_second) * 1000)
        desired_duration = max(config.min_duration_ms, reading_duration)
        maximum_end = cue.start_ms + config.max_duration_ms
        base_end = min(max(cue.start_ms + 1, cue.end_ms), maximum_end)
        desired_end = min(max(base_end, cue.start_ms + desired_duration), maximum_end)
        if next_start is not None:
            gap_limited_end = next_start - config.min_gap_ms
            if gap_limited_end >= base_end:
                desired_end = min(desired_end, gap_limited_end)
            else:
                # Only added reading time is expendable. A following speaker
                # must not truncate speech already present in this interval.
                desired_end = base_end
        end = desired_end
        adjusted.append(
            SubtitleSegment(
                index=index + 1,
                start_ms=cue.start_ms,
                end_ms=end,
                text=cue.text,
                speaker=cue.speaker,
            )
        )
    return adjusted


def finalize_segments(
    segments: list[SubtitleSegment],
    config: SubtitleFinalizationConfig,
    *,
    preserve_timing: bool = False,
) -> list[SubtitleSegment]:
    output: list[SubtitleSegment] = []
    for segment in segments:
        for item in _split_segment(segment, config, preserve_timing=preserve_timing):
            next_start = item.start_ms
            next_end = (
                item.end_ms
                if preserve_timing
                else min(item.end_ms, next_start + config.max_duration_ms)
            )
            output.append(
                SubtitleSegment(
                    index=0,
                    start_ms=next_start,
                    end_ms=next_end,
                    text=item.text,
                    speaker=item.speaker,
                )
            )
    if preserve_timing:
        return [replace(cue, index=index) for index, cue in enumerate(output, start=1)]
    return _adjust_durations(output, config)


def finalize_srt_content(
    content: str,
    settings: dict[str, Any] | None = None,
    *,
    preserve_timing: bool = False,
) -> str:
    segments = parse_srt(content, infer_speakers=False)
    config = SubtitleFinalizationConfig.from_settings(
        settings, text=join_fragments(cue.text for cue in segments)
    )
    return compose_srt(finalize_segments(segments, config, preserve_timing=preserve_timing))


def diagnose_srt_content(
    content: str,
    settings: dict[str, Any] | None = None,
    *,
    detail_limit: int = 20,
) -> dict[str, Any]:
    """Count delivery-limit observations without changing cue composition.

    The parser normalizes nonpositive spans to 100 ms. Count these separately
    from the original timing lines so they cannot be mistaken for valid CPS.
    """
    from .srt_utils import parse_srt_timestamp

    cues = parse_srt(content, infer_speakers=False)
    config = SubtitleFinalizationConfig.from_settings(
        settings, text=join_fragments(cue.text for cue in cues)
    )
    invalid_ordinals: set[int] = set()
    accepted_ordinal = 0
    for block in re.split(r"\n\s*\n+", content.replace("\r\n", "\n").replace("\r", "\n")):
        # Parse each block with the same acceptance rules as the full parser.
        # Cue position, rather than normalized timestamps, distinguishes two
        # cues that collapse to the same span after duration repair.
        if not parse_srt(block, infer_speakers=False):
            continue
        block_lines = [line.rstrip() for line in block.splitlines() if line.strip()]
        timing = next(line for line in block_lines if "-->" in line)
        start, end = timing.split("-->", 1)
        try:
            start_ms, end_ms = parse_srt_timestamp(start), parse_srt_timestamp(end)
            if end_ms <= start_ms:
                invalid_ordinals.add(accepted_ordinal)
        except ValueError:
            pass
        accepted_ordinal += 1
    invalid_durations = len(invalid_ordinals)
    below_minimum_durations = 0
    above_maximum_durations = 0
    violating_lines = 0
    line_cues = 0
    speed_cues = 0
    max_lines_cues = 0
    maximum_line = 0.0
    maximum_cps = 0.0
    issues: list[dict[str, Any]] = []
    issue_count = 0
    overlapping_cues = 0
    overlaps: list[list[int]] = []
    previous_end_ms = 0
    previous_end_ordinal = 0
    detail_limit = max(0, min(detail_limit, 100))
    for ordinal, cue in enumerate(cues):
        reasons: list[str] = []
        lines = cue.text.splitlines()
        lengths = [config.character_count(line) for line in lines]
        excess = sum(length > config.max_chars_per_line for length in lengths)
        violating_lines += excess
        line_cues += bool(excess)
        max_lines_cues += len(lines) > config.max_lines
        if excess:
            reasons.append("line_length")
        if len(lines) > config.max_lines:
            reasons.append("line_count")
        if ordinal in invalid_ordinals:
            reasons.append("invalid_duration")
        if ordinal > 0 and cue.start_ms < previous_end_ms:
            overlapping_cues += 1
            reasons.append("overlap")
            if len(overlaps) < _OVERLAP_ROW_LIMIT:
                overlaps.append(
                    [
                        previous_end_ordinal or ordinal,
                        ordinal + 1,
                        # A cue nested inside an earlier span overlaps only up to
                        # its own end; the span end would overstate it.
                        min(previous_end_ms, cue.end_ms) - cue.start_ms,
                    ]
                )
        if cue.end_ms >= previous_end_ms:
            previous_end_ordinal = ordinal + 1
        previous_end_ms = max(previous_end_ms, cue.end_ms)
        maximum_line = max(maximum_line, *lengths) if lengths else maximum_line
        duration_ms = cue.end_ms - cue.start_ms
        cps = None
        if ordinal not in invalid_ordinals and duration_ms > 0:
            if duration_ms < config.min_duration_ms:
                below_minimum_durations += 1
                reasons.append("duration_below_minimum")
            if duration_ms > config.max_duration_ms:
                above_maximum_durations += 1
                reasons.append("duration_above_maximum")
            cps = config.character_count(cue.text) * 1000.0 / duration_ms
            maximum_cps = max(maximum_cps, cps)
            too_fast = (
                config.character_count(cue.text) * 1000 > config.max_chars_per_second * duration_ms
            )
            speed_cues += too_fast
            if too_fast:
                reasons.append("reading_speed")
        if reasons:
            issue_count += 1
            if len(issues) < detail_limit:
                issues.append(
                    {
                        "ordinal": ordinal + 1,
                        "start_ms": cue.start_ms,
                        "end_ms": cue.end_ms,
                        "cps": cps,
                        "reasons": reasons,
                    }
                )
    return {
        "cue_count": len(cues),
        "line_length_violating_cues": line_cues,
        "line_length_violating_lines": violating_lines,
        "reading_speed_violating_cues": speed_cues,
        "max_lines_violating_cues": max_lines_cues,
        "invalid_duration_cues": invalid_durations,
        "min_duration_violating_cues": below_minimum_durations,
        "max_duration_violating_cues": above_maximum_durations,
        "observed_max_units_per_line": maximum_line,
        "observed_max_cps": maximum_cps,
        "overlapping_cues": overlapping_cues,
        "overlaps": overlaps,
        "issues": issues,
        "issues_total": issue_count,
        "issues_truncated": issue_count > len(issues),
        "semantics": "display units; strict greater-than limits; millisecond cue duration",
    }


def _clamp_overlaps(
    segments: list[SubtitleSegment],
    config: SubtitleFinalizationConfig,
) -> tuple[list[SubtitleSegment], int, int]:
    """Trim overlapping cue ends to the next start minus the minimum gap.

    A cue that would fall below the minimum duration is left alone and counted
    as unresolved: an explicit export option must never invent a micro-cue.
    """

    min_gap_ms = max(0, int(config.min_gap_ms))
    min_duration_ms = max(1, int(config.min_duration_ms))
    output = list(segments)
    clamped = 0
    unresolved = 0
    for index in range(len(output) - 1):
        cue = output[index]
        next_start = output[index + 1].start_ms
        if cue.end_ms <= next_start:
            continue
        limit = next_start - min_gap_ms
        if limit - cue.start_ms >= min_duration_ms:
            output[index] = replace(cue, end_ms=limit)
            clamped += 1
        else:
            unresolved += 1
    return output, clamped, unresolved


def clamp_overlaps_enabled(settings: dict[str, Any] | None) -> bool:
    values = dict(settings or {})
    return bool(values.get("clamp_overlaps") or values.get("subtitle_clamp_overlaps"))


def clamp_cue_overlaps(
    content: str,
    settings: dict[str, Any] | None = None,
    *,
    exact: bool = False,
) -> tuple[str, int, int]:
    """Return overlap-clamped SRT content with the clamped and unresolved counts.

    ``exact`` keeps the text of approved captions to the letter.
    """

    segments = parse_exact_srt(content) if exact else parse_srt(content, infer_speakers=False)
    config = SubtitleFinalizationConfig.from_settings(
        settings, text=join_fragments(cue.text for cue in segments)
    )
    clamped_segments, clamped, unresolved = _clamp_overlaps(segments, config)
    if exact:
        # Nothing to change: the file stays as it is.
        clamped_content = compose_exact_srt(clamped_segments) if clamped else content
        return clamped_content, clamped, unresolved
    return compose_srt(clamped_segments), clamped, unresolved


def finalize_srt_file(
    source: str | Path,
    destination: str | Path,
    settings: dict[str, Any] | None = None,
    *,
    preserve_timing: bool = True,
    report: dict[str, int] | None = None,
    keep_captions: bool = False,
) -> str:
    """Lay out a subtitle file for delivery.

    ``keep_captions`` writes an approved file as it is, without reflowing or
    splitting; only overlap clamping, when asked for, still changes end times.
    """
    source_path, destination_path = Path(source), Path(destination)
    content = source_path.read_text(encoding="utf-8-sig")
    finalized = (
        content
        if keep_captions
        else finalize_srt_content(content, settings, preserve_timing=preserve_timing)
    )
    if not subtitle_text_integrity(content, finalized)["matches"]:
        raise ValueError(
            "Subtitle finalization failed text preservation verification: "
            + describe_text_difference(content, finalized)
        )
    if clamp_overlaps_enabled(settings):
        finalized, clamped, unresolved = clamp_cue_overlaps(
            finalized, settings, exact=keep_captions
        )
        if not subtitle_text_integrity(content, finalized)["matches"]:
            raise ValueError(
                "Subtitle overlap clamping failed text preservation verification: "
                + describe_text_difference(content, finalized)
            )
        if isinstance(report, dict):
            report["overlaps_clamped"] = clamped
            report["overlaps_unresolved"] = unresolved
    elif isinstance(report, dict):
        report.setdefault("overlaps_clamped", 0)
        report.setdefault("overlaps_unresolved", 0)
    destination_path.parent.mkdir(parents=True, exist_ok=True)
    destination_path.write_text(
        finalized,
        encoding="utf-8",
    )
    return str(destination_path)


def _sanitize_timed_words(words: list[_TimedWord]) -> list[_TimedWord]:
    """Repair implausible word spans without discarding the transcript.

    Some ASR backends attach the whole following silence to the preceding word.
    Keeping such a span (we have observed 16-second single words) defeats both
    maximum cue duration and silence detection.  The median-based cap is
    deliberately conservative. Unspaced CJK phrase-sized tokens retain their
    native envelope: they are not a single Western lexical word. A following
    word from the same speaker may
    bound the span; a different speaker can legitimately talk over it.
    """

    if not words:
        return []
    plausible = [
        word.end_ms - word.start_ms for word in words if 20 <= word.end_ms - word.start_ms <= 2000
    ]
    typical_duration = int(median(plausible)) if plausible else 160
    word_duration_cap = max(800, min(1600, typical_duration * 8))
    output: list[_TimedWord] = []
    previous_start = -1
    for index, word in enumerate(words):
        start = max(word.start_ms, previous_start)
        next_start = words[index + 1].start_ms if index + 1 < len(words) else None
        # Durations within the same range used to estimate normal speech are
        # already plausible. Only cap outliers, not ordinary sustained words.
        end = word.end_ms
        coarse_cjk_phrase = contains_cjk(word.text) and display_length(word.text) >= 8
        if end - start > 2000 and not coarse_cjk_phrase:
            end = start + word_duration_cap
        if (
            next_start is not None
            and next_start > start
            and words[index + 1].speaker == word.speaker
        ):
            end = min(end, next_start)
        end = max(start + 20, end)
        output.append(
            _TimedWord(
                index=index,
                text=word.text,
                start_ms=start,
                end_ms=end,
                speaker=word.speaker,
                source_segment_id=word.source_segment_id,
                canonical_ordinal=word.canonical_ordinal,
            )
        )
        previous_start = start
    return output


def _normalized_overlap_token(text: str) -> str:
    normalized = re.sub(r"[^\w]+", "", _clean_text(text).casefold())
    return normalized or _clean_text(text).casefold()


def _deduplicate_moss_overlap_words(words: list[_TimedWord]) -> list[_TimedWord]:
    """Remove only strong, time-aligned duplicated runs at MOSS chunk seams.

    MOSS-diarize emits independently decoded native turns. Older Pandrator
    defaults asked CrispASR for a three-second chunk overlap, but that backend
    has no token stream during chunk stitching, so the overlap could appear
    twice and even carry different local speaker IDs. Isolated repeated words
    can be real overlapping speech; this guard therefore requires either a
    substantial four-word run or a tightly time-aligned three-word run from
    different source segment IDs.
    """

    groups: dict[str, list[_TimedWord]] = {}
    for word in words:
        if word.source_segment_id:
            groups.setdefault(word.source_segment_id, []).append(word)
    group_items = sorted(
        groups.items(),
        key=lambda item: (
            min(word.start_ms for word in item[1]),
            max(word.end_ms for word in item[1]),
        ),
    )
    if len(group_items) < 2:
        return words

    dropped: set[int] = set()
    speaker_overrides: dict[int, str] = {}
    for left_position, (_left_id, left_words) in enumerate(group_items):
        left_start = min(word.start_ms for word in left_words)
        left_end = max(word.end_ms for word in left_words)
        left_tokens = [_normalized_overlap_token(word.text) for word in left_words]
        for _right_id, right_words in group_items[left_position + 1 :]:
            right_start = min(word.start_ms for word in right_words)
            right_end = max(word.end_ms for word in right_words)
            if right_start > left_end:
                break
            if min(left_end, right_end) - max(left_start, right_start) < 200:
                continue
            right_tokens = [_normalized_overlap_token(word.text) for word in right_words]
            matcher = SequenceMatcher(None, left_tokens, right_tokens, autojunk=False)
            for match in matcher.get_matching_blocks():
                visible_chars = sum(
                    len(right_words[match.b + offset].text) for offset in range(match.size)
                )
                offsets = [
                    abs(
                        left_words[match.a + offset].start_ms
                        - right_words[match.b + offset].start_ms
                    )
                    for offset in range(match.size)
                ]
                strong_long_run = (
                    match.size >= 4
                    and visible_chars >= 20
                    and sum(offset <= 1000 for offset in offsets) / match.size >= 0.75
                )
                strong_short_run = (
                    match.size >= 3
                    and visible_chars >= 12
                    and all(offset <= 400 for offset in offsets)
                )
                if not (strong_long_run or strong_short_run):
                    continue
                # The common MOSS failure is a suffix/prefix overlap where the
                # later turn continues with new words. Keep that later stream
                # and remove the earlier duplicate suffix so a speaker change
                # happens once, at the start of the repeated phrase. Other
                # duplicate shapes retain the earlier stream.
                suffix_prefix_overlap = match.a + match.size >= len(left_words) - 1 and match.b <= 1
                duplicate_words = left_words if suffix_prefix_overlap else right_words
                duplicate_start = match.a if suffix_prefix_overlap else match.b
                dropped.update(
                    id(duplicate_words[duplicate_start + offset]) for offset in range(match.size)
                )

                if suffix_prefix_overlap:
                    left_speaker = left_words[match.a].speaker
                    right_speaker = right_words[match.b].speaker
                    # A one- or two-word fragment immediately before a large
                    # duplicated suffix is usually a decoder omission, not a
                    # real one-word speaker turn. Carry it with the retained
                    # later stream unless a sentence boundary separates it.
                    prefix_tail = left_words[max(0, match.a - 2) : match.a]
                    if (
                        left_speaker
                        and right_speaker
                        and left_speaker != right_speaker
                        and 0 < match.a <= 2
                        and prefix_tail
                        and not any(
                            _last_syntactic_char(word.text) in _SENTENCE_END_CHARS
                            for word in prefix_tail
                        )
                    ):
                        speaker_overrides.update({id(word): right_speaker for word in prefix_tail})

    if not dropped:
        return words
    logger.warning(
        "Removed %d duplicated MOSS word(s) from time-aligned chunk seams.",
        len(dropped),
    )
    return [
        replace(word, speaker=speaker_overrides.get(id(word), word.speaker))
        for word in words
        if id(word) not in dropped
    ]


def _timed_words(
    payload: NormalizedTranscript | Any,
    *,
    canonical_ordinals: tuple[int, ...] | None = None,
) -> list[_TimedWord]:
    transcript = normalize_transcript(payload)
    occurrences = [
        (segment_index, word_index, word)
        for segment_index, segment in enumerate(transcript.segments)
        for word_index, word in enumerate(segment.words)
    ]
    canonical_order_by_occurrence = {
        (segment_index, word_index): ordinal
        for ordinal, (segment_index, word_index, _word) in enumerate(
            sorted(occurrences, key=lambda item: (item[2].start_ms, item[2].end_ms))
        )
    }
    if canonical_ordinals is not None and len(canonical_ordinals) != len(occurrences):
        raise ValueError("Canonical word ordinals must cover every input occurrence.")
    result: list[_TimedWord] = []
    flat_index = 0
    for segment_index, segment in enumerate(transcript.segments):
        for word_index, word in enumerate(segment.words):
            if canonical_ordinals is not None:
                canonical_ordinal = canonical_ordinals[flat_index]
            else:
                canonical_ordinal = canonical_order_by_occurrence[(segment_index, word_index)]
            result.append(
                _TimedWord(
                    index=len(result),
                    text=word.text,
                    start_ms=word.start_ms,
                    end_ms=word.end_ms,
                    speaker=word.speaker or segment.speaker,
                    source_segment_id=str(word.metadata.get("moss_segment_id") or ""),
                    canonical_ordinal=canonical_ordinal,
                )
            )
            flat_index += 1
    # Use chronological order only while comparing MOSS seam overlaps. Keep
    # the normalized source-order indexes as ownership and lexical authority.
    result.sort(key=lambda word: (word.start_ms, word.end_ms, word.index))
    result = _deduplicate_moss_overlap_words(result)
    result.sort(key=lambda word: word.index)
    return _sanitize_timed_words(result)


def subtitle_timing_words(transcript: NormalizedTranscript) -> tuple[TimedWord, ...]:
    """Expose the composer's derived timing view without changing ASR evidence.

    Canonical ordinals identify original occurrences even with overlapping
    speakers, source-order repairs, or MOSS seam deduplication.
    """
    originals = transcript.words
    return tuple(
        replace(
            originals[word.canonical_ordinal],
            text=word.text,
            start_ms=word.start_ms,
            end_ms=word.end_ms,
            speaker=word.speaker,
        )
        for word in _timed_words(transcript)
    )


def _source_text_and_spans(
    words: list[_TimedWord], language: str = ""
) -> tuple[str, list[_TimedWord]]:
    text = ""
    output: list[_TimedWord] = []
    for word in words:
        token = _clean_text(word.text)
        if not token:
            continue
        separator = word_separator(text, token, language)
        text += separator
        start = len(text)
        text += token
        output.append(
            _TimedWord(
                index=len(output),
                text=token,
                start_ms=word.start_ms,
                end_ms=word.end_ms,
                speaker=word.speaker,
                source_segment_id=word.source_segment_id,
                char_start=start,
                char_end=len(text),
                canonical_ordinal=word.canonical_ordinal,
            )
        )
    return text, output


def _cue_plain_text(words: list[_TimedWord], language: str = "") -> str:
    return join_words((item.text for item in words), language)


def _cue_text(words: list[_TimedWord], config: SubtitleFinalizationConfig) -> str:
    return wrap_subtitle_text(_cue_plain_text(words, config.language), config)


def _last_syntactic_char(text: str) -> str:
    cleaned = _clean_text(text).rstrip()
    while cleaned and cleaned[-1] in _TRAILING_MARKS:
        cleaned = cleaned[:-1].rstrip()
    return cleaned[-1] if cleaned else ""


def _normalized_lexeme(text: str) -> str:
    return _clean_text(text).strip(".,!?;:\"'()[]{}\u2018\u2019\u201c\u201d").casefold()


def _sat_boundary_probabilities(
    source_text: str,
    words: list[_TimedWord],
    threshold: float,
) -> list[float]:
    if len(words) < 2 or not source_text:
        return []
    return _sentence_boundary_scores(
        source_text,
        [
            (current.char_end - 1, following.char_start + 1)
            for current, following in pairwise(words)
        ],
        threshold,
    )


def _sentence_boundary_scores(
    source_text: str,
    spans: list[tuple[int, int]],
    threshold: float,
) -> list[float]:
    """Shared SaT evidence at candidate boundaries; scores do not force cuts."""
    try:
        prediction = sentence_segmenter.predict_boundaries(
            source_text,
            threshold=threshold,
        )
    except Exception as exc:  # noqa: BLE001 - optional model failures must retain the deterministic fallback
        logger.warning(
            "SaT boundary prediction failed; using deterministic boundary evidence: %s", exc
        )
        prediction = None
    if not prediction:
        return [0.0] * len(spans)

    raw_probabilities = prediction.get("probabilities")
    probabilities = list(raw_probabilities) if isinstance(raw_probabilities, (list, tuple)) else []
    raw_boundaries = prediction.get("boundaries")
    explicit: set[int] = set()
    boundary_values = raw_boundaries if isinstance(raw_boundaries, (list, tuple)) else []
    for value in boundary_values:
        boundary_index = value.get("index") if isinstance(value, dict) else value
        if isinstance(boundary_index, (int, float)):
            explicit.add(int(boundary_index))
    raw_threshold = prediction.get("threshold")
    predicted_threshold = (
        float(raw_threshold) if isinstance(raw_threshold, (int, float)) else threshold
    )
    effective_threshold = max(
        0.01,
        min(0.99, predicted_threshold),
    )
    output: list[float] = []
    for start, end in spans:
        left = max(0, start)
        right = min(len(probabilities), max(left + 1, end))
        probability = max((float(value) for value in probabilities[left:right]), default=0.0)
        is_explicit = any(left <= boundary < right for boundary in explicit)
        if probability < effective_threshold and not is_explicit:
            output.append(0.0)
            continue
        normalized = max(
            0.0,
            min(
                1.0,
                (probability - effective_threshold) / (1.0 - effective_threshold),
            ),
        )
        # Crossing the configured threshold is meaningful even if the raw
        # score only just clears it. This floor keeps threshold-selected SaT
        # boundaries competitive with punctuation without making them hard.
        output.append(max(0.20 if is_explicit else 0.0, normalized))
    return output


def _boundary_evidence(
    words: list[_TimedWord],
    probabilities: list[float],
    config: SubtitleFinalizationConfig,
) -> list[_BoundaryEvidence]:
    output: list[_BoundaryEvidence] = []
    for index, (current, following) in enumerate(pairwise(words)):
        last_char = _last_syntactic_char(current.text)
        following_lexeme = _normalized_lexeme(following.text)
        current_lexeme = _normalized_lexeme(current.text)
        gap_ms = max(0, following.start_ms - current.end_ms)
        output.append(
            _BoundaryEvidence(
                probability=probabilities[index] if index < len(probabilities) else 0.0,
                gap_ms=gap_ms,
                sentence_end=last_char in _SENTENCE_END_CHARS,
                punctuation=last_char in _CLAUSE_PUNCTUATION,
                clause_start=following_lexeme in _CLAUSE_STARTERS,
                speaker_change=current.speaker != following.speaker,
                hard_silence=gap_ms >= config.hard_gap_ms,
                weak_start=following_lexeme in _WEAK_CUE_STARTS,
                weak_end=current_lexeme in _WEAK_CUE_ENDS,
            )
        )
    return output


def _boundary_reward(evidence: _BoundaryEvidence, config: SubtitleFinalizationConfig) -> float:
    reward = 0.0
    if evidence.speaker_change:
        reward -= 120.0
    if evidence.hard_silence:
        reward -= 90.0
    if evidence.sentence_end:
        reward -= 74.0
    reward -= 50.0 * evidence.probability
    if evidence.punctuation:
        reward -= 20.0
    if evidence.clause_start:
        reward -= 9.0
    if evidence.gap_ms >= config.phrase_gap_ms:
        reward -= 34.0
    elif evidence.gap_ms >= 350:
        reward -= 15.0
    elif evidence.gap_ms >= 200:
        reward -= 6.0
    if evidence.weak_start:
        reward += 18.0
    if evidence.weak_end:
        reward += 20.0
    if not (
        evidence.speaker_change
        or evidence.hard_silence
        or evidence.sentence_end
        or evidence.punctuation
        or evidence.clause_start
        or evidence.probability >= 0.15
        or evidence.gap_ms >= 200
    ):
        reward += 14.0
    return reward


def _cue_cost(
    words: list[_TimedWord],
    start: int,
    end: int,
    text: str,
    evidence: list[_BoundaryEvidence],
    config: SubtitleFinalizationConfig,
) -> float:
    visible_chars = config.character_count(text)
    raw_duration = max(100, words[end - 1].end_ms - words[start].start_ms)
    if end < len(words):
        available_duration = max(
            raw_duration,
            words[end].start_ms - config.min_gap_ms - words[start].start_ms,
        )
    else:
        available_duration = raw_duration
    readable_duration = min(config.max_duration_ms, max(config.min_duration_ms, available_duration))
    cps = visible_chars / max(0.1, readable_duration / 1000.0)

    # A fixed cue cost avoids excessive fragmentation.  Short-cue penalties are
    # intentionally steep because the most visible failure mode is a dangling
    # article or sentence tail that could have remained with its neighbours.
    cost = 30.0
    short_scale = min(1.0, config.max_chars_per_line / 60.0)
    scoring_chars = visible_chars / short_scale
    if scoring_chars < 10:
        cost += 130.0 + (10 - scoring_chars) * 5.0
    elif scoring_chars < 20:
        cost += 20.0 + (20 - scoring_chars) * 1.5
    elif scoring_chars < 28:
        cost += (28 - scoring_chars) * 1.2

    target_chars = min(
        68 * short_scale, max(36 * short_scale, round(config.max_event_chars * 0.72))
    )
    if visible_chars > target_chars:
        cost += (visible_chars - target_chars) * 0.35
    if raw_duration < config.min_duration_ms:
        cost += (config.min_duration_ms - raw_duration) / 80.0
    if cps > config.max_chars_per_second:
        # Reading speed is a presentation warning, not a reason to chop one
        # fast-spoken phrase into several even less readable fragments.
        cost += ((cps - config.max_chars_per_second) ** 2) * 0.5

    first_lexeme = _normalized_lexeme(words[start].text)
    last_lexeme = _normalized_lexeme(words[end - 1].text)
    if start > 0 and first_lexeme in _WEAK_CUE_STARTS:
        cost += 16.0
    if end < len(words) and last_lexeme in _WEAK_CUE_ENDS:
        cost += 18.0

    if end < len(words):
        cost += _boundary_reward(evidence[end - 1], config)
    elif _last_syntactic_char(words[end - 1].text) in _SENTENCE_END_CHARS:
        cost -= 18.0
    return cost


def _compose_semantic_cues(
    words: list[_TimedWord],
    source_text: str,
    config: SubtitleFinalizationConfig,
) -> list[_ComposedCue]:
    if not words:
        return []
    probabilities = _sat_boundary_probabilities(
        source_text,
        words,
        config.sentence_boundary_threshold,
    )
    evidence = _boundary_evidence(words, probabilities, config)
    lexical_ends = (
        cjk_word_boundaries(source_text, config.language.split("-")[0])
        if config.language.split("-")[0] in {"ja", "zh"}
        else None
    )
    word_count = len(words)
    costs = [float("inf")] * (word_count + 1)
    previous: list[int | None] = [None] * (word_count + 1)
    costs[0] = 0.0

    for start in range(word_count):
        if costs[start] == float("inf"):
            continue
        for end in range(start + 1, word_count + 1):
            # Do not permit a cue to cross a speaker change or an unambiguous
            # long silence.  It may, of course, end immediately before either.
            crossed_boundary = end - 2
            if crossed_boundary >= start:
                crossed = evidence[crossed_boundary]
                if crossed.speaker_change or crossed.hard_silence:
                    break

            duration = words[end - 1].end_ms - words[start].start_ms
            text = _cue_plain_text(words[start:end], config.language)
            pathological_single_word = end == start + 1
            if duration > config.max_duration_ms and not pathological_single_word:
                break
            if not pathological_single_word and (
                config.character_count(text) > config.max_event_chars
                or not _fits_layout(text, config)
            ):
                break

            candidate_cost = costs[start] + _cue_cost(words, start, end, text, evidence, config)
            if (
                lexical_ends is not None
                and end < word_count
                and words[end - 1].char_end not in lexical_ends
            ):
                # ASR may label individual characters as words. Penalize a
                # display cut inside a lexical word without inventing acoustic
                # subword timestamps or changing canonical word ownership.
                candidate_cost += 120.0
            if candidate_cost < costs[end]:
                costs[end] = candidate_cost
                previous[end] = start

    if previous[word_count] is None:
        logger.warning(
            "Global subtitle composition found no valid path; using individual word cues"
        )
        return [
            _ComposedCue(
                SubtitleSegment(
                    0,
                    word.start_ms,
                    word.end_ms,
                    _cue_plain_text([word]),
                    word.speaker,
                ),
                (word.canonical_ordinal,) if word.canonical_ordinal >= 0 else (),
            )
            for word in words
        ]

    ranges: list[tuple[int, int]] = []
    cursor = word_count
    while cursor > 0:
        range_start = previous[cursor]
        if range_start is None:  # pragma: no cover - guarded by the valid final path above
            break
        ranges.append((range_start, cursor))
        cursor = range_start
    ranges.reverse()
    return [
        _ComposedCue(
            SubtitleSegment(
                index=index,
                start_ms=words[start].start_ms,
                end_ms=words[end - 1].end_ms,
                text=_cue_plain_text(words[start:end], config.language),
                speaker=words[start].speaker,
            ),
            tuple(
                word.canonical_ordinal for word in words[start:end] if word.canonical_ordinal >= 0
            ),
        )
        for index, (start, end) in enumerate(ranges, start=1)
    ]


def _coalesce_semantic_cues(
    cues: list[_ComposedCue],
    config: SubtitleFinalizationConfig,
) -> list[_ComposedCue]:
    """Join compact same-speaker fragments left by source cue punctuation.

    The DP uses punctuation as useful boundary evidence.  A source cue can
    nevertheless carry a misleading period, so this final semantic pass
    removes a short dangling fragment when all timing, speaker, capacity, and
    reading-speed invariants still hold.
    """

    coalesced: list[_ComposedCue] = []
    for cue in cues:
        if not coalesced:
            coalesced.append(cue)
            continue
        previous = coalesced[-1]
        gap_ms = cue.cue.start_ms - previous.cue.end_ms
        combined_text = join_words((previous.cue.text, cue.cue.text), config.language)
        combined_duration = cue.cue.end_ms - previous.cue.start_ms
        combined_cps = config.character_count(combined_text) / max(0.1, combined_duration / 1000.0)
        can_merge = (
            previous.cue.speaker == cue.cue.speaker
            and gap_ms >= 0
            and gap_ms < config.phrase_gap_ms
            and gap_ms < config.hard_gap_ms
            and combined_duration <= config.max_duration_ms
            and len(combined_text) <= config.max_event_chars
            and _fits_layout(combined_text, config)
            and combined_cps <= config.max_chars_per_second
        )
        if can_merge:
            coalesced[-1] = _ComposedCue(
                cue=SubtitleSegment(
                    index=0,
                    start_ms=previous.cue.start_ms,
                    end_ms=cue.cue.end_ms,
                    text=combined_text,
                    speaker=previous.cue.speaker,
                ),
                word_ordinals=(*previous.word_ordinals, *cue.word_ordinals),
            )
        else:
            coalesced.append(cue)
    return coalesced


def compose_transcript_segments_with_ownership(
    metadata_path_or_normalized_transcript: str | Path | NormalizedTranscript | Any,
    settings: dict[str, Any] | None = None,
) -> TranscriptCompositionResult:
    """Compose a normalized transcript into deterministic display cues.

    Word-timed runs are composed semantically across their original cue
    boundaries.  A source segment without words is a hard run boundary, but is
    retained as an ordinary finalized cue instead of disappearing from the
    published transcript.
    """

    transcript = (
        load_transcript(metadata_path_or_normalized_transcript)
        if isinstance(metadata_path_or_normalized_transcript, (str, Path))
        else normalize_transcript(metadata_path_or_normalized_transcript)
    )
    config = SubtitleFinalizationConfig.from_settings(
        settings,
        language=transcript.language or "auto",
        text=join_fragments(segment.text for segment in transcript.segments),
    )
    output: list[_ComposedCue] = []
    timed_run: list[tuple[int, TimedSegment]] = []

    canonical_occurrences = [
        (segment_index, word_index, word)
        for segment_index, segment in enumerate(transcript.segments)
        for word_index, word in enumerate(segment.words)
    ]
    canonical_ordinals = {
        (segment_index, word_index): ordinal
        for ordinal, (segment_index, word_index, _word) in enumerate(
            sorted(
                canonical_occurrences,
                key=lambda item: (item[2].start_ms, item[2].end_ms),
            )
        )
    }

    def flush_timed_run() -> None:
        nonlocal timed_run
        if not timed_run:
            return
        run_transcript = NormalizedTranscript(
            segments=tuple(segment for _segment_index, segment in timed_run),
            source_format=transcript.source_format,
            language=transcript.language,
            metadata=transcript.metadata,
        )
        run_word_ordinals = tuple(
            canonical_ordinals[(segment_index, word_index)]
            for segment_index, segment in timed_run
            for word_index, _word in enumerate(segment.words)
        )
        words = _timed_words(
            run_transcript,
            canonical_ordinals=run_word_ordinals,
        )
        if words:
            source_text, words = _source_text_and_spans(words, config.language)
            semantic_cues = _compose_semantic_cues(words, source_text, config)
            for item in _coalesce_semantic_cues(semantic_cues, config):
                if contains_cjk(item.cue.text) and (
                    not _fits_layout(item.cue.text, config)
                    or item.cue.end_ms - item.cue.start_ms > config.max_duration_ms
                ):
                    # Some ASR engines call a whole unspaced sentence a word.
                    # Split display timing only; retain the original acoustic
                    # word and give it one canonical owner, never fake subwords.
                    pieces = _split_segment(item.cue, config)
                    output.extend(
                        _ComposedCue(piece, item.word_ordinals if index == 0 else ())
                        for index, piece in enumerate(pieces)
                    )
                else:
                    output.append(item)
        timed_run = []

    for segment_index, segment in enumerate(transcript.segments):
        if segment.words:
            timed_run.append((segment_index, segment))
            continue
        flush_timed_run()
        output.extend(
            _ComposedCue(cue)
            for cue in _split_segment(
                SubtitleSegment(
                    0,
                    segment.start_ms,
                    segment.end_ms,
                    segment.text,
                    segment.speaker,
                ),
                config,
            )
        )
    flush_timed_run()

    # Keep composition order, which is source order. Sorting by start time
    # can move a cue whose first word was aligned a few ms early ahead of the
    # preceding speaker's interjection and reorder the text. Instead, a start
    # that would go backwards is held at the previous cue's start.
    ordered: list[_ComposedCue] = []
    previous_start: int | None = None
    for item in output:
        start = (
            item.cue.start_ms if previous_start is None else max(item.cue.start_ms, previous_start)
        )
        if start != item.cue.start_ms:
            item = _ComposedCue(
                replace(item.cue, start_ms=start, end_ms=max(item.cue.end_ms, start + 1)),
                item.word_ordinals,
            )
        ordered.append(item)
        previous_start = start
    adjusted = _adjust_durations([item.cue for item in ordered], config)
    # One subtitle track displays one cue at a time. Trim each cue end that
    # still overlaps the next cue after duration adjustment; starts and word
    # timings stay untouched because alignment and editing read them as
    # evidence. A cue that cannot shrink to the minimum duration is left as it
    # is and counted as unresolved.
    adjusted, overlaps_clamped, overlaps_unresolved = _clamp_overlaps(adjusted, config)
    final_segments: list[SubtitleSegment] = []
    word_segment_ordinals: dict[int, int] = {}
    for index, (item, cue) in enumerate(zip(ordered, adjusted, strict=False), start=1):
        final_cue = SubtitleSegment(
            index=index,
            start_ms=cue.start_ms,
            end_ms=cue.end_ms,
            text=wrap_subtitle_text(cue.text, config),
            speaker=cue.speaker,
        )
        final_segments.append(final_cue)
        for word_ordinal in item.word_ordinals:
            word_segment_ordinals[word_ordinal] = index - 1
    return TranscriptCompositionResult(
        final_segments,
        word_segment_ordinals,
        overlaps_clamped=overlaps_clamped,
        overlaps_unresolved=overlaps_unresolved,
    )


def compose_from_transcript_json(
    metadata_path: str | Path,
    settings: dict[str, Any] | None = None,
    *,
    report: dict[str, int] | None = None,
) -> str:
    """Compose one display track and, optionally, report its overlap counts."""

    composition = compose_transcript_segments_with_ownership(metadata_path, settings)
    if isinstance(report, dict):
        report["overlaps_clamped"] = composition.overlaps_clamped
        report["overlaps_unresolved"] = composition.overlaps_unresolved
    return compose_srt(composition.segments)
