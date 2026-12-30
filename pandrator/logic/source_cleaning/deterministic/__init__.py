from __future__ import annotations

import re
from collections import Counter
from dataclasses import replace

from ..epub_narration import validate_narration_modes
from ..left_out import (
    LeftOut,
    cleaned_paragraphs,
    finalize_left_out,
    leave_out,
    slot_before,
    word_tokens,
)
from ..prose import ends_sentence, is_protected_prose, legal_phrases, reads_as_prose
from . import boilerplate, chapters, diagnostics, footnotes, illustrations, parser, toc
from .diagnostics import EpubExtractionError as EpubExtractionError
from .diagnostics import EpubExtractionResult as EpubExtractionResult
from .diagnostics import EpubSourceProbe as EpubSourceProbe
from .note_targets import NoteDocumentIndex

# In place of a file name, for the licence cut from the text of the whole book.
GUTENBERG_START = "gutenberg-start"
GUTENBERG_END = "gutenberg-end"


def extract_clean_epub_with_left_out(
    epub_path: str,
    remove_footnotes: bool = False,
    filter_citations: bool = True,
    *,
    epub_table_mode: str = "headers",
    epub_image_mode: str = "descriptions",
) -> tuple[str, list[LeftOut]]:
    """Extract clean text and every passage the rules left out of it."""
    left_out: list[LeftOut] = []
    validate_narration_modes(epub_table_mode, epub_image_mode)
    structure = parser.unpack_epub_structure(
        epub_path,
        epub_table_mode=epub_table_mode,
        epub_image_mode=epub_image_mode,
    )
    spine = structure["spine"]
    parsed_docs = structure["parsed_documents"]
    document_index = NoteDocumentIndex(parsed_docs)
    metadata = structure.get("metadata", {})

    detected_lang = footnotes.detect_book_language(metadata, parsed_docs)

    total_spine_files = len(spine)
    content_docs = []
    global_toc = toc.build_global_toc_map(structure)
    navigation_note_hrefs = footnotes.navigation_note_section_hrefs(
        spine,
        global_toc,
    )

    book_words = sum(boilerplate.document_words(doc.get("blocks")) for doc in parsed_docs.values())
    front_hrefs = {
        item["href"]
        for idx, item in enumerate(spine)
        if boilerplate.is_front_position(idx, total_spine_files)
    }

    note_files: list[str] = []
    for idx, item in enumerate(spine):
        href = item["href"]
        if href not in parsed_docs:
            continue

        doc = parsed_docs[href]
        size = doc["size"]

        blocks = doc.get("blocks", [])
        if toc.is_toc_file(href, doc, spine):
            _, entries = leave_out(blocks, range(len(blocks)), "table_of_contents", file=href)
            left_out.extend(entries)
            continue
        if footnotes.is_footnote_file(href, size, parsed_doc=doc, spine_item=item):
            note_files.append(href)
            continue
        if boilerplate.is_front_boilerplate(
            idx,
            total_spine_files,
            size,
            href,
            blocks=blocks,
            book_words=book_words,
        ):
            _, entries = leave_out(blocks, range(len(blocks)), "publishing_details", file=href)
            left_out.extend(entries)
            continue
        if boilerplate.is_end_boilerplate(idx, total_spine_files, href, blocks, book_words):
            _, entries = leave_out(blocks, range(len(blocks)), "publishing_details", file=href)
            left_out.extend(entries)
            continue

        content_docs.append(href)

    repositioned_block_ids = set()
    extracted_chapters = []
    doc_lines_by_href: dict[str, list[str]] = {}
    line_of_index_by_href: dict[str, dict[int, int]] = {}

    backlink_map = footnotes.build_backlink_map(
        parsed_docs,
        document_index=document_index,
    )
    for doc_href in content_docs:
        doc = parsed_docs[doc_href]
        blocks = _strip_block_boilerplate(
            list(doc["blocks"]),
            metadata=metadata,
            detected_lang=detected_lang,
            doc_href=doc_href,
            in_front_matter=doc_href in front_hrefs,
            left_out=left_out,
        )
        if not blocks:
            continue

        # Preserve likely structural headings while removing visual-only blocks.
        # Navigation links are deliberately not used here: a page-list or nested
        # TOC entry must never create an audiobook chapter by itself.
        visual_indexes = illustrations.visual_block_indexes(
            blocks,
            protected_indexes={
                idx
                for idx, block in enumerate(blocks)
                if (
                    chapters.has_direct_chapter_semantics(block)
                    or chapters.is_chapter_block(
                        block,
                        idx,
                        lang=detected_lang,
                        allow_heading_fallback=False,
                    )
                )
            },
        )
        if visual_indexes:
            blocks, visual_entries = leave_out(
                blocks, visual_indexes, "illustration_text", file=doc_href
            )
            left_out.extend(visual_entries)

        ids_by_block_index = _ids_by_block_index(doc)
        chapter_titles = _direct_chapter_titles(
            blocks,
            doc_href,
            ids_by_block_index,
            global_toc,
            metadata,
            detected_lang,
        )
        recovered_title = None
        allow_heading_fallback = False

        # Direct structural signals are authoritative over weak heading and
        # navigation fallbacks. Explicit chapter text is still additive: a
        # publisher can legitimately put a Part wrapper and ``1. Title`` in
        # the same document.
        for idx, block in enumerate(blocks):
            if idx in chapter_titles:
                continue
            text = block.get("text", "").strip()
            matched_title = _matched_toc_title(
                doc_href,
                block,
                ids_by_block_index,
                global_toc,
            )
            if _is_standalone_chapter_number(text) and any(
                idx < title_idx <= idx + 6 for title_idx in chapter_titles
            ):
                continue
            if _has_divergent_toc_title_for_number(text, matched_title):
                continue
            if chapters.is_chapter_block(
                block,
                idx,
                lang=detected_lang,
                allow_heading_fallback=False,
            ):
                chapter_titles[idx] = text

        # TOC entries validate matching headings when no stronger evidence is
        # available. A strongly formatted all-caps TOC heading can also be an
        # additive title inside a document containing another direct chapter
        # boundary (common in older Gutenberg EPUBs).
        for idx, block in enumerate(blocks):
            if idx in chapter_titles:
                continue
            text = block.get("text", "").strip()
            matched_title = _matched_toc_title(
                doc_href,
                block,
                ids_by_block_index,
                global_toc,
            )
            if _is_toc_validated_parent_heading(
                block,
                idx,
                matched_title,
                chapter_titles,
                metadata,
            ):
                chapter_titles[idx] = text
                continue
            if _is_toc_validated_numbered_heading(
                blocks,
                idx,
                doc_href,
                ids_by_block_index,
                global_toc,
            ):
                chapter_titles[idx] = text
                continue
            if chapter_titles and not _is_all_caps_heading(text):
                continue
            if _is_toc_validated_heading(
                block,
                matched_title,
                metadata,
                detected_lang,
            ):
                chapter_titles[idx] = text

        if not chapter_titles and _has_meaningful_text(blocks):
            raw_recovered_title = global_toc.get(doc_href.lower())
            recovered_title = _usable_recovered_doc_title(
                doc_href,
                global_toc,
                metadata,
                detected_lang,
            )
            # A navigation target still tells us that this document belongs to
            # a larger hierarchy.  If its title is a map item, page label, or
            # other unusable value, do not fall back to every heading in the
            # document; that turns guidebook lists into hundreds of chapters.
            allow_heading_fallback = not recovered_title and not raw_recovered_title

        chapter_titles = _dedupe_numbered_chapter_titles(chapter_titles)

        if doc_href.lower().replace("\\", "/") in navigation_note_hrefs:
            chapter_titles = {}
            recovered_title = None
            allow_heading_fallback = False

        formatted_blocks = []
        last_chapter_title_norm = ""

        if recovered_title:
            formatted_blocks.append(_heading_block(doc_href, recovered_title))
            last_chapter_title_norm = _norm_title(recovered_title)

        for idx_in_doc, block in enumerate(blocks):
            block_copy = block.copy()
            title = chapter_titles.get(idx_in_doc, "")
            if (
                not title
                and allow_heading_fallback
                and chapters.is_chapter_block(
                    block,
                    idx_in_doc,
                    lang=detected_lang,
                    allow_heading_fallback=True,
                )
            ):
                title = block.get("text", "").strip()

            if title:
                if title and _norm_title(title) != last_chapter_title_norm:
                    if Counter(word_tokens(block.get("text", ""))) - Counter(word_tokens(title)):
                        # A title from the contents over the first paragraph of a
                        # chapter: the paragraph stays.
                        formatted_blocks.append(_heading_block(doc_href, title))
                    elif not title.startswith("[[Chapter]]"):
                        block_copy["text"] = f"[[Chapter]]{title}"
                    last_chapter_title_norm = _norm_title(title)

            formatted_blocks.append(block_copy)

        doc_lines = footnotes.reposition_footnotes_in_document(
            doc_href,
            formatted_blocks,
            parsed_docs,
            repositioned_block_ids,
            remove_footnotes=remove_footnotes,
            filter_citations=filter_citations,
            detected_lang=detected_lang,
            backlink_map=backlink_map,
            document_index=document_index,
            left_out=left_out,
            lines_by_href=line_of_index_by_href,
        )
        doc_lines_by_href[doc_href] = doc_lines

        chapter_text = "\n\n".join(line for line in doc_lines if line.strip()).strip()
        if chapter_text:
            extracted_chapters.append(chapter_text)

    # Notes that a marker led to are in the text or in the list by now.
    for href in note_files:
        blocks = parsed_docs[href].get("blocks", [])
        unread = [
            index
            for index, block in enumerate(blocks)
            if (href, block["block_index"]) not in repositioned_block_ids
        ]
        left_out.extend(leave_out(blocks, unread, "note", file=href)[1])

    full_text = "\n\n".join(extracted_chapters)

    prefix_paragraphs = start_removed = 0
    start_match = boilerplate.PROJECT_GUTENBERG_START_RE.search(full_text)
    if start_match:
        removed = full_text[: start_match.end()].strip()
        if removed:
            left_out.append(
                LeftOut(removed, "publishing_details", "before Chapter 1", file=GUTENBERG_START)
            )
        all_paragraphs = len(cleaned_paragraphs(full_text))
        prefix_paragraphs = len(cleaned_paragraphs(removed))
        full_text = full_text[start_match.end() :].strip()
        # The last of them stays if only its beginning was cut.
        start_removed = all_paragraphs - len(cleaned_paragraphs(full_text))

    end_match = boilerplate.PROJECT_GUTENBERG_END_RE.search(full_text)
    if end_match:
        removed = full_text[end_match.start() :].strip()
        if removed:
            left_out.append(
                LeftOut(removed, "publishing_details", "at the end", file=GUTENBERG_END)
            )
        full_text = full_text[: end_match.start()].strip()

    # Exact paragraph numbers for every block of every spine document, in one
    # pass from the end. No search by text is used anywhere.
    kept_count = len(cleaned_paragraphs(full_text))
    spine_hrefs = [item["href"] for item in spine]
    ordered_keys: list[tuple[str, int]] = []
    kept_paragraph: dict[tuple[str, int], int] = {}
    start_key: tuple[str, int] = (GUTENBERG_START, 0)
    paragraph_cursor = 0
    for href in spine_hrefs:
        doc = parsed_docs.get(href)
        if not doc:
            continue
        doc_lines = doc_lines_by_href.get(href, [])
        line_of_index = line_of_index_by_href.get(href, {})
        lines_paragraph_counts = [len(cleaned_paragraphs(line)) for line in doc_lines]
        running_counts: list[int] = []
        total = 0
        for count in lines_paragraph_counts:
            running_counts.append(total)
            total += count
        for block in doc.get("blocks", []):
            block_idx = int(block.get("block_index", -1))
            key = (href, block_idx)
            ordered_keys.append(key)
            line_no = line_of_index.get(block_idx)
            if line_no is None or line_no >= len(lines_paragraph_counts):
                continue
            if lines_paragraph_counts[line_no]:
                paragraph = paragraph_cursor + running_counts[line_no]
                if paragraph < prefix_paragraphs:
                    start_key = key
                if start_removed <= paragraph < start_removed + kept_count:
                    kept_paragraph[key] = paragraph - start_removed
        paragraph_cursor += sum(lines_paragraph_counts)
    slots = slot_before(ordered_keys, kept_paragraph)
    position = {key: number for number, key in enumerate(ordered_keys)}

    def stands(entry: LeftOut) -> tuple[str, int]:
        return start_key if entry.file == GUTENBERG_START else (entry.file, entry.block_index or 0)

    # In the order of the book, whichever rule came first.
    left_out.sort(key=lambda entry: position.get(stands(entry), len(ordered_keys)))
    return full_text, finalize_left_out(
        [
            replace(
                entry,
                before_index=0 if entry.file == GUTENBERG_START else slots.get(stands(entry)),
            )
            for entry in left_out
        ],
        full_text,
    )


