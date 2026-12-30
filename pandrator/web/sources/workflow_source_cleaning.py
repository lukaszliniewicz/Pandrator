"""Native source cleaning with current authority and atomic publication."""

from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import select, update

from ..access.contracts import AccessDenied
from ..access.session_policy import SessionNotFound
from ..access.source_preparation_policy import require_source_cleaning_access
from ..accounts.execution_actor import current_execution_actor
from ..credentials.credentials import redact_inline_secrets
from ..db.job_execution import current_job_lease
from ..db.models import AgentRun, AgentStep, Artifact, UsageEvent, new_id, utcnow
from ..ownership.usage_identity import bind_usage_ownership

if TYPE_CHECKING:
    from .workflow_source_context import Progress, SourceWorkflowContext


class _CleaningStopView:
    def __init__(self, event: threading.Event, denied: Callable[[], bool]) -> None:
        self._event = event
        self._denied = denied

    def is_set(self) -> bool:
        return self._event.is_set() or self._denied()


def _run_filters(
    run_id: str,
    session_id: str,
    source_id: str,
    present_actor: bool,
    job_id: str | None,
) -> list[Any]:
    filters = [AgentRun.id == run_id, AgentRun.session_id == session_id]
    if present_actor:
        filters.extend(
            (
                AgentRun.source_artifact_id == source_id,
                AgentRun.kind == "source_cleaning",
                AgentRun.job_id == job_id if job_id is not None else AgentRun.job_id.is_(None),
            )
        )
    return filters


def _load_source(
    context: SourceWorkflowContext,
    session_id: str,
    source_id: str,
    agent_run_id: str,
) -> tuple[str, Path]:
    if current_execution_actor.get() is None:
        source, path = context._resolve_input(source_id)
        return source.id, path
    with context.database.snapshot_session() as unit:
        require_source_cleaning_access(unit, session_id, source_id, agent_run_id=agent_run_id)
        row = unit.execute(
            select(Artifact.id, Artifact.relative_path).where(
                Artifact.id == source_id,
                Artifact.state != "deleted",
            )
        ).one_or_none()
        if row is None:
            raise KeyError("Source artifact not found.")
        try:
            path = context.paths.managed_path(row.relative_path)
        except (OSError, ValueError):
            raise KeyError("Source artifact not found.") from None
        if not path.is_file():
            raise KeyError("Source artifact not found.")
        return row.id, path


def _why_empty(filename: str, baseline_text: str, document: Any | None) -> str:
    """Say why cleaning left nothing to narrate, and what the person can do."""
    if baseline_text.strip():
        return (
            f"Cleaning removed all the text of {filename}. Switch off some of the options that "
            "remove text, then clean the source again."
        )
    ingestion = document.attributes.get("pdf_ingestion") if document is not None else None
    if not ingestion:
        return f"{filename} holds no text that Pandrator could read. Choose another file."
    opening = f"{filename} has no text of its own, its pages are probably pictures"
    if ingestion.get("config", {}).get("ocr_mode") == "off":
        return (
            f"{opening}, and text recognition (OCR) is switched off. Set PDF OCR to automatic, "
            "then clean the source again."
        )
    errors = [
        str(page["ocr"]["error"])
        for page in ingestion.get("pages", [])
        if isinstance(page.get("ocr"), dict) and page["ocr"].get("error")
    ]
    if any(error.startswith(("ModuleNotFoundError", "ImportError")) for error in errors):
        return (
            f"{opening}, and text recognition (OCR) is not installed. Install PaddleOCR for "
            "Pandrator and clean the source again, or use a PDF with text in it."
        )
    if errors:
        return (
            f"{opening}, and text recognition (OCR) failed: {errors[0]}. "
            "Clean the source again to try once more."
        )
    pages = ingestion.get("pages", [])
    untried = sum(not isinstance(page.get("ocr"), dict) for page in pages)
    if untried == len(pages):
        return (
            f"Pandrator found no text in {filename} and no pictures on its pages, so it did not "
            "try text recognition (OCR). Set PDF OCR to always, then clean the source again."
        )
    if untried:
        return (
            f"Pandrator found no text in {filename}. Text recognition (OCR) found none either, but "
            f"it left out {untried} of {len(pages)} pages, which hold no picture. Set PDF OCR to "
            "always to try them too, then clean the source again."
        )
    return (
        f"Pandrator found no text in {filename}, and text recognition (OCR) found none on its "
        "pages either. Choose another file."
    )


