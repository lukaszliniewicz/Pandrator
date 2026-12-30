from __future__ import annotations

import os
import re

from ..prose import (
    ends_sentence,
    is_imprint_prose,
    is_protected_prose,
    legal_phrases,
    opens_with_legal_phrase,
    reads_as_prose,
    word_count,
)

HEADING_TAGS = {"h1", "h2", "h3", "h4", "h5", "h6"}

PROJECT_GUTENBERG_START_RE = re.compile(
    r"\*\*\*\s*START OF (?:THE|THIS) PROJECT GUTENBERG EBOOK.*?\*\*\*",
    re.IGNORECASE,
)
PROJECT_GUTENBERG_END_RE = re.compile(
    r"\*\*\*\s*END OF (?:THE|THIS) PROJECT GUTENBERG EBOOK.*?\*\*\*",
    re.IGNORECASE,
)

INLINE_TOC_HEADING_RE = re.compile(
    r"^(?:"
    r"table\s+of\s+contents|contents|illustrations|list\s+of\s+illustrations|"
    r"list\s+of\s+figures|list\s+of\s+tables|"
    r"spis\s+treści|spis\s+tresci|inhaltsverzeichnis|inhoudsopgave|inhoud|"
    r"table\s+des\s+matières|table\s+des\s+matieres|sommaire|"
    r"índice|indice|sommario|оглавление|содержание"
    r")$",
    re.IGNORECASE,
)

BOILERPLATE_TEXT_RE = re.compile(
    r"(?:the\s+project\s+gutenberg\s+ebook|project\s+gutenberg|"
    r"gutenberg(?:™|tm)?\s+license|"
    r"this\s+ebook\s+is\s+for\s+the\s+use\s+of\s+anyone|"
    r"www\.gutenberg\.org|gutenberg\.org/ebooks|"
    r"all\s+rights\s+reserved|isbn\b)",
    re.IGNORECASE,
)

GUTENBERG_METADATA_LINE_RE = re.compile(
    r"^(?:release\s+date|language|credits):\s+\S",
    re.IGNORECASE,
)

FRONT_LEGAL_TEXT_RE = re.compile(
    r"(?:all\s+rights\s+reserved|isbn\b|library\s+of\s+congress|"
    r"copyright\b|published\s+by|this\s+book\s+is\s+a\s+work\s+of\s+fiction|"
    r"registered\s+trademarks?|bulk\s+purchases|permissions\s+requests)",
    re.IGNORECASE,
)

FB2_EXPORT_TEXT_RE = re.compile(
    r"^(?:fb2\s+document\s+info|document\s+(?:authors?|version|creation\s+date)|source\s+urls?)\s*:?.*$",
    re.IGNORECASE,
)

TITLEPAGE_TEXT_RE = re.compile(
    r"^(?:illustrated\s+by\s+.+|translator:\s+.+|illustrator:\s+.+|"
    r"author:\s+.+|title:\s+.+|publisher:\s+.+|original\s+publication:\s+.+|"
    r"copyright\b.*|\(c\)\s*(?:19|20)\d{2}\b.*|©\s*.*)$",
    re.IGNORECASE,
)

# Lines that belong to an imprint page once two others have shown it to be one.
IMPRINT_LINE_RE = re.compile(
    r"^(?:first|second|third)\s+(?:published|edition|printing)|^printed\s+(?:and\s+bound\s+)?(?:in|by|on)\b|"
    r"^manufactured\s+in\b|\bimprint\s+of\b|catalogu?ing|catalogue\s+record|\blccn\b|^lc\s+record|"
    r"^(?:names|other\s+titles|description|identifiers|subjects|classification)\s*:|^cip$|^p\.\s*cm\b|^includes\s+(?:bibliographical|index)\b|\bdc\d\d$|©",
    re.IGNORECASE,
)

FRONT_FILE_TOKENS = {
    "cover",
    "cvi",
    "cvr",
    "title",
    "tp",
    "copyright",
    "cop",
    "cpy",
    "colophon",
    "col",
    "fm",
    "halftitle",
}
FRONT_FILE_SUBSTRINGS = ("cover", "title", "copyright", "colophon", "halftitle")
END_FILE_TOKENS = {
    "index",
    "biblio",
    "bibliography",
    "bib",
    "about",
    "ads",
    "adc",
    "adv",
    "advertisement",
    "colophon",
    "col",
    "copyright",
    "cop",
    "copy",
    "ata",
    "bm",
}
END_FILE_SUBSTRINGS = ("index", "biblio", "advertis", "colophon", "copyright", "backmatter")

# From this many words of narrative on, a document is kept whatever its name.
NARRATIVE_MIN_WORDS = 40


def _file_name_matches(href: str, tokens: set[str], substrings: tuple[str, ...]) -> bool:
    name_lower = os.path.basename(href).lower()
    name_tokens = set(re.sub(r"[^a-z0-9]", " ", name_lower).split())
    return bool(name_tokens & tokens) or any(value in name_lower for value in substrings)


