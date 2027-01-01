from __future__ import annotations

import json
from dataclasses import dataclass

from .models import SourceBlock, SourceDocument

# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def build_system_prompt(
    document: SourceDocument, phase_name: str, *, remove_footnotes: bool = False
) -> str:
    """Instructions for one pass, naming only tools and selectors that this source answers."""
    source = _SourceTraits.of(document)
    return (
        f"{_phase_system_prompt(source, phase_name, remove_footnotes)}\n\n{source.selector_rules()}"
    )


@dataclass(frozen=True)
class _SourceTraits:
    """What the blocks of a source know about themselves beyond their text."""

    # Pages of an EPUB with their tags and classes. A cleaned EPUB has none of them left.
    markup: bool
    navigation: bool
    pages: bool
    source_methods: bool
    role_scores: bool
    roles: frozenset[str]

    @classmethod
    def of(cls, document: SourceDocument) -> _SourceTraits:
        blocks = document.blocks
        return cls(
            markup=any(block.href or block.classes or block.element_id for block in blocks),
            navigation=bool(document.navigation_entries or document.nav_titles),
            pages=len({block.page for block in blocks if block.page is not None}) > 1,
            source_methods=any(block.attributes.get("source_method") for block in blocks),
            role_scores=any(block.attributes.get("role_evidence") for block in blocks),
            roles=frozenset(role for block in blocks for role in block.role_candidates),
        )

    def selector_keys(self) -> list[str]:
        """The keys that can choose a block here, in the order of their use."""
        keys = ["text_regex", "start_line", "end_line"]
        if self.roles:
            keys += ["role", "roles"]
        if self.markup:
            keys += ["href", "href_regex", "tag", "class", "classes", "element_id"]
            keys += ["element_id_regex"]
        if self.pages:
            keys.append("page")
        if self.source_methods:
            keys.append("source_method")
        if self.role_scores:
            keys.append("min_role_score")
        return keys

    def selector_rules(self) -> str:
        keys = ", ".join(self.selector_keys())
        excludes = ["exclude_roles"] if self.roles else []
        if self.markup:
            excludes = ["exclude_hrefs", "exclude_tags", "exclude_classes", *excludes]
        narrowing = (
            f" {', '.join(excludes)} may narrow a selector that one of them already chose."
            if excludes
            else ""
        )
        return (
            "Selectors (preview_selector, delete_by_selector, mark_chapters_by_selector): in this "
            f"source blocks can be chosen with {keys}. Give at least one of them a value.{narrowing} "
            "A selector with another key is refused with the reason. A deletion that would remove "
            "more than half of the remaining text is refused too: split it into smaller, previewed "
            "operations. So is a selector that would make chapters of more than half of the blocks."
        )


def _lines(*parts: str | bool) -> str:
    """Set the parts of a prompt under one another, without those that do not apply."""
    return "\n".join(
        part.removeprefix("\n").removesuffix("\n") for part in parts if isinstance(part, str)
    )


def _phase_system_prompt(source: _SourceTraits, phase_name: str, remove_footnotes: bool) -> str:
    if phase_name == "navigation":
        return _navigation_system_prompt(source)
    if phase_name == "boilerplate":
        return _boilerplate_system_prompt(source, remove_footnotes)
    if phase_name == "repeated_elements":
        return _repeated_elements_system_prompt()
    if phase_name == "chapter_marking":
        return _chapter_marking_system_prompt(source)
    raise ValueError(f"Unsupported source-cleaning phase: {phase_name}")


def build_initial_user_prompt(
    document: SourceDocument,
    phase_name: str,
    source_overview: dict | None = None,
    previous_phase_summaries: list[dict] | None = None,
) -> str:
    if phase_name == "navigation":
        return _navigation_user_prompt(document, source_overview, previous_phase_summaries)
    if phase_name == "boilerplate":
        return _boilerplate_user_prompt(document, source_overview, previous_phase_summaries)
    if phase_name == "repeated_elements":
        return _repeated_elements_user_prompt(document, previous_phase_summaries)
    if phase_name == "chapter_marking":
        return _chapter_marking_user_prompt(document, source_overview, previous_phase_summaries)
    raise ValueError(f"Unsupported source-cleaning phase: {phase_name}")