def _pipeline_summary(pipeline: Any) -> dict[str, Any]:
    """Keep counts, warnings and validation; the full trace stays in the audit files."""
    phases = []
    for phase in getattr(pipeline, "phases", None) or []:
        operations = getattr(phase, "operations", None) or []
        phases.append(
            {
                "name": phase.phase_name,
                "phase_description": phase.phase_description,
                "status": (
                    "stopped"
                    if phase.stopped
                    else ("completed_with_warnings" if phase.warnings else "completed")
                ),
                "iterations": phase.iterations,
                "max_iterations": phase.max_iterations,
                "operation_count": len(operations),
                "operation_types": sorted(
                    {
                        str(item.get("op") or item.get("type") or item.get("operation") or "edit")
                        for item in operations
                        if isinstance(item, dict)
                    }
                ),
                "summary": phase.summary,
                "confidence": phase.confidence,
                "warnings": list(phase.warnings or []),
            }
        )
    return {
        "phases": phases,
        "total_iterations": getattr(pipeline, "total_iterations", 0),
        "operation_count": len(getattr(pipeline, "all_operations", None) or []),
        "stopped": bool(getattr(pipeline, "stopped", False)),
        "warnings": list(getattr(pipeline, "warnings", None) or []),
        "llm_usage": dict(getattr(pipeline, "llm_usage", None) or {}),
        "audit_files": (
            "source_cleaning/cleaning_rules.json, cleaning_report.json, left_out.json, diff.patch"
        ),
    }


def _record_spent_cleaning_usage(
    context: SourceWorkflowContext,
    *,
    session_id: str,
    job_id: str | None,
    model_name: str,
    result: Any | None,
) -> None:
    """Store usage already spent when a non-callback cleaning run fails."""
    if result is None:
        return
    raw_usage = getattr(result, "usage", None)
    usage = raw_usage if isinstance(raw_usage, dict) else {}
    detail = (
        usage.get("prompt_tokens_details")
        or usage.get("input_tokens_details")
        or usage.get("token_details")
        or {}
    )
    detail = detail if isinstance(detail, dict) else {}
    model = str(getattr(result, "model", "") or model_name)
    provider_key = model.split("/", 1)[0] if "/" in model else model
    raw_cost = getattr(result, "cost", None)
    cost_source = ",".join(
        dict.fromkeys(
            source for source in str(getattr(result, "cost_source", "") or "").split(",") if source
        )
    )
    with context.database.immediate_session() as session:
        event = UsageEvent(
            session_id=session_id,
            job_id=job_id,
            stage="source_cleaning",
            provider_key=provider_key,
            model_id=model,
            input_tokens=int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0),
            cached_input_tokens=int(
                usage.get("cached_prompt_tokens") or detail.get("cached_tokens") or 0
            ),
            output_tokens=int(usage.get("completion_tokens") or usage.get("output_tokens") or 0),
            cost_usd=float(raw_cost) if raw_cost is not None else None,
            cost_source=cost_source or None,
            raw_usage_json=usage,
        )
        bind_usage_ownership(session, event)
        session.add(event)


