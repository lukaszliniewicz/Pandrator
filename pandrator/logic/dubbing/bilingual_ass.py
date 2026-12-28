"""ASS subtitle writer for a source track and its translation."""

from __future__ import annotations

import re

from .subtitle_comparison import _segments

REFERENCE_SHORTER_SIDE = 1080
SOURCE_FONT_SIZE = 38
TRANSLATION_FONT_SIZE = 46
SOURCE_SIDE_MARGIN = 80
TRANSLATION_MARGIN_V = 52
LINE_HEIGHT = 49
_MARKUP = re.compile(r"<(/?)([A-Za-z][^>]*)>")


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


def _ass_markup(text: str) -> str:
    """Turn i, b and u HTML marks into ASS marks and drop other marks."""

    parts: list[str] = []
    last = 0
    for match in _MARKUP.finditer(text):
        parts.append(_escape_text(text[last : match.start()]))
        closing = bool(match.group(1))
        name = match.group(2).strip().split(" ", 1)[0].rstrip("/").lower()
        if name in {"i", "b", "u"}:
            parts.append(f"{{\\{name}{0 if closing else 1}}}")
        last = match.end()
    parts.append(_escape_text(text[last:]))
    return "".join(parts)


def _scale(value: int, shorter_side: int, *, minimum: int = 1) -> int:
    return max(minimum, round(value * shorter_side / REFERENCE_SHORTER_SIDE))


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
    source_margin = translation_margin + max(1, int(max_lines)) * line_height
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
        "Format: Layer,Start,End,Style,Text\n"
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
    lines = [header]
    for start_ms, end_ms, layer, style, text in events:
        lines.append(
            f"Dialogue: {layer},{_ass_time(start_ms)},{_ass_time(end_ms)},{style},{text}\n"
        )
    with open(output_path, "w", encoding="utf-8-sig") as handle:
        handle.write("".join(lines))
    return output_path