def extract_epub_with_diagnostics(
    epub_path: str,
    remove_footnotes: bool = False,
    filter_citations: bool = True,
    *,
    epub_table_mode: str = "headers",
    epub_image_mode: str = "descriptions",
) -> EpubExtractionResult:
    """Extract EPUB text and classify unsupported or unexpectedly empty input.

    Encrypted books, scans without text, gaps of the parser and books that are
    really empty are told apart here, so that none of them passes as cleaned.
    """
    validate_narration_modes(epub_table_mode, epub_image_mode)
    package_probe = diagnostics.inspect_epub_source(epub_path)
    if package_probe.encrypted_narrative_resources:
        return diagnostics.classify_epub_extraction("", package_probe)

    text, left_out = extract_clean_epub_with_left_out(
        epub_path,
        remove_footnotes=remove_footnotes,
        filter_citations=filter_citations,
        epub_table_mode=epub_table_mode,
        epub_image_mode=epub_image_mode,
    )
    if text.strip():
        result = diagnostics.classify_epub_extraction(text, package_probe)
        return replace(result, left_out=tuple(left_out))

    content_probe = diagnostics.inspect_epub_source(
        epub_path,
        analyze_content=True,
    )
    return diagnostics.classify_epub_extraction(text, content_probe)


def _strip_block_boilerplate(
    blocks: list[dict],
    metadata: dict,
    detected_lang: str,
    doc_href: str,
    in_front_matter: bool = True,
    left_out: list[LeftOut] | None = None,
) -> list[dict]:
    to_remove = set()

    start_indexes = [
        idx
        for idx, block in enumerate(blocks)
        if boilerplate.is_project_gutenberg_start(block.get("text", ""))
    ]
    if start_indexes:
        to_remove.update(range(0, start_indexes[-1] + 1))

    end_indexes = [
        idx
        for idx, block in enumerate(blocks)
        if boilerplate.is_project_gutenberg_end(block.get("text", ""))
    ]
    if end_indexes:
        to_remove.update(range(end_indexes[0], len(blocks)))

    if len(blocks) <= 2:
        href_lower = doc_href.lower()
        for idx, block in enumerate(blocks):
            if block.get("text", "").strip().lower() in {"cover", "back"} and ".wrap" in href_lower:
                to_remove.add(idx)

    for idx, block in enumerate(blocks):
        text = block.get("text", "").strip()
        if boilerplate.is_boilerplate_text(text):
            to_remove.add(idx)

    toc_indexes = _inline_toc_indexes(blocks, detected_lang)
    to_remove.update(toc_indexes)
    if in_front_matter:
        to_remove.update(boilerplate.imprint_indexes(blocks))
        to_remove.update(
            _titlepage_line_indexes(blocks, metadata, detected_lang, already_removed=to_remove)
        )

    if not to_remove:
        return blocks
    if left_out is not None:
        for reason, indexes in (
            ("table_of_contents", sorted(toc_indexes)),
            ("publishing_details", sorted(to_remove - toc_indexes)),
        ):
            if indexes:
                _, entries = leave_out(blocks, indexes, reason, file=doc_href)
                left_out.extend(entries)
    return [block for idx, block in enumerate(blocks) if idx not in to_remove]


