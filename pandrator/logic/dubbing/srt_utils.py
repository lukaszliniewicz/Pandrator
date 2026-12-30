"""Deterministic SRT utilities for the Pandrator-native dubbing pipeline."""

from __future__ import annotations

import html
import logging
import re
from collections import Counter
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal, NamedTuple, cast

from pandrator.logic.speaker_labels import (
    normalize_speaker_label,
    speaker_label_candidate,
)
from pandrator.logic.text_reading import read_text_file

from .languages import normalize_language_code
from .models import SubtitleSegment
from .natural_boundaries import classify_boundary
from .pause_policy import DEFAULT_CONTINUATION_GAP_MS, may_bridge_unfinished_pause
from .text_units import clean_text, join_fragments

logger = logging.getLogger(__name__)

_TIME_RE = re.compile(
    r"(?P<hours>\d{1,3}):(?P<minutes>\d{2}):(?P<seconds>\d{2})[,.](?P<millis>\d{1,3})"
)
_SPEAKER_RE = re.compile(
    r"^\[(?P<speaker>SPEAKER(?:[\s_-]+)[^\]]+)\][ \t\r\n]*:?[ \t\r\n]*(?P<text>.*)",
    re.IGNORECASE | re.DOTALL,
)
_EMPTY_LINE_RUN = re.compile(r"\n(?:[ \t]*\n)+")

_WEBVTT_KNOWN_TAGS = frozenset(
    {"b", "br", "c", "font", "i", "lang", "rt", "ruby", "s", "span", "strike", "u", "v"}
)
_WEBVTT_KEEP_TAGS = frozenset({"b", "i", "u"})
_WEBVTT_MARKUP_RE = re.compile(
    r"<(?P<time>(?:\d{2,}:)?\d{2}:\d{2}[.,]\d{1,3})>"
    r"|</?(?P<name>[A-Za-z][\w-]*)(?P<attributes>(?=[\s./>])[^>]*)>",
    re.IGNORECASE,
)
# The reading printed over a character says the same word once more.
_RUBY_READING_RE = re.compile(
    r"<rt(?:\.[^>]*)?>.*?(?:</rt>|(?=</ruby>)|$)", re.IGNORECASE | re.DOTALL
)
_VOICE_TAG_RE = re.compile(r"<v(?:\.[^\s>]+)?\s+([^>]+)>", re.IGNORECASE)
_VTT_ALLOWED_TAG_RE = re.compile(r"</?(?:i|b|u|c|v|lang|ruby)(?=[\s./>])[^>]*>", re.IGNORECASE)


def read_caption_text(path: str | Path) -> str:
    """Read a caption file in whatever encoding it was saved in.

    Newlines are returned as they are in the file. A file that cannot be read
    gets a sentence that says what to do instead of a codec traceback.
    """
    return read_text_file(path).text


def clean_caption_markup(payload: str) -> tuple[str | None, str]:
    """Clean WebVTT markup from one cue, returning its first voice and text.

    Styling tags, voice tags and inline timestamps come off, and entities become
    letters. Italic, bold and underline marks stay because burned-in captions
    render them. Angle-bracket text that is not a WebVTT tag, such as
    ``<Music>``, stays as the caption says it.
    """

    payload = _RUBY_READING_RE.sub("", payload)
    voice = _VOICE_TAG_RE.search(payload)
    speaker = voice.group(1).strip() if voice is not None else None
    parts: list[str] = []
    last = 0
    for match in _WEBVTT_MARKUP_RE.finditer(payload):
        parts.append(payload[last : match.start()])
        if match.group("time") is None:
            name = match.group("name").lower()
            if name in _WEBVTT_KEEP_TAGS:
                # Without its classes: <i.foreign> is <i> to everything that reads it.
                parts.append(f"</{name}>" if match.group(0)[1] == "/" else f"<{name}>")
            elif name == "br":
                parts.append("\n")
            elif name not in _WEBVTT_KNOWN_TAGS:
                parts.append(match.group(0))
        last = match.end()
    parts.append(payload[last:])
    return speaker, html.unescape("".join(parts))


