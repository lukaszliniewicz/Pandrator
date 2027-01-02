"""Chapter marks for a text without any markup.

What a heading looks like is decided by the same rules as in a PDF. A text has
no type sizes to confirm it, so the lines around it have to: a wrong chapter in
the middle of a story is worse than one that a person has to add.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass

from ..dubbing.text_units import contains_cjk
from .headings import (
    CJK_CHAPTER_RE,
    CONTENTS_LABELS,
    is_explicit_chapter_heading_text,
    is_minor_section_heading,
    match_label_and_number,
)
from .left_out import CHAPTER_MARK
from .pdf_native_layout import _is_major_section_heading_text
from .pdf_structure import _IMPRINT_LINE_START_RE, _NON_NARRATIVE_HEADING_RE
from .pdf_text_adapter import (
    _ENDS_SENTENCE_RE,
    _has_blank_line_inside,
    _normalize_pdf_line,
    _parted,
)

_CONTENTS_RE = re.compile(rf"(?:{CONTENTS_LABELS})\s*[:.]?", re.IGNORECASE)
# "Ein Teil", "Une partie", "One part": an article, not the first of several.
_ONE_RE = re.compile(r"one|eine?s?|une?|un[oa]|een|egy|jed(?:en|na)|один|одна", re.IGNORECASE)
# No line of a title that takes two is longer, and no text is wrapped more narrowly.
_TITLE_WIDTH = 60
_FEW_WORDS = 8
# Publishing details say nothing of where the story begins. A story may speak of
# them too: "Copyright protects the work of every writer.", "Published by the
# local newspaper, her story soon reached every house in the town." Not so
# "Published by the author, with illustrations by John Smith and Mary Jones."
_RIGHTS_RE = re.compile(r"(?:^|[.,;]\s*)all rights reserved\W*$|^isbn\b", re.IGNORECASE)
_CREDIT_GOES_ON = (
    r"(?:and|by|for|from|of|or)\b|under\s+(?:licen[cs]e|(?:the\s+)?imprint)\b"
    r"|with\s+(?:\S+\s+){1,4}(?:by|from|of)\b|with\s+(?:kind\s+)?permission\b"
    r"|in\s+(?:the\s+)?(?:spring|summer|autumn|fall|winter|month|year)\s+(?:of\b|\d)"
    r"|(?:at|in|on)\s+(?:[A-Z\d]|(?:arrangement|association|behalf|collaboration|"
    r"conjunction|co-?operation|partnership)\b)"
)
_TOLD_RE = re.compile(
    r"(?i:copyright)\s+(?!(?:by|for|held|in|is|notice|of|page|the)\b)[^\W\d_A-Z]"
    r"|(?i:published by)(?:\s+[a-z][\w'’-]*){2,8},"
    rf"\s+(?!{_CREDIT_GOES_ON})[a-z][\w'’-]*(?:\s+\S+){{5}}"
)
# What a book may open with before its first numbered chapter.
_OPENING_RE = re.compile(
    r"(?:prologue|prolog|preface|foreword|introduction|wst[eę]p|przedmowa|pr[eé]face|"
    r"avant-propos|vorwort|einleitung|prefacio|introducci[oó]n|pref[aá]cio|introdu[cç][aã]o|"
    r"inleiding|bevezet[eé]s|el[oő]sz[oó])\b",
    re.IGNORECASE,
)


@dataclass
class _Unit:
    """A paragraph, or a line that stands like one; with a kind it is a heading."""

    text: str
    first_line: int
    last_line: int
    kind: str = ""
    number: str = ""

    @property
    def key(self) -> tuple[str, str]:
        return self.kind, self.number

    @property
    def is_long(self) -> bool:
        return len(self.text) > 100 or len(self.text.split()) > _FEW_WORDS

    @property
    def tells(self) -> bool:
        """Whether this belongs to the story; a title and an author's name do not."""
        imprint = _IMPRINT_LINE_START_RE.match(self.text) and not _TOLD_RE.match(self.text)
        if imprint or _RIGHTS_RE.search(self.text):
            return False
        if not _ENDS_SENTENCE_RE.search(self.text):
            return len(self.text) > 100
        # "Who Goes There?" may be a title too.
        return self.is_long or re.search(r"[!?！？]\W*$", self.text) is None


