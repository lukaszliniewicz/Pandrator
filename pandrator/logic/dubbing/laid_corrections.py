"""Lay somebody's corrections on a text that has changed in the meantime.

A volunteer reads one version, and until the corrections arrive others may have
saved newer ones. Each corrected piece is looked up in the present version: where
nobody else touched it, the correction counts; where both changed the same piece,
a person has to choose. The pieces are sentences or subtitle rows, in order.

The same words can stand in a text many times ("Yes."). Then the time at which
they are said tells which piece is meant, if it is known.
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
    #: Whether one piece has taken its place, so that the correction can still replace it.
    can_be_replaced: bool = False


@dataclass(slots=True)
class LaidCorrections:
    #: Corrections that count, as positions in the base and in the present version.
    places: dict[int, int] = field(default_factory=dict)
    #: The same for corrections that the present version has already.
    already_there: dict[int, int] = field(default_factory=dict)
    both_changed: list[BothChanged] = field(default_factory=list)


#: When a piece is said, from and to.
Time = tuple[int, int]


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


def _by_text(
    old: Sequence[str], new: Sequence[str], old_from: int, new_from: int
) -> dict[int, tuple[int, ...]]:
    found: dict[int, tuple[int, ...]] = {}
    for kind, old_start, old_end, new_start, new_end in SequenceMatcher(
        None, old, new, autojunk=False
    ).get_opcodes():
        if kind == "equal":
            for offset in range(old_end - old_start):
                found[old_from + old_start + offset] = (new_from + new_start + offset,)
        elif kind == "replace":
            by_words = _by_words(
                old[old_start:old_end],
                new[new_start:new_end],
                old_from + old_start,
                new_from + new_start,
            )
            if old_end - old_start == new_end - new_start:
                # As many pieces as before: one that was written anew stands where it stood.
                taken = {place for places in by_words.values() for place in places}
                for offset in range(old_end - old_start):
                    place = new_from + new_start + offset
                    if place not in taken:
                        by_words.setdefault(old_from + old_start + offset, (place,))
            found.update(by_words)
    return found


def counterparts(
    base: Sequence[str],
    present: Sequence[str],
    base_times: Sequence[Time] | None = None,
    present_times: Sequence[Time] | None = None,
) -> dict[int, tuple[int, ...]]:
    """For each piece of ``base`` the pieces of ``present`` that hold its words now."""
    old = [_plain(text) for text in base]
    new = [_plain(text) for text in present]
    found: dict[int, tuple[int, ...]] = {}
    stretches = [(0, len(old), 0, len(new))]
    if base_times is not None and present_times is not None:
        # What is said at the same time is the same piece, whatever it reads now.
        # Two people may speak at once, so those of the same words come first.
        for old_keys, new_keys in (
            (
                list(zip(old, base_times, strict=True)),
                list(zip(new, present_times, strict=True)),
            ),
            (base_times, present_times),
        ):
            left = []
            for a, b, c, d in stretches:
                matcher = SequenceMatcher(None, old_keys[a:b], new_keys[c:d], autojunk=False)
                for kind, old_start, old_end, new_start, new_end in matcher.get_opcodes():
                    if kind == "equal":
                        for offset in range(old_end - old_start):
                            found[a + old_start + offset] = (c + new_start + offset,)
                    else:
                        left.append((a + old_start, a + old_end, c + new_start, c + new_end))
            stretches = left
    for a, b, c, d in stretches:
        found.update(_by_text(old[a:b], new[c:d], a, c))
    # A sentence that was moved past others is known by words that stand nowhere else.
    in_old, in_new = Counter(old), Counter(new)
    taken = {place for places in found.values() for place in places}
    for index, text in enumerate(old):
        if index not in found and in_old[text] == in_new[text] == 1:
            place = new.index(text)
            if place not in taken:
                found[index] = (place,)
    return found


def lay_corrections(
    base: Sequence[str],
    present: Sequence[str],
    corrections: Mapping[int, str],
    base_times: Sequence[Time] | None = None,
    present_times: Sequence[Time] | None = None,
) -> LaidCorrections:
    """What ``corrections`` of pieces of ``base`` mean for the ``present`` version."""
    places = counterparts(base, present, base_times, present_times)
    shown_by = Counter(place for found in places.values() for place in found)
    old = [_plain(text) for text in base]
    new = [_plain(text) for text in present]
    in_old, in_new = Counter(old), Counter(new)
    said_old = Counter(zip(old, base_times or (), strict=False))
    said_new = Counter(zip(new, present_times or (), strict=False))
    often = {text for counts in (in_old, in_new) for text, count in counts.items() if count > 1}

    def same(index: int, place: int) -> bool:
        return places.get(index) == (place,) and old[index] == new[place]

    def one_of_two_at_once(index: int) -> bool:
        """Whether two said the same at the same time, and one of them was changed since."""
        said = (old[index], base_times[index]) if base_times else None
        return said is not None and said_old[said] > 1 and said_old[said] != said_new[said]

    def doubtful(index: int, place: int) -> bool:
        """Whether another piece of the same words could be meant as well."""
        if old[index] not in often:
            return False
        if base_times and present_times and base_times[index] == present_times[place]:
            return one_of_two_at_once(index)
        return not (same(index - 1, place - 1) or same(index + 1, place + 1))

    result = LaidCorrections()
    for index, text in sorted(corrections.items()):
        found = places.get(index, ())
        one_for_one = len(found) == 1 and shown_by[found[0]] == 1
        if one_for_one:
            now = new[found[0]]
            if now != old[index] and in_old[old[index]] == in_new[old[index]] == 1:
                # Its time and its words point to two places, so neither may be overwritten.
                places_now = tuple(sorted((found[0], new.index(old[index]))))
                result.both_changed.append(BothChanged(index, places_now))
                continue
            if now == _plain(text):
                result.already_there[index] = found[0]
                continue
            if now == old[index] and not doubtful(index, found[0]):
                result.places[index] = found[0]
                continue
        # Nobody could tell which of the two a correction would overwrite.
        replaceable = one_for_one and not one_of_two_at_once(index)
        result.both_changed.append(BothChanged(index, found, replaceable))
    return result
