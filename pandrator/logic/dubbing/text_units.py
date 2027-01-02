"""Unicode-safe text seams and subtitle layout units.

Layout units are NOT linguistic words and must never be used to cut speech
blocks. Python character offsets remain code-point offsets; only display
capacity and reading-speed calculations use the weighted grapheme counts here.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from functools import lru_cache

import regex

_CJK = regex.compile(r"[\p{Han}\p{Hiragana}\p{Katakana}\p{Hangul}]")
_UNSPACED = regex.compile(r"[\p{Han}\p{Hiragana}\p{Katakana}]")
_HANGUL = regex.compile(r"\p{Hangul}")
_GRAPHEMES = regex.compile(r"\X")
_INLINE_SPACE = re.compile(r"[^\S\n\r\u00a0\u2000-\u200a\u202f\u205f\u3000]+")
_LINE_BREAK = re.compile(r"[ \t]*[\r\n]+[ \t]*")
# Caption text is laid out on ordinary white space; a no-break, narrow
# no-break or thin space belongs to the words around it.
_WORD_SPACE = re.compile(r"[ \t\r\n\f\v]+")
# Conservative kinsoku guards, not a replacement for a language-specific
# morphological analyser or a complete Unicode line-breaking implementation.
NO_LINE_START = frozenset(
    ",.!?:;%)]}…、。，．！？：；％）］｝」』】〉》〕〗〙〛"
    "ぁぃぅぇぉっゃゅょゎゕゖァィゥェォッャュョヮヵヶー々ゝゞヽヾ"
    "ｧｨｩｪｫｯｬｭｮｰﾞﾟ"
)
NO_LINE_END = frozenset("([{（［｛「『【〈《〔〖〘〚")
_CJK_PUNCTUATION = frozenset("、。，．！？：；（）［］｛｝「」『』【】〈〉《》〔〕")
_NO_SPACE_BEFORE = frozenset(",.!?:;%)]}…、。，．！？：；％）］｝」』】〉》〕\u201d\u2019")
_NO_SPACE_AFTER = NO_LINE_END | frozenset("£€$")
_APOSTROPHES = frozenset("'\u2019")
# Endings a speech recogniser may report as a word of their own: it + 's.
_WORD_ENDING = re.compile(r"['\u2019](?:s|t|re|ve|ll|d|m)(?!\w)", re.IGNORECASE)
# 'I, 't, '¿Qué: a word follows at once, unlike in a closing quote with a dash.
_APOSTROPHE_WORD = re.compile(r"['\u2019][¿¡(\[{“„«\"‘]*\w")
# These write such words apart: in 's avonds, op 't moment, dis 'n boom.
_APOSTROPHE_WORD_LANGUAGES = frozenset({"nl", "dutch", "af", "afrikaans", "fy"})


def contains_cjk(text: str) -> bool:
    value = str(text or "")
    return not value.isascii() and bool(_CJK.search(value))


def infer_cjk_language(text: str) -> str:
    """Only infer a script family when no usable language metadata exists."""
    value = str(text or "")
    if regex.search(r"[\p{Hiragana}\p{Katakana}]", value):
        return "ja"
    if _HANGUL.search(value):
        return "ko"
    return "zh" if regex.search(r"\p{Han}", value) else ""


def _starts_with_apostrophe_word(left: str, right: str) -> bool:
    """Whether ``right`` opens with a word like 'I or 't, not with a closing quote."""
    return bool(_APOSTROPHE_WORD.match(right)) and not _UNSPACED.search(left[-1] + right[1:2])


def fragment_separator(left: str, right: str) -> str:
    """Join transcript/cue fragments without manufacturing Japanese spaces.

    The fragments are cues, lines or words that were apart in their source; for
    the words of a speech recogniser see :func:`word_separator`. Korean remains
    word-spaced. Existing whitespace inside each fragment is preserved,
    including the meaningful Japanese ideographic space (U+3000).
    """
    if not left or not right or left[-1].isspace() or right[0].isspace():
        return ""
    a, b = left[-1], right[0]
    # ASCII double quotes are symmetric: an odd count in the accumulated
    # fragment means the next quote closes, and the last quote opens. Counted
    # only at a quote: the fragment can be a whole film's text.
    if '"' in (a, b) and left.count('"') % 2 == 1:
        return ""
    if a in {"„", "‘"}:
        return ""
    # U+201C opens English quotes but closes German low/high quotes. Treat it
    # as opening only at an opening seam, not after the quoted word.
    if a == "“" and (len(left) == 1 or left[-2].isspace() or left[-2] in NO_LINE_END):
        return ""
    if b == "“" and left.rfind("„") > left.rfind("“"):
        return ""
    if a in _NO_SPACE_AFTER:
        return ""
    if _starts_with_apostrophe_word(left, right):
        return " "
    if b in _NO_SPACE_BEFORE or b in _APOSTROPHES:
        return ""
    if not (_HANGUL.search(a) or _HANGUL.search(b)) and (
        _UNSPACED.search(a) or _UNSPACED.search(b) or a in _CJK_PUNCTUATION or b in _CJK_PUNCTUATION
    ):
        return ""
    return " "


def join_wrapped_lines(lines: Iterable[str]) -> str:
    """Join the lines of one paragraph; Chinese and Japanese take no space there."""
    result = ""
    previous = ""
    for line in lines:
        if previous:
            # Korean puts a space between its words, so Hangul alone changes nothing.
            unspaced = _UNSPACED.search(previous + line) is not None
            result += fragment_separator(previous, line) if unspaced else " "
        result += line
        previous = line
    return result


def word_separator(left: str, word: str, language: str = "") -> str:
    """Join a recogniser's word, which may be only the ending of the last one."""
    if (
        left[-1:].isalnum()
        and _WORD_ENDING.match(word)
        and re.split(r"[-_]", language.casefold())[0] not in _APOSTROPHE_WORD_LANGUAGES
    ):
        return ""
    return fragment_separator(left, word)


