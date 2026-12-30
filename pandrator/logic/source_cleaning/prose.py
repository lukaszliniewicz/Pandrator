"""Tell running prose from imprint lines, for the EPUB and the PDF cleaner.

A word such as ``ISBN`` or ``copyright`` is no reason to leave out a passage
that reads as prose. Both cleaners ask here before they drop a block.
"""

from __future__ import annotations

import re

# Chinese and Japanese are written without spaces: about two characters make
# a word, and one character takes the room of two and a half Latin letters.
_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_THAI_RE = re.compile(r"[\u0e00-\u0e7f]")

_SENTENCE_END = r"[.!?…。！？｡]"
_CLOSING = r"[\"'”’“»«)\]」』】〉》]*"
# A note marker may stand directly behind the full stop.
_ENDS_SENTENCE_RE = re.compile(rf"{_SENTENCE_END}{_CLOSING}(?:\[?\d{{1,3}}\]?|[*†‡]+)?\s*$")
_HAS_SENTENCE_END_RE = re.compile(rf"{_SENTENCE_END}{_CLOSING}(?:\s|\d|$)|[。！？｡]")

PROSE_MIN_CHARACTERS = 100
PROSE_MIN_WORDS = 25

# Phrases that are at home on an imprint page. A single one may be quoted in
# any story; two different ones in one passage mark it as legal text.
_LEGAL_PHRASES = {
    "rights reserved": re.compile(
        r"all\s+rights\s+reserved|alle\s+rechte\s+vorbehalten|"
        r"(?:wszelkie|wszystkie)\s+prawa\s+zastrzeżone",
        re.IGNORECASE,
    ),
    "reproduction": re.compile(
        r"no\s+part\s+of\s+this\s+(?:e-?book|book|publication|work|volume)|"
        r"żadna\s+część\s+(?:tej|niniejszej)|(?:複製|転載)を(?:禁|固)",
        re.IGNORECASE,
    ),
    "isbn": re.compile(r"\be?-?isbn\b[^\d]{0,30}\d(?:[-–\s]?\d){7,12}(?:[-–\s]?x)?", re.IGNORECASE),
    "copyright line": re.compile(
        r"(?:\bcopyright\b|\(c\))[\s,:]*(?:©|\(c\)|by\b|(?:1[5-9]|20)\d{2}\b)|©\s*\w",
        re.IGNORECASE,
    ),
    "project gutenberg": re.compile(r"project\s+gutenberg|gutenberg\.org", re.IGNORECASE),
    "gutenberg licence": re.compile(
        r"gutenberg(?:™|tm)?[-\s]+li[cz]en|ebook\s+is\s+for\s+the\s+use\s+of\s+anyone",
        re.IGNORECASE,
    ),
    "library record": re.compile(
        r"library\s+of\s+congress\s+(?:catalog|control)|cataloging[-\s]in[-\s]publication|"
        r"catalogue\s+record\s+for\s+this\s+book",
        re.IGNORECASE,
    ),
    "work of fiction": re.compile(
        r"this\s+(?:book\s+)?is\s+a\s+work\s+of\s+fiction|"
        r"resemblance\s+to\s+(?:actual|real)\s+(?:persons|people|events)",
        re.IGNORECASE,
    ),
}


# Further wording of imprint pages. It only tells legal prose from narrative
# within a document that already shows other signs of being an imprint page.
_IMPRINT_PROSE_RE = re.compile(
    r"\bsubject to copyright\b|\bgeneral descriptive names\b|\bimprint is published by\b|"
    r"\bpublisher remains neutral\b|"
    r"moral\s+rights?\b|\bto\s+be\s+identified\s+as\s+the\s+(?:author|translator|editor)|"
    r"sold\s+subject\s+to\s+the\s+condition|permission\s+(?:in\s+writing\s+)?(?:of|from)\s+the\s+(?:publisher|copyright)|"
    r"names,\s+characters|trace\s+(?:the\s+)?copyright|berne\s+convention|"
    r"copyright,\s+designs\s+and\s+patents|creative\s+commons|rights\s+and\s+permissions|"
    r"permission\s+to\s+(?:quote|reprint|reproduce)|includes\s+bibliographical\s+references|"
    r"registered\s+trademarks?|bulk\s+purchases|permissions\s+requests|"
    r"urheberrechtlich\s+geschützt|jede\s+verwertung|deutsche\s+nationalbibliothek|"
    r"zgody\s+(?:wydawcy|właściciela|autora)|prawa\s+autorskie|"
    r"tous\s+droits\s+réservés|niets\s+uit\s+deze\s+uitgave|著作権|無断",
    re.IGNORECASE,
)


def _cjk_count(text: str) -> int:
    return len(_CJK_RE.findall(text))


def word_count(text: str) -> int:
    """Count words, also in scripts that do not put spaces between them."""
    text = text or ""
    spaced = _THAI_RE.sub(" ", _CJK_RE.sub(" ", text))
    words = sum(1 for word in spaced.split() if any(char.isalnum() for char in word))
    return words + (_cjk_count(text) + 1) // 2 + (len(_THAI_RE.findall(text)) + 4) // 5


def ends_sentence(text: str) -> bool:
    return bool(_ENDS_SENTENCE_RE.search(text or ""))


def reads_as_prose(text: str) -> bool:
    """Whether a block is long enough to be a passage rather than a line."""
    normalized = re.sub(r"\s+", " ", text or "").strip()
    if len(normalized) + 1.5 * _cjk_count(normalized) > PROSE_MIN_CHARACTERS:
        return True
    return word_count(normalized) >= PROSE_MIN_WORDS and bool(
        _HAS_SENTENCE_END_RE.search(normalized)
    )


def legal_phrases(text: str) -> set[str]:
    """Name the different kinds of legal phrase in a passage."""
    return {name for name, pattern in _LEGAL_PHRASES.items() if pattern.search(text or "")}


def opens_with_legal_phrase(text: str) -> bool:
    """Whether the first words of a passage are legal wording, and not quoted."""
    first = min(
        (
            match.start()
            for pattern in _LEGAL_PHRASES.values()
            if (match := pattern.search(text or ""))
        ),
        default=None,
    )
    return first is not None and first <= 15 and not re.search(r"[\"“„«»「『]", text[:first])


def is_protected_prose(text: str) -> bool:
    """Prose is left out as legal text only on two different legal phrases."""
    return reads_as_prose(text) and len(legal_phrases(text)) < 2


def is_imprint_prose(text: str) -> bool:
    """Whether a passage is worded like an imprint page.

    One phrase is enough here, so ask only about a page that shows other signs
    of being an imprint page, never to delete a passage on its own.
    """
    return bool(legal_phrases(text) or _IMPRINT_PROSE_RE.search(text or ""))