def clean_source(
    context: SourceWorkflowContext,
    payload: dict[str, Any],
    progress: Progress,
    cancel_event: threading.Event,
) -> dict[str, Any]:
    """Run deterministic extraction and the optional auditable agentic pipeline."""
    session_id = str(payload.get("session_id") or "")
    agent_run_id = str(payload.get("agent_run_id") or "")
    source_id = str(payload.get("source_artifact_id") or "")
    present_actor = current_execution_actor.get() is not None
    denied: AccessDenied | SessionNotFound | KeyError | None = None

    def prove() -> None:
        nonlocal denied
        if not present_actor:
            return
        if denied is not None:
            raise denied
        try:
            with context.database.snapshot_session() as unit:
                require_source_cleaning_access(
                    unit,
                    session_id,
                    source_id,
                    agent_run_id=agent_run_id,
                )
        except (AccessDenied, SessionNotFound, KeyError) as error:
            denied = error
            raise

    source_id, source_path = _load_source(context, session_id, source_id, agent_run_id)
    lease = current_job_lease.get() if present_actor else None
    job_id = lease["job_id"] if lease is not None else None
    if agent_run_id:
        with context.database.immediate_session() as unit:
            require_source_cleaning_access(
                unit,
                session_id,
                source_id,
                agent_run_id=agent_run_id,
            )
            unit.execute(
                update(AgentRun)
                .where(
                    *_run_filters(agent_run_id, session_id, source_id, present_actor, job_id),
                    AgentRun.status.in_(("queued", "running", "retrying")),
                )
                .values(status="running", updated_at=utcnow())
            )
    from pandrator.logic import file_handler, source_cleaning
    from pandrator.logic.source_cleaning.models import SourceDocument
    from pandrator.logic.source_cleaning.pdf_cache import has_ocr_errors

    original_progress = progress

    def guarded_progress(value: float, detail: str | None = None) -> None:
        prove()
        try:
            original_progress(value, detail)
        finally:
            prove()

    if present_actor:
        progress = guarded_progress
    stop_event = (
        _CleaningStopView(cancel_event, lambda: denied is not None)
        if present_actor
        else cancel_event
    )
    operation_directory: Path | None = None

    def operation_dir() -> Path:
        nonlocal operation_directory
        if operation_directory is None:
            prove()
            operation_directory = context._operation_dir(session_id, "clean-source")
            prove()
        return operation_directory

    def session_dir() -> Path:
        prove()
        directory = context._session_dir(session_id)
        prove()
        return directory

    def fraction(start: float, end: float) -> Callable[[str], None]:
        prove()
        callback = context._fraction_message_callback(progress, start, end)
        prove()
        return callback

    settings = dict(payload.get("settings") or {})
    pdf_config = source_cleaning.PDFIngestionConfig(
        ocr_mode=str(settings.get("pdf_ocr_mode") or "auto"),
        ocr_language=str(settings.get("pdf_ocr_language") or "auto"),
        ocr_dpi=int(settings.get("pdf_ocr_dpi") or 200),
    )
    from pandrator.logic.source_cleaning.left_out import (
        LEFT_OUT_REASONS,
        LeftOut,
        before_blocks,
        counts_by_reason,
        finalize_left_out,
        word_share_left_out,
        words_left_out,
        write_left_out,
    )

    deterministic_operations: list[dict[str, Any]] = []
    baseline_text = ""
    text_read: Any | None = None
    pdf_document: Any | None = None
    left_out_entries: list[LeftOut] = []
    progress(0.05, "Extracting source text")
    extension = source_path.suffix.lower()
    if extension == ".txt":
        prove()
        from pandrator.logic.text_reading import read_text_file

        text_read = read_text_file(source_path)
        cleaned_text = text_read.text
        baseline_text = cleaned_text
        from pandrator.logic.source_cleaning.deterministic.boilerplate import (
            PROJECT_GUTENBERG_END_RE,
            PROJECT_GUTENBERG_START_RE,
        )

        start_match = PROJECT_GUTENBERG_START_RE.search(cleaned_text)
        if start_match:
            removed = cleaned_text[: start_match.end()].strip()
            if removed:
                left_out_entries.append(
                    LeftOut(
                        removed,
                        "publishing_details",
                        "before Chapter 1",
                        file=source_path.name,
                        before_index=0,
                    )
                )
            cleaned_text = cleaned_text[start_match.end() :].strip()
        end_match = PROJECT_GUTENBERG_END_RE.search(cleaned_text)
        if end_match:
            removed = cleaned_text[end_match.start() :].strip()
            if removed:
                left_out_entries.append(
                    LeftOut(
                        removed,
                        "publishing_details",
                        "at the end",
                        file=source_path.name,
                    )
                )
            cleaned_text = cleaned_text[: end_match.start()].strip()
        left_out_entries = finalize_left_out(left_out_entries, cleaned_text, name_places=False)
    elif extension == ".epub":
        prove()
        cleaned_text, epub_left_out = file_handler.extract_text_from_epub_with_left_out(
            str(source_path),
            remove_footnotes=bool(settings.get("remove_footnotes", False)),
            filter_citations=bool(settings.get("filter_citations", True)),
            epub_table_mode=settings.get("epub_table_mode", "rows"),
            epub_image_mode=settings.get("epub_image_mode", "skip"),
        )
        left_out_entries.extend(epub_left_out)
        baseline_text = cleaned_text
    elif extension == ".pdf":
        ingestion_dir = session_dir() / "source_ingestion"
        extraction_progress = fraction(0.05, 0.35)
        prove()
        try:
            document = source_cleaning.build_source_document(
                str(source_path),
                pdf_config=pdf_config,
                artifact_dir=str(ingestion_dir),
                progress_callback=extraction_progress,
                stop_event=stop_event,
            )
        except InterruptedError:
            prove()
            if cancel_event.is_set():
                return {}
            raise
        prove()
        pdf_document = document
        deterministic_operations = source_cleaning.propose_deterministic_operations(
            document,
            remove_footnotes=bool(settings.get("remove_footnotes", False)),
            remove_toc=bool(settings.get("pdf_remove_toc", True)),
            remove_repeated_marginals=bool(settings.get("pdf_remove_repeated_marginals", True)),
        )
        prove()
        baseline_text = document.plain_text()
        prove()
        by_rules = source_cleaning.apply_cleaning_operations(
            document,
            deterministic_operations,
            trusted_operations=len(deterministic_operations),
        )
        cleaned_text = by_rules.cleaned_text
        left_out_entries = by_rules.left_out
    elif extension in {".docx", ".mobi"}:
        extracted = operation_dir() / f"{source_path.stem}_extracted.txt"
        prove()
        try:
            reason = file_handler.convert_doc_to_text(
                str(source_path), str(extracted), cancel_event=cancel_event
            )
        except InterruptedError:
            prove()
            if cancel_event.is_set():
                return {}
            raise
        if reason is not None:
            raise RuntimeError(reason)
        prove()
        from pandrator.logic.text_reading import read_text_file

        text_read = read_text_file(extracted)
        cleaned_text = text_read.text
        baseline_text = cleaned_text
    else:
        raise ValueError(f"Unsupported document type: {extension or 'unknown'}")
    prove()
    if cancel_event.is_set():
        return {}
    progress(0.38, "Source extraction complete")
    # Counted once: no edit of a model and no passage put back changes the source.
    source_words = len(baseline_text.split()) + (
        words_left_out(left_out_entries) if extension == ".epub" else 0
    )
    extraction = "deterministic"
    source_warnings = list(pdf_document.warnings) if pdf_document is not None else []
    report: dict[str, Any] = {"warnings": source_warnings} if source_warnings else {}
    if text_read is not None:
        report.update(text_read.report)
    validation_errors: list[str] = []
    # Without any text there is nothing for a model to clean.
    if baseline_text.strip() and bool(settings.get("agentic", False)):
        from ..providers.provider_settings import build_llm_settings, requested_llm_model

        progress(0.4, "Building source-cleaning index")
        if extension == ".epub":
            prove()
            document = source_cleaning.build_cleaned_epub_source_document(
                str(source_path),
                cleaned_text,
            )
            prove()
            deterministic_operations = source_cleaning.propose_embedded_chapter_operations(document)
        elif extension == ".pdf":
            if pdf_document is not None and has_ocr_errors(pdf_document):
                # An extraction with a failure is not cached. Take a copy
                # rather than recognizing every page a second time.
                document = SourceDocument.from_dict(pdf_document.to_dict())
            else:
                ingestion_dir = session_dir() / "source_ingestion"
                extraction_progress = fraction(0.4, 0.45)
                prove()
                try:
                    document = source_cleaning.build_source_document(
                        str(source_path),
                        pdf_config=pdf_config,
                        artifact_dir=str(ingestion_dir),
                        progress_callback=extraction_progress,
                        stop_event=stop_event,
                    )
                except InterruptedError:
                    prove()
                    if cancel_event.is_set():
                        return {}
                    raise
                prove()
        else:
            from pandrator.logic.source_cleaning.pdf_text_adapter import (
                build_source_document_from_text,
            )

            prove()
            document = build_source_document_from_text(
                cleaned_text,
                source_path=str(source_path),
                filename=source_path.name,
            )
        if extension != ".pdf":
            # A PDF is cleaned again from its first block, with the rules' own operations.
            document.left_out = before_blocks(left_out_entries, cleaned_text, document.blocks)
        prove()
        llm_settings, model_name = build_llm_settings(
            context.database,
            context.paths,
            requested_model=requested_llm_model(settings, "source_cleaning"),
            request_timeout_seconds=int(settings.get("request_timeout_seconds") or 600),
            session_id=session_id,
        )
        total_iterations = max(1, int(settings.get("max_iterations") or 53))
        phase_iterations = settings.get("phase_max_iterations")
        requested_phase_names = (
            settings.get("phase_names") if isinstance(settings.get("phase_names"), list) else None
        )
        phase_names = list(requested_phase_names or source_cleaning.PHASE_ORDER)
        phase_budgets = source_cleaning.resolve_phase_max_iterations(
            phase_iterations if isinstance(phase_iterations, dict) else None,
            total=total_iterations,
            phase_names=phase_names,
        )
        prove()
        phase_progress = context._source_cleaning_progress_callback(
            progress,
            0.45,
            0.9,
            phase_names=phase_names,
            phase_budgets=phase_budgets,
        )
        prove()
        completion_kwargs: dict[str, Any] = {}
        if present_actor:
            from .source_cleaning_llm import build_source_cleaning_completion

            completion_kwargs["completion_func"] = build_source_cleaning_completion(
                context.database,
                context.paths,
                session_id,
                model_name,
                int(settings.get("request_timeout_seconds") or 600),
                prove,
                job_id=job_id,
                cancel_event=cancel_event,
            )
        prove()
        try:
            pipeline = source_cleaning.run_cleaning_pipeline(
                document,
                llm_settings=llm_settings,
                config=source_cleaning.SourceCleaningPipelineConfig(
                    model_name=model_name,
                    remove_footnotes=bool(settings.get("remove_footnotes", False)),
                    total_max_iterations=total_iterations,
                    phase_max_iterations=phase_iterations
                    if isinstance(phase_iterations, dict)
                    else None,
                    phase_names=requested_phase_names,
                    baseline_operations=deterministic_operations,
                ),
                progress_callback=phase_progress,
                stop_event=stop_event,
                **completion_kwargs,
            )
        except Exception as error:
            from pandrator.logic.llm_handler import LLMRequestError
            from pandrator.logic.source_cleaning.agent import SourceCleaningModelError

            if not present_actor and isinstance(
                error, (SourceCleaningModelError, LLMRequestError, InterruptedError)
            ):
                _record_spent_cleaning_usage(
                    context,
                    session_id=session_id,
                    job_id=str(payload.get("_job_id") or "") or None,
                    model_name=model_name,
                    result=getattr(error, "result", None),
                )
            raise
        prove()
        if not present_actor:
            usage = pipeline.llm_usage
            models = list(usage.get("models") or [])
            details_raw = usage.get("token_details")
            details = details_raw if isinstance(details_raw, dict) else {}
            with context.database.immediate_session() as session:
                event = UsageEvent(
                    session_id=session_id,
                    job_id=str(payload.get("_job_id") or "") or None,
                    stage="source_cleaning",
                    provider_key=(
                        models[0].split("/", 1)[0] if models else model_name.split("/", 1)[0]
                    ),
                    model_id=(models[0] if models else model_name),
                    input_tokens=int(usage.get("prompt_tokens") or 0),
                    cached_input_tokens=int(details.get("cached_tokens") or 0),
                    output_tokens=int(usage.get("completion_tokens") or 0),
                    cost_usd=float(usage["cost_usd"])
                    if usage.get("cost_usd") is not None
                    else None,
                    cost_source=",".join(usage.get("cost_sources") or []) or None,
                    raw_usage_json=usage,
                )
                bind_usage_ownership(session, event)
                session.add(event)
        if cancel_event.is_set():
            return {}
        progress(0.9, "Source-cleaning analysis complete")
        all_operations = [*deterministic_operations, *pipeline.all_operations]
        prove()
        cleaning_result = source_cleaning.apply_cleaning_operations(
            document, all_operations, trusted_operations=len(deterministic_operations)
        )
        prove()
        validation = source_cleaning.validate_cleaning_result(
            document,
            cleaning_result,
            remove_footnotes=bool(settings.get("remove_footnotes", False)),
        )
        cleaned_text = cleaning_result.cleaned_text
        left_out_entries = cleaning_result.left_out
        report = {
            **(text_read.report if text_read is not None else {}),
            **cleaning_result.report,
            "pipeline": _pipeline_summary(pipeline),
            "validation": validation.to_dict(),
            "warnings": source_warnings + pipeline.warnings + validation.warnings,
        }
        validation_errors = list(validation.errors)
        audit_dir = session_dir() / "source_cleaning"
        prove()
        source_cleaning.write_cleaning_artifacts(
            document,
            all_operations,
            cleaning_result,
            str(audit_dir),
        )
        extraction = "agentic"
    if not cleaned_text.strip():
        raise ValueError(_why_empty(source_path.name, baseline_text, pdf_document))
    prove()
    from .source_left_out import apply_kept_choices, get_choices

    with context.database.snapshot_session() as unit:
        cleaned_text, left_out_entries = apply_kept_choices(
            get_choices(unit, session_id), cleaned_text, left_out_entries
        )
    left_out_counts = counts_by_reason(left_out_entries)
    left_out_share = word_share_left_out(source_words, left_out_entries)
    report["left_out_counts"] = left_out_counts
    report["left_out_word_share"] = left_out_share
    if left_out_share > 0.15:
        report.setdefault("warnings", []).append(
            f"About {round(left_out_share * 100)}% of the words of {source_path.name} "
            "were left out of the narration; you can put passages back from the left-out list."
        )
    validation_errors = list(report.get("validation", {}).get("errors") or [])
    if validation_errors:
        raise ValueError(
            f"The cleaned text of {source_path.name} did not pass the check: "
            f"{' '.join(validation_errors)} Clean the source again."
        )
    progress(0.93, "Saving source-cleaning artifacts")
    comparison_dir = session_dir() / "source_cleaning"
    prove()
    comparison_dir.mkdir(parents=True, exist_ok=True)
    baseline_path = comparison_dir / f"extracted-{new_id()}.txt"
    prove()
    baseline_path.write_text(baseline_text, encoding="utf-8", newline="\n")
    destination = operation_dir() / f"{source_path.stem}_cleaned.txt"
    prove()
    destination.write_text(cleaned_text, encoding="utf-8", newline="\n")
    left_out_path = operation_dir() / f"{source_path.stem}_left_out.json"
    prove()
    write_left_out(left_out_path, left_out_entries)
    prove()
    baseline_prepared = context.artifacts.prepare_registration(baseline_path)
    prove()
    clean_prepared = context.artifacts.prepare_registration(destination, settings=settings)
    prove()
    left_out_prepared = context.artifacts.prepare_registration(left_out_path)
    prove()
    if cancel_event.is_set():
        return {}
    # Books imported before 0.22.2 get their details with the next cleaning. Read
    # them last, so that a cleaning that fails or is stopped leaves no cover behind.
    from ..artifacts.epub_source_metadata import cover_kept_on_success, prepare_epub_book_metadata

    found_epub_metadata: dict[str, Any] = {}
    legacy_cover_path = None
    if extension == ".epub":
        with context.database.snapshot_session() as unit:
            source_row = unit.get(Artifact, source_id)
            known = source_row is not None and bool(
                (source_row.metadata_json or {}).get("epub_metadata")
            )
        if not known:
            found_epub_metadata, legacy_cover_path = prepare_epub_book_metadata(
                source_path, context.paths
            )
    with (
        cover_kept_on_success(legacy_cover_path),
        context.database.immediate_session() as session,
    ):
        require_source_cleaning_access(
            session,
            session_id,
            source_id,
            agent_run_id=agent_run_id,
        )
        if found_epub_metadata:
            from ..artifacts.epub_source_metadata import attach_prepared_epub_metadata

            source_row = session.get(Artifact, source_id)
            if source_row is None:
                raise KeyError("Source artifact not found.")
            attach_prepared_epub_metadata(
                session,
                context.artifacts,
                source_row,
                found_epub_metadata,
                legacy_cover_path,
            )
        baseline_artifact = context.artifacts.register_in_session(
            session,
            baseline_path,
            kind="text",
            role="extracted_text",
            session_id=session_id,
            parent_ids=[source_id],
            metadata={"comparison_source": True, "source_filename": source_path.name},
            _prepared=baseline_prepared,
        )
        artifact = context.artifacts.register_in_session(
            session,
            destination,
            kind="text",
            role="clean_text",
            session_id=session_id,
            parent_ids=[source_id, baseline_artifact.id],
            settings=settings,
            metadata={
                "extraction": extraction,
                "left_out_counts": left_out_counts,
                "left_out_word_share": left_out_share,
                "left_out_source_words": source_words,
                "left_out_reasons": LEFT_OUT_REASONS,
                "requested_settings": redact_inline_secrets(settings),
            },
            _prepared=clean_prepared,
        )
        context.artifacts.register_in_session(
            session,
            left_out_path,
            kind="json",
            role="left_out_list",
            session_id=session_id,
            parent_ids=[artifact.id],
            metadata={
                "clean_text_artifact_id": artifact.id,
                "reasons": LEFT_OUT_REASONS,
                "counts": left_out_counts,
                "word_share": left_out_share,
            },
            _prepared=left_out_prepared,
        )
        artifact_id, artifact_path = artifact.id, artifact.relative_path
        if agent_run_id:
            pipeline_report_raw = report.get("pipeline")
            pipeline_report = pipeline_report_raw if isinstance(pipeline_report_raw, dict) else {}
            phases_raw = pipeline_report.get("phases")
            phases = phases_raw if isinstance(phases_raw, list) else []
            matched = session.scalar(
                update(AgentRun)
                .where(
                    *_run_filters(agent_run_id, session_id, source_id, present_actor, job_id),
                )
                .values(status="completed", result_artifact_id=artifact_id, updated_at=utcnow())
                .returning(AgentRun.id)
            )
            if matched is not None:
                for ordinal, phase in enumerate(phases):
                    safe_phase = phase if isinstance(phase, dict) else {"name": str(phase)}
                    operations_raw = safe_phase.get("operations")
                    operations = operations_raw if isinstance(operations_raw, list) else []
                    warnings_raw = safe_phase.get("warnings")
                    warnings = warnings_raw if isinstance(warnings_raw, list) else []
                    operation_types = safe_phase.get("operation_types")
                    if not isinstance(operation_types, list):
                        operation_types = sorted(
                            {
                                str(
                                    item.get("op")
                                    or item.get("type")
                                    or item.get("operation")
                                    or "edit"
                                )
                                for item in operations
                                if isinstance(item, dict)
                            }
                        )
                    operation_count = safe_phase.get("operation_count")
                    if not isinstance(operation_count, int):
                        operation_count = len(operations)
                    session.add(
                        AgentStep(
                            agent_run_id=agent_run_id,
                            ordinal=ordinal,
                            phase=str(
                                safe_phase.get("name")
                                or safe_phase.get("phase_name")
                                or safe_phase.get("phase")
                                or f"Phase {ordinal + 1}"
                            ),
                            status=str(safe_phase.get("status") or "completed"),
                            summary=str(
                                safe_phase.get("summary")
                                or safe_phase.get("phase_description")
                                or f"{operation_count} proposed operation(s), {len(warnings)} warning(s)."
                            ),
                            input_json={
                                "operation_count": operation_count,
                                "max_iterations": safe_phase.get("max_iterations"),
                            },
                            output_json={
                                "warnings": warnings,
                                "operation_types": operation_types,
                            },
                        )
                    )
    original_progress(0.98, "Cleaned source artifacts registered")
    original_progress(1.0, "Source text ready")
    return {
        "artifact_id": artifact_id,
        "path": artifact_path,
        "characters": len(cleaned_text),
        "report": report,
    }