def mark_plain_text_chapters(text: str) -> tuple[str, list[str]]:
    """Put a chapter mark before each line that is the title of a chapter.

    Returns the text and the titles. Only the lines of titles change, and no
    empty line comes or goes. A text that already has marks is left alone.
    """
    if CHAPTER_MARK in text:
        return text, []
    lines = text.split("\n")
    chapters = _chapters(list(_units(lines)))
    dropped: set[int] = set()
    for unit in chapters:
        first, last = unit.first_line, unit.last_line
        if first and "\f" in lines[first]:
            lines[first - 1] += "\f"
        ending = "\r" if lines[last].endswith("\r") else ""
        lines[first] = f"{CHAPTER_MARK}{unit.text}{ending}"
        dropped.update(range(first + 1, last + 1))
    marked = "\n".join(line for index, line in enumerate(lines) if index not in dropped)
    return marked, [unit.text for unit in chapters]


def _units(lines: list[str]) -> Iterator[_Unit]:
    cleaned = [_normalize_pdf_line(line) for line in lines]
    if not _has_blank_line_inside(lines):
        yield from _units_by_line(cleaned)
        return
    start = 0
    while start < len(cleaned):
        end = start
        while end < len(cleaned) and cleaned[end] and (end == start or "\f" not in lines[end]):
            end += 1
        if end > start:
            yield from _units_of_paragraph(cleaned[start:end], start)
        start = max(end, start + 1)


def _units_of_paragraph(paragraph: list[str], start: int) -> Iterator[_Unit]:
    compact = max(map(len, paragraph)) <= _TITLE_WIDTH
    if compact and sum(_heading(line, 0) is not None for line in paragraph) > 1:
        # One title under the other, as in a table of contents.
        for index, line in enumerate(paragraph, start=start):
            yield _heading(line, index) or _Unit(line, index, index)
        return
    position = start
    opens = True
    for group in _parted(paragraph):
        after = position + len(group)
        whole = compact and len(group) == len(paragraph)
        title = _title_of(group, position, whole) if opens else None
        if title:
            yield title
            position = title.last_line + 1
        opens = title is not None
        if position < after:
            yield _Unit(" ".join(paragraph[position - start : after - start]), position, after - 1)
        position = after


def _title_of(group: list[str], line: int, whole: bool) -> _Unit | None:
    """The heading that a group of lines is, or that a short paragraph begins with."""
    if len(group) == 1:
        return _heading(group[0], line)
    if not whole:
        return None
    if len(group) == 2 and (title := _heading(" ".join(group), line)):
        # "CHAPTER II" over "Down to the Water".
        title.last_line = line + 1
        return title
    return None if group[1][0].islower() else _heading(group[0], line)


def _units_by_line(cleaned: list[str]) -> Iterator[_Unit]:
    """Without empty lines each line is a paragraph, or the text breaks its lines.

    A title is then a line that was ended on purpose, after another that was.
    """
    filled = [(index, line) for index, line in enumerate(cleaned) if line]
    if not filled:
        return
    width = max(_TITLE_WIDTH, *(len(line) for _index, line in filled))
    opens = True
    for (index, line), following in zip(
        filled, [*(line for _, line in filled[1:]), ""], strict=True
    ):
        ended = len(line) + 1 + len(following.split(" ", 1)[0]) <= width
        title = _heading(line, index) if opens and ended and not following[:1].islower() else None
        yield title or _Unit(line, index, index)
        opens = _ENDS_SENTENCE_RE.search(line) is not None or (
            ended and not line.endswith((",", ";"))
        )