def _inline_toc_indexes(blocks: list[dict], detected_lang: str) -> set[int]:
    to_remove = set()
    idx = 0
    while idx < len(blocks):
        text = blocks[idx].get("text", "").strip()
        if not boilerplate.is_inline_toc_heading(text):
            idx += 1
            continue

        to_remove.add(idx)
        idx += 1
        while idx < len(blocks):
            next_block = blocks[idx]
            next_text = next_block.get("text", "").strip()
            if not next_text:
                to_remove.add(idx)
                idx += 1
                continue
            if ends_sentence(next_text) and is_protected_prose(next_text):
                break
            if boilerplate.is_inline_toc_heading(next_text):
                to_remove.add(idx)
                idx += 1
                continue
            if chapters.is_explicit_chapter_title(next_text, lang=detected_lang):
                if _is_inline_toc_item(next_block):
                    to_remove.add(idx)
                    idx += 1
                    continue
                break
            if next_block.get("tag", "").lower() in chapters.HEADING_TAGS:
                break
            if boilerplate.looks_like_toc_entry(next_block) or chapters.is_plausible_heading_text(
                next_text
            ):
                to_remove.add(idx)
                idx += 1
                continue
            break
    return to_remove


def _is_inline_toc_item(block: dict) -> bool:
    tag = block.get("tag", "").lower()
    has_anchor = any(part.get("type") == "anchor" for part in block.get("parts", []))
    return has_anchor or tag in {"li", "p", "div", "dd", "dt"}


