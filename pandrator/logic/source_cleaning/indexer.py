from __future__ import annotations

import os

import pandrator.logic.source_cleaning.epub_adapter as epub_adapter
import pandrator.logic.source_cleaning.pdf_adapter as pdf_adapter
import pandrator.logic.source_cleaning.pdf_text_adapter as pdf_text_adapter

from .left_out import CHAPTER_MARK
from .models import SourceDocument
from .source_names import name_without_upload_id


def build_cleaned_epub_source_document(
    source_path: str,
    extracted_text: str,
    *,
    include_source_inspection: bool = False,
) -> SourceDocument:
    """Index a deterministic EPUB baseline without reopening removed content.

    The structured EPUB index remains useful for metadata and navigation hints,
    but its raw blocks predate deterministic cleanup.  Agentic cleanup must work
    on the already-cleaned text so that a no-op model cannot reintroduce a table
    of contents, publisher boilerplate, illustrations, or removed notes.
    """
    document = pdf_text_adapter.build_source_document_from_text(
        extracted_text or "",
        source_path=source_path,
        filename=name_without_upload_id(os.path.basename(source_path)),
    )
    document.source_type = "epub_cleaned_text"
    read_embedded_chapter_marks(document)

    try:
        structured = epub_adapter.build_source_document(source_path)
    except Exception as error:  # noqa: BLE001 - EPUB parser failures span several libraries
        document.warnings.append(
            f"Structured EPUB metadata indexing failed; using the cleaned text baseline: {error}"
        )
        return document

    document.metadata_candidates = structured.metadata_candidates or document.metadata_candidates
    document.language = structured.language
    document.nav_titles = structured.nav_titles
    document.navigation_entries = structured.navigation_entries
    document.warnings.extend(structured.warnings)
    document.attributes["epub_baseline"] = {
        "structured_block_count": len(structured.blocks),
        "agent_block_count": len(document.blocks),
        "raw_markup_tools_available": include_source_inspection,
    }
    if include_source_inspection:
        # Read-only sidecar: passive operations still target cleaned-baseline IDs.
        # Keeping the original block index here lets a leased model inspect raw
        # markup and relationships without reintroducing removed source content.
        document.attributes["epub_source_inspection_document"] = structured.to_dict()
    return document


def read_embedded_chapter_marks(document: SourceDocument) -> None:
    """Keep a chapter mark of the text as the role of its block, so that it can be taken back."""
    for block in document.blocks:
        if block.text.startswith(CHAPTER_MARK):
            block.text = block.text.removeprefix(CHAPTER_MARK).strip()
            block.role_candidates.append("deterministic_chapter")


def propose_embedded_chapter_operations(
    document: SourceDocument,
) -> list[dict[str, object]]:
    """Turn chapter roles embedded by a text adapter into reversible operations."""
    return [
        {
            "op": "mark_chapter",
            "block_id": block.block_id,
            "title": block.text,
            "reason": "deterministic embedded chapter marker",
        }
        for block in document.blocks
        if block.text and "deterministic_chapter" in block.role_candidates
    ]


def build_source_document(
    source_path: str,
    pdf_config: pdf_adapter.PDFIngestionConfig | None = None,
    artifact_dir: str | None = None,
    progress_callback=None,
    stop_event=None,
) -> SourceDocument:
    """Index a PDF source."""
    return pdf_adapter.build_source_document(
        source_path,
        config=pdf_config,
        artifact_dir=artifact_dir,
        progress_callback=progress_callback,
        stop_event=stop_event,
    )