def escape_vtt_text(text: str) -> str:
    """Escape ampersands and angle brackets that do not open a WebVTT tag."""

    def escaped(part: str) -> str:
        # An arrow in the text would start a new caption.
        part = part.replace("&", "&amp;").replace("<", "&lt;")
        return part.replace("-->", "--&gt;")

    parts: list[str] = []
    last = 0
    for match in _VTT_ALLOWED_TAG_RE.finditer(text):
        parts += [escaped(text[last : match.start()]), match.group(0)]
        last = match.end()
    return "".join((*parts, escaped(text[last:])))


TimingContextMode = Literal["full", "overlap_only", "none"]
TIMING_CONTEXT_MODES: tuple[TimingContextMode, ...] = (
    "full",
    "overlap_only",
    "none",
)


def normalize_timing_context_mode(
    value: object = None,
    *,
    legacy_enabled: object = None,
    default: TimingContextMode = "full",
) -> TimingContextMode:
    """Resolve the canonical timing-disclosure mode.

    ``timing_context_enabled`` used to be a boolean whose false branch still
    leaked overlap timing.  Treating a legacy false value as ``none`` makes the
    old setting finally mean what it says.  ``overlap_only`` is now an explicit
    choice instead of a hidden exception.
    """

    normalized = str(value or "").strip().lower().replace("-", "_")
    if normalized in TIMING_CONTEXT_MODES:
        return cast(TimingContextMode, normalized)
    if legacy_enabled is not None and legacy_enabled != "":
        if isinstance(legacy_enabled, str):
            enabled = legacy_enabled.strip().lower() not in {
                "0",
                "false",
                "no",
                "off",
            }
        else:
            enabled = bool(legacy_enabled)
        return "full" if enabled else "none"
    return default


def timing_context_mode_from_settings(
    settings: Mapping[str, Any],
    *,
    default: TimingContextMode = "full",
) -> TimingContextMode:
    """Read canonical timing settings with compatibility for saved sessions."""

    return normalize_timing_context_mode(
        settings.get("timing_context_mode"),
        legacy_enabled=settings.get("timing_context_enabled"),
        default=default,
    )


def parse_srt_timestamp(timestamp: str) -> int:
    """Parse an SRT timestamp into milliseconds."""
    match = _TIME_RE.search(str(timestamp or "").strip())
    if not match:
        raise ValueError(f"Invalid SRT timestamp: {timestamp!r}")

    millis_text = match.group("millis").ljust(3, "0")[:3]
    return (
        int(match.group("hours")) * 3_600_000
        + int(match.group("minutes")) * 60_000
        + int(match.group("seconds")) * 1_000
        + int(millis_text)
    )


