"""Words known by their letters and digits, however programs cut and write them.

An aligner cuts a text at other places than spaces. CrispASR's cuts it at every mark but
the plain apostrophe: "clean-", "looking" and "1,", "000". A mark that stands alone has no
time at all.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Sequence
from difflib import SequenceMatcher


def letter_places(text: str) -> list[tuple[str, int]]:
    """Each letter and digit in one spelling, without accents, and its place in the text."""
    return [
        (folded, place)
        for place, character in enumerate(text)
        for folded in unicodedata.normalize("NFKD", character).casefold()
        if folded.isalnum()
    ]


def letters(text: str) -> str:
    return "".join(letter for letter, _place in letter_places(text))


def spoken_words(text: str) -> tuple[str, ...]:
    """The words of a text. A mark that stands alone goes with the word before it."""
    words: list[str] = []
    marks = ""
    for token in str(text or "").split():
        if letters(token):
            words.append(f"{marks} {token}".strip())
            marks = ""
        elif words:
            words[-1] += f" {token}"
        else:
            marks = f"{marks} {token}".strip()
    return tuple(words)


def parts_of_words(words: Sequence[str], parts: Sequence[str]) -> list[tuple[int, int] | None]:
    """Which parts spell each word, as the first and the one after the last.

    None for a word that the parts do not spell. What follows it is found again.
    """
    spelled = [letters(part) for part in parts]
    begins: dict[int, int] = {}
    ends: dict[int, int] = {}
    place = 0
    for number, part in enumerate(spelled):
        if part:
            begins[place] = number
            place += len(part)
            ends[place] = number + 1
    wanted = [letters(word) for word in words]
    source, target = "".join(wanted), "".join(spelled)
    # Almost always the letters are the same, and the places with them.
    blocks = (
        [(0, 0, len(source))]
        if source == target
        else SequenceMatcher(None, source, target, autojunk=False).get_matching_blocks()
    )
    shifts: dict[int, int] = {
        at: there - here for here, there, size in blocks for at in range(here, here + size)
    }
    found: list[tuple[int, int] | None] = []
    place = 0
    for word in wanted:
        after = place + len(word)
        shift = shifts.get(place)
        whole = shift is not None and all(shifts.get(at) == shift for at in range(place, after))
        first = begins.get(place + shift) if whole and shift is not None else None
        last = ends.get(after + shift) if whole and shift is not None else None
        found.append(None if first is None or last is None else (first, last))
        place = after
    return found
