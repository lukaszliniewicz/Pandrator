"""Let the passages of a text follow its subtitle rows.

A person edits rows: words, line breaks, times, speakers, and where one row ends
and the next begins. What is saved is exactly that. The passages underneath,
which translation, speech and evidence refer to, are worked out from the rows
again: each word finds the passage it belonged to, and a passage that no change
touched stays as it was, to the letter.
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from itertools import groupby
from typing import Any

from .text_units import joined_as_in
from .words_in_rows import Word, words_of


@dataclass(frozen=True, slots=True)
class Row:
    """One subtitle: what is on the screen from ``start_ms`` to ``end_ms``."""

    text: str
    start_ms: int
    end_ms: int
    speaker: str = ""
    id: str = ""
    #: For a row of the new text: the rows of the old one it was made from.
    origins: tuple[str, ...] = ()
    #: For a row of the old text: the passages it is known to show.
    passage_ids: tuple[str, ...] = ()
    #: Whether a new utterance begins with this row, which ends the sentence before it.
    opens: bool = False

    def shows_the_same_as(self, other: Row) -> bool:
        return (self.text, self.start_ms, self.end_ms, self.speaker) == (
            other.text,
            other.start_ms,
            other.end_ms,
            other.speaker,
        )


@dataclass(frozen=True, slots=True)
class RowPassages:
    #: The passages of the new text. ``source_passage_ids`` names those they come from.
    passages: list[dict[str, Any]]
    #: For each new row, the positions in ``passages`` of those it shows.
    owners: list[tuple[int, ...]]


@dataclass(slots=True)
class _Part:
    """The words of one passage within one row."""

    row: int
    first: Word
    last: Word
    opens_row: bool
    closes_row: bool


@dataclass(slots=True)
class _Found:
    """What the new rows hold of one old passage, or of no passage at all."""

    passage: int | None
    parts: list[_Part] = field(default_factory=list)


def _aligned_owners(old: Sequence[tuple[str, int]], new: Sequence[str]) -> list[int | None]:
    """For each new word the passage of the old word whose place it takes."""
    owners: list[int | None] = [None] * len(new)
    if not old:
        return owners
    matcher = SequenceMatcher(None, [key for key, _owner in old], new, autojunk=False)
    for kind, old_start, old_end, new_start, new_end in matcher.get_opcodes():
        if kind == "delete":
            continue
        if kind == "insert":
            # An added word goes with the word before it.
            owner = old[max(0, old_start - 1)][1]
            owners[new_start:new_end] = [owner] * (new_end - new_start)
            continue
        for position in range(new_start, new_end):
            share = (position - new_start) * (old_end - old_start) // (new_end - new_start)
            owners[position] = old[old_start + share][1]
    return owners


def _overlap(left: Row, right: Mapping[str, Any]) -> int:
    return min(left.end_ms, right["end_ms"]) - max(left.start_ms, right["start_ms"])


def _candidates(passages: Sequence[Mapping[str, Any]], rows: Sequence[Row]) -> list[list[int]]:
    """The passages each old row may show, in the order of the text."""
    by_id = {str(passage["id"]): index for index, passage in enumerate(passages)}
    by_cue: dict[str, list[int]] = {}
    for index, passage in enumerate(passages):
        for cue_id in passage.get("source_cue_ids") or ():
            by_cue.setdefault(str(cue_id), []).append(index)
    order = sorted(range(len(passages)), key=lambda index: passages[index]["start_ms"])
    starts = [passages[index]["start_ms"] for index in order]
    longest = max((item["end_ms"] - item["start_ms"] for item in passages), default=0)
    found: list[list[int]] = []
    for row in rows:
        known = sorted({by_id[value] for value in row.passage_ids if value in by_id})
        if not known:
            known = sorted(set(by_cue.get(row.id, ())))
        if not known:
            # A row may run past the window of its passage, so its neighbours count as well.
            first = bisect_right(starts, row.start_ms - longest)
            near = [
                place
                for place in range(first, bisect_right(starts, row.end_ms))
                if _overlap(row, passages[order[place]]) > 0
            ]
            if near:
                near = range(max(0, near[0] - 1), min(len(order), near[-1] + 2))
            near = [order[place] for place in near]
            same = [
                index
                for index in near
                if not row.speaker
                or not passages[index].get("speaker")
                or str(passages[index]["speaker"]).casefold() == row.speaker.casefold()
            ]
            known = sorted(same or near)
        found.append(known)
    return found


def _old_owners(
    passages: Sequence[Mapping[str, Any]], rows: Sequence[Row], words: Sequence[Sequence[Word]]
) -> list[list[int | None]]:
    """For each word of the old rows the passage it belongs to."""
    passage_words: dict[int, list[str]] = {}
    taken = [0] * len(passages)
    owners: list[list[int | None]] = []
    for row_words, candidates in zip(words, _candidates(passages, rows), strict=True):
        if len(candidates) == 1:
            owner = candidates[0]
            found: list[int | None] = [owner] * len(row_words)
        else:
            for index in candidates:
                if index not in passage_words:
                    passage_words[index] = [
                        word.key for word in words_of(str(passages[index]["text"]))
                    ]
            # What earlier rows have shown already is not looked for again.
            old = [
                (key, index) for index in candidates for key in passage_words[index][taken[index] :]
            ]
            found = _aligned_owners(old, [word.key for word in row_words])
        for index in candidates:
            taken[index] += found.count(index)
        owners.append(found)
    return owners


def _groups(
    old_ids: Mapping[str, int], new: Sequence[Row]
) -> Iterable[tuple[list[int], list[int]]]:
    """Old and new rows that were made into each other, as positions."""
    parent: dict[tuple[str, int], tuple[str, int]] = {}

    def find(node: tuple[str, int]) -> tuple[str, int]:
        parent.setdefault(node, node)
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    for index, row in enumerate(new):
        find(("new", index))
        for origin in row.origins:
            if origin in old_ids:
                parent[find(("old", old_ids[origin]))] = find(("new", index))
    groups: dict[tuple[str, int], tuple[list[int], list[int]]] = {}
    for node in sorted(parent, key=lambda item: item[1]):
        groups.setdefault(find(node), ([], []))[node[0] == "new"].append(node[1])
    return groups.values()


def _new_owners(
    old: Sequence[Row],
    old_words: Sequence[Sequence[Word]],
    old_owners: Sequence[Sequence[int | None]],
    new: Sequence[Row],
    new_words: Sequence[Sequence[Word]],
) -> tuple[list[list[int | None]], set[int]]:
    """For each word of the new rows its passage, and the old rows that did not change."""
    old_ids = {row.id: index for index, row in enumerate(old) if row.id}
    owners: list[list[int | None]] = [[None] * len(words) for words in new_words]
    unchanged: set[int] = set()
    for old_group, new_group in _groups(old_ids, new):
        if len(old_group) == len(new_group) == 1 and new[new_group[0]].shows_the_same_as(
            old[old_group[0]]
        ):
            owners[new_group[0]] = list(old_owners[old_group[0]])
            unchanged.add(old_group[0])
            continue
        before = [
            (word.key, owner)
            for index in old_group
            for word, owner in zip(old_words[index], old_owners[index], strict=True)
            if owner is not None
        ]
        found = _aligned_owners(
            before, [word.key for index in new_group for word in new_words[index]]
        )
        position = 0
        for index in new_group:
            count = len(new_words[index])
            owners[index] = found[position : position + count]
            position += count
    return owners, unchanged


def _voice(row: Row) -> str:
    return row.speaker.casefold()


def _spoken_between(owners: Sequence[Sequence[int | None]]) -> set[tuple[int, int | None]]:
    """Pairs of passages of which the second is shown between two rows of the first."""
    runs = [owner for row in owners for owner, _words in groupby(row)]
    latest: dict[int, int] = {}
    between: set[tuple[int, int | None]] = set()
    for position, owner in enumerate(runs):
        if owner is None:
            continue
        since = latest.get(owner, position)
        between.update((owner, other) for other in runs[since + 1 : position])
        latest[owner] = position
    return between


def _found_passages(
    rows: Sequence[Row],
    words: Sequence[Sequence[Word]],
    owners: Sequence[Sequence[int | None]],
    touched: set[int],
    between_before: set[tuple[int, int | None]],
) -> list[_Found]:
    """The passages in the order in which the rows show them.

    One is divided where somebody changed the speaker, where a new utterance
    begins, and where the same speaker now says something else in the middle
    of it, which ``touched`` learns here.
    """
    found: list[_Found] = []
    latest: dict[int, _Found] = {}
    runs: list[tuple[int | None, str]] = []
    run_of: dict[int, int] = {}
    for index, (row, row_words, row_owners) in enumerate(zip(rows, words, owners, strict=True)):
        voice = _voice(row)
        start = 0
        while start < len(row_words):
            owner = row_owners[start]
            end = start
            while end + 1 < len(row_words) and row_owners[end + 1] == owner:
                end += 1
            part = _Part(
                index, row_words[start], row_words[end], start == 0, end == len(row_words) - 1
            )
            known = latest.get(owner) if owner is not None else None
            if known is not None and owner is not None:
                new_here = row.opens and start == 0 and known.parts[-1].row != index
                interrupted = any(
                    speaker == voice
                    and other != owner
                    and (other is None or (owner, other) not in between_before)
                    for other, speaker in runs[run_of[owner] + 1 :]
                )
                if new_here or interrupted:
                    touched.add(owner)
                    known = None
                elif owner in touched and _voice(rows[known.parts[-1].row]) != voice:
                    known = None
            if known is None:
                known = _Found(owner)
                found.append(known)
                if owner is not None:
                    latest[owner] = known
            known.parts.append(part)
            if owner is not None:
                run_of[owner] = len(runs)
            runs.append((owner, voice))
            start = end + 1
    return found


def _share(row: Row, position: int) -> int:
    """The moment at which a letter of the row is spoken, if all took the same time."""
    return row.start_ms + (row.end_ms - row.start_ms) * position // max(1, len(row.text))


def _keeps_edge(old: Row | None, new: Row, at_edge: bool, name: str) -> bool:
    """Whether a passage still begins (or ends) in the row, and at the place, where it did."""
    if old is None:
        return False
    return old.shows_the_same_as(new) or (at_edge and getattr(old, name) == getattr(new, name))


def _window(
    found: _Found,
    rows: Sequence[Row],
    passage: Mapping[str, Any] | None,
    shown: tuple[Row, Row] | None,
    said: int,
) -> tuple[int, int]:
    """When a changed passage is spoken.

    ``shown`` are the old rows it began and ended in, and ``said`` is the end of the
    passage before it in the same row.
    """
    first, last = found.parts[0], found.parts[-1]
    opening, closing = rows[first.row], rows[last.row]
    start = opening.start_ms if first.opens_row else _share(opening, first.first.start)
    end = closing.end_ms if last.closes_row else _share(closing, last.last.end)
    if passage is not None:
        # What is known from the recording stays as long as it fits the rows.
        old_start, old_end = passage["start_ms"], passage["end_ms"]
        begins_there = first.opens_row and old_start < opening.end_ms
        ends_there = last.closes_row and old_end > closing.start_ms
        if (
            _keeps_edge(shown and shown[0], opening, begins_there, "start_ms")
            or not first.opens_row
            and opening.start_ms <= old_start < opening.end_ms
        ):
            start = old_start
        if (
            _keeps_edge(shown and shown[1], closing, ends_there, "end_ms")
            or not last.closes_row
            and closing.start_ms < old_end <= closing.end_ms
        ):
            end = old_end
    if not first.opens_row:
        # Two passages in one row: the second begins when the first has ended.
        start = max(start, said)
    if end <= start:
        end = closing.end_ms
    return start, max(end, start + 1)


def _keep_apart(
    found: Sequence[_Found],
    result: Sequence[dict[str, Any]],
    changed: set[int],
    rows: Sequence[Row],
) -> None:
    """Rows that follow each other show sentences that are spoken one after the other.

    The recording can have a sentence begin before its row, so that a row
    somebody made longer would end within it. What changed gives way.
    """
    latest: dict[str, int] = {}
    for index, passage in enumerate(result):
        voice = _voice(rows[found[index].parts[0].row])
        before = latest.get(voice)
        latest[voice] = index
        if before is None or not {before, index} & changed:
            continue
        earlier = result[before]
        in_turn = (
            rows[found[before].parts[-1].row].end_ms <= rows[found[index].parts[0].row].start_ms
        )
        if not in_turn or passage["start_ms"] >= earlier["end_ms"]:
            continue
        if before in changed and earlier["start_ms"] < passage["start_ms"]:
            earlier["end_ms"] = passage["start_ms"]
        elif index in changed and earlier["end_ms"] < passage["end_ms"]:
            passage["start_ms"] = earlier["end_ms"]


def _text(found: _Found, rows: Sequence[Row], known: str) -> str:
    return joined_as_in(
        (
            line
            for part in found.parts
            for line in rows[part.row].text[part.first.start : part.last.end].splitlines()
        ),
        known,
    )


def passages_for_rows(
    passages: Sequence[Mapping[str, Any]], old: Sequence[Row], new: Sequence[Row]
) -> RowPassages:
    """The passages of ``new``, made from those of ``old`` by what became of each word."""
    of_text = {text: words_of(text) for text in {row.text for row in (*old, *new)}}
    old_words = [of_text[row.text] for row in old]
    new_words = [of_text[row.text] for row in new]
    old_owners = _old_owners(passages, old, old_words)
    owners, unchanged = _new_owners(old, old_words, old_owners, new, new_words)
    touched: set[int] = set()
    shown: dict[int, tuple[Row, Row]] = {}
    for index, row_owners in enumerate(old_owners):
        for owner in row_owners:
            if owner is None:
                continue
            shown[owner] = (shown[owner][0] if owner in shown else old[index], old[index])
            if index not in unchanged:
                touched.add(owner)
    result: list[dict[str, Any]] = []
    of_row: list[list[int]] = [[] for _row in new]
    # For each row the end of the last passage that ends in it.
    ended: dict[int, int] = {}
    changed: set[int] = set()
    all_found = _found_passages(new, new_words, owners, touched, _spoken_between(old_owners))
    for found in all_found:
        for part in found.parts:
            if len(result) not in of_row[part.row]:
                of_row[part.row].append(len(result))
        source = passages[found.passage] if found.passage is not None else None
        if source is not None and found.passage not in touched:
            ended[found.parts[-1].row] = source["end_ms"]
            result.append({**source, "source_passage_ids": [source["id"]]})
            continue
        first, last = found.parts[0], found.parts[-1]
        start, end = _window(
            found,
            new,
            source,
            shown.get(found.passage) if found.passage is not None else None,
            ended.get(first.row, 0),
        )
        ended[last.row] = end
        changed.add(len(result))
        result.append(
            {
                **(source or {}),
                "text": _text(found, new, str(source["text"]) if source is not None else ""),
                "start_ms": start,
                "end_ms": end,
                "speaker": new[first.row].speaker,
                "source_passage_ids": [source["id"]] if source is not None else [],
            }
        )
    _keep_apart(all_found, result, changed, new)
    return RowPassages(result, [tuple(indexes) for indexes in of_row])