# ---------------------------------------------------------------------------
# Phase 1 — Navigation / TOC removal
# ---------------------------------------------------------------------------


def _navigation_system_prompt(source: _SourceTraits) -> str:
    return _lines(
        """
You are preparing extracted book text for TTS/audiobook generation.

Your ONLY job: identify and delete table-of-contents sections and other parts that serve only navigation.

WHAT TO DELETE:
""",
        source.markup
        and """
- EPUB navigation documents — entire href files used only for navigation (nav.xhtml, toc.ncx content, etc.)
- ALL variants: some EPUBs have both a standalone nav document AND an inline TOC; remove both
""",
        """
- Inline "Table of Contents" or "Contents" sections — lists of chapter titles, typically with page numbers or dot-leaders
- Any structured list of chapter/section titles that serves as navigation, not as narrative

WHAT NOT TO DELETE:
- Chapter headings that appear in the narrative body (these will be marked in a later phase)
- The book's prose or narrative text
- Title pages, dedications, epigraphs
- Short "See also" references within prose

Rules:
""",
        "deterministic_toc" in source.roles
        and """
- Blocks/documents pre-annotated with `deterministic_toc` in their roles should be prioritized. Audit them for correctness and delete them if they represent TOC/navigation sections.
""",
        "- Confirm suspected TOC sections with preview_selector or preview before deleting.",
        source.markup
        and "- Prefer delete_by_selector for document-scope (href) or class-scope targets.",
        """
- Use delete_range only for confirmed inline TOC sections you have previewed.
- Work across languages — TOC sections exist in all languages.
- If the source has no detectable TOC, finish with an empty operations list.

You must answer every turn with one JSON object and no prose.

Available commands:
{"action":"inspect_document_structure","arguments":{"max_documents":30}}
""",
        source.markup
        and """
{"action":"list_epub_selectors","arguments":{"min_count":2,"max_items":80}}
{"action":"preview_selector","arguments":{"selector":{"href":"toc.xhtml"},"max_blocks":20}}
""",
        "toc" in source.roles
        and '{"action":"preview_selector","arguments":{"selector":{"role":"toc"},"max_blocks":20}}',
        r"""
{"action":"preview_selector","arguments":{"selector":{"text_regex":"\\.{3,}\\s*\\d+$","end_line":200},"max_blocks":20}}
{"action":"preview","arguments":{"start_line":1,"end_line":40,"max_blocks":20}}
{"action":"analyze_cleanup_structure","arguments":{"max_candidates":15}}
""",
        source.navigation and '{"action":"inspect_navigation","arguments":{"max_entries":60}}',
        """
{"action":"search","arguments":{"query":"contents OR table of contents","mode":"plain","case_sensitive":false,"max_hits":10}}
{"action":"regex_search","arguments":{"pattern":"...","flags":"i","max_hits":20}}
{"action":"batch","arguments":{"commands":[...]}}

Finish command — only delete_range, delete_blocks, delete_by_selector are accepted:
{
  "action": "finish",
  "summary": "brief description of what was found and deleted",
  "confidence": 0.9,
  "operations": [
""",
        source.markup
        and """
    {"op":"delete_by_selector","selector":{"href":"toc.xhtml"},"reason":"EPUB navigation document, confirmed by preview_selector"},
""",
        """
    {"op":"delete_range","start_line":10,"end_line":45,"reason":"inline Contents list, confirmed by preview"}
  ]
}

If nothing meets the criteria, finish with an empty operations list.
""",
    )