def split_words(text: str) -> list[str]:
    """Split caption text on ordinary white space only.

    ``str.split()`` also breaks on U+00A0, U+202F and U+2009, which French,
    Polish and number formatting use inside words; rejoining with an ordinary
    space then changes the text and fails the export's preservation check.
    """
    return [word for word in _WORD_SPACE.split(str(text or "")) if word]


def joined_as_in(pieces: Iterable[str], known: str) -> str:
    """Join pieces of a text with what stood between them in ``known``.

    Thai and others put a space between phrases and none between words, so the
    letters alone do not say whether one belongs at a seam.
    """
    context = 12
    known = clean_text(known)

    def between(left: str, right: str, length: int) -> str | None:
        """The gap in ``known`` next to where the seam should be; words can stand there twice."""
        near: list[tuple[int, str]] = []
        for gap in ("", " "):
            at = known.find(left + gap + right)
            while at >= 0:
                near.append((abs(at + len(left) - length), gap))
                at = known.find(left + gap + right, at + 1)
        return min(near)[1] if near else None

    result = ""
    for piece in pieces:
        text = clean_text(piece)
        if not text:
            continue
        if result:
            gap = between(result[-context:], text[:context], len(result))
            result += fragment_separator(result, text) if gap is None else gap
        result += text
    return result


def clean_text(value: object) -> str:
    """Flatten presentation line breaks without romanizing or changing script."""
    text = _INLINE_SPACE.sub(" ", str(value or ""))
    if "\n" not in text and "\r" not in text:
        return text.strip(" \t\r\n")
    parts = _LINE_BREAK.split(text)
    result = parts[0]
    for part in parts[1:]:
        result += fragment_separator(result, part) + part
    return result.strip(" \t\r\n")


def join_fragments(values: Iterable[object]) -> str:
    result = ""
    for value in values:
        text = clean_text(value)
        if text:
            result += fragment_separator(result, text) + text
    return result.strip(" \t\r\n")


def join_words(words: Iterable[object], language: str = "") -> str:
    """Join the words of a speech recogniser."""
    result = ""
    for word in words:
        text = clean_text(word)
        if text:
            result += word_separator(result, text, language) + text
    return result.strip(" \t\r\n")


