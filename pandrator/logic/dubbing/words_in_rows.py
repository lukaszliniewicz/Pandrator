"""The words of a subtitle and where they stand in it."""

from __future__ import annotations

from dataclasses import dataclass

import regex

# Scripts that write without spaces are compared letter by letter.
_TOKENS = regex.compile(
    r"[\p{Han}\p{Hiragana}\p{Katakana}\p{Thai}\p{Lao}\p{Khmer}\p{Myanmar}]\p{M}*"
    r"|[^\s\p{Han}\p{Hiragana}\p{Katakana}\p{Thai}\p{Lao}\p{Khmer}\p{Myanmar}]+"
)
_SIGN = regex.compile(r".\p{M}*", regex.DOTALL)
_LETTERS = regex.compile(r"[^\p{L}\p{N}]+")


@dataclass(frozen=True, slots=True)
class Word:
    #: What is compared: its letters and digits in lower case, or its signs if it has none.
    key: str
    start: int
    end: int


def words_of(text: str) -> list[Word]:
    words: list[Word] = []
    for match in _TOKENS.finditer(text):
        key = _LETTERS.sub("", match.group()).casefold()
        if key:
            words.append(Word(key, match.start(), match.end()))
            continue
        # Signs that belong to no word count one by one: in Japanese a row can
        # end between a full stop and the bracket after it.
        words.extend(
            Word(sign.group(), sign.start(), sign.end())
            for sign in _SIGN.finditer(text, match.start(), match.end())
        )
    return words
