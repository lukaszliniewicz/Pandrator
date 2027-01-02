"""Put the corrected words of a sentence into the rows that show it.

The rows stay as somebody laid them out: where each begins and ends, and where
its lines break. Only words change.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher

from .text_units import clean_text, fragment_separator, split_words
from .words_in_rows import Word, words_of


@dataclass(frozen=True, slots=True)
class CorrectedRow:
    #: Empty if nothing of the row is left.
    text: str
    #: Positions of the passages it shows; None for a row that did not change.
    passages: tuple[int, ...] | None = None


@dataclass(slots=True)
class _Place:
    """One word of a row, and what stands there after the correction."""

    row: int
    word: Word
    passage: int
    text: str
    #: What stands before it in its line, if the correction changed that.
    gap: str | None = None


def _changed_words(old: str, new: str) -> tuple[dict[int, str], dict[int, str]] | None:
    """For positions of words in ``old`` what stands there and before them in ``new``.

    None if it had no words.
    """
    before, after = words_of(old), words_of(new)
    if not before:
        return None
    changed: dict[int, str] = {}
    gaps: dict[int, str] = {}
    matcher = SequenceMatcher(
        None,
        [old[word.start : word.end] for word in before],
        [new[word.start : word.end] for word in after],
        autojunk=False,
    )

    def said(first: int, end: int) -> str:
        return clean_text(new[after[first].start : after[end - 1].end]) if end > first else ""

    def between(text: str, words: Sequence[Word], position: int) -> str:
        left, right = words[position - 1], words[position]
        gap = text[left.end : right.start]
        if "\n" in gap:
            return fragment_separator(text[left.start : left.end], text[right.start : right.end])
        return gap

    def gap(position: int) -> str:
        """What stands before a word of the new text: a space, or nothing in Thai or Japanese."""
        return between(new, after, position)

    for kind, old_start, old_end, new_start, new_end in matcher.get_opcodes():
        if kind == "insert":
            # An added word goes with the word before it, the first ones with the word after.
            at = max(0, old_start - 1)
            known = changed.get(at, old[before[at].start : before[at].end])
            added = said(new_start, new_end)
            changed[at] = (
                known + gap(new_start) + added if old_start else added + gap(new_end) + known
            )
        elif kind != "equal":
            count, room = new_end - new_start, old_end - old_start
            for offset in range(room):
                at, position = old_start + offset, new_start + offset * count // room
                changed[at] = said(position, new_start + (offset + 1) * count // room)
                # A word that is gone takes the space before it along.
                if at:
                    gaps[at] = gap(position) if changed[at] and position else ""
        else:
            for at, position in zip(
                range(old_start, old_end), range(new_start, new_end), strict=True
            ):
                if at and position and between(old, before, at) != gap(position):
                    gaps[at] = gap(position)
    return changed, gaps


def _row_text(text: str, places: Sequence[_Place]) -> str:
    result, end = "", 0
    for place in places:
        before = text[end : place.word.start]
        if end and place.gap is not None and "\n" not in before:
            before = place.gap
        if end and not result.strip():
            before = ""
        result += before + place.text
        end = place.word.end
    lines = (result + text[end:]).split("\n")
    return "\n".join(
        line for line in (" ".join(split_words(line)) for line in lines) if line.strip()
    )


def correct_rows(
    rows: Sequence[str], old: Sequence[str], new: Sequence[str]
) -> list[CorrectedRow] | None:
    """Rows that showed the passages ``old``, with the words of ``new``.

    None if the rows do not show these passages word for word, one after the
    other: then nobody can tell which word stands where.
    """
    places: list[_Place] = []
    shown = [(row, word) for row, text in enumerate(rows) for word in words_of(text)]
    for passage, (before, after) in enumerate(zip(old, new, strict=True)):
        words = words_of(before)
        first = len(places)
        here = shown[first : first + len(words)]
        if [word.key for _row, word in here] != [word.key for word in words]:
            return None
        places.extend(
            _Place(row, word, passage, rows[row][word.start : word.end]) for row, word in here
        )
        if before == after:
            continue
        changed = _changed_words(before, after)
        if changed is None:
            return None
        for position, text in changed[0].items():
            places[first + position].text = text
        for position, gap in changed[1].items():
            places[first + position].gap = gap
    if len(places) != len(shown):
        return None

    result: list[CorrectedRow] = []
    for row, text in enumerate(rows):
        own = [place for place in places if place.row == row]
        corrected = text
        if any(
            place.gap is not None or place.text != text[place.word.start : place.word.end]
            for place in own
        ):
            corrected = _row_text(text, own)
        if corrected == text:
            result.append(CorrectedRow(text))
            continue
        result.append(
            CorrectedRow(
                corrected,
                tuple(dict.fromkeys(place.passage for place in own if place.text)),
            )
        )
    return result