def _opens_book_text(block: dict, metadata: dict, detected_lang: str) -> bool:
    """Whether the title page is over: a chapter heading, or running prose."""
    text = block.get("text", "").strip()
    if not text:
        return False
    if chapters.is_explicit_chapter_title(text, lang=detected_lang):
        return True
    if block.get("tag", "").lower() in chapters.HEADING_TAGS and (
        _is_standalone_chapter_number(text) or chapters.is_numbered_heading_with_title(text)
    ):
        return True
    if boilerplate.is_titlepage_metadata_text(text, metadata):
        return False
    return chapters.has_direct_chapter_semantics(block) or (
        ends_sentence(text) and is_protected_prose(text) and not legal_phrases(text)
    )


_PRAISE_RE = re.compile(r"[“„«\"'‘]\s*\w[^“”\"]{0,40}[”“»\"'’]")
_PRAISE_SOURCE_RE = re.compile(r"[—–]\s*[^\W\d_][^.!?]{0,60}")


def _is_title_line(text: str) -> bool:
    """A short line set like a title, such as a subtitle."""
    words = [word for word in re.findall(r"[^\W\d_]+", text) if len(word) > 3]
    return (
        bool(words)
        and chapters.is_plausible_heading_text(text, max_chars=120)
        and not ends_sentence(text)
        and not re.search(r"[\d“”„«»\"]", text)
        and not re.match(r"(?:for|to|dla|für|in\s+memory|pamięci)\b", text, re.IGNORECASE)
        and all(word[0].isupper() for word in words)
    )