@lru_cache(maxsize=8192)
def _cluster_width(cluster: str, cjk: bool) -> float:
    if cluster in {"\n", "\r", "\r\n"}:
        return 0.0
    if not cjk:
        return 1.0
    # Combining kana marks, variation selectors, Jamo and ZWJ sequences form
    # one grapheme. Use its widest base, rather than counting each code point.
    bases = [c for c in cluster if unicodedata.category(c) not in {"Mn", "Mc", "Me", "Cf"}]
    if not bases:
        return 0.0
    return 1.0 if any(unicodedata.east_asian_width(c) in {"W", "F"} for c in bases) else 0.5


def display_length(text: str, *, cjk: bool | None = None) -> float:
    value = str(text or "")
    weighted = contains_cjk(value) if cjk is None else cjk
    if value.isascii():
        return len(value.replace("\n", "").replace("\r", "")) * (0.5 if weighted else 1.0)
    return sum(_cluster_width(cluster, weighted) for cluster in _GRAPHEMES.findall(value))


def subtitle_units(text: str, *, split_hangul: bool = False) -> list[str]:
    """Return losslessly joinable layout units, retaining existing spaces.

    Han/kana can wrap without spaces. Korean prefers existing word boundaries;
    syllable boundaries are an explicit fallback for an over-capacity word.
    Opening/closing punctuation and small kana stay with their neighbour.
    Latin words and grapheme clusters are never cut internally.
    """
    value = clean_text(text)
    clusters = list(_GRAPHEMES.finditer(value))
    if not clusters:
        return []
    cuts = [0]
    for left, right in zip(clusters, clusters[1:], strict=False):
        a, b = left.group(), right.group()
        if a[-1] in NO_LINE_END or b[0] in NO_LINE_START:
            continue
        if b.isspace() or a in {"\u00a0", "\u202f"} or b in {"\u00a0", "\u202f"}:
            continue
        if (
            a.isspace()
            or _UNSPACED.search(a)
            or _UNSPACED.search(b)
            or (split_hangul and (_HANGUL.search(a) or _HANGUL.search(b)))
            or a[-1] in _CJK_PUNCTUATION
            or b[0] in _CJK_PUNCTUATION
        ):
            cuts.append(left.end())
    cuts.append(len(value))
    return [value[start:end] for start, end in zip(cuts, cuts[1:], strict=False)]


def pronunciation_pattern(value: str, *, flexible_whitespace: bool = False) -> str:
    """Match reviewed names at script-appropriate boundaries.

    Multi-character Han/kana names may adjoin particles without spaces.
    A single Han/kana character remains conservatively word-bounded. Latin
    words still require Latin word boundaries, but may adjoin Han/kana.
    """
    if not value:
        return r"(?!)"
    multi = len(_GRAPHEMES.findall(value)) > 1
    unspaced = r"[\p{Han}\p{Hiragana}\p{Katakana}]"
    prefix = suffix = ""
    if value[0].isalnum() and not (multi and _UNSPACED.match(value[0])):
        prefix = rf"(?:(?<!\w)|(?<={unspaced}))" if not _UNSPACED.match(value[0]) else r"(?<!\w)"
    if value[-1].isalnum() and not (multi and _UNSPACED.match(value[-1])):
        suffix = rf"(?:(?!\w)|(?={unspaced}))" if not _UNSPACED.match(value[-1]) else r"(?!\w)"
    body = (
        r"\s+".join(regex.escape(part) for part in value.split())
        if flexible_whitespace
        else regex.escape(value)
    )
    return prefix + body + suffix


def strip_latin_diacritics(text: str) -> str:
    """Remove Latin accents only, never dakuten, Hangul, Han or other scripts."""

    def convert(match: regex.Match) -> str:
        cluster = match.group()
        if not regex.match(r"\p{Latin}", cluster):
            return cluster
        return "".join(
            c for c in unicodedata.normalize("NFD", cluster) if not unicodedata.combining(c)
        )

    return _GRAPHEMES.sub(convert, str(text or ""))
