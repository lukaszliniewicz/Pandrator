"""Deterministic cue-boundary selection for early voiceover repair.

The repair pass deliberately consumes only complete, trusted provenance cues.
It does not infer a split inside a cue: a result is returned only when both
text layers and their source mappings are internally consistent.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, TypeGuard

from .natural_boundaries import (
    MIN_NATURAL_FRAGMENT_CHARS,
    classify_boundary,
    period_is_non_boundary,
    resolve_speech_language,
    starts_with_safe_conjunction,
    strip_closing_marks,
)


@dataclass(frozen=True)
class RepairBoundary:
    """A source-cue boundary that is safe to use for one repair split."""

    display_cursor: int
    speech_cursor: int
    start_ms: int
    boundary_ms: int
    end_ms: int
    estimated_advance_ms: int


@dataclass(frozen=True)
class _SourceCue:
    reference: int | str
    start_ms: int
    end_ms: int
    display_text: str
    speech_text: str
    display_span: tuple[int, int]
    speech_span: tuple[int, int]


# Words this far ahead of their subtitle pass unnoticed: among places that keep
# every subtitle within it, the most natural one wins, not the best timed.
UNNOTICED_LEAD_MS = 1500
# What a less natural place must gain over a better one, per step between a
# finished sentence, a clause, a comma and a conjunction without a mark.
NATURAL_PAUSE_WORTH_MS = 1000

_BOUNDARY_PUNCTUATION = set(".!?;:,。！？；：，—")


def _is_integer(value: Any) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _normalise_whitespace(value: str) -> str:
    return " ".join(value.split())


def _is_whitespace(value: str) -> bool:
    return not value.strip()


def _read_span(value: Any, text_length: int) -> tuple[int, int] | None:
    if not isinstance(value, (list, tuple)) or len(value) != 1:
        return None
    pair = value[0]
    if not isinstance(pair, (list, tuple)) or len(pair) != 2:
        return None
    start, end = pair
    if not _is_integer(start) or not _is_integer(end):
        return None
    if start < 0 or end <= start or end > text_length:
        return None
    return start, end


def _validate_text_spans(
    text: str,
    spans: list[tuple[int, int]],
    cue_texts: list[str],
) -> bool:
    """Validate complete, non-overlapping coverage by one span per cue."""

    previous_end = 0
    for (start, end), cue_text in zip(spans, cue_texts, strict=True):
        if start < previous_end:
            return False
        if not _is_whitespace(text[previous_end:start]):
            return False
        if _normalise_whitespace(text[start:end]) != _normalise_whitespace(cue_text):
            return False
        if not _normalise_whitespace(cue_text):
            return False
        previous_end = end
    return _is_whitespace(text[previous_end:])


def _load_cues(
    text: str,
    spoken_text: str,
    provenance: dict[str, Any],
) -> list[_SourceCue] | None:
    source_cues = provenance.get("source_cues")
    if not isinstance(source_cues, list) or len(source_cues) < 2:
        return None

    cues: list[_SourceCue] = []
    references: set[int | str] = set()
    previous_end_ms: int | None = None
    for raw_cue in source_cues:
        if not isinstance(raw_cue, dict):
            return None

        reference = raw_cue.get("reference")
        if isinstance(reference, bool) or not isinstance(reference, (int, str)):
            return None
        if isinstance(reference, str) and not reference.strip():
            return None
        if reference in references:
            return None
        references.add(reference)

        start_ms = raw_cue.get("start_ms")
        end_ms = raw_cue.get("end_ms")
        if (
            not _is_integer(start_ms)
            or not _is_integer(end_ms)
            or start_ms < 0
            or end_ms <= start_ms
        ):
            return None
        if previous_end_ms is not None and start_ms < previous_end_ms:
            return None
        previous_end_ms = end_ms

        display_text = raw_cue.get("display_text")
        if not isinstance(display_text, str):
            return None
        speech_text = raw_cue.get("speech_text")
        if speech_text is None or (
            isinstance(speech_text, str) and not speech_text.strip()
        ):
            speech_text = display_text
        if not isinstance(speech_text, str):
            return None

        display_span = _read_span(raw_cue.get("display_spans"), len(text))
        speech_span = _read_span(raw_cue.get("speech_spans"), len(spoken_text))
        if display_span is None or speech_span is None:
            return None
        cues.append(
            _SourceCue(
                reference=reference,
                start_ms=start_ms,
                end_ms=end_ms,
                display_text=display_text,
                speech_text=speech_text,
                display_span=display_span,
                speech_span=speech_span,
            )
        )

    if not _validate_text_spans(
        text,
        [cue.display_span for cue in cues],
        [cue.display_text for cue in cues],
    ):
        return None
    if not _validate_text_spans(
        spoken_text,
        [cue.speech_span for cue in cues],
        [cue.speech_text for cue in cues],
    ):
        return None
    return cues


def _without_closing_marks(value: str) -> str:
    return strip_closing_marks(value)


def _period_is_non_boundary(value: str, following: str) -> bool:
    return period_is_non_boundary(value, following)


def _has_boundary_punctuation(left: str, right: str) -> bool:
    candidate = _without_closing_marks(left)
    if not candidate or candidate[-1] not in _BOUNDARY_PUNCTUATION:
        return False
    return candidate[-1] != "." or not _period_is_non_boundary(candidate, right)


def _layer_rank(
    cue_text: str, following_text: str, language_code: str
) -> int | None:
    """Rank one text layer at a cue seam, if the seam is usable.

    A punctuated cue ranks by its terminal mark (sentence 0, strong clause
    1, comma 2).  Without punctuation, only a safe clause-conjunction
    continuation (``because``, ``weil``, … — never blanket ``and``/``und``)
    licenses the seam, ranking 3.  Anything else is unusable.
    """

    return classify_boundary(cue_text, following_text, language_code=language_code)


def _valid_duration(value: Any, *, positive: bool = False) -> bool:
    return _is_integer(value) and (value > 0 if positive else value >= 0)


def find_repair_boundary(
    text: str,
    spoken_text: str,
    provenance: dict[str, Any],
    audio_duration_ms: int,
    *,
    incoming_delay_ms: int = 0,
    start_delay_ms: int = 0,
    min_shortfall_ms: int = 1000,
    min_shortfall_percent: int = 20,
    min_advance_ms: int = 1000,
    min_child_span_ms: int = 1000,
    language_code: str = "en",
    fastest_audio_ms: int | None = None,
    latest_end_ms: int | None = None,
) -> RepairBoundary | None:
    """Find the complete-cue boundary that best repairs early speech.

    Every usable boundary is judged by where it would put the words, taking
    the audio as spread evenly over the text: how far the worst subtitle would
    still trail its words, with the second half starting at its own cue. The
    smallest figure wins, and places that all stay within
    ``UNNOTICED_LEAD_MS`` are ranked by how natural the pause is.

    A block that starts late (``incoming_delay_ms``) has that much less to
    gain. ``fastest_audio_ms`` is the take at the highest speed the fitter may
    use and ``latest_end_ms`` the latest end that delays nothing after the
    block; a second half that could not end by then is not proposed.

    The returned boundary is deliberately conservative.  Any malformed or
    stale provenance invalidates the complete block, since guessing a cursor
    could create text/audio mismatches in the repair flow.  Only complete
    cue boundaries are considered and the authored canonical text is never
    rewritten: the result carries cursors, not edited wording.
    ``language_code`` selects the conjunction policy used when preferring a
    conjunction-led continuation among equally strong anchors; the runtime
    wires the real target language through it.
    """

    if not isinstance(text, str) or not isinstance(spoken_text, str):
        return None
    if not isinstance(provenance, dict):
        return None
    if not _valid_duration(audio_duration_ms, positive=True):
        return None
    if not _valid_duration(incoming_delay_ms) or not _valid_duration(start_delay_ms):
        return None
    if (
        not _is_integer(min_shortfall_ms)
        or not 100 <= min_shortfall_ms <= 60000
        or not _is_integer(min_shortfall_percent)
        or not 1 <= min_shortfall_percent <= 95
        or not _is_integer(min_advance_ms)
        or not 100 <= min_advance_ms <= 60000
        or not _is_integer(min_child_span_ms)
        or not 250 <= min_child_span_ms <= 60000
    ):
        return None
    if (fastest_audio_ms is None) != (latest_end_ms is None):
        return None
    if not isinstance(language_code, str):
        return None
    language_code = resolve_speech_language(language_code)

    cues = _load_cues(text, spoken_text, provenance)
    if cues is None:
        return None

    first = cues[0]
    last = cues[-1]
    source_span = last.end_ms - first.start_ms
    shortfall = source_span - incoming_delay_ms - audio_duration_ms - start_delay_ms
    if (
        shortfall < min_shortfall_ms
        or shortfall * 100 < source_span * min_shortfall_percent
    ):
        return None

    speech_start = first.start_ms + incoming_delay_ms + start_delay_ms
    spoken_total = len(spoken_text.strip())
    # The spoken text before each cue, as a share of the whole take.
    offsets = [
        len(spoken_text[: cue.speech_span[0]].strip()) / max(1, spoken_total)
        for cue in cues
    ]
    leads = [
        cue.start_ms - speech_start - audio_duration_ms * offset
        for cue, offset in zip(cues, offsets, strict=True)
    ]
    worst_lead = max(leads)

    best: tuple[float, int, float, int, int, RepairBoundary] | None = None
    for position, (left, right) in enumerate(zip(cues, cues[1:], strict=False), start=1):
        display_left = text[: left.display_span[1]]
        display_right = text[right.display_span[0] :]
        speech_left = spoken_text[: left.speech_span[1]]
        speech_right = spoken_text[right.speech_span[0] :]
        if (
            min(
                len(display_left.strip()),
                len(display_right.strip()),
                len(speech_left.strip()),
                len(speech_right.strip()),
            )
            < MIN_NATURAL_FRAGMENT_CHARS
        ):
            continue

        display_cue = text[left.display_span[0] : left.display_span[1]]
        display_following = text[right.display_span[0] : right.display_span[1]]
        speech_cue = spoken_text[left.speech_span[0] : left.speech_span[1]]
        speech_following = spoken_text[right.speech_span[0] : right.speech_span[1]]
        display_rank = _layer_rank(display_cue, display_following, language_code)
        speech_rank = _layer_rank(speech_cue, speech_following, language_code)
        if display_rank is None or speech_rank is None:
            continue

        left_child_span = left.end_ms - first.start_ms
        right_child_span = last.end_ms - right.start_ms
        if (
            left_child_span < min_child_span_ms
            or right_child_span < min_child_span_ms
        ):
            continue

        spoken_left_length = len(speech_left.strip())
        spoken_right_length = len(speech_right.strip())
        total_spoken_length = spoken_left_length + spoken_right_length
        if total_spoken_length <= 0:
            continue
        approximate_left_audio = (
            audio_duration_ms * spoken_left_length / total_spoken_length
        )
        estimated_advance = (
            right.start_ms - speech_start - approximate_left_audio
        )
        if estimated_advance < min_advance_ms:
            continue
        right_share = spoken_right_length / total_spoken_length
        if (
            fastest_audio_ms is not None
            and latest_end_ms is not None
            and right.start_ms + fastest_audio_ms * right_share > latest_end_ms
        ):
            continue
        # The second half starts at its own cue, so everything in it moves
        # later by what the words of that cue were ahead.
        remaining_lead = max(
            max(leads[:position]),
            max(leads[position:]) - leads[position],
        )
        if worst_lead - remaining_lead < min_advance_ms:
            # The subtitle that trails the most would still trail about as much.
            continue

        boundary = RepairBoundary(
            display_cursor=left.display_span[1],
            speech_cursor=left.speech_span[1],
            start_ms=first.start_ms,
            boundary_ms=right.start_ms,
            end_ms=last.end_ms,
            estimated_advance_ms=round(estimated_advance),
        )
        # Among places that time equally well, prefer a finished sentence over
        # a clause pause, a clause pause over a bare comma, and any punctuation
        # over a safe-conjunction seam.  A safe-conjunction
        # continuation ("…, because …") is a natural discourse seam and wins
        # ties without ever rewriting the authored text.
        rank = max(display_rank, speech_rank)
        conjunction_led = (
            starts_with_safe_conjunction(display_following, language_code=language_code)
            or starts_with_safe_conjunction(speech_following, language_code=language_code)
        )
        candidate = (
            max(remaining_lead, UNNOTICED_LEAD_MS) + rank * NATURAL_PAUSE_WORTH_MS,
            rank,
            -estimated_advance,
            0 if conjunction_led else 1,
            right.start_ms,
            boundary,
        )
        if best is None or candidate[:-1] < best[:-1]:
            best = candidate

    return best[-1] if best is not None else None