def format_srt_timestamp(milliseconds: int) -> str:
    """Format milliseconds as an SRT timestamp."""
    total = max(0, milliseconds)
    hours, remainder = divmod(total, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    seconds, millis = divmod(remainder, 1_000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def format_vtt_timestamp(milliseconds: int) -> str:
    """Format milliseconds as a WebVTT timestamp."""

    return format_srt_timestamp(milliseconds).replace(",", ".")


class _ParsedCue(NamedTuple):
    number: int
    start_ms: int
    end_ms: int
    speaker: str | None
    text: str
    # The file has the caption end at or before its beginning; ``end_ms`` is mended.
    without_time: bool


def _parse_cues(srt_content: str) -> list[_ParsedCue]:
    normalized = str(srt_content or "").replace("\ufeff", "")
    normalized = normalized.replace("\r\n", "\n").replace("\r", "\n").strip(" \t\r\n")
    if not normalized:
        return []

    cues: list[_ParsedCue] = []
    for fallback_index, block in enumerate(re.split(r"\n[ \t]*\n+", normalized), start=1):
        lines = [line.rstrip(" \t") for line in block.split("\n") if line.strip(" \t")]
        if not lines:
            continue

        time_line_index = next((idx for idx, line in enumerate(lines) if "-->" in line), -1)
        if time_line_index < 0:
            logger.warning("Skipping SRT block without timestamp line: %s", block)
            continue

        index = fallback_index
        if time_line_index > 0:
            try:
                index = int(lines[time_line_index - 1].strip())
            except ValueError:
                index = fallback_index

        start_text, end_text = lines[time_line_index].split("-->", 1)
        try:
            start_ms = parse_srt_timestamp(start_text)
            end_ms = parse_srt_timestamp(end_text)
        except ValueError as error:
            logger.warning("Skipping SRT block with invalid timing: %s", error)
            continue

        speaker, text = split_speaker_label(
            "\n".join(lines[time_line_index + 1 :]).strip(" \t\r\n")
        )
        if not text:
            continue
        without_time = end_ms <= start_ms
        cues.append(
            _ParsedCue(
                index,
                start_ms,
                start_ms + 100 if without_time else end_ms,
                speaker,
                text,
                without_time,
            )
        )
    return cues


def _repeated_speakers(cues: list[_ParsedCue]) -> set[str]:
    """Labels such as ``Anna:`` that at least two captions begin with."""
    candidates = (speaker_label_candidate(cue.text) for cue in cues if not cue.speaker)
    counts = Counter(candidate[0].casefold() for candidate in candidates if candidate is not None)
    return {label for label, count in counts.items() if count >= 2}


def cues_without_time(srt_content: str) -> set[int]:
    """Positions in ``parse_srt``'s list of captions that end before they begin."""
    return {position for position, cue in enumerate(_parse_cues(srt_content)) if cue.without_time}


def parse_srt(srt_content: str, *, infer_speakers: bool = False) -> list[SubtitleSegment]:
    """Parse SRT content into subtitle segments.

    Invalid blocks are skipped, which mirrors the forgiving behavior Pandrator
    needs for user-supplied subtitle files.

    ``infer_speakers`` is off by default: Pandrator's own files never carry
    ``Name:`` labels, so guessing on them only takes ordinary words such as
    "Chapter One:" out of a caption. A subtitle file from outside is read once
    with inference, when it is adopted (see ``subtitle_sources``), and only a
    label that occurs at least twice in the file counts as a speaker.
    """
    parsed = _parse_cues(srt_content)
    repeated_speakers = _repeated_speakers(parsed) if infer_speakers else set()
    segments: list[SubtitleSegment] = []
    for cue in parsed:
        speaker, text = cue.speaker, cue.text
        if speaker is None and repeated_speakers:
            candidate = speaker_label_candidate(text)
            if candidate is not None and candidate[0].casefold() in repeated_speakers:
                speaker, text = normalize_speaker_label(text, repeated_speakers)
        segments.append(
            SubtitleSegment(
                index=cue.number,
                start_ms=cue.start_ms,
                end_ms=cue.end_ms,
                text=text,
                speaker=speaker or "",
            )
        )
    return segments


def compose_srt(segments: list[SubtitleSegment]) -> str:
    """Compose clean viewer-facing subtitle text without metadata labels."""
    blocks: list[str] = []
    for segment in segments:
        _speaker, plain_text = split_speaker_label(str(segment.text or ""))
        plain_text = close_empty_lines(plain_text)
        if not plain_text:
            continue
        blocks.append(
            "\n".join(
                [
                    str(len(blocks) + 1),
                    f"{format_srt_timestamp(segment.start_ms)} --> {format_srt_timestamp(segment.end_ms)}",
                    plain_text,
                ]
            )
        )
    return "\n\n".join(blocks) + ("\n" if blocks else "")


def compose_exact_srt(segments: list[SubtitleSegment]) -> str:
    """Compose approved captions, keeping each one's text as it stands."""

    blocks = [
        f"{format_srt_timestamp(segment.start_ms)} --> "
        f"{format_srt_timestamp(segment.end_ms)}\n{close_empty_lines(segment.text)}"
        for segment in segments
        if close_empty_lines(segment.text).strip()
    ]
    numbered = [f"{number}\n{block}" for number, block in enumerate(blocks, start=1)]
    return "\n\n".join(numbered) + ("\n" if numbered else "")


def parse_exact_srt(srt_content: str) -> list[SubtitleSegment]:
    """Read captions written by :func:`compose_exact_srt` without cleaning them."""

    normalized = str(srt_content or "").replace("\ufeff", "")
    normalized = normalized.replace("\r\n", "\n").replace("\r", "\n").strip("\n")
    segments: list[SubtitleSegment] = []
    for block in re.split(r"\n[ \t]*\n+", normalized) if normalized else []:
        lines = block.strip("\n").split("\n")
        timing = next((index for index, line in enumerate(lines) if "-->" in line), None)
        if timing is None:
            raise ValueError("The approved subtitle file has a caption without a timing line.")
        start_text, end_text = lines[timing].split("-->", 1)
        number = lines[timing - 1].strip() if timing else ""
        segments.append(
            SubtitleSegment(
                index=int(number) if number.isdigit() else len(segments) + 1,
                start_ms=parse_srt_timestamp(start_text),
                end_ms=parse_srt_timestamp(end_text),
                text="\n".join(lines[timing + 1 :]),
            )
        )
    return segments


def compose_vtt(segments: list[SubtitleSegment]) -> str:
    """Compose subtitle segments as browser-compatible WebVTT."""

    blocks = []
    for segment in segments:
        text = escape_vtt_text(close_empty_lines(split_speaker_label(str(segment.text or ""))[1]))
        if not text:
            continue
        blocks.append(
            "\n".join(
                [
                    f"{format_vtt_timestamp(segment.start_ms)} --> {format_vtt_timestamp(segment.end_ms)}",
                    text,
                ]
            )
        )
    return "WEBVTT\n\n" + "\n\n".join(blocks) + ("\n" if blocks else "")


def srt_to_vtt(srt_content: str) -> str:
    """Convert forgiving SRT input to WebVTT."""

    return compose_vtt(parse_srt(srt_content, infer_speakers=False))


def concatenate_subtitle_text(srt_content: str) -> str:
    """Join cue text into a readable plain-text transcript."""

    cues = [clean_text(segment.text) for segment in parse_srt(srt_content, infer_speakers=False)]
    return join_fragments(cue for cue in cues if cue) + ("\n" if cues else "")


def renumber_subtitles(srt_content: str) -> str:
    """Renumber subtitles to consecutive indexes."""
    return compose_srt(parse_srt(srt_content, infer_speakers=False))


def cut_speaker_label(text: str) -> tuple[str | None, str]:
    """Take off a bracketed speaker prefix and leave the rest as it stands."""

    stripped = text.lstrip(" \t\r\n")
    match = _SPEAKER_RE.match(stripped)
    if not match:
        return None, text
    lead = text[: len(text) - len(stripped)]
    return match.group("speaker").strip(), lead + stripped[match.start("text") :]


def split_speaker_label(text: str) -> tuple[str | None, str]:
    """Extract a legacy bracketed speaker prefix from otherwise plain cue text.

    Speaker labels were historically serialized into SRT text. They are now
    accepted only as an import compatibility format and are never emitted by
    the SRT composers.
    """

    match = _SPEAKER_RE.match(str(text or "").strip(" \t\r\n"))
    if not match:
        return None, str(text or "").strip(" \t\r\n")
    return match.group("speaker").strip(), match.group("text").strip(" \t\r\n")


def close_empty_lines(text: str) -> str:
    """Keep a caption's words and line breaks, with no empty line inside it.

    An empty line ends an SRT block, so everything after it disappears on the
    next read. An editor's second Enter would silently lose the rest of the
    caption from every export and from the speech.
    """

    return _EMPTY_LINE_RUN.sub("\n", str(text or ""))


def subtitle_prompt_context(
    subtitle: Mapping[str, Any],
    *,
    timing_context_mode: TimingContextMode | str | None = None,
    include_timing: bool | None = None,
) -> dict[str, Any]:
    """Return compact, non-spoken cue evidence for an LLM task.

    Timing is nested under one key so callers cannot accidentally disclose the
    same values in several peer fields.  ``none`` excludes all timing,
    ``overlap_only`` discloses only positive overlap, and ``full`` discloses the
    absolute interval plus the relationship to the preceding cue.
    """

    context: dict[str, Any] = {}
    speaker = str(subtitle.get("speaker") or "").strip()
    if speaker:
        context["speaker"] = speaker
    mode = normalize_timing_context_mode(
        timing_context_mode,
        legacy_enabled=include_timing,
        default="none",
    )
    timing: dict[str, int] = {}
    overlap_ms = max(0, int(subtitle.get("overlap_with_previous_ms") or 0))
    if mode == "full":
        timing["start_ms"] = int(subtitle.get("start_ms") or 0)
        timing["end_ms"] = int(subtitle.get("end_ms") or 0)
        if overlap_ms:
            timing["overlap_with_previous_ms"] = overlap_ms
        elif "gap_from_previous_ms" in subtitle:
            timing["gap_from_previous_ms"] = max(
                0,
                int(subtitle.get("gap_from_previous_ms") or 0),
            )
    elif overlap_ms and mode == "overlap_only":
        timing["overlap_with_previous_ms"] = overlap_ms
    if timing:
        context["timing"] = timing
    return context


def subtitle_task_cue(
    subtitle: Mapping[str, Any],
    *,
    timing_context_mode: TimingContextMode | str,
) -> dict[str, Any]:
    """Build the canonical model-visible cue used by native and passive work."""

    cue_id = int(subtitle["index"])
    return {
        "cue_id": cue_id,
        "text": re.sub(r"\s+", " ", str(subtitle.get("text") or "")).strip(),
        **subtitle_prompt_context(
            subtitle,
            timing_context_mode=timing_context_mode,
        ),
    }


def subtitle_boundary_cue(subtitle: Mapping[str, Any]) -> dict[str, str] | None:
    """Build non-actionable continuity evidence without identity or timing."""

    text = re.sub(r"\s+", " ", str(subtitle.get("text") or "")).strip()
    if not text:
        return None
    cue = {"text": text}
    speaker = str(subtitle.get("speaker") or "").strip()
    if speaker:
        cue["speaker"] = speaker
    return cue


def create_translation_blocks(
    srt_content: str,
    char_limit: int,
    source_language: str,
    *,
    max_subtitles_per_block: int | None = None,
    speaker_by_subtitle: Mapping[int, str] | None = None,
    substantial_gap_ms: int | None = None,
    infer_speakers: bool = True,
) -> list[list[dict[str, Any]]]:
    """Group subtitle segments without cutting avoidable semantic boundaries.

    Timing and speaker metadata are included as non-text evidence for LLM
    correction/translation.  In particular, an overlap marker lets the model
    distinguish ordinary consecutive cues from simultaneous speech or an ASR
    chunk-boundary duplicate.  When configured, a non-overlapping substantial
    gap is also a preferred batch boundary; this does not alter cue timing or
    subtitle composition.
    """
    normalized_language = normalize_language_code(source_language, default="")
    if normalized_language.split("-")[0] in {"ja", "zh", "ko"}:
        char_limit = max(1, char_limit // 2)

    if max_subtitles_per_block is not None:
        max_subtitles_per_block = max(1, int(max_subtitles_per_block))
    if substantial_gap_ms is not None:
        substantial_gap_ms = max(0, int(substantial_gap_ms))

    def is_sentence_ending(text: str) -> bool:
        return classify_boundary(str(text or ""), "", language_code=source_language) == 0

    records: list[dict[str, Any]] = []
    previous_segment: SubtitleSegment | None = None
    for segment in parse_srt(srt_content, infer_speakers=infer_speakers):
        gap_ms = (
            max(0, segment.start_ms - previous_segment.end_ms)
            if previous_segment is not None
            else 0
        )
        overlap_ms = (
            max(0, previous_segment.end_ms - segment.start_ms)
            if previous_segment is not None
            else 0
        )
        record = {
            "index": segment.index,
            "text": segment.text,
            "start": segment.start_ms / 1000,
            "end": segment.end_ms / 1000,
            "start_ms": segment.start_ms,
            "end_ms": segment.end_ms,
            "_source_language": source_language,
            "speaker": str(
                (speaker_by_subtitle or {}).get(segment.index) or segment.speaker or ""
            ).strip(),
        }
        if overlap_ms:
            record["overlap_with_previous_ms"] = overlap_ms
        elif previous_segment is not None:
            record["gap_from_previous_ms"] = gap_ms
        records.append(record)
        previous_segment = segment

    def safe_boundary(left: dict[str, Any], right: dict[str, Any]) -> bool:
        if int(right.get("overlap_with_previous_ms") or 0) > 0:
            return False
        gap = int(right.get("gap_from_previous_ms") or 0)
        same_speaker = (
            str(left.get("speaker") or "").casefold() == str(right.get("speaker") or "").casefold()
        )
        # Do not deliberately choose a batch seam that prevents the model
        # from repairing an unfinished phrase. Character/count limits remain
        # hard request-size limits; this is a choice among feasible seams.
        unfinished_pause = (
            substantial_gap_ms is not None
            and same_speaker
            and may_bridge_unfinished_pause(
                str(left.get("text") or ""),
                str(right.get("text") or ""),
                gap,
                ordinary_gap_ms=max(0, substantial_gap_ms - 1),
                continuation_gap_ms=DEFAULT_CONTINUATION_GAP_MS,
                language_code=source_language,
                combined_span_ms=int(right["end_ms"]) - int(left["start_ms"]),
            )
        )
        return bool(
            is_sentence_ending(str(left.get("text") or ""))
            or (
                str(left.get("speaker") or "")
                and str(right.get("speaker") or "")
                and str(left.get("speaker")).casefold() != str(right.get("speaker")).casefold()
            )
            or (
                substantial_gap_ms is not None
                and not unfinished_pause
                and int(right.get("gap_from_previous_ms") or 0) >= substantial_gap_ms
            )
        )

    def preferred_split(
        current: list[dict[str, Any]],
        following: dict[str, Any],
    ) -> int:
        candidates = [
            index
            for index in range(1, len(current) + 1)
            if safe_boundary(
                current[index - 1],
                current[index] if index < len(current) else following,
            )
        ]
        if not candidates:
            return len(current)
        # Keep a short semantic tail with the next request rather than forcing
        # a hard batch boundary through it.  Prefer the latest safe cut that
        # still leaves at most half of the current batch behind.
        minimum = max(1, len(current) // 2)
        return next(
            (candidate for candidate in reversed(candidates) if candidate >= minimum),
            candidates[-1],
        )

    blocks: list[list[dict[str, Any]]] = []
    current_block: list[dict[str, Any]] = []
    current_char_count = 0

    for record in records:
        while current_block and (
            (max_subtitles_per_block is not None and len(current_block) >= max_subtitles_per_block)
            or current_char_count + len(str(record["text"])) > char_limit
        ):
            split_at = preferred_split(current_block, record)
            blocks.append(current_block[:split_at])
            current_block = current_block[split_at:]
            current_char_count = sum(len(str(item.get("text") or "")) for item in current_block)

        current_block.append(record)
        current_char_count += len(str(record["text"]))

    if current_block:
        blocks.append(current_block)

    return blocks