def _titlepage_line_indexes(
    blocks: list[dict],
    metadata: dict,
    detected_lang: str,
    already_removed: set[int],
) -> set[int]:
    """Find the lines of a title page that stand before the text of the book.

    Every line needs evidence of its own: the title or the author of the book,
    a line such as "Illustrated by ...", or a word of praise with its source.
    Only the subtitle, the one line right behind the title, is judged by what
    surrounds it.
    """
    lines = []
    ends_at_chapter = False
    for idx, block in enumerate(blocks):
        if idx in already_removed or not block.get("text", "").strip():
            continue
        if _opens_book_text(block, metadata, detected_lang):
            ends_at_chapter = not reads_as_prose(block["text"])
            break
        lines.append(idx)

    texts = [blocks[idx]["text"].strip() for idx in lines]
    evidence = [boilerplate.is_titlepage_metadata_text(text, metadata) for text in texts]
    if not any(evidence):
        return set()
    for position in range(evidence.index(True) + 1, len(lines) - 1):
        if (
            _PRAISE_RE.fullmatch(texts[position])
            and len(texts[position].split()) <= 3
            and _PRAISE_SOURCE_RE.fullmatch(texts[position + 1])
        ):
            evidence[position] = evidence[position + 1] = True

    title = re.sub(r"\s+", " ", str(metadata.get("title") or "")).strip().lower()
    selected = {lines[position] for position, matched in enumerate(evidence) if matched}
    for position, text in enumerate(texts[1:], start=1):
        if (
            title
            and re.sub(r"\s+", " ", texts[position - 1]).lower() == title
            and not evidence[position]
            and _is_title_line(text)
        ):
            if position + 1 < len(lines):
                is_subtitle = evidence[position + 1]
            else:
                # In a heading of its own it may be the name of a part.
                tag = blocks[lines[position]].get("tag", "").lower()
                is_subtitle = ends_at_chapter and tag not in chapters.HEADING_TAGS
            if is_subtitle:
                selected.add(lines[position])
    return selected


