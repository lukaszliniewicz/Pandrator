"""Lay somebody's corrections on a text that has changed in the meantime.

A volunteer reads one version, and until the corrections arrive others may have
saved newer ones. Each corrected piece is looked up in the present version: where
nobody else touched it, the correction counts; where both changed the same piece,
a person has to choose. The pieces are sentences or subtitle rows, in order.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from difflib import SequenceMatcher


@dataclass(frozen=True, slots=True)
class BothChanged:
    """A piece that the corrections and the present version have changed differently."""

    base: int
    #: Where its words are now; empty if the piece is gone.
    present: tuple[int, ...]


@dataclass(slots=True)
class LaidCorrections:
    #: What to write, by position in the present version.
    texts: dict[int, str] = field(default_factory=dict)
    #: Positions in the base of corrections that the present version has already.
    already_there: list[int] = field(default_factory=list)
    both_changed: list[BothChanged] = field(default_factory=list)


def _plain(text: str) -> str:
    return " ".join(text.split())


def _by_words(
    base: Sequence[str], present: Sequence[str], base_from: int, present_from: int
) -> dict[int, tuple[int, ...]]:
    """Counterparts within a stretch that differs, by the words the pieces share."""
    old = [(word, index) for index, text in enumerate(base) for word in text.casefold().split()]
    new = [(word, index) for index, text in enumerate(present) for word in text.casefold().split()]
    shared: dict[int, Counter[int]] = {}
    matcher = SequenceMatcher(
        None, [word for word, _index in old], [word for word, _index in new], autojunk=False
    )
    for block in matcher.get_matching_blocks():
        for offset in range(block.size):
            shared.setdefault(old[block.a + offset][1], Counter())[new[block.b + offset][1]] += 1
    lengths = [len(text.split()) for text in present]
    found: dict[int, tuple[int, ...]] = {}
    for index, counts in shared.items():
        # A common word or two in a longer sentence do not make it the same one.
        size = len(base[index].split())
        near = sorted(
            place
            for place, count in counts.items()
            if 3 * count >= min(size, max(1, lengths[place]))
        )
        if near:
            found[base_from + index] = tuple(present_from + place for place in near)
    return found


def counterparts(base: Sequence[str], present: Sequence[str]) -> dict[int, tuple[int, ...]]:
    """For each piece of ``base`` the pieces of ``present`` that hold its words now."""
    old = [_plain(text) for text in base]
    new = [_plain(text) for text in present]
    found: dict[int, tuple[int, ...]] = {}
    for kind, old_start, old_end, new_start, new_end in SequenceMatcher(
        None, old, new, autojunk=False
    ).get_opcodes():
        if kind == "equal":
            for offset in range(old_end - old_start):
                found[old_start + offset] = (new_start + offset,)
        elif kind == "replace":
            by_words = _by_words(
                old[old_start:old_end], new[new_start:new_end], old_start, new_start
            )
            if old_end - old_start == new_end - new_start:
                # As many pieces as before: one that was written anew stands where it stood.
                taken = {place for places in by_words.values() for place in places}
                for offset in range(old_end - old_start):
                    if new_start + offset not in taken:
                        by_words.setdefault(old_start + offset, (new_start + offset,))
            found.update(by_words)
    return found


def lay_corrections(
    base: Sequence[str], present: Sequence[str], corrections: Mapping[int, str]
) -> LaidCorrections:
    """What ``corrections`` of pieces of ``base`` mean for the ``present`` version."""
    places = counterparts(base, present)
    shown_by = Counter(place for found in places.values() for place in found)
    result = LaidCorrections()
    for index, text in sorted(corrections.items()):
        found = places.get(index, ())
        if len(found) == 1 and shown_by[found[0]] == 1:
            now = _plain(present[found[0]])
            if now == _plain(text):
                result.already_there.append(index)
                continue
            if now == _plain(base[index]):
                result.texts[found[0]] = text
                continue
        result.both_changed.append(BothChanged(index, found))
    return result