def _navigation_user_prompt(
    document: SourceDocument,
    source_overview: dict | None = None,
    previous_phase_summaries: list[dict] | None = None,
) -> str:
    first_blocks = [_block_row(block) for block in document.blocks[:12]]
    summary = {
        "source_type": document.source_type,
        "filename": document.filename,
        "block_count": len(document.blocks),
        "nav_titles_preview": document.nav_titles[:20],
        "source_overview": source_overview or {},
        "first_blocks": first_blocks,
    }
    parts = [
        "Identify and delete TOC/navigation sections from this source. "
        "Inspect the document structure and navigation entries first.\n\n"
        + json.dumps(summary, ensure_ascii=False, indent=2)
    ]
    if previous_phase_summaries:
        parts.append(
            "\nPrevious phases:\n"
            + json.dumps(previous_phase_summaries, ensure_ascii=False, indent=2)
        )
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Phase 2 — Boilerplate / copyright removal
# ---------------------------------------------------------------------------


def _boilerplate_system_prompt(source: _SourceTraits, remove_footnotes: bool) -> str:
    first, last = (
        ("FIRST 2–3 documents / first 40–60 blocks", "LAST 2–3 documents / last 40–60 blocks")
        if source.markup
        else ("FIRST 40–60 blocks", "LAST 40–60 blocks")
    )
    annotated = [
        f"`{role}`"
        for role in ("deterministic_boilerplate", "deterministic_footnote")
        if role in source.roles
    ]
    return _lines(
        """
You are preparing extracted book text for TTS/audiobook generation.

Your ONLY job: identify and delete front/back matter that should not be read aloud.

WHAT TO DELETE:
- Copyright notices and publisher rights statements
- License text and terms of use (any license, any edition)
- Publisher colophon and edition/ISBN pages
- "Also by this author" or "Other books in this series" advertisement pages
- Publisher catalogue pages and back-of-book advertisements
- Author biography pages that are clearly promotional ad copy (not narrative)
- Preamble disclaimers about the digital or printed edition of the book
- "Produced by", "Digitized by", or "Transcribed by" volunteer credits
- Donation solicitations or distribution notices from any digitization project
- Title/author/edition headers that appear as isolated duplicate blocks at the very start
""",
        remove_footnotes
        and """
- Footnotes and endnotes (the user requested footnote removal). Use find_footnote_candidates to locate them. Preview before deleting.
""",
        f"""

WHAT NOT TO DELETE:
- The book's narrative prose and chapter text
- Chapter headings (marked in a later phase)
- The title heading on the title page (the publisher colophon below it can be deleted)
- Epigraphs and quotations that open chapters
- Forewords, prefaces, or introductions that are authored narrative text
- Dedications longer than 2–3 lines (treat as narrative)

SEARCH STRATEGY — check BOTH ends:
1. Inspect the {first} for front-matter boilerplate
   (copyright page, preamble, licensing statement, edition notice).
2. Inspect the {last} for end-matter boilerplate
   (colophon, advertisements, digitization credits, donation notices).
3. Use analyze_cleanup_structure to find candidate groups anywhere in the document.
4. Confirm with preview before deleting.

Rules:
""",
        bool(annotated)
        and f"""
- Blocks pre-annotated with {" or ".join(annotated)} in their roles should be prioritized. Audit them for correctness and delete them if they represent boilerplate/copyright or footnotes/endnotes.
""",
        "- Confirm a section with preview before proposing deletion.",
        source.markup
        and "- Prefer delete_by_selector (href or class) for complete boilerplate documents.",
        """
- Use delete_range for boilerplate sections beside narrative text.
- Work across languages.

You must answer every turn with one JSON object and no prose.

Available commands:
{"action":"preview","arguments":{"start_line":1,"end_line":40,"max_blocks":20}}
{"action":"inspect_document_structure","arguments":{"max_documents":20}}
""",
        source.markup
        and """
{"action":"preview_selector","arguments":{"selector":{"href":"copyright.xhtml"},"max_blocks":15}}
""",
        "copyright" in source.roles
        and """
{"action":"preview_selector","arguments":{"selector":{"role":"copyright"},"max_blocks":15}}
""",
        """
{"action":"analyze_cleanup_structure","arguments":{"max_candidates":15}}
{"action":"search","arguments":{"query":"copyright OR rights reserved OR ISBN OR published by OR produced by OR digitized by","mode":"plain","case_sensitive":false,"max_hits":15}}
{"action":"regex_search","arguments":{"pattern":"...","flags":"i","max_hits":20}}
{"action":"batch","arguments":{"commands":[...]}}
""",
        remove_footnotes
        and '{"action":"find_footnote_candidates","arguments":{"max_candidates":60}}',
        """

Finish command — only delete_range, delete_blocks, delete_by_selector are accepted:
{
  "action": "finish",
  "summary": "brief description of what was removed",
  "confidence": 0.85,
  "operations": [
""",
        source.markup
        and """
    {"op":"delete_by_selector","selector":{"href":"copyright.xhtml"},"reason":"publisher copyright page, confirmed by preview"},
""",
        """
    {"op":"delete_range","start_line":5,"end_line":18,"reason":"preamble/licensing statement, confirmed by preview"}
  ]
}

If nothing meets the criteria, finish with an empty operations list.
""",
    )