def _is_standalone_chapter_number(text: str) -> bool:
    return chapters.is_standalone_chapter_number(text)


def _dedupe_numbered_chapter_titles(chapter_titles: dict[int, str]) -> dict[int, str]:
    """Keep the cleaner of adjacent duplicate chapter-number headings."""
    selected: dict[str, tuple[int, str]] = {}
    unkeyed: list[tuple[int, str]] = []
    for index, title in chapter_titles.items():
        normalized = re.sub(r"\s+", " ", title or "").strip()
        match = re.search(r"\b(?:chapter|ch)\s+(\d{1,4})\b", normalized, re.IGNORECASE)
        if not match:
            unkeyed.append((index, title))
            continue

        key = f"chapter:{match.group(1)}"
        current = selected.get(key)
        candidate_score = (
            int(bool(re.match(r"^(?:chapter|ch)\s+\d{1,4}\b", normalized, re.IGNORECASE))),
            -len(normalized),
        )
        if current is None:
            selected[key] = (index, title)
            continue

        current_title = re.sub(r"\s+", " ", current[1] or "").strip()
        current_score = (
            int(bool(re.match(r"^(?:chapter|ch)\s+\d{1,4}\b", current_title, re.IGNORECASE))),
            -len(current_title),
        )
        if candidate_score > current_score:
            selected[key] = (index, title)

    return dict(sorted(unkeyed + list(selected.values())))


def _is_direct_title_candidate(block: dict) -> bool:
    """Whether a block can supply the spoken title for a chapter container."""
    text = re.sub(r"\s+", " ", block.get("text", "") or "").strip()
    if (
        not text
        or _is_standalone_chapter_number(text)
        or chapters.is_navigation_label(text)
        or chapters.is_heading_fragment(text)
        or chapters.is_non_chapter_heading_text(text)
        or not chapters.is_plausible_heading_text(text, max_chars=220)
    ):
        return False

    tag = str(block.get("tag", "")).lower()
    return tag in chapters.HEADING_TAGS or chapters.has_direct_chapter_semantics(block)


def _direct_title_after_container(blocks: list[dict], start_idx: int) -> tuple[int, str] | None:
    """Find a nearby title for an empty semantic chapter wrapper.

    Several commercial EPUBs encode a chapter as an empty ``section`` followed
    by a page number, a chapter number, then the actual heading.  We preserve
    the chapter number only when it is itself structurally tagged and join it
    to the first meaningful title.
    """
    number_prefix = ""
    for idx in range(start_idx, min(len(blocks), start_idx + 8)):
        block = blocks[idx]
        text = re.sub(r"\s+", " ", block.get("text", "") or "").strip()

        if text and _is_standalone_chapter_number(text):
            if chapters.has_direct_chapter_semantics(block):
                number_prefix = text.rstrip(".)")
            continue

        if _is_direct_title_candidate(block):
            if number_prefix and not re.match(rf"^{re.escape(number_prefix)}(?:[.)]|\s|:)", text):
                text = f"{number_prefix}. {text}"
            return idx, text

        # A normal paragraph before a title indicates that this container has
        # no separately marked chapter title.
        if text and not chapters.is_plausible_heading_text(text, max_chars=220):
            break

    return None


def _direct_chapter_titles(
    blocks: list[dict],
    doc_href: str,
    ids_by_block_index: dict[int, list[str]],
    global_toc: dict[str, str],
    metadata: dict,
    detected_lang: str,
) -> dict[int, str]:
    """Return title-bearing blocks selected from direct chapter structure.

    Navigation is used only as a title fallback for a direct semantic element;
    it cannot independently add a chapter boundary.  This avoids promoting
    page-list targets and nested TOC entries to M4B chapters.
    """
    titles: dict[int, str] = {}
    seen_container_ids: set[str] = set()

    for idx, block in enumerate(blocks):
        if not chapters.has_direct_chapter_semantics(block):
            continue

        container_id = str(block.get("id") or "").strip().lower()
        if container_id and container_id in seen_container_ids:
            continue
        if container_id:
            seen_container_ids.add(container_id)

        matched_title = _matched_toc_title(
            doc_href,
            block,
            ids_by_block_index,
            global_toc,
        )
        block_text = re.sub(r"\s+", " ", block.get("text", "") or "").strip()
        if _has_divergent_toc_title_for_number(block_text, matched_title):
            continue

        resolved = _direct_title_after_container(blocks, idx)
        if resolved:
            title_idx, title = resolved
            titles.setdefault(title_idx, title)
            continue

        if _is_usable_toc_chapter(block, matched_title, metadata, detected_lang):
            title = re.sub(r"\s+", " ", matched_title or "").strip()
            if title and not _is_standalone_chapter_number(title):
                titles.setdefault(idx, title)

    return titles


