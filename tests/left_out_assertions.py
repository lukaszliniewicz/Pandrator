"""Shared checks of what cleaning promises about a person's text.

Every word of the source is in the cleaned text or once in the list of what was
left out, and putting an entry back changes nothing but its own place.
"""

from __future__ import annotations

import random
import re
from collections import Counter

from pandrator.logic.source_cleaning.left_out import BEFORE_CHARS, LeftOut, cleaned_paragraphs

# A number is a word too, also one that is set close to a word: "harbour12".
WORD_RE = re.compile(r"[^\W\d_]+|\d+", re.UNICODE)
# Signs that cleaning adds; they are no words of the source.
_ADDED_SIGNS_RE = re.compile(r"\[\[Chapter\]\]|\[Footnote:")


def words(text: str) -> Counter[str]:
    return Counter(WORD_RE.findall(_ADDED_SIGNS_RE.sub(" ", str(text or "")).lower()))


def assert_words_accounted_for(
    source: str,
    cleaned: str,
    left_out: list[LeftOut],
    *,
    named_rules: tuple[str, ...] = (),
    added: str = "",
) -> None:
    """Every word of the source is in the cleaned text or once in the left-out list.

    The rule ``footnote_marker`` allows the number of a note to go unlisted, in
    the text and before the note. ``added`` holds words that cleaning wrote
    itself, such as a title taken from the table of contents.
    """
    paragraphs = cleaned_paragraphs(cleaned)
    listed: Counter[str] = Counter()
    for entry in left_out:
        # These paragraphs stand in the text in place of the entry's own words.
        for index in range(entry.before_index or 0, (entry.before_index or 0) + entry.replaces):
            assert paragraphs[index], f"Two entries stand for one paragraph: {entry}"
            paragraphs[index] = ""
        for word, number in words(entry.text).items():
            listed[word] += number * entry.count
    accounted = words("\n\n".join(paragraphs)) + listed
    missing = words(source) - accounted
    if "footnote_marker" in named_rules:
        missing = Counter(
            {word: n for word, n in missing.items() if not (word.isdigit() and len(word) <= 3)}
        )
    assert not missing, f"Words with no left-out entry ({', '.join(named_rules)}): {missing}"
    more = accounted - words(source) - words(added)
    twice = {word: number for word, number in more.items() if word in listed}
    assert not twice, f"Words that are in the list and somewhere else as well: {twice}"


def assert_before_matches_cleaned_text(cleaned: str, left_out: list[LeftOut]) -> None:
    """Each entry's before is found in the cleaned text at before_index."""
    paragraphs = cleaned_paragraphs(cleaned)
    for entry in left_out:
        assert len(entry.before) <= BEFORE_CHARS, entry
        if not entry.before:
            assert entry.before_index is None, entry
            continue
        index = entry.before_index
        assert index is not None and 0 <= index < len(paragraphs), (entry, len(paragraphs))
        assert paragraphs[index].startswith(entry.before), (entry, paragraphs[index])
        assert index + entry.replaces <= len(paragraphs), entry
    assert len({entry.entry_id for entry in left_out}) == len(left_out)


def put_back(cleaned: str, left_out: list[LeftOut], entry: LeftOut) -> tuple[str, list[LeftOut]]:
    """One click: the new text, and the list of what is still left out."""
    from pandrator.web.sources.source_left_out import insert_passages, shift_entries

    text, placements, shifts = insert_passages(cleaned, [entry])
    assert placements == [], entry
    return text, shift_entries([item for item in left_out if item is not entry], shifts, text)


def assert_each_goes_back_to_its_own_place(
    source: str,
    cleaned: str,
    left_out: list[LeftOut],
    *,
    named_rules: tuple[str, ...] = (),
    added: str = "",
    seed: int = 0,
) -> str:
    """Putting an entry back changes nothing but its own place.

    Holds for each entry alone and for all of them, one after the other in any
    order. Returns the text with everything put back.
    """
    from pandrator.web.sources.source_left_out import insert_passages

    before = cleaned_paragraphs(cleaned)
    for entry in left_out:
        if entry.part:
            continue
        text, remaining = put_back(cleaned, left_out, entry)
        start = len(before) if entry.before_index is None else entry.before_index
        assert cleaned_paragraphs(text) == [
            *before[:start],
            *cleaned_paragraphs(entry.text) * entry.count,
            *before[start + entry.replaces :],
        ], entry
        assert_before_matches_cleaned_text(text, remaining)
        assert_words_accounted_for(source, text, remaining, named_rules=named_rules, added=added)

    at_once = insert_passages(cleaned, [entry for entry in left_out if not entry.part])[0]
    clicks = random.Random(seed)
    text, remaining = cleaned, list(left_out)
    while waiting := [entry for entry in remaining if not entry.part]:
        text, remaining = put_back(text, remaining, clicks.choice(waiting))
        assert_before_matches_cleaned_text(text, remaining)
        assert_words_accounted_for(source, text, remaining, named_rules=named_rules, added=added)
    assert text == at_once
    return text