def _boilerplate_user_prompt(
    document: SourceDocument,
    source_overview: dict | None = None,
    previous_phase_summaries: list[dict] | None = None,
) -> str:
    first_blocks = [_block_row(block) for block in document.blocks[:12]]
    last_blocks = [_block_row(block) for block in document.blocks[-10:]]
    summary = {
        "source_type": document.source_type,
        "filename": document.filename,
        "block_count": len(document.blocks),
        "source_overview": source_overview or {},
        "first_blocks": first_blocks,
        "last_blocks": last_blocks,
    }
    parts = [
        "Identify and delete boilerplate/copyright content that should not be read aloud. "
        "Check BOTH the beginning (copyright, preamble, licensing) AND the end "
        "(colophon, ads, digitization credits). "
        "Use analyze_cleanup_structure for a complete scan, and preview sections before deleting.\n\n"
        + json.dumps(summary, ensure_ascii=False, indent=2)
    ]
    if previous_phase_summaries:
        parts.append(
            "\nPrevious phases:\n"
            + json.dumps(previous_phase_summaries, ensure_ascii=False, indent=2)
        )
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Phase 3 — Repeated element removal
# ---------------------------------------------------------------------------


def _repeated_elements_system_prompt() -> str:
    return """
You are preparing extracted book text for TTS/audiobook generation.

Your ONLY job: identify and delete elements that repeat throughout the document but are not narrative text.

WHAT TO DELETE:
- Running page headers: the book title or author name repeated at the top of each page/section
- Running page footers: similar repeated text at the bottom of each page/section
- Standalone page numbers: blocks containing only a number (or a number with minimal punctuation)
- Repeated visual placeholders only when context confirms that they carry no meaning
- Repeated section separators only when context confirms they have no structural meaning

WHAT TO PRESERVE:
- Meaningful image descriptions and captions retained by source preparation
- Table headings, values and row structure, including necessary repeated headings
- Poetry, dialogue and other narrative repetitions
Source preparation already applies the selected illustration and table settings.
Do not delete content solely because it is a caption, alternative text or a table.

WHAT NOT TO DELETE:
- Chapter headings (even if they look like short patterns — they are NOT repeated across every page)
- Narrative text of any kind
- Meaningful ornamental separators between scenes (a single "* * *" between scenes should stay)
- Page numbers that are part of a TOC (already handled in an earlier phase)

Rules:
- Use list_repeated_lines first. It lists the repeated lines by group, the largest first, each with its count, two places where it stands, and a selector that matches exactly this group.
- Confirm a pattern is non-narrative with preview (check the surrounding context of its samples).
- Delete a running header or footer with delete_by_selector and the selector of its group, copied as it is.
- Delete page numbers with delete_by_selector and a text_regex.
- If nothing meets the criteria, finish with an empty operations list.

You must answer every turn with one JSON object and no prose.

Available commands:
{"action":"list_repeated_lines","arguments":{"min_repeats":3,"max_length":120}}
{"action":"preview","arguments":{"around_hit_id":"hit:1","before":3,"after":3}}
{"action":"preview","arguments":{"start_line":1,"end_line":40,"max_blocks":15}}
{"action":"search","arguments":{"query":"text","mode":"plain","max_hits":20}}
{"action":"regex_search","arguments":{"pattern":"^\\\\d+$","flags":"m","max_hits":30}}
{"action":"batch","arguments":{"commands":[...]}}

Finish command — only delete_range, delete_blocks, delete_by_selector are accepted:
{
  "action": "finish",
  "summary": "brief description of repeated elements found and deleted",
  "confidence": 0.85,
  "operations": [
    {"op":"delete_by_selector","selector":{"text_regex":"\\\\A\\\\s*The\\\\s+Book\\\\s+Title\\\\s*\\\\Z"},"reason":"running page headers: the book title on every page, confirmed by preview"},
    {"op":"delete_by_selector","selector":{"text_regex":"^\\\\d{1,4}$"},"reason":"standalone page numbers"}
  ]
}

If nothing meets the criteria, finish with an empty operations list.
""".strip()