def _ids_by_block_index(doc: dict) -> dict[int, list[str]]:
    ids_by_block: dict[int, list[str]] = {}
    for nested_id, block_idx in doc.get("ids", {}).items():
        ids_by_block.setdefault(block_idx, []).append(nested_id)
    return ids_by_block


def _matched_toc_title(
    doc_href: str,
    block: dict,
    ids_by_block_index: dict[int, list[str]],
    global_toc: dict[str, str],
) -> str | None:
    block_ids = []
    if block.get("id"):
        block_ids.append(block["id"])
    block_index = block.get("block_index")
    if isinstance(block_index, int):
        block_ids.extend(ids_by_block_index.get(block_index, []))

    for block_id in block_ids:
        frag_key = f"{doc_href.lower()}#{str(block_id).lower()}"
        if frag_key in global_toc:
            return global_toc[frag_key]
    if int(block.get("block_index", -1)) == 0:
        return global_toc.get(doc_href.lower())
    return None


def _is_usable_toc_chapter(
    block: dict,
    matched_title: str | None,
    metadata: dict,
    detected_lang: str,
) -> bool:
    if not matched_title:
        return False
    title = re.sub(r"\s+", " ", matched_title).strip()
    if not title:
        return False
    if chapters.is_non_chapter_heading_text(title):
        return False
    if boilerplate.is_titlepage_metadata_text(title, metadata):
        return False
    if not chapters.is_plausible_heading_text(title, max_chars=220):
        return False
    if _is_standalone_chapter_number(title):
        return False
    if chapters.is_navigation_label(title):
        return False
    if chapters.is_heading_fragment(title):
        return False

    if chapters.is_explicit_chapter_title(title, lang=detected_lang):
        return True
    if chapters.is_chapter_block(block, 0, lang=detected_lang, allow_heading_fallback=False):
        return True
    if block.get("tag", "").lower() in chapters.HEADING_TAGS:
        return True
    return False


def _has_meaningful_text(blocks: list[dict]) -> bool:
    """Whether a navigation target has text, rather than only images/anchors."""
    for block in blocks:
        text = re.sub(r"\s+", " ", block.get("text", "") or "").strip()
        if not text or _is_standalone_chapter_number(text):
            continue
        return True
    return False


def _is_all_caps_heading(text: str) -> bool:
    letters = [character for character in str(text or "") if character.isalpha()]
    return bool(letters) and all(character.isupper() for character in letters)


def _is_toc_validated_heading(
    block: dict,
    matched_title: str | None,
    metadata: dict,
    detected_lang: str,
) -> bool:
    """Use TOC metadata only to validate an already-present heading element."""
    if str(block.get("tag", "")).lower() not in chapters.HEADING_TAGS:
        return False
    block_text = re.sub(r"\s+", " ", block.get("text", "") or "").strip()
    toc_text = re.sub(r"\s+", " ", matched_title or "").strip()
    if not block_text or _norm_title(block_text) != _norm_title(toc_text):
        return False
    if chapters.STANDALONE_ROMAN_CHAPTER_NUMBER_RE.fullmatch(block_text):
        return True
    return _is_usable_toc_chapter(
        block,
        matched_title,
        metadata,
        detected_lang,
    )


def _has_divergent_toc_title_for_number(
    block_text: str,
    matched_title: str | None,
) -> bool:
    """Do not replace a visible section number with a different TOC label."""
    text = re.sub(r"\s+", " ", block_text or "").strip()
    title = re.sub(r"\s+", " ", matched_title or "").strip()
    number = text.rstrip(".)")
    return bool(
        _is_standalone_chapter_number(text)
        and title
        and _norm_title(text) != _norm_title(title)
        and not re.match(rf"^{re.escape(number)}(?:[.)]|\s|:)", title)
    )