def is_front_file_name(href: str) -> bool:
    return _file_name_matches(href, FRONT_FILE_TOKENS, FRONT_FILE_SUBSTRINGS)


def is_end_file_name(href: str) -> bool:
    # Calibre numbers the parts of one split source file "index_split_000".
    if "index_split" in os.path.basename(href).lower():
        return False
    return _file_name_matches(href, END_FILE_TOKENS, END_FILE_SUBSTRINGS)


def is_front_position(idx: int, total_spine_files: int) -> bool:
    """The first 5 files or the first 15% of the book."""
    return idx < 5 or (idx / max(1, total_spine_files)) < 0.15


def is_end_position(idx: int, total_spine_files: int) -> bool:
    """The last 5 files or the last 25% of the book."""
    return idx > total_spine_files - 5 or (idx / max(1, total_spine_files)) > 0.75


def document_words(blocks: list[dict] | None) -> int:
    return sum(word_count(str(block.get("text") or "")) for block in blocks or [])


def _looks_like_reference(text: str) -> bool:
    """A bibliography entry: a year among mostly capitalised words."""
    if not re.search(r"\b(?:1[5-9]|20)\d{2}\b", text):
        return False
    words = re.findall(r"[^\W\d_]{2,}", text)
    return sum(word[0].isupper() for word in words) >= 0.4 * max(1, len(words))


def narrative_words(blocks: list[dict] | None) -> int:
    """Count the words in sentences that are neither legal text nor references."""
    total = 0
    for block in blocks or []:
        text = str(block.get("text") or "").strip()
        if (
            not ends_sentence(text)
            or is_imprint_prose(text)
            or (not reads_as_prose(text) and FRONT_LEGAL_TEXT_RE.search(text))
            or _looks_like_reference(text)
        ):
            continue
        total += word_count(text)
    return total


def _holds_most_of_book(blocks: list[dict] | None, book_words: int | None) -> bool:
    return bool(book_words) and document_words(blocks) * 2 > (book_words or 0)


def _holds_book_text(blocks: list[dict] | None, book_words: int | None) -> bool:
    """Whether a document must stay in spite of its file name."""
    if _holds_most_of_book(blocks, book_words):
        return True
    words = document_words(blocks)
    narrative = narrative_words(blocks)
    # A long index or bibliography may open with a sentence or two.
    return narrative >= NARRATIVE_MIN_WORDS and narrative * 5 >= words


def is_front_boilerplate(
    idx: int,
    total_spine_files: int,
    size: int,
    href: str,
    blocks: list[dict] | None = None,
    book_words: int | None = None,
) -> bool:
    """
    Determines if a document is front-matter boilerplate (e.g. cover, title page, copyright).
    """
    if not is_front_position(idx, total_spine_files):
        return False
    if is_front_legal_document(blocks) and not _holds_most_of_book(blocks, book_words):
        return True
    return size < 3500 and is_front_file_name(href) and not _holds_book_text(blocks, book_words)


def _is_legal_block(text: str) -> bool:
    if reads_as_prose(text):
        return is_imprint_prose(text)
    match = FRONT_LEGAL_TEXT_RE.search(text)
    if match is None:
        return False
    # "The second edition was published by them" tells a story; an imprint
    # line begins with its phrase, or is no sentence.
    return match.start() == 0 or not ends_sentence(text) or bool(legal_phrases(text))


def _hints_at_imprint(text: str) -> bool:
    """Whether a short line is worded like one of an imprint page.

    In a sentence the wording must stand first: "She was cataloguing the
    letters" belongs to the story, "A catalogue record is available" does not.
    """
    match = IMPRINT_LINE_RE.search(text)
    return match is not None and (
        text[: match.start()].strip().lower() in {"", "a"} or not ends_sentence(text)
    )


def imprint_indexes(blocks: list[dict]) -> set[int]:
    """Find the imprint lines in a document that also holds narrative.

    A short line without evidence of its own goes only between two imprint
    lines, and never a heading or a sentence. Behind a heading, a sentence goes
    only for a legal phrase, and behind a passage of prose too every other line:
    there the story has begun. Prose without a heading may be the book's blurb.
    """
    texts = [str(block.get("text") or "").strip() for block in blocks]
    if len(texts) > 100 or sum(_is_legal_block(text) for text in texts) < 2:
        return set()
    selected: set[int] = set()
    between: list[int] | None = None
    chapter_opened = in_story = False
    for idx, (block, text) in enumerate(zip(blocks, texts, strict=True)):
        if not text:
            continue
        heading = str(block.get("tag") or "").lower() in HEADING_TAGS
        if (
            not heading
            and not is_protected_prose(text)
            and (
                _is_legal_block(text)
                or (
                    not in_story
                    and _hints_at_imprint(text)
                    and not (chapter_opened and ends_sentence(text))
                )
            )
        ):
            selected.update([*(between or []), idx])
            between = []
        elif heading or ends_sentence(text) or reads_as_prose(text):
            between = None
            chapter_opened |= heading and bool(selected)
            in_story |= chapter_opened and is_protected_prose(text) and not is_imprint_prose(text)
        elif between is not None:
            between.append(idx)
    return selected