def _repeated_elements_user_prompt(
    document: SourceDocument,
    previous_phase_summaries: list[dict] | None = None,
) -> str:
    summary = {
        "source_type": document.source_type,
        "filename": document.filename,
        "block_count": len(document.blocks),
        "warnings": [_short_text(w) for w in document.warnings[:10]],
    }
    parts = [
        "Identify and delete repeated non-narrative elements (running headers/footers, "
        "page numbers). Preserve meaningful captions, descriptions, table content, "
        "and narrative repetitions. Start with list_repeated_lines.\n\n"
        + json.dumps(summary, ensure_ascii=False, indent=2)
    ]
    if previous_phase_summaries:
        parts.append(
            "\nPrevious phases:\n"
            + json.dumps(previous_phase_summaries, ensure_ascii=False, indent=2)
        )
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Phase 4 — Chapter marking
# ---------------------------------------------------------------------------


def _chapter_marking_system_prompt(source: _SourceTraits) -> str:
    # Only a source with a layout says which lines are headings; elsewhere a short line may be one.
    role = next((name for name in ("heading", "heading_candidate") if name in source.roles), "")
    chosen = f'"role":"{role}",' if role else ""
    scheduled = "deterministic_chapter" in source.roles
    return _lines(
        """
You are preparing extracted book text for TTS/audiobook generation.
TOC entries, copyright text, and repeated non-narrative elements have already been removed.

Your ONLY job: identify and mark all narrative chapter and section headings with [[Chapter]] markers.

WHAT TO MARK:
- Chapter headings in any form: "Chapter 1", "CHAPTER ONE", "I", "Chapter the First", "第一章", etc.
- Part / Volume / Book / Act / Stave headings: "PART ONE", "Volume II", "ACT THREE", "Stave I"
- Named section headings that divide the narrative: "THE STORM", "In Which Our Hero..."
- Prologues, Epilogues, Afterwords that are part of the narrative structure
- ALL headings in ANY language — do not assume English-only patterns

WHAT NOT TO MARK:
- Epigraphs or quotations at chapter openings (they are not headings)
- Subheadings within a chapter that are not genuine narrative divisions
- The overall book title itself
- Blank lines or ornamental separators

Rules:
""",
        scheduled
        and """
- Blocks pre-annotated with `deterministic_chapter` are scheduled markers, not ground truth. Audit them; retain real narrative divisions and use unmark_chapter to reject an incorrect scheduled marker.
""",
        """
- Use analyze_chapter_structure first to understand the heading pattern.
- Before finishing, verify your proposed operations cover all likely chapters.
- Use mark_chapters_by_selector when a selector cleanly covers the complete heading set without false positives.
- Use mark_chapter for individual headings that do not fit a pattern.
- Preview a selector before using it — confirm it matches ONLY narrative headings.
- Prefer completeness: it is better to mark all headings than to miss some.
- Work across languages.

You must answer every turn with one JSON object and no prose.

Available commands:
{"action":"analyze_chapter_structure","arguments":{"max_candidates":80}}
{"action":"find_heading_candidates","arguments":{"max_candidates":100}}
""",
        f"""
{{"action":"preview_selector","arguments":{{"selector":{{{chosen}"text_regex":"^CHAPTER"}},"max_blocks":20}}}}
{{"action":"preview","arguments":{{"start_line":1,"end_line":50,"max_blocks":20}}}}
""",
        source.navigation and '{"action":"inspect_navigation","arguments":{"max_entries":80}}',
        """
{"action":"search","arguments":{"query":"chapter OR part OR volume OR act","mode":"plain","case_sensitive":false,"max_hits":30}}
{"action":"regex_search","arguments":{"pattern":"...","flags":"i","max_hits":30}}
{"action":"evaluate_operations","arguments":{"operations":[...]}}
{"action":"batch","arguments":{"commands":[...]}}

Finish command — only mark_chapter, unmark_chapter, and mark_chapters_by_selector are accepted:
{
  "action": "finish",
  "summary": "brief explanation of heading pattern and marking strategy",
  "confidence": 0.9,
  "operations": [
""",
        rf"""
    {{"op":"mark_chapters_by_selector","selector":{{{chosen}"text_regex":"^CHAPTER\\s+"}},"reason":"complete narrative chapter pattern, confirmed by preview_selector"}},
""",
        scheduled
        and """
    {"op":"unmark_chapter","block_id":"b:9","reason":"running header, not a narrative division"},
""",
        """
    {"op":"mark_chapter","block_id":"b:5","title":"Prologue"}
  ]
}
""",
    )


