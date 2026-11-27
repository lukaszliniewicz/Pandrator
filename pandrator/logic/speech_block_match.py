"""Match the blocks of a rebuilt speech plan to the blocks it replaces.

Preparing a plan again cuts the text into new blocks with new IDs. Both block
lists are cuts of nearly the same text, so they are matched by the text itself,
in reading order: whitespace is set aside, the two texts are walked side by
side, and each new block is placed on the old blocks that hold its characters.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import accumulate, pairwise

SAME = "same"
EDITED = "edited"
DERIVED = "derived"

# An anchor long enough that finding it somewhere else in a book is unlikely.
# A wrong anchor costs matches, never correctness: a block is only placed on
# old text that equals it character for character.
_ANCHOR_CHARS = 48
_MIN_ANCHOR_CHARS = 16
# Block starts tried on each side of a difference before the nearest is taken,
# and how far the search goes on when none of them is found.
_NEAR_STARTS = 6
_FAR_STARTS = 200
_COMPARE_CHUNK = 4096


@dataclass(frozen=True)
class BlockMatch:
    """One new block and the old blocks it came from.

    ``new`` and ``parents`` index the two input lists. ``kind`` is:

    - ``same``: the block is one old block, with identical text;
    - ``edited``: the block stands where one old block stood, with other
      text. Between boundaries both cuts share, as many new blocks as old ones
      are taken as those blocks, in order;
    - ``derived``: the block's text is unchanged text of its parents, cut at
      other boundaries. ``skip`` counts the characters of the first parent,
      whitespace aside, that come before the block.
    """

    new: int
    kind: str
    parents: tuple[int, ...]
    skip: int = 0


@dataclass(frozen=True)
class DerivedSlice:
    """Where a ``derived`` block lies in the text of its joined parents.

    ``seams`` is the text to join consecutive parents with, ``text`` the
    joined text, and ``text[start:end]`` the block.
    """

    text: str
    seams: tuple[str, ...]
    start: int
    end: int


def _unspaced(text: str) -> str:
    return "".join(text.split())


def _common_prefix(a: str, i: int, b: str, j: int) -> int:
    """Length of the common prefix of ``a[i:]`` and ``b[j:]``."""
    limit = min(len(a) - i, len(b) - j)
    done = 0
    while done < limit:
        size = min(_COMPARE_CHUNK, limit - done)
        if a[i + done : i + done + size] == b[j + done : j + done + size]:
            done += size
            continue
        low, high = 0, size
        while high - low > 1:
            middle = (low + high) // 2
            if a[i + done + low : i + done + middle] == b[j + done + low : j + done + middle]:
                low = middle
            else:
                high = middle
        return done + low
    return done


def _anchors(
    text: str, bounds: list[int], start: int, other: str, other_start: int, tries: range
) -> list[tuple[int, int]]:
    """Where blocks of ``text`` that begin at or after ``start`` begin in ``other``."""
    first = bisect_left(bounds, start)
    found: list[tuple[int, int]] = []
    for index in tries:
        if first + index >= len(bounds) - 1:
            break
        offset = bounds[first + index]
        anchor = text[offset : offset + _ANCHOR_CHARS]
        if len(anchor) < _MIN_ANCHOR_CHARS:
            continue
        position = other.find(anchor, other_start)
        if position >= 0:
            found.append((offset, position))
    return found


def _resync(
    a: str, a_bounds: list[int], i: int, b: str, b_bounds: list[int], j: int
) -> tuple[int, int] | None:
    """The nearest place after a difference where the two texts agree again."""

    def candidates(tries: range) -> list[tuple[int, int]]:
        return _anchors(a, a_bounds, i, b, j, tries) + [
            (position, offset) for offset, position in _anchors(b, b_bounds, j, a, i, tries)
        ]

    found = candidates(range(_NEAR_STARTS))
    for index in range(_NEAR_STARTS, _NEAR_STARTS + _FAR_STARTS):
        if found:
            break
        found = candidates(range(index, index + 1))
    if not found:
        return None
    return min(found, key=lambda pair: (pair[0] - i) + (pair[1] - j))


def _equal_stretches(
    a: str, a_bounds: list[int], b: str, b_bounds: list[int]
) -> list[tuple[int, int, int]]:
    """Runs ``(a offset, b offset, length)`` where the texts agree, in order."""
    stretches: list[tuple[int, int, int]] = []
    i = j = 0
    while i < len(a) and j < len(b):
        length = _common_prefix(a, i, b, j)
        if length:
            stretches.append((i, j, length))
            i += length
            j += length
            if i == len(a) or j == len(b):
                break
        found = _resync(a, a_bounds, i, b, b_bounds, j)
        if found is None:
            break
        i, j = found
    return stretches


def match_blocks(old: Sequence[str], new: Sequence[str]) -> list[BlockMatch]:
    """Place each block of ``new`` on the blocks of ``old`` it came from.

    Matches come in reading order, at most one per new block. A new block
    without a match has no counterpart: its text was added, or changed together
    with its boundaries. Blank blocks are never matched.
    """
    old_at = [index for index, text in enumerate(old) if text.strip()]
    new_at = [index for index, text in enumerate(new) if text.strip()]
    old_parts = [_unspaced(old[index]) for index in old_at]
    new_parts = [_unspaced(new[index]) for index in new_at]
    a, b = "".join(old_parts), "".join(new_parts)
    a_bounds = [0, *accumulate(len(part) for part in old_parts)]
    b_bounds = [0, *accumulate(len(part) for part in new_parts)]
    stretches = _equal_stretches(a, a_bounds, b, b_bounds)
    stretch_starts = [other_start for _start, other_start, _length in stretches]
    matches: dict[int, BlockMatch] = {}
    # A block whose every character lies in one agreeing run is unchanged text.
    for j, index in enumerate(new_at):
        k = bisect_right(stretch_starts, b_bounds[j]) - 1
        if k < 0:
            continue
        start, other_start, length = stretches[k]
        if b_bounds[j + 1] > other_start + length:
            continue
        low = b_bounds[j] - other_start + start
        high = b_bounds[j + 1] - other_start + start
        first = bisect_right(a_bounds, low) - 1
        last = bisect_left(a_bounds, high) - 1
        parents = tuple(old_at[first : last + 1])
        if first == last and a_bounds[first] == low and a_bounds[first + 1] == high:
            kind = SAME if old[parents[0]] == new[index] else EDITED
            matches[index] = BlockMatch(index, kind, parents)
        else:
            matches[index] = BlockMatch(index, DERIVED, parents, low - a_bounds[first])
    # Between boundaries both cuts share, as many new blocks as old ones are
    # those blocks with their text changed, in order. Whether an entry made
    # for the old text still fits is for its reader to judge.
    b_bound_at = {offset: position for position, offset in enumerate(b_bounds)}
    shared = {(0, 0), (len(old_at), len(new_at))}
    for start, other_start, length in stretches:
        for position in range(
            bisect_left(a_bounds, start), bisect_right(a_bounds, start + length)
        ):
            other = b_bound_at.get(a_bounds[position] - start + other_start)
            if other is not None:
                shared.add((position, other))
    for (i1, j1), (i2, j2) in pairwise(sorted(shared)):
        if i2 - i1 != j2 - j1:
            continue
        for i, j in zip(range(i1, i2), range(j1, j2), strict=True):
            if new_at[j] not in matches:
                # A short line after a change, too short to find again, can
                # stand here with its text as it was.
                kind = SAME if old[old_at[i]] == new[new_at[j]] else EDITED
                matches[new_at[j]] = BlockMatch(new_at[j], kind, (old_at[i],))
    return [matches[index] for index in sorted(matches)]


def _gaps(text: str) -> list[str]:
    """The whitespace that follows each character of ``text`` that is not whitespace."""
    gaps: list[str] = []
    index = 0
    while index < len(text):
        end = index + 1
        while end < len(text) and text[end].isspace():
            end += 1
        gaps.append(text[index + 1 : end])
        index = end
    return gaps


def derived_slice(parents: Sequence[str], text: str, skip: int) -> DerivedSlice | None:
    """Join the parents of a ``derived`` block so that the block is a slice.

    Where two parents meet inside the block, they are joined with the block's
    own whitespace at that place. ``None`` when a text has outer whitespace, or
    when the block spaces its words differently from a parent, so that it is
    not a slice of them.
    """
    if not parents or not text or any(value != value.strip() for value in (*parents, text)):
        return None
    gaps = _gaps(text)
    sizes = [len(_unspaced(parent)) for parent in parents]
    seams: list[str] = []
    for end in list(accumulate(sizes))[:-1]:
        inside = end - skip
        if not 0 < inside < len(gaps):
            return None
        seams.append(gaps[inside - 1])
    joined = parents[0]
    for seam, parent in zip(seams, parents[1:], strict=True):
        joined += seam + parent
    start = 0
    for _ in range(skip):
        start += 1
        while start < len(parents[0]) and parents[0][start].isspace():
            start += 1
    end = start + len(text)
    if joined[start:end] != text:
        return None
    return DerivedSlice(joined, tuple(seams), start, end)
