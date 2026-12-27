from __future__ import annotations

import os
import re
from itertools import groupby
from typing import Any

from ..dubbing.text_units import contains_cjk, join_wrapped_lines
from .deterministic.chapters import (
    EXPLICIT_CHAPTER_RE,
    STANDALONE_CHAPTER_NUMBER_RE,
    STANDALONE_CHAPTER_RE,
)
from .models import SourceBlock, SourceDocument

_MANAGED_UPLOAD_PREFIX_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-"
    r"[0-9a-f]{12}-",
    re.IGNORECASE,
)


_PAGE_NUMBER_RE = re.compile(r"\d{1,4}")
_ENDS_SENTENCE_RE = re.compile(r"[.!?…。！？][\"'”’»」』)\]]*$")


def build_source_document_from_text(
    text: str,
    source_path: str = "",
    filename: str = "",
) -> SourceDocument:
    """Builds a searchable index from already-extracted PDF text."""
    normalized_path = os.path.abspath(source_path) if source_path else ""
    resolved_filename = filename or (os.path.basename(source_path) if source_path else "")
    metadata_candidates = _metadata_from_filename(os.path.splitext(resolved_filename)[0])
    document = SourceDocument(
        source_type="pdf_text",
        source_path=normalized_path,
        filename=resolved_filename,
        metadata_candidates=metadata_candidates,
    )

    line_number = 1
    source_index = 0
    pages = re.split(r"\f+", str(text or "").replace("\r\n", "\n").replace("\r", "\n"))
    page_lines = [page_text.split("\n") for page_text in pages]
    # Hard-wrapped text (Project Gutenberg, for one) breaks its lines at about
    # seventy columns; only its blank lines mark where paragraphs end.
    by_paragraph = any(_has_blank_line_inside(lines) for lines in page_lines)
    for page_index, lines in enumerate(page_lines, start=1):
        for cleaned in _block_texts(lines, by_paragraph=by_paragraph, paged=len(pages) > 1):
            source_index += 1
            document.blocks.append(
                SourceBlock(
                    block_id=f"pdf:{page_index}:{source_index}",
                    text=cleaned,
                    line_start=line_number,
                    line_end=line_number,
                    source_index=source_index,
                    page=page_index,
                    role_candidates=_infer_pdf_roles(cleaned),
                )
            )
            line_number += 1

    front_matter_candidates = _front_matter_metadata(document.blocks)
    for key, values in front_matter_candidates.items():
        document.metadata_candidates.setdefault(key, []).extend(values)

    return document


def _normalize_pdf_line(line: str) -> str:
    # Tabs and other control characters separate words; deleting them joins them.
    line = re.sub(r"[\x00-\x09\x0B-\x1F\x7F]", " ", str(line or ""))
    line = re.sub(r"\s+", " ", line).strip()
    return line


def _has_blank_line_inside(lines: list[str]) -> bool:
    """Whether a blank line parts two others; the end of a file is not one."""
    filled = [bool(_normalize_pdf_line(line)) for line in lines]
    if True not in filled:
        return False
    first = filled.index(True)
    last = len(filled) - filled[::-1].index(True)
    return not all(filled[first:last])


def _block_texts(lines: list[str], *, by_paragraph: bool, paged: bool = False) -> list[str]:
    """The cleaned text of each block on one page.

    One block per non-blank line, or, when the file has blank lines, one block
    per paragraph, with its lines joined. A page number or a chapter heading that
    no blank line sets off keeps a block of its own.
    """
    cleaned_lines = [_normalize_pdf_line(line) for line in lines]
    if not by_paragraph:
        return [line for line in cleaned_lines if line]
    while cleaned_lines and not cleaned_lines[0]:
        cleaned_lines.pop(0)
    while cleaned_lines and not cleaned_lines[-1]:
        cleaned_lines.pop()
    before: list[str] = []
    after: list[str] = []
    if paged and cleaned_lines and _PAGE_NUMBER_RE.fullmatch(cleaned_lines[0]):
        before.append(cleaned_lines.pop(0))
    if paged and cleaned_lines and _PAGE_NUMBER_RE.fullmatch(cleaned_lines[-1]):
        after.append(cleaned_lines.pop())
    blocks: list[str] = []
    for filled, paragraph in groupby(cleaned_lines, key=bool):
        if filled:
            blocks.extend(join_wrapped_lines(group) for group in _parted(list(paragraph)))
    return [*before, *blocks, *after]