def _heading(text: str, line: int) -> _Unit | None:
    """The line as a heading, if it reads like one and not like a sentence."""
    if len(text) > 180 or len(text.split()) > 18 or text.endswith((",", ";")):
        return None
    if _CONTENTS_RE.fullmatch(text):
        return _Unit(text, line, line, "contents")
    if contains_cjk(text[:1]):
        match = CJK_CHAPTER_RE.match(text) if is_explicit_chapter_heading_text(text) else None
        # "第三章" is a 章 with the number 三.
        return match and _Unit(text, line, line, match.group()[-1], match.group()[1:-1].strip())
    if not _is_major_section_heading_text(text) or is_minor_section_heading(text):
        return None
    numbered = match_label_and_number(text)
    if numbered is None:
        label = re.split(r"[\s.:;,–—-]", text, maxsplit=1)[0]
        kind, number, title = label, "", text[len(label) :].strip()
        if kind.casefold() == "act":
            return None  # "ACT NOW"
        if kind.casefold() == "appendix":
            number = title[:1]
    else:
        start, end = numbered.span("number")
        number, title = numbered.group("number"), text[numbered.end() :].strip()
        kind = (text[:start] + text[end : numbered.end()]).strip()
        if start == 0 and _ONE_RE.fullmatch(number):
            return None
    if not text.isupper():
        if title.startswith(","):
            return None
        # "Chapter 1. The Harbour." but not "Chapter 1. He read it twice."
        if title.endswith(".") and any(
            len(word) > 3 and word.islower() for word in re.findall(r"[^\W\d_]+", title)
        ):
            return None
    return _Unit(text, line, line, kind.casefold(), number.casefold())


def _chapters(units: list[_Unit]) -> list[_Unit]:
    """The headings that begin a chapter, without contents and running heads."""
    listed: set[int] = set()
    for run in _runs(units, lambda unit: unit.tells):
        listed.update(_contents_entries(run, units))
    # Contents may end each title with a full stop: then the same chapters come again.
    times = Counter(unit.key for unit in units if unit.kind)
    for run in _runs(units, lambda unit: unit.is_long):
        entries = _contents_entries(run, units)
        if len(entries) > 2 and all(times[units[place].key] > 1 for place in entries):
            listed.update(entries)
    chapters: list[_Unit] = []
    open_numbers: dict[str, str] = {}
    marked: set[tuple[str, str]] = set()
    in_notes = False
    for place, unit in enumerate(units[:-1]):
        if not unit.kind:
            in_notes = in_notes or _NON_NARRATIVE_HEADING_RE.fullmatch(unit.text) is not None
            continue
        if place in listed or unit.kind == "contents":
            continue
        if open_numbers.get(unit.kind) == unit.number:
            continue  # the same title again, as at the head of every page
        if in_notes and unit.key in marked:
            continue  # notes at the end name the chapters that they belong to
        in_notes = False
        # A new part begins its chapters again; what came first in the book is above.
        kinds = list(open_numbers)
        for lower in kinds[kinds.index(unit.kind) + 1 :] if unit.kind in kinds else []:
            del open_numbers[lower]
        open_numbers[unit.kind] = unit.number
        marked.add(unit.key)
        chapters.append(unit)
    return chapters


def _runs(units: list[_Unit], parts: Callable[[_Unit], bool]) -> Iterator[list[int]]:
    """The places of headings that nothing parts from one another."""
    run: list[int] = []
    for place, unit in enumerate(units):
        if unit.kind:
            run.append(place)
        elif run and parts(unit):
            yield run
            run = []
    if run:
        yield run


def _contents_entries(run: list[int], units: list[_Unit]) -> list[int]:
    """Which headings of a run only list chapters: none of a part and its first chapter."""
    headings = [units[place] for place in run]
    kinds = Counter(unit.kind for unit in headings)
    if len(run) < 4 and len(kinds) == len(run) and all(unit.number for unit in headings[:-1]):
        return []
    # The first chapter itself, or a part and its chapter, may follow the list at once.
    first = len(run)
    own: set[str] = set()
    while first > 1:
        unit = headings[first - 1]
        if unit.kind in own or unit.key not in {other.key for other in headings[: first - 1]}:
            break
        own.add(unit.kind)
        first -= 1
    last = headings[-1]
    opening = last.number or _OPENING_RE.match(last.text)
    if first == len(run) and opening and kinds[last.kind] == 1:
        if any(unit.tells for unit in units[run[-1] + 1 : run[-1] + 3]):
            first -= 1
    return run[:first]
