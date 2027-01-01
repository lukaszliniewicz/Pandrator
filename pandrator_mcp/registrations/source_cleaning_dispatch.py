"""Source-cleaning dispatch registrations borrow the adapter's validation guard."""

from __future__ import annotations

from collections.abc import Callable
from typing import Annotated, Any, Literal

from pydantic import Field

from ..context import McpRuntime
from ..native_enums import NativeNullableEnum
from ..schemas.common import IdempotencyKey
from ..schemas.source_cleaning_dispatch import (
    CreateSourceCleaningDispatchRunInput,
    InspectSourceCleaningDispatchExtractionInput,
    SourceCleaningDispatchResultInput,
    SubmitSourceCleaningDispatchBatchInput,
)
from ..tools.source_cleaning_dispatch import (
    create_source_cleaning_dispatch_run,
    inspect_source_cleaning_dispatch_extraction,
    submit_source_cleaning_dispatch_batch,
)


def register_source_cleaning_dispatch_tools(
    server: Any,
    runtime: McpRuntime,
    _call_with_validated_input: Callable[..., dict[str, Any]],
    *,
    write_action: Any,
) -> None:
    """Register source-cleaning dispatch tools at their existing inventory position."""

    @server.tool(
        name="pandrator_create_source_cleaning_dispatch_run",
        title="Create a passive PDF/EPUB cleanup run",
        annotations=write_action,
    )
    def source_cleaning_dispatch_create_tool(
        session_id: str,
        idempotency_key: IdempotencyKey,
        source_artifact_id: Annotated[
            str | None,
            Field(min_length=1, max_length=80),
        ] = None,
        instructions: Annotated[str, Field(max_length=16_000)] = "",
        evidence_limit: Annotated[int, Field(ge=20, le=2_000)] = 500,
        remove_footnotes: bool | None = None,
        filter_citations: bool | None = None,
        pdf_ocr_mode: NativeNullableEnum[Literal["auto", "off", "force"]] = None,
        pdf_ocr_language: Annotated[
            str | None,
            Field(min_length=2, max_length=80),
        ] = None,
        pdf_ocr_dpi: Annotated[int | None, Field(ge=120, le=400)] = None,
        pdf_remove_toc: bool | None = None,
        pdf_remove_repeated_marginals: bool | None = None,
        epub_table_mode: NativeNullableEnum[Literal["headers", "rows", "skip"]] = None,
        epub_image_mode: NativeNullableEnum[Literal["descriptions", "captions", "skip"]] = None,
    ) -> dict[str, Any]:
        """Queue deterministic preparation; no model provider or token budget is used."""

        return _call_with_validated_input(
            create_source_cleaning_dispatch_run,
            runtime,
            CreateSourceCleaningDispatchRunInput,
            {
                "session_id": session_id,
                "source_artifact_id": source_artifact_id,
                "instructions": instructions,
                "evidence_limit": evidence_limit,
                "remove_footnotes": remove_footnotes,
                "filter_citations": filter_citations,
                "pdf_ocr_mode": pdf_ocr_mode,
                "pdf_ocr_language": pdf_ocr_language,
                "pdf_ocr_dpi": pdf_ocr_dpi,
                "pdf_remove_toc": pdf_remove_toc,
                "pdf_remove_repeated_marginals": pdf_remove_repeated_marginals,
                "epub_table_mode": epub_table_mode,
                "epub_image_mode": epub_image_mode,
                "idempotency_key": idempotency_key,
            },
        )

    @server.tool(
        name="pandrator_inspect_source_cleaning_dispatch_extraction",
        title="Inspect a leased PDF/EPUB extraction",
        annotations=write_action,
    )
    def source_cleaning_dispatch_inspect_tool(
        batch_id: str,
        lease_token: Annotated[str, Field(min_length=1, max_length=160)],
        action: Literal[
            "batch",
            "inspect_document_structure",
            "inspect_navigation",
            "search",
            "regex_search",
            "preview",
            "inspect_block",
            "get_epub_markup_for_text",
            "preview_raw_markup_range",
            "list_epub_selectors",
            "preview_selector",
            "list_repeated_lines",
            "find_heading_candidates",
            "analyze_chapter_structure",
            "analyze_cleanup_structure",
            "find_footnote_candidates",
            "find_metadata_candidates",
        ],
        arguments: Annotated[dict[str, Any], Field(max_length=100)],
        idempotency_key: IdempotencyKey,
        view: Literal["working", "baseline", "source"] = "working",
    ) -> dict[str, Any]:
        """Browse/search the full pinned extraction and authorize returned blocks."""

        return _call_with_validated_input(
            inspect_source_cleaning_dispatch_extraction,
            runtime,
            InspectSourceCleaningDispatchExtractionInput,
            {
                "batch_id": batch_id,
                "lease_token": lease_token,
                "action": action,
                "arguments": arguments,
                "view": view,
                "idempotency_key": idempotency_key,
            },
        )

    @server.tool(
        name="pandrator_submit_source_cleaning_dispatch_batch",
        title="Submit a PDF/EPUB cleanup phase",
        annotations=write_action,
    )
    def source_cleaning_dispatch_submit_tool(
        batch_id: str,
        lease_token: Annotated[str, Field(min_length=1, max_length=160)],
        result: SourceCleaningDispatchResultInput,
        idempotency_key: IdempotencyKey,
    ) -> dict[str, Any]:
        """Submit typed proposal decisions and optional phase-scoped operations."""

        return _call_with_validated_input(
            submit_source_cleaning_dispatch_batch,
            runtime,
            SubmitSourceCleaningDispatchBatchInput,
            {
                "batch_id": batch_id,
                "lease_token": lease_token,
                "result": result,
                "idempotency_key": idempotency_key,
            },
        )