def is_front_legal_document(blocks: list[dict] | None) -> bool:
    """Identify a self-contained legal page without discarding a mixed body file.

    Calibre and other converters sometimes put a copyright page and many
    chapters in one large XHTML resource, and an introduction may tell the
    history of its editions. Publisher phrases are evidence for individual
    boilerplate blocks; the complete resource goes only when next to nothing
    in it is narrative.
    """
    if not blocks:
        return False
    text_blocks = [
        str(block.get("text", "")).strip() for block in blocks if str(block.get("text", "")).strip()
    ]
    if len(text_blocks) > 100 or sum(word_count(text) for text in text_blocks) > 3_000:
        return False
    legal = [text for text in text_blocks if _is_legal_block(text)]
    # An introduction may speak of moral rights and creative commons. A page is an
    # imprint page only with a line, or a passage of several phrases, that shows it.
    if len(legal) < 2 or all(is_protected_prose(text) for text in legal):
        return False
    narrative = narrative_words(blocks)
    return narrative < NARRATIVE_MIN_WORDS and narrative * 2 < document_words(blocks)


def is_end_boilerplate(
    idx: int,
    total_spine_files: int,
    href: str,
    blocks: list[dict] | None = None,
    book_words: int | None = None,
) -> bool:
    """
    Determines if a document is end-matter boilerplate (e.g. bibliography, index, advertisements).
    """
    return (
        is_end_position(idx, total_spine_files)
        and is_end_file_name(href)
        and not _holds_book_text(blocks, book_words)
    )


def is_project_gutenberg_start(text: str) -> bool:
    return bool(PROJECT_GUTENBERG_START_RE.search(text or ""))


def is_project_gutenberg_end(text: str) -> bool:
    return bool(PROJECT_GUTENBERG_END_RE.search(text or ""))


def is_inline_toc_heading(text: str) -> bool:
    normalized = re.sub(r"\s+", " ", text or "").strip()
    return bool(INLINE_TOC_HEADING_RE.match(normalized))


_OPENING_QUOTES = "\"'“‘„«»「『"


def is_boilerplate_text(text: str) -> bool:
    normalized = re.sub(r"\s+", " ", text or "").strip()
    if not normalized:
        return False
    if is_project_gutenberg_start(normalized) or is_project_gutenberg_end(normalized):
        return True
    if reads_as_prose(normalized):
        # A story may quote a notice with two phrases. Without other lines of an
        # imprint around it, a passage goes when it opens like one or has three.
        return not is_protected_prose(normalized) and (
            opens_with_legal_phrase(normalized) or len(legal_phrases(normalized)) > 2
        )
    if normalized[0] in _OPENING_QUOTES:
        # Somebody is speaking; an imprint line does not open with a quotation.
        return False
    return bool(
        BOILERPLATE_TEXT_RE.search(normalized)
        or GUTENBERG_METADATA_LINE_RE.match(normalized)
        or FB2_EXPORT_TEXT_RE.match(normalized)
    )


def normalized_metadata_values(metadata: dict) -> set[str]:
    values = set()
    for key in ("title", "creator", "author"):
        value = metadata.get(key)
        if not value:
            continue
        normalized = re.sub(r"\s+", " ", str(value)).strip().lower()
        if normalized:
            values.add(normalized)
            if "," in normalized:
                parts = [part.strip() for part in normalized.split(",") if part.strip()]
                if len(parts) == 2:
                    values.add(" ".join(reversed(parts)))
    return values


def is_titlepage_metadata_text(text: str, metadata: dict) -> bool:
    normalized = re.sub(r"\s+", " ", text or "").strip()
    if not normalized:
        return False
    lowered = normalized.lower()
    if lowered in normalized_metadata_values(metadata):
        return True
    if reads_as_prose(normalized):
        return False
    if normalized[0] in _OPENING_QUOTES or normalized[-1] in "!?！？":
        # "Emma!" in a novel called Emma is dialogue, not its title page.
        return False
    compact_lowered = re.sub(r"[^a-z0-9]", "", lowered)
    if compact_lowered and compact_lowered in {
        re.sub(r"[^a-z0-9]", "", value) for value in normalized_metadata_values(metadata)
    }:
        return True
    for value in normalized_metadata_values(metadata):
        if value and lowered in {f"by {value}", f"author: {value}", f"title: {value}"}:
            return True
    return bool(TITLEPAGE_TEXT_RE.match(normalized))


def looks_like_toc_entry(block: dict) -> bool:
    text = re.sub(r"\s+", " ", block.get("text", "") or "").strip()
    if not text:
        return False
    words = text.split()
    if len(text) <= 140 and len(words) <= 18 and not re.search(r"[.!?]\s*$", text):
        return True
    anchor_count = sum(1 for part in block.get("parts", []) if part.get("type") == "anchor")
    return anchor_count > 0 and len(words) <= 40