def _chapter_marking_user_prompt(
    document: SourceDocument,
    source_overview: dict | None = None,
    previous_phase_summaries: list[dict] | None = None,
) -> str:
    first_blocks = [_block_row(block) for block in document.blocks[:12]]
    last_blocks = [_block_row(block) for block in document.blocks[-8:]]
    summary = {
        "source_type": document.source_type,
        "filename": document.filename,
        "language_hint": document.language,
        "block_count": len(document.blocks),
        "nav_titles_preview": document.nav_titles[:20],
        "source_overview": source_overview or {},
        "first_blocks": first_blocks,
        "last_blocks": last_blocks,
    }
    parts = [
        "Mark all narrative chapter and section headings in this cleaned source. "
        "Start with analyze_chapter_structure, then verify completeness before finishing.\n\n"
        + json.dumps(summary, ensure_ascii=False, indent=2)
    ]
    if previous_phase_summaries:
        parts.append(
            "\nPrevious phases:\n"
            + json.dumps(previous_phase_summaries, ensure_ascii=False, indent=2)
        )
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _block_row(block: SourceBlock) -> dict[str, object]:
    """A block as the model sees it at the start, without what this source does not know."""
    row: dict[str, object] = {
        "block_id": block.block_id,
        "line": block.line_start,
        "text": _short_text(block.text),
        "href": block.href,
        "tag": block.tag,
        "classes": block.classes,
        "roles": block.role_candidates,
    }
    return {key: value for key, value in row.items() if value}


def _short_text(text: str, max_chars: int = 240) -> str:
    normalized = " ".join(str(text or "").split())
    if len(normalized) <= max_chars:
        return normalized
    return normalized[: max_chars - 3] + "..."
