"""Pure media-edit timeline primitives.

The functions in this module deliberately know nothing about audio/video
backends.  They operate on a half-open millisecond timeline and are intended
to be used by a revisioned, removal-only editor.
"""

from __future__ import annotations

import bisect
import itertools
import math
import re
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from difflib import SequenceMatcher
from typing import Literal, TypedDict

from .dubbing.srt_utils import clean_caption_markup
from .dubbing.subtitle_integrity import subtitle_text_integrity
from .dubbing.text_units import join_words
from .speaker_labels import normalize_speaker_label, speaker_label_candidate


def _validate_time(value: int, name: str) -> None:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")


def _validate_interval(start_ms: int, end_ms: int, *, name: str) -> None:
    _validate_time(start_ms, f"{name}.start_ms")
    _validate_time(end_ms, f"{name}.end_ms")
    if end_ms <= start_ms:
        raise ValueError(f"{name} must have end_ms greater than start_ms")


@dataclass(frozen=True)
class MediaWord:
    """A word and its half-open position on the source timeline."""

    text: str
    start_ms: int
    end_ms: int
    confidence: float | None = None

    def __post_init__(self) -> None:
        _validate_interval(self.start_ms, self.end_ms, name="MediaWord")
        if self.confidence is not None and not 0 <= self.confidence <= 1:
            raise ValueError("MediaWord.confidence must be between 0 and 1")


@dataclass(frozen=True)
class MediaCue:
    """A caption cue with optional aligned word-level timing."""

    id: str
    start_ms: int
    end_ms: int
    text: str
    speaker: str | None = None
    words: tuple[MediaWord, ...] = field(default_factory=tuple)
    timing_confidence: float | None = None
    timing_source: str = "caption"

    def __post_init__(self) -> None:
        _validate_interval(self.start_ms, self.end_ms, name="MediaCue")
        if not isinstance(self.id, str) or not self.id:
            raise ValueError("MediaCue.id must be a non-empty string")
        if not isinstance(self.text, str):
            raise TypeError("MediaCue.text must be a string")
        words = tuple(self.words)
        if any(not isinstance(word, MediaWord) for word in words):
            raise ValueError("MediaCue.words must contain MediaWord values")
        object.__setattr__(self, "words", words)
        if self.timing_confidence is not None and not 0 <= self.timing_confidence <= 1:
            raise ValueError("MediaCue.timing_confidence must be between 0 and 1")


@dataclass(frozen=True)
class KeepRange:
    """A retained half-open source interval."""

    id: str
    start_ms: int
    end_ms: int
    label: str | None = None

    def __post_init__(self) -> None:
        _validate_interval(self.start_ms, self.end_ms, name="KeepRange")
        if not isinstance(self.id, str) or not self.id:
            raise ValueError("KeepRange.id must be a non-empty string")