def _is_toc_validated_parent_heading(
    block: dict,
    block_index: int,
    matched_title: str | None,
    chapter_titles: dict[int, str],
    metadata: dict,
) -> bool:
    """Keep an early exact TOC title above validated child chapters."""
    if not chapter_titles or block_index > 6 or block_index >= min(chapter_titles):
        return False
    text = re.sub(r"\s+", " ", block.get("text", "") or "").strip()
    title = re.sub(r"\s+", " ", matched_title or "").strip()
    if not text or _norm_title(text) != _norm_title(title):
        return False
    if (
        _is_standalone_chapter_number(text)
        or chapters.is_non_chapter_heading_text(text)
        or chapters.is_navigation_label(text)
        or chapters.is_heading_fragment(text)
        or boilerplate.is_titlepage_metadata_text(text, metadata)
    ):
        return False
    return chapters.is_plausible_heading_text(text, max_chars=220)


def _is_toc_validated_numbered_heading(
    blocks: list[dict],
    block_index: int,
    doc_href: str,
    ids_by_block_index: dict[int, list[str]],
    global_toc: dict[str, str],
) -> bool:
    """Accept a bare h1/h2 number when nearby navigation validates it.

    Some EPUBs put the visible number in a heading and the TOC target on the
    first prose paragraph. The combined evidence is strong; either signal by
    itself is deliberately insufficient.
    """
    block = blocks[block_index]
    text = re.sub(r"\s+", " ", block.get("text", "") or "").strip()
    if str(block.get("tag", "")).lower() not in {"h1", "h2"} or not _is_standalone_chapter_number(
        text
    ):
        return False

    checked = 0
    for target_block in blocks[block_index:]:
        if not str(target_block.get("text") or "").strip():
            continue
        checked += 1
        matched_title = _matched_toc_title(
            doc_href,
            target_block,
            ids_by_block_index,
            global_toc,
        )
        if _norm_title(matched_title or "") == _norm_title(text):
            return True
        if checked >= 4:
            break
    return False


def _usable_recovered_doc_title(
    doc_href: str,
    global_toc: dict[str, str],
    metadata: dict,
    detected_lang: str,
) -> str | None:
    recovered_title = global_toc.get(doc_href.lower())
    if not recovered_title:
        return None
    if chapters.is_non_chapter_heading_text(recovered_title):
        return None
    if boilerplate.is_titlepage_metadata_text(recovered_title, metadata):
        return None
    if _is_standalone_chapter_number(recovered_title):
        return None
    if chapters.is_navigation_label(recovered_title):
        return None
    if _looks_like_navigation_noise(recovered_title):
        return None
    if not chapters.is_plausible_heading_text(recovered_title, max_chars=220):
        return None
    return recovered_title


def _looks_like_navigation_noise(title: str) -> bool:
    """Reject page-list and map/POI labels masquerading as document titles."""
    normalized = re.sub(r"\s+", " ", title or "").strip()
    lowered = normalized.lower()
    if re.match(r"^\d+(?:[.,]\d+)?\s+(?:million|thousand|billion)\b", lowered):
        return True
    if re.match(r"^\d+\s*(?:\.{2,}|…)", normalized):
        return True
    if re.match(r"^\d{1,4}\s*[-–]\s*\d{1,4}$", normalized):
        return True
    if re.match(r"^\d{2,4}\s+", normalized) and not re.match(r"^\d{1,4}\s*[.)•:–—-]", normalized):
        return True
    if normalized.startswith("♦"):
        return True
    if re.match(r"^(?:early|mid|late)[ -]?\d+(?:st|nd|rd|th)\s+century$", lowered):
        return True
    if re.search(r"\b(?:hostel|hotel|guesthouse|temple|museum)\W*$", lowered):
        return True
    if re.search(r"[A-Z]\d$", normalized):
        return True
    return lowered in {"book designers", "our writers"}


def _heading_block(doc_href: str, title: str) -> dict:
    return {
        "tag": "h1",
        "id": "",
        "classes": ["chapter"],
        "role": "doc-chapter",
        "epub_type": "chapter",
        "roles": ["doc-chapter"],
        "epub_types": ["chapter"],
        "parts": [{"type": "text", "content": title}],
        "text": f"[[Chapter]]{title}",
        "href": doc_href,
        "block_index": -1,
    }


def _norm_title(title: str) -> str:
    return re.sub(r"\s+", "", title or "").lower()
