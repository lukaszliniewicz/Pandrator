"""ASS subtitle writer for a source track and its translation."""

from __future__ import annotations

import re
from itertools import pairwise

from .subtitle_comparison import _segments

REFERENCE_SHORTER_SIDE = 1080
SOURCE_FONT_SIZE = 38
TRANSLATION_FONT_SIZE = 46
SOURCE_SIDE_MARGIN = 80
TRANSLATION_MARGIN_V = 52
LINE_HEIGHT = 49
_MARKUP = re.compile(r"<(/?)([A-Za-z\d][^>]*)>")


def _ass_time(ms: int) -> str:
    centiseconds = max(0, int(ms)) // 10
    seconds, cs = divmod(centiseconds, 100)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02}:{seconds:02}.{cs:02}"


def _escape_text(text: str) -> str:
    return (
        str(text or "")
        .replace("\r\n", "\n")
        .replace("\r", "\n")
        .replace("{", r"\{")
        .replace("}", r"\}")
        .replace("\n", r"\N")
    )


_KNOWN_MARKS = frozenset(
    {"b", "br", "c", "font", "i", "lang", "rt", "ruby", "s", "span", "strike", "u", "v"}
)
_WEBVTT_TIME = re.compile(r"(?:\d{2,}:)?[0-5]\d:[0-5]\d\.\d{3}")


def _ass_markup(text: str) -> str:
    """Turn the marks of SRT and WebVTT into ASS ones, or drop them.

    Anything else in angle brackets is what the caption says.
    """

    parts: list[str] = []
    last = 0
    for match in _MARKUP.finditer(text):
        closing = bool(match.group(1))
        name = re.split(r"[\s./]", match.group(2).strip(), maxsplit=1)[0].lower()
        if name not in _KNOWN_MARKS and not _WEBVTT_TIME.fullmatch(match.group(2)):
            continue
        parts.append(_escape_text(text[last : match.start()]))
        if name in {"i", "b", "u"}:
            parts.append(f"{{\\{name}{0 if closing else 1}}}")
        elif name == "br":
            parts.append("\\N")
        last = match.end()
    parts.append(_escape_text(text[last:]))
    return "".join(parts)


def _scale(value: int, shorter_side: int, *, minimum: int = 1) -> int:
    return max(minimum, round(value * shorter_side / REFERENCE_SHORTER_SIDE))


def _crowded_times(cues: list[tuple[int, int, int]], limit: int) -> list[tuple[int, int, int]]:
    """When the cues shown together have more rows than ``limit``, and how many."""
    changes: dict[int, int] = {}
    for start, end, rows in cues:
        if end > start:
            changes[start] = changes.get(start, 0) + rows
            changes[end] = changes.get(end, 0) - rows
    crowded = []
    shown = 0
    moments = sorted(changes)
    for moment, following in pairwise(moments):
        shown += changes[moment]
        if shown > limit:
            crowded.append((moment, following, shown))
    return crowded


def write_bilingual_ass(
    source_srt: str,
    translated_srt: str,
    output_path: str,
    *,
    frame_width: int = 1920,
    frame_height: int = 1080,
    max_lines: int = 2,
) -> str:
    width = max(1, int(frame_width))
    height = max(1, int(frame_height))
    shorter_side = min(width, height)
    source_size = _scale(SOURCE_FONT_SIZE, shorter_side, minimum=8)
    translation_size = _scale(TRANSLATION_FONT_SIZE, shorter_side, minimum=8)
    side_margin = _scale(SOURCE_SIDE_MARGIN, shorter_side, minimum=4)
    translation_margin = _scale(TRANSLATION_MARGIN_V, shorter_side, minimum=4)
    line_height = _scale(LINE_HEIGHT, shorter_side, minimum=4)
    reserved_rows = max(1, int(max_lines))
    source_margin = translation_margin + reserved_rows * line_height
    header = (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        f"PlayResX: {width}\n"
        f"PlayResY: {height}\n"
        "WrapStyle: 0\n"
        "\n"
        "[V4+ Styles]\n"
        "Format: Name,Fontname,Fontsize,PrimaryColour,OutlineColour,BackColour,"
        "Bold,Italic,Alignment,MarginL,MarginR,MarginV,Outline,Shadow\n"
        f"Style: Source,Arial,{source_size},&H00FFFFFF,&H00000000,&H70000000,"
        f"0,0,2,{side_margin},{side_margin},{source_margin},2,0\n"
        f"Style: Translation,Arial,{translation_size},&H0000FFFF,&H00000000,"
        f"&H70000000,-1,0,2,{side_margin},{side_margin},{translation_margin},2,0\n"
        "\n"
        "[Events]\n"
        "Format: Layer,Start,End,Style,MarginV,Text\n"
    )
    events: list[tuple[int, int, int, str, str]] = []
    for layer, style, path in (
        (0, "Source", source_srt),
        (1, "Translation", translated_srt),
    ):
        for segment in _segments(path):
            raw_text = str(segment.text or "")
            if not raw_text.strip():
                continue
            events.append(
                (
                    int(segment.start_ms),
                    int(segment.end_ms),
                    layer,
                    style,
                    _ass_markup(raw_text),
                )
            )
    events.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
    # Two people speaking at once have two translations above each other; the
    # original then moves up as well.
    crowded = _crowded_times(
        [
            (start, end, text.count(r"\N") + 1)
            for start, end, layer, _style, text in events
            if layer
        ],
        reserved_rows,
    )
    lines = [header]
    for start_ms, end_ms, layer, style, text in events:
        rows = (
            0
            if layer
            else max(
                (many for begin, end, many in crowded if begin < end_ms and end > start_ms),
                default=0,
            )
        )
        # 0 keeps the margin of the style.
        margin = translation_margin + rows * line_height if rows else 0
        lines.append(
            f"Dialogue: {layer},{_ass_time(start_ms)},{_ass_time(end_ms)},{style},{margin},{text}\n"
        )
    with open(output_path, "w", encoding="utf-8-sig") as handle:
        handle.write("".join(lines))
    return output_path