@dataclass(frozen=True)
class BoundaryEvidence:
    """Evidence used to explain an optional silence-based boundary refinement."""

    original_ms: int
    refined_ms: int
    confidence: float
    method: str
    warnings: tuple[str, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        _validate_time(self.original_ms, "BoundaryEvidence.original_ms")
        _validate_time(self.refined_ms, "BoundaryEvidence.refined_ms")
        if not 0 <= self.confidence <= 1:
            raise ValueError("BoundaryEvidence.confidence must be between 0 and 1")
        if not isinstance(self.method, str) or not self.method:
            raise ValueError("BoundaryEvidence.method must be a non-empty string")
        object.__setattr__(self, "warnings", tuple(self.warnings))


_TIMESTAMP_RE = re.compile(
    r"^(?:(?P<hours>\d+):)?(?P<minutes>\d{1,2}):"
    r"(?P<seconds>\d{2})(?:[.,](?P<millis>\d{1,3}))?$"
)
_TIMESTAMP_HMS_RE = re.compile(
    r"^(?P<hours>\d+):(?P<minutes>\d{2}):(?P<seconds>\d{2})"
    r"(?:[.,](?P<millis>\d{1,3}))?$"
)
_STYLE_TAG_RE = re.compile(r"</?[biu](?:\.[^<>\s]*)?(?:\s[^<>]*)?>", re.IGNORECASE)


def _parse_timestamp(value: str) -> int:
    """Parse SRT/VTT timestamps, including VTT's minute-only form."""

    value = value.strip().split()[0] if value.strip() else ""
    match = _TIMESTAMP_HMS_RE.fullmatch(value)
    if match is None:
        match = _TIMESTAMP_RE.fullmatch(value)
    if match is None:
        raise ValueError(f"Invalid caption timestamp: {value!r}")
    millis_text = match.group("millis") or "0"
    millis = int(millis_text.ljust(3, "0"))
    hours = int(match.group("hours") or 0)
    minutes = int(match.group("minutes"))
    seconds = int(match.group("seconds"))
    if seconds > 59 or minutes > 59:
        raise ValueError(f"Invalid caption timestamp: {value!r}")
    return hours * 3_600_000 + minutes * 60_000 + seconds * 1_000 + millis


def _parse_timing_line(line: str) -> tuple[int, int]:
    if "-->" not in line:
        raise ValueError("Caption block has no timing arrow")
    start_text, end_text = line.split("-->", 1)
    start_ms = _parse_timestamp(start_text)
    end_ms = _parse_timestamp(end_text)
    if end_ms <= start_ms:
        raise ValueError("Caption cue must end after it starts")
    return start_ms, end_ms


def _strip_caption_markup(payload_lines: Sequence[str]) -> tuple[str | None, str]:
    # Words are matched with what was heard, where italics are not. The marks come off
    # first: "&lt;b&gt;" is something the caption says.
    payload = _STYLE_TAG_RE.sub("", "\n".join(payload_lines).strip())
    speaker, payload = clean_caption_markup(payload)
    payload = re.sub(r"\s+", " ", payload).strip()
    return speaker, payload


def parse_caption_text(text: str) -> tuple[MediaCue, ...]:
    """Parse SRT or WebVTT content by inspecting its contents.

    Invalid/non-caption blocks are ignored once a valid caption format has
    been identified.  Completely empty or unrecognised input is rejected so
    callers cannot silently create an empty edit timeline.
    """

    if not isinstance(text, str):
        raise TypeError("Caption content must be text")
    normalized = text.replace("\ufeff", "").replace("\r\n", "\n").replace("\r", "\n")
    normalized = normalized.strip()
    if not normalized:
        raise ValueError("Caption content is empty")
    lines = normalized.split("\n")
    is_vtt = any(line.strip().upper().startswith("WEBVTT") for line in lines[:2])
    blocks = re.split(r"\n\s*\n+", normalized)
    parsed_cues: list[tuple[int, int, str | None, str]] = []
    for block in blocks:
        block_lines = [line.rstrip() for line in block.split("\n")]
        meaningful = [line.strip() for line in block_lines if line.strip()]
        if not meaningful:
            continue
        first_upper = meaningful[0].upper()
        if first_upper.startswith(("WEBVTT", "NOTE", "STYLE", "REGION")):
            continue
        timing_index = next(
            (index for index, line in enumerate(block_lines) if "-->" in line),
            -1,
        )
        if timing_index < 0:
            continue
        try:
            start_ms, end_ms = _parse_timing_line(block_lines[timing_index])
        except ValueError:
            continue
        speaker, cue_text = _strip_caption_markup(block_lines[timing_index + 1 :])
        if not cue_text:
            continue
        parsed_cues.append((start_ms, end_ms, speaker, cue_text))
    repeated_speakers: set[str] = set()
    candidate_counts: dict[str, int] = {}
    for _start_ms, _end_ms, speaker, cue_text in parsed_cues:
        if speaker is not None:
            continue
        candidate = speaker_label_candidate(cue_text)
        if candidate is not None:
            label, _payload = candidate
            key = label.casefold()
            candidate_counts[key] = candidate_counts.get(key, 0) + 1
    repeated_speakers.update(label for label, count in candidate_counts.items() if count >= 2)
    cues: list[MediaCue] = []
    for start_ms, end_ms, markup_speaker, cue_payload in parsed_cues:
        speaker = markup_speaker
        cue_text = cue_payload
        if speaker is None:
            speaker, cue_text = normalize_speaker_label(cue_payload, repeated_speakers)
        cues.append(
            MediaCue(
                id=f"cue-{len(cues) + 1:06d}",
                start_ms=start_ms,
                end_ms=end_ms,
                text=cue_text,
                speaker=speaker,
            )
        )
    if not cues:
        format_name = "WebVTT" if is_vtt else "SRT/caption"
        raise ValueError(f"No valid {format_name} cues found")
    return tuple(cues)


def _normalise_token(token: str) -> str:
    normalized = unicodedata.normalize("NFKC", token).casefold()
    return "".join(char for char in normalized if char.isalnum())


def _text_tokens(text: str) -> list[tuple[str, str]]:
    """Return caption token surfaces together with their match keys."""

    return [
        (raw, normalized)
        for raw in re.findall(r"\S+", text)
        if (normalized := _normalise_token(raw))
    ]


# Alignment deliberately has a bounded temporal search area.  Keeping the
# value here makes the safety boundary explicit while allowing callers that
# have a more precise timing contract to choose a different padding.
DEFAULT_ALIGNMENT_PADDING_MS = 2_000
MAX_ALIGNMENT_WORD_SPAN_MS = 5_000


def _interpolate_words(
    cue_tokens: Sequence[str],
    matches: dict[int, int],
    words: Sequence[MediaWord],
) -> tuple[MediaWord, ...]:
    matched_positions = sorted(matches)
    if len(matched_positions) < 2:
        position = matched_positions[0]
        return (replace(words[matches[position]], text=cue_tokens[position]),)
    by_token: dict[int, MediaWord] = {}
    for position in matched_positions:
        # The caption is authoritative for lexical surface text.  Keep ASR
        # timing/confidence, but do not let its casing or punctuation leak
        # into the edited transcript.
        by_token[position] = replace(words[matches[position]], text=cue_tokens[position])
    for left_position, right_position in itertools.pairwise(matched_positions):
        left_word = words[matches[left_position]]
        right_word = words[matches[right_position]]
        interior_positions = list(range(left_position + 1, right_position))
        if not interior_positions or right_word.start_ms < left_word.end_ms:
            continue
        gap = right_word.start_ms - left_word.end_ms
        slots = len(interior_positions) + 1
        for slot, token_position in enumerate(interior_positions, start=1):
            start_ms = left_word.end_ms + (gap * slot) // slots
            end_ms = left_word.end_ms + (gap * (slot + 1)) // slots
            if end_ms > start_ms:
                by_token[token_position] = MediaWord(
                    text=cue_tokens[token_position],
                    start_ms=start_ms,
                    end_ms=end_ms,
                )
    return tuple(by_token[position] for position in sorted(by_token))


def _joined_key_span(
    cue_key: str,
    candidate_positions: Sequence[int],
    external_words: Sequence[MediaWord],
) -> tuple[int, ...] | None:
    """Find one contiguous run of words whose joined key equals ``cue_key``.

    This works whether the recogniser returns one character per word, groups
    several characters into a word, or returns whole Latin words.
    """

    if not cue_key:
        return None
    keys = [_normalise_token(external_words[index].text) for index in candidate_positions]
    for start in range(len(keys)):
        joined = ""
        for offset in range(start, len(keys)):
            joined += keys[offset]
            if joined == cue_key:
                return tuple(candidate_positions[start : offset + 1])
            if not cue_key.startswith(joined):
                break
    return None


def _cue_word_surfaces(cue_text: str, word_texts: Sequence[str]) -> tuple[str, ...]:
    """Distribute the cue's own characters over ASR words by normalized length."""

    keys = [_normalise_token(text) for text in word_texts]
    if not keys or sum(len(key) for key in keys) != len(_normalise_token(cue_text)):
        return tuple(word_texts)
    surfaces: list[str] = []
    cursor = 0
    for index, key in enumerate(keys):
        start = cursor
        remaining = len(key)
        while cursor < len(cue_text) and remaining > 0:
            remaining -= len(_normalise_token(cue_text[cursor]))
            cursor += 1
        if remaining < 0:
            # One sign of the caption was heard as several words ("㍿").
            return tuple(word_texts)
        if index < len(keys) - 1:
            trail = cursor
            while trail < len(cue_text) and not _normalise_token(cue_text[trail]):
                trail += 1
            if trail < len(cue_text):
                cursor = trail
        else:
            cursor = len(cue_text)
        surfaces.append(cue_text[start:cursor].strip() or word_texts[index])
    return tuple(surfaces)


def align_cues_to_words(
    cues: Sequence[MediaCue],
    words: Sequence[MediaWord],
    *,
    padding_ms: int = DEFAULT_ALIGNMENT_PADDING_MS,
) -> tuple[MediaCue, ...]:
    """Align caption text to cue-local, monotonic ASR word matches.

    ASR words are evidence only when their complete spans fit inside the
    caption cue's original interval plus ``padding_ms``. Matching restarts
    for every cue so a failed cue cannot move a global lexical cursor past
    words that belong to a later cue; overlapping cues may therefore reuse
    the same evidence. Spaced cues match token by token first, then by the
    joined normalized key of the whole cue, which also covers unspaced
    Chinese and Japanese captions.
    """

    if not cues:
        return ()
    _validate_time(padding_ms, "padding_ms")
    external_words = tuple(words)
    start_order = sorted(
        range(len(external_words)),
        key=lambda index: (
            external_words[index].start_ms,
            external_words[index].end_ms,
            index,
        ),
    )
    ordered_starts = [external_words[index].start_ms for index in start_order]
    aligned_cues: list[MediaCue] = []
    for cue in cues:
        cue_token_pairs = _text_tokens(cue.text)
        cue_tokens = [surface for surface, _normalized in cue_token_pairs]
        cue_match_tokens = [normalized for _surface, normalized in cue_token_pairs]
        window_start = max(0, cue.start_ms - padding_ms)
        window_end = cue.end_ms + padding_ms
        low = bisect.bisect_left(ordered_starts, window_start)
        high = bisect.bisect_right(ordered_starts, window_end)
        candidate_positions = sorted(
            index
            for index in start_order[low:high]
            if external_words[index].end_ms - external_words[index].start_ms
            <= MAX_ALIGNMENT_WORD_SPAN_MS
            and external_words[index].end_ms <= window_end
        )
        positions_by_token: dict[str, list[int]] = {}
        for word_index in candidate_positions:
            token = _normalise_token(external_words[word_index].text)
            if token:
                positions_by_token.setdefault(token, []).append(word_index)
        matches: dict[int, int] = {}
        search_index = candidate_positions[0] if candidate_positions else 0
        for token_index, _cue_token in enumerate(cue_tokens):
            positions = positions_by_token.get(cue_match_tokens[token_index], ())
            match_index = next(
                (position for position in positions if position >= search_index),
                None,
            )
            if match_index is None:
                continue
            matches[token_index] = match_index
            search_index = match_index + 1
        confidence = len(matches) / max(1, len(cue_tokens))
        accepts_alignment = bool(matches) and (len(cue_tokens) == 1 or confidence > 0.5)
        joined_span: tuple[int, ...] | None = None
        if not accepts_alignment:
            joined_span = _joined_key_span(
                "".join(cue_match_tokens), candidate_positions, external_words
            )
        if not accepts_alignment and joined_span is None:
            aligned_cues.append(
                replace(
                    cue,
                    words=(),
                    timing_confidence=0.0,
                    timing_source="caption",
                )
            )
            continue
        if joined_span is not None:
            heard = [external_words[index].text for index in joined_span]
            surfaces = (
                tuple(cue_tokens)
                if [_normalise_token(text) for text in heard] == cue_match_tokens
                else _cue_word_surfaces(cue.text, heard)
            )
            matched_words = tuple(
                replace(external_words[index], text=surface)
                for index, surface in zip(joined_span, surfaces, strict=True)
            )
            if len(joined_span) == len(cue_tokens):
                matches = dict(enumerate(joined_span))
                confidence = 1.0
            else:
                matches = {0: joined_span[0]}
                confidence = 1.0
        else:
            matched_words = _interpolate_words(cue_tokens, matches, external_words)
        if not matched_words or any(
            word.start_ms < window_start
            or word.end_ms > window_end
            or word.end_ms - word.start_ms > MAX_ALIGNMENT_WORD_SPAN_MS
            for word in matched_words
        ):
            aligned_cues.append(
                replace(
                    cue,
                    words=(),
                    timing_confidence=0.0,
                    timing_source="caption",
                )
            )
            continue
        first_word = external_words[min(matches.values())]
        last_word = external_words[max(matches.values())]
        first_token_matched = 0 in matches
        final_token_matched = (len(cue_tokens) - 1) in matches
        if joined_span is not None:
            first_word = external_words[joined_span[0]]
            last_word = external_words[joined_span[-1]]
            first_token_matched = True
            final_token_matched = True
        chosen_start = cue.start_ms
        chosen_end = cue.end_ms
        if first_token_matched and abs(first_word.start_ms - cue.start_ms) <= padding_ms:
            chosen_start = first_word.start_ms
        if final_token_matched and abs(last_word.end_ms - cue.end_ms) <= padding_ms:
            chosen_end = last_word.end_ms
        if chosen_end <= chosen_start or any(
            word.start_ms < chosen_start or word.end_ms > chosen_end for word in matched_words
        ):
            aligned_cues.append(
                replace(
                    cue,
                    words=(),
                    timing_confidence=0.0,
                    timing_source="caption",
                )
            )
            continue
        aligned_cues.append(
            replace(
                cue,
                start_ms=chosen_start,
                end_ms=chosen_end,
                words=matched_words,
                timing_confidence=max(0.0, min(1.0, confidence)),
                timing_source="asr_alignment",
            )
        )
    return tuple(aligned_cues)


def media_cues_to_transcript(
    cues: Sequence[MediaCue],
    *,
    language: str = "",
    source_format: str = "media_edit",
    metadata: dict[str, object] | None = None,
) -> dict[str, object]:
    """Serialize media-edit cues to the canonical transcript JSON shape.

    Cue text and speaker labels are authoritative.  Word timing and confidence
    remain evidence attached to those cue-owned lexical surfaces.
    """

    segments: list[dict[str, object]] = []
    for cue in cues:
        timing_metadata = {
            "timing_source": cue.timing_source,
            "timing_confidence": cue.timing_confidence,
        }
        words = [
            {
                "text": word.text,
                "start_ms": word.start_ms,
                "end_ms": word.end_ms,
                "speaker": cue.speaker or None,
                "confidence": word.confidence,
                "metadata": {
                    "source_cue_id": cue.id,
                    "timing_source": cue.timing_source,
                },
            }
            for word in cue.words
        ]
        segments.append(
            {
                "id": cue.id,
                "start_ms": cue.start_ms,
                "end_ms": cue.end_ms,
                "speaker": cue.speaker or None,
                "text": cue.text,
                "metadata": timing_metadata,
                "words": words,
            }
        )
    return {
        "schema": "pandrator.transcript.v1",
        "source_format": source_format,
        "language": language,
        "metadata": dict(metadata or {}),
        "segments": segments,
    }


def _merge_labels(labels: Sequence[str | None]) -> str | None:
    values: list[str] = []
    for label in labels:
        cleaned = label.strip() if label else ""
        if cleaned and cleaned not in values:
            values.append(cleaned)
    return " / ".join(values) if values else None


def normalize_keep_ranges(
    ranges: Sequence[KeepRange],
    duration_ms: int,
    *,
    merge_gap_ms: int = 0,
) -> tuple[KeepRange, ...]:
    """Clamp, sort, merge, and deterministically identify retained ranges."""

    _validate_time(duration_ms, "duration_ms")
    if duration_ms <= 0:
        raise ValueError("duration_ms must be greater than zero")
    _validate_time(merge_gap_ms, "merge_gap_ms")
    clamped: list[tuple[int, int, str | None, int]] = []
    for source_index, item in enumerate(ranges):
        if not isinstance(item, KeepRange):
            raise TypeError("ranges must contain KeepRange values")
        start_ms = min(duration_ms, max(0, item.start_ms))
        end_ms = min(duration_ms, max(0, item.end_ms))
        if end_ms <= start_ms:
            continue
        clamped.append((start_ms, end_ms, item.label, source_index))
    if not clamped:
        raise ValueError("No retained range remains after clamping")
    clamped.sort(key=lambda item: (item[0], item[1], item[3]))
    merged: list[tuple[int, int, list[str | None]]] = []
    for start_ms, end_ms, label, _source_index in clamped:
        if not merged or start_ms > merged[-1][1] + merge_gap_ms:
            merged.append((start_ms, end_ms, [label]))
            continue
        old_start, old_end, labels = merged[-1]
        merged[-1] = (old_start, max(old_end, end_ms), [*labels, label])
    return tuple(
        KeepRange(
            id=f"keep-{index:06d}",
            start_ms=start_ms,
            end_ms=end_ms,
            label=_merge_labels(labels),
        )
        for index, (start_ms, end_ms, labels) in enumerate(merged, start=1)
    )


def snap_keep_ranges_to_frames(
    ranges: Sequence[KeepRange], frame_rate: float
) -> tuple[KeepRange, ...]:
    """Snap range boundaries to the frame grid of ``frame_rate``.

    Video ``trim`` selects whole frames while audio ``atrim`` cuts at exact
    milliseconds. Leaving the boundaries unsnapped makes each concat part as
    long as its longer stream, so the rendered picture grows against its
    subtitles by up to a frame at every cut. Snapping both boundaries of every
    range to the nearest frame keeps each part on the frame grid without gaps
    or overlaps, and shifts a cut by at most one frame across its two ends.
    """

    if not math.isfinite(frame_rate) or frame_rate <= 0:
        raise ValueError("frame_rate must be positive and finite")
    frame_ms = 1000.0 / frame_rate
    snapped: list[KeepRange] = []
    cursor = 0.0
    for item in ranges:
        start = max(round(item.start_ms / frame_ms) * frame_ms, cursor)
        end = max(round(item.end_ms / frame_ms) * frame_ms, start + frame_ms)
        snapped.append(
            KeepRange(
                item.id,
                int(round(start)),
                int(round(end)),
                item.label,
            )
        )
        cursor = end
    return tuple(snapped)


def keep_ranges_from_cuts(
    cuts: Sequence[tuple[int, int]],
    duration_ms: int,
    *,
    minimum_keep_ms: int = 1,
) -> tuple[KeepRange, ...]:
    """Return the complement of clamped, merged removal intervals."""

    _validate_time(duration_ms, "duration_ms")
    if duration_ms <= 0:
        raise ValueError("duration_ms must be greater than zero")
    _validate_time(minimum_keep_ms, "minimum_keep_ms")
    if minimum_keep_ms <= 0:
        raise ValueError("minimum_keep_ms must be greater than zero")
    normalized_cuts: list[tuple[int, int]] = []
    for cut in cuts:
        if len(cut) != 2:
            raise ValueError("Each cut must contain start and end milliseconds")
        start_ms, end_ms = cut
        if (
            not isinstance(start_ms, int)
            or isinstance(start_ms, bool)
            or not isinstance(end_ms, int)
            or isinstance(end_ms, bool)
        ):
            raise TypeError("cut endpoints must be integers")
        start_ms = min(duration_ms, max(0, start_ms))
        end_ms = min(duration_ms, max(0, end_ms))
        if end_ms <= start_ms:
            continue
        normalized_cuts.append((start_ms, end_ms))
    if not normalized_cuts:
        return (KeepRange("keep-000001", 0, duration_ms),)
    normalized_cuts.sort()
    merged_cuts: list[tuple[int, int]] = []
    for start_ms, end_ms in normalized_cuts:
        if not merged_cuts or start_ms > merged_cuts[-1][1]:
            merged_cuts.append((start_ms, end_ms))
        else:
            merged_cuts[-1] = (merged_cuts[-1][0], max(merged_cuts[-1][1], end_ms))
    complements: list[KeepRange] = []
    cursor = 0
    for cut_start, cut_end in merged_cuts:
        if cut_start - cursor >= minimum_keep_ms:
            complements.append(KeepRange("pending", cursor, cut_start))
        cursor = max(cursor, cut_end)
    if duration_ms - cursor >= minimum_keep_ms:
        complements.append(KeepRange("pending", cursor, duration_ms))
    return tuple(
        KeepRange(f"keep-{index:06d}", item.start_ms, item.end_ms)
        for index, item in enumerate(complements, start=1)
    )


def _coalesce_ranges(ranges: Sequence[KeepRange]) -> tuple[KeepRange, ...]:
    ordered = sorted(ranges, key=lambda item: (item.start_ms, item.end_ms, item.id))
    result: list[KeepRange] = []
    for item in ordered:
        if not result or item.start_ms > result[-1].end_ms:
            result.append(item)
        else:
            current = result[-1]
            result[-1] = KeepRange(
                current.id,
                current.start_ms,
                max(current.end_ms, item.end_ms),
                _merge_labels((current.label, item.label)),
            )
    return tuple(result)


class MediaCueWordCoverage(TypedDict):
    status: Literal["complete", "partial", "unavailable"]
    missing_text: str
    missing_text_truncated: bool


def media_cue_word_coverage(cue: MediaCue) -> MediaCueWordCoverage:
    """Check whether word surfaces preserve the full cue under export semantics."""
    word_text = join_words(word.text for word in cue.words)
    if cue.words and word_text == cue.text:
        return {"status": "complete", "missing_text": "", "missing_text_truncated": False}

    def comparable(text: str) -> str:
        # English joins 's to the word before it and Dutch does not, and older
        # cues have every such word joined: none of that is missing text.
        return caption_to_srt((replace(cue, text=re.sub(r"\s+(?=['’]\w)", "", text)),))

    if (
        cue.words
        and subtitle_text_integrity(comparable(cue.text), comparable(word_text))["matches"]
    ):
        return {"status": "complete", "missing_text": "", "missing_text_truncated": False}
    # Detail is diagnostic only; the independent integrity guard above decides
    # coverage. Bound both comparison work and the returned excerpt.
    source, target = cue.text[:4096], word_text[:4096]
    missing = " ".join(
        source[start:end]
        for operation, start, end, _left, _right in SequenceMatcher(
            None, source, target, autojunk=False
        ).get_opcodes()
        if operation in {"delete", "replace"}
    ).strip()
    return {
        "status": "partial" if cue.words else "unavailable",
        "missing_text": missing[:256],
        "missing_text_truncated": len(missing) > 256 or len(cue.text) > 4096,
    }


def media_word_coverage_summary(
    cues: Sequence[MediaCue], incomplete_ids: set[str] | None = None
) -> dict[str, object]:
    """Return bounded, read-only coverage evidence for a prepared timeline.

    ``incomplete_ids`` receives the ID of every cue that is not complete.
    """
    counts = {"complete": 0, "partial": 0, "unavailable": 0}
    issues: list[dict[str, object]] = []
    partial_cues: list[dict[str, object]] = []
    for cue in cues:
        coverage = media_cue_word_coverage(cue)
        counts[coverage["status"]] += 1
        if coverage["status"] == "complete":
            continue
        if incomplete_ids is not None:
            incomplete_ids.add(cue.id)
        detail: dict[str, object] = {"cue_id": cue.id[:160], **coverage}
        if len(issues) < 20:
            issues.append(detail)
        if coverage["status"] == "partial" and len(partial_cues) < 20:
            partial_cues.append(detail)
    issues_total = counts["partial"] + counts["unavailable"]
    return {
        **counts,
        "partial_cues": partial_cues,
        "issues": issues,
        "issues_total": issues_total,
        "truncated": issues_total > len(issues),
    }


class MediaEditWordCoverageError(ValueError):
    """A retained-range boundary needs unavailable complete word timing."""

    def __init__(self, cues: Sequence[MediaCue]) -> None:
        self.details = media_word_coverage_summary(cues)
        super().__init__(
            "A retained-range boundary cuts inside a cue without complete word "
            "timing. Keep or remove the whole cue, or obtain complete aligned "
            "word timing before rendering."
        )


def validate_retime_word_coverage(
    cues: Sequence[MediaCue], keep_ranges: Sequence[KeepRange]
) -> None:
    """Reject interior cuts into incomplete cues; whole-cue removal is safe."""
    ranges = _coalesce_ranges(keep_ranges)
    incomplete = [
        cue
        for cue in cues
        if any(
            cue.start_ms < edge < cue.end_ms
            for item in ranges
            for edge in (item.start_ms, item.end_ms)
        )
        and media_cue_word_coverage(cue)["status"] != "complete"
    ]
    if incomplete:
        raise MediaEditWordCoverageError(incomplete)


def _placed(cut_start: int, length: float, base: float) -> Callable[[int], int]:
    """Where a moment of the recording is once the cuts are made."""
    return lambda moment: round(base + min(max(moment - cut_start, 0), length))


def _at_least_a_moment(start: int, end: int, low: int, high: int) -> tuple[int, int]:
    """The span with a length of its own, inside ``low`` to ``high`` where that has room."""
    if end > start:
        return start, end
    start = max(low, min(start, high - 1))
    return start, start + 1


def retime_cues(
    cues: Sequence[MediaCue],
    keep_ranges: Sequence[KeepRange],
    *,
    frame_rate: float | None = None,
) -> tuple[MediaCue, ...]:
    """Map cue portions from source time into the contiguous kept timeline.

    What stays is decided by ``keep_ranges`` as the person set them. With a
    ``frame_rate`` its place is taken from the whole frames the picture is cut at:
    300 cuts of 400 ms at 29.97 frames a second are 120 ms longer than their sum.
    """

    ranges = _coalesce_ranges(tuple(keep_ranges))
    validate_retime_word_coverage(cues, ranges)
    if not ranges:
        return ()
    frame_ms = 1000.0 / frame_rate if frame_rate else 0.0
    cuts = snap_keep_ranges_to_frames(ranges, frame_rate) if frame_rate else ranges
    output_bases: list[tuple[KeepRange, Callable[[int], int], int, int]] = []
    output_cursor = 0.0
    for item, cut in zip(ranges, cuts, strict=True):
        length: float = cut.end_ms - cut.start_ms
        if frame_ms:
            length = round(length / frame_ms) * frame_ms
        output_bases.append(
            (
                item,
                _placed(cut.start_ms, length, output_cursor),
                round(output_cursor),
                round(output_cursor + length),
            )
        )
        output_cursor += length

    result: list[MediaCue] = []
    for cue in cues:
        complete = media_cue_word_coverage(cue)["status"] == "complete"
        intersections: list[tuple[Callable[[int], int], int, int, int, int]] = []
        for item, placed, low, high in output_bases:
            start_ms = max(cue.start_ms, item.start_ms)
            end_ms = min(cue.end_ms, item.end_ms)
            if end_ms > start_ms:
                intersections.append((placed, low, high, start_ms, end_ms))
        if not intersections:
            continue
        multi_part = len(intersections) > 1
        for part_index, (placed, low, high, part_start, part_end) in enumerate(
            intersections, start=1
        ):
            new_start, new_end = _at_least_a_moment(placed(part_start), placed(part_end), low, high)
            spans = (
                (
                    word,
                    _at_least_a_moment(
                        placed(max(word.start_ms, part_start)),
                        placed(min(word.end_ms, part_end)),
                        new_start,
                        new_end,
                    ),
                )
                for word in (cue.words if complete else ())
                if word.end_ms > part_start and word.start_ms < part_end
            )
            selected_words = tuple(
                replace(word, start_ms=start_ms, end_ms=end_ms)
                for word, (start_ms, end_ms) in spans
            )
            if complete and not selected_words:
                continue
            if selected_words:
                piece_text = (
                    cue.text
                    if len(selected_words) == len(cue.words)
                    else join_words(word.text for word in selected_words)
                )
            else:
                piece_text = cue.text
            piece_id = f"{cue.id}-part-{part_index:03d}" if multi_part else cue.id
            result.append(
                replace(
                    cue,
                    id=piece_id,
                    start_ms=new_start,
                    end_ms=new_end,
                    text=piece_text,
                    words=selected_words,
                    timing_source=cue.timing_source if complete else "caption",
                    timing_confidence=cue.timing_confidence if complete else None,
                )
            )
    return tuple(result)


def _word_gaps(words: Sequence[MediaWord]) -> list[tuple[int, int]]:
    ordered = sorted(words, key=lambda word: (word.start_ms, word.end_ms))
    return [
        (left.end_ms, right.start_ms)
        for left, right in itertools.pairwise(ordered)
        if right.start_ms > left.end_ms
    ]


def refine_boundary(
    boundary_ms: int,
    words: Sequence[MediaWord],
    *,
    side: Literal["start", "end"],
    search_ms: int = 1500,
    preroll_ms: int = 120,
    min_silence_ms: int = 80,
) -> BoundaryEvidence:
    """Refine a cut boundary using nearby word gaps, never energy/VAD."""

    _validate_time(search_ms, "search_ms")
    _validate_time(preroll_ms, "preroll_ms")
    _validate_time(min_silence_ms, "min_silence_ms")
    if side not in {"start", "end"}:
        raise ValueError("side must be 'start' or 'end'")
    if not isinstance(boundary_ms, int) or isinstance(boundary_ms, bool):
        raise TypeError("boundary_ms must be an integer")
    original = max(0, boundary_ms)
    ordered_words = tuple(sorted(words, key=lambda word: (word.start_ms, word.end_ms)))
    for word in ordered_words:
        if word.start_ms < boundary_ms < word.end_ms:
            edge = word.start_ms if side == "start" else word.end_ms
            return BoundaryEvidence(
                original,
                edge,
                0.25,
                "word_edge",
                ("boundary fell inside a word; moved to its edge",),
            )
    candidates: list[tuple[int, int]] = []
    for gap_start, gap_end in _word_gaps(ordered_words):
        if gap_end - gap_start < min_silence_ms:
            continue
        if side == "start":
            if gap_start > boundary_ms:
                continue
            candidate = gap_end - min(preroll_ms, max(1, (gap_end - gap_start) // 2))
        else:
            if gap_end < boundary_ms:
                continue
            candidate = gap_start + min(preroll_ms, max(1, (gap_end - gap_start) // 2))
        if abs(candidate - boundary_ms) <= search_ms and gap_start <= candidate <= gap_end:
            candidates.append((abs(candidate - boundary_ms), candidate))
    if not candidates:
        return BoundaryEvidence(
            original,
            original,
            0.0,
            "original",
            ("no unambiguous silence gap near boundary",),
        )
    candidates.sort()
    distance, refined = candidates[0]
    confidence = max(0.5, 1.0 - distance / max(1, search_ms * 2))
    return BoundaryEvidence(
        original,
        refined,
        min(1.0, confidence),
        f"word_gap_{side}",
    )


def _format_srt_timestamp(milliseconds: int) -> str:
    total = max(0, milliseconds)
    hours, remainder = divmod(total, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    seconds, millis = divmod(remainder, 1_000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def caption_to_srt(cues: Sequence[MediaCue]) -> str:
    """Serialize clean cue text as standards-compliant SRT.

    Speaker identity remains structured Pandrator metadata; it is deliberately
    not baked back into the subtitle text.
    """

    blocks: list[str] = []
    for output_index, cue in enumerate((cue for cue in cues if cue.text.strip()), start=1):
        text = cue.text.strip()
        blocks.append(
            "\n".join(
                (
                    str(output_index),
                    (
                        f"{_format_srt_timestamp(cue.start_ms)} --> "
                        f"{_format_srt_timestamp(cue.end_ms)}"
                    ),
                    text,
                )
            )
        )
    return "\n\n".join(blocks) + ("\n" if blocks else "")
