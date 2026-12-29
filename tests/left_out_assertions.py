"""Shared checks that cleaning lost no word and recorded its place correctly."""

from __future__ import annotations

import re
from collections import Counter

from pandrator.logic.source_cleaning.left_out import BEFORE_CHARS, LeftOut, cleaned_paragraphs

WORD_RE = re.compile(r"[^\W\d_]+", re.UNICODE)


def words(text: str) -> Counter[str]:
    return Counter(WORD_RE.findall(str(text or "").lower()))


def assert_words_accounted_for(
    source: str,
    cleaned: str,
    left_out: list[LeftOut],
    *,
    named_rules: tuple[str, ...] = (),
) -> None:
    """Every word of the source is in the cleaned text or in the left-out list."""
    accounted = words(cleaned)
    for entry in left_out:
        if entry.replaces:
            # The shortened paragraph stays in the cleaned text; only the
            # difference in words is left out.
            accounted = accounted - words(entry.before)
            counted = Counter({key: value * entry.count for key, value in words(entry.text).items()})
            accounted = accounted + counted
        else:
            counted = Counter({key: value * entry.count for key, value in words(entry.text).items()})
            accounted = accounted + counted
    missing = words(source) - accounted
    assert not missing, f"Words with no left-out entry ({', '.join(named_rules)}): {missing}"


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
