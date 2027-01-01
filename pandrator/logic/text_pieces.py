"""Cut a long plain text into pieces that join back into it exactly."""

from __future__ import annotations

import re
import unicodedata
from bisect import bisect_right
from collections.abc import Sequence
from dataclasses import dataclass

from .sentence_ends import AFTER_SENTENCE_RE

# Two or more line ends with only spaces or tabs between them. Atomic, so that
# one CRLF is never read as two line ends.
_LINE_END = r"(?>\r\n|\r|\n)"
_BLANK_LINES = re.compile(rf"{_LINE_END}(?:[ \t]*+{_LINE_END})++")
# Where a line may be broken: the no-break spaces are left out.
_SPACES = (" ", "\n", "\r", "\t", "\u3000")
_JOINER = "\u200d"


@dataclass(frozen=True, slots=True)
class TextPiece:
    """One piece of a text and what stood around it."""

    text: str
    after: str = ""
    before: str = ""


def join_pieces(pieces: Sequence[TextPiece]) -> str:
    return "".join(f"{piece.before}{piece.text}{piece.after}" for piece in pieces)


def pieces_from_spans(text: str, spans: Sequence[Sequence[int]]) -> list[TextPiece]:
    """The pieces at the given places of a text, with everything between them kept."""
    pieces = []
    previous_end = 0
    for index, (start, end) in enumerate(spans):
        following = spans[index + 1][0] if index + 1 < len(spans) else len(text)
        if not previous_end <= start < end <= following:
            raise ValueError("The saved places of the text units do not fit the text.")
        pieces.append(
            TextPiece(
                text=text[start:end],
                after=text[end:following],
                before=text[:start] if index == 0 else "",
            )
        )
        previous_end = end
    return pieces


def _joins_previous(text: str, index: int) -> bool:
    """Whether a cut before this character would take a letter apart."""
    if index >= len(text):
        return False
    character = text[index]
    return (
        character == _JOINER
        or text[index - 1] == _JOINER
        or "\U0001f3fb" <= character <= "\U0001f3ff"  # skin tones
        or unicodedata.category(character).startswith("M")
    )


def _hard_cut(text: str, start: int, target: int) -> int:
    cut = target
    while cut > start and _joins_previous(text, cut):
        cut -= 1
    if cut == start:
        # The limit is shorter than one letter with its marks.
        cut = target
        while _joins_previous(text, cut):
            cut += 1
    return cut


def _last_within(cuts: list[int], start: int, target: int) -> int | None:
    index = bisect_right(cuts, target) - 1
    return cuts[index] if index >= 0 and cuts[index] > start else None


def _last_space(text: str, start: int, target: int) -> int | None:
    end = target + 1
    while True:
        cut = max(text.rfind(space, start + 1, end) for space in _SPACES)
        if cut < 0:
            return None
        if not _joins_previous(text, cut + 1):
            return cut
        end = cut


def _paragraph_spans(text: str, start: int, end: int, limit: int) -> list[tuple[int, int]]:
    """Where the parts of one stripped paragraph begin and end."""
    if end - start <= limit:
        return [(start, end)]
    paragraph = text[start:end]
    sentences = [
        match.end()
        for match in AFTER_SENTENCE_RE.finditer(paragraph)
        if not _joins_previous(paragraph, match.end())
    ]
    spans = []
    position = 0
    while len(paragraph) - position > limit:
        target = position + limit
        cut = _last_within(sentences, position, target)
        if cut is None:
            cut = _last_space(paragraph, position, target)
        if cut is None:
            cut = _hard_cut(paragraph, position, target)
        part = paragraph[position:cut].rstrip()
        spans.append((start + position, start + position + len(part)))
        position = cut
        while position < len(paragraph) and paragraph[position].isspace():
            position += 1
    if position < len(paragraph):
        spans.append((start + position, end))
    return spans


def cut_text(text: str, limit: int) -> list[TextPiece]:
    """Cut at blank lines, and a paragraph longer than ``limit`` within itself.

    A long paragraph is cut at the ends of sentences, failing that at a space,
    failing that at ``limit``. Each piece is stripped; what was stripped is in
    its separators, so that ``join_pieces`` gives the text back.
    """
    if limit < 1:
        raise ValueError("The limit of a text piece must be at least one character.")
    breaks = [match.span() for match in _BLANK_LINES.finditer(text)]
    starts = [0, *(end for _start, end in breaks)]
    ends = [*(start for start, _end in breaks), len(text)]
    spans: list[tuple[int, int]] = []
    for start, end in zip(starts, ends, strict=True):
        paragraph = text[start:end]
        stripped = paragraph.strip()
        if not stripped:
            continue
        start += len(paragraph) - len(paragraph.lstrip())
        spans.extend(_paragraph_spans(text, start, start + len(stripped), limit))
    if not spans:
        return [TextPiece("", before=text)] if text else []
    return pieces_from_spans(text, spans)
