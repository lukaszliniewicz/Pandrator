"""Sentence ends and clause marks shared by text preparation, speech blocks and review.

One set of marks for every script Pandrator prepares, so a sentence end in
Hindi, Arabic, Armenian, Ethiopic, Burmese or Khmer is never given a second
full stop and is never mistaken for a mid-sentence clause.
"""

from __future__ import annotations

import re

# U+037E is the Greek question mark; Greek also writes it as ASCII `;`,
# handled by the language-aware callers.
SENTENCE_ENDS = frozenset(
    ".!?…。！？｡．‥⋯﹒﹖﹗\u037e"
    "\u0964\u0965"  # Devanagari danda, double danda
    "\u061f"  # Arabic question mark
    "\u06d4"  # Urdu / Arabic full stop
    "\u0589"  # Armenian full stop
    "\u1362"  # Ethiopic full stop
    "\u104b"  # Burmese full stop
    "\u17d4"  # Khmer full stop
)
GREEK_QUESTION_MARKS = frozenset(";")
STRONG_CLAUSE_MARKS = frozenset(";:\u2014\u2013\uff1b\uff1a\u061b")
WEAK_CLAUSE_MARKS = frozenset(",\u060c\uff0c\u3001")
# Only marks that can close: a Japanese or Chinese opening quote belongs to
# the sentence after it.
CLOSING_MARKS = frozenset(
    "\"'“‘”’»›«‹)]}）］｝〕】〉》〙〛」』〟〞〃"
)

_CLOSING_PATTERN = "[" + re.escape("".join(sorted(CLOSING_MARKS))) + "]*"
SENTENCE_END_PATTERN = (
    "[" + re.escape("".join(sorted(SENTENCE_ENDS))) + "]" + _CLOSING_PATTERN
)
SENTENCE_END_RE = re.compile(SENTENCE_END_PATTERN + r"$")
STRONG_CLAUSE_PATTERN = (
    "[" + re.escape("".join(sorted(STRONG_CLAUSE_MARKS))) + "]" + _CLOSING_PATTERN
)
WEAK_CLAUSE_PATTERN = (
    "[" + re.escape("".join(sorted(WEAK_CLAUSE_MARKS))) + "]" + _CLOSING_PATTERN
)
# After_sentence: a run of sentence marks (mixed scripts included) is one
# ending, not one per mark. ASCII-only runs need whitespace or end of text so
# decimals and version numbers are never cut; a run with a full-width or
# non-Latin mark ends the sentence wherever it appears.
_ASCII_ENDS = frozenset(".!?…")
_NON_ASCII_ENDS = SENTENCE_ENDS - _ASCII_ENDS
_ASCII_CLASS = "[" + re.escape("".join(sorted(_ASCII_ENDS))) + "]"
_NON_ASCII_CLASS = "[" + re.escape("".join(sorted(_NON_ASCII_ENDS))) + "]"
_ANY_END_CLASS = "[" + re.escape("".join(sorted(SENTENCE_ENDS))) + "]"
# A run is looked at once, from its first mark: a row of dots in a table of
# contents would take a time that grows with the square of its length.
AFTER_SENTENCE_RE = re.compile(
    # A full-width point between two digits is a decimal point.
    f"(?<!{_ANY_END_CLASS})(?!(?<=\\d)\uff0e\\d)(?:"
    f"{_ANY_END_CLASS}++{_CLOSING_PATTERN}(?=\\s|$)"
    f"|{_ASCII_CLASS}*+{_NON_ASCII_CLASS}{_ANY_END_CLASS}*+{_CLOSING_PATTERN})"
)