def _parted(paragraph: list[str]) -> list[list[str]]:
    """Set the headings and numbers above or inside a passage apart from it."""
    width = max(len(line) for line in paragraph)
    if width <= 60 and not _ENDS_SENTENCE_RE.search(paragraph[-1]):
        # A heading of several lines, "CHAPTER I" over "The Pool of Tears".
        return [paragraph]
    groups: list[list[str]] = [[]]
    for line, following in zip(paragraph, [*paragraph[1:], ""], strict=True):
        first_word = following.split(" ", 1)[0]
        if contains_cjk(following[:1]):
            first_word = following[:1]
        # A line that had room for the next word was ended on purpose.
        ended = bool(following) and len(line) + 1 + len(first_word) <= width
        if ended and _is_heading_line(line):
            groups.extend([[line], []])
        else:
            groups[-1].append(line)
    return [group for group in groups if group]


def _is_heading_line(line: str) -> bool:
    return bool(
        STANDALONE_CHAPTER_NUMBER_RE.fullmatch(line)
        or EXPLICIT_CHAPTER_RE.match(line)
        or STANDALONE_CHAPTER_RE.match(line)
        or (line.isupper() and sum(char.isalpha() for char in line) > 1)
    )


def _metadata_from_filename(stem: str) -> dict[str, list[dict[str, Any]]]:
    original = str(stem or "").strip()
    cleaned = re.sub(r"[_]+", " ", _MANAGED_UPLOAD_PREFIX_RE.sub("", original)).strip()
    if not cleaned:
        return {}

    candidates: dict[str, list[dict[str, Any]]] = {
        "title": [{"value": cleaned, "source": "filename", "confidence": 0.4}]
    }
    for separator in (" - ", " -- ", " by "):
        if separator not in cleaned:
            continue
        left, right = [part.strip() for part in cleaned.split(separator, 1)]
        if not left or not right:
            continue
        if separator.strip().lower() == "by":
            candidates = {
                "title": [{"value": left, "source": "filename", "confidence": 0.55}],
                "author": [{"value": right, "source": "filename", "confidence": 0.45}],
            }
        else:
            candidates = {
                "title": [{"value": right, "source": "filename", "confidence": 0.45}],
                "author": [{"value": left, "source": "filename", "confidence": 0.35}],
            }
        break
    return candidates


def _front_matter_metadata(blocks: list[SourceBlock]) -> dict[str, list[dict[str, Any]]]:
    short_blocks = [
        block.text
        for block in blocks[:30]
        if 1 <= len(block.text.split()) <= 12 and len(block.text) <= 100
    ]
    if not short_blocks:
        return {}

    candidates: dict[str, list[dict[str, Any]]] = {}
    candidates["title"] = [
        {
            "value": short_blocks[0],
            "source": "front_matter",
            "line": blocks[0].line_start if blocks else 1,
            "confidence": 0.35,
        }
    ]
    if len(short_blocks) > 1:
        candidates["author"] = [
            {
                "value": short_blocks[1],
                "source": "front_matter",
                "confidence": 0.25,
            }
        ]
    return candidates


def _infer_pdf_roles(text: str) -> list[str]:
    roles: list[str] = []
    stripped = text.strip()
    lowered = stripped.lower()
    if re.fullmatch(r"\d{1,4}", stripped):
        roles.append("page_number")
    if len(stripped) <= 140 and len(stripped.split()) <= 16:
        roles.append("heading_candidate")
    if any(token in lowered for token in ("copyright", "all rights reserved", "isbn")):
        roles.append("copyright")
    if re.match(r"^(\[\d+\]|\d{1,3}[\.)]|[*†‡])\s+\S+", stripped):
        roles.append("footnote_candidate")
    return roles
