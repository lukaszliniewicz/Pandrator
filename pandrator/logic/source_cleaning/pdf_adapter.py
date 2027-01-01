"""Geometry-aware PDF ingestion with text recognition (OCR) for the pages that need it."""

from __future__ import annotations

import importlib
import json
import os
import statistics
from collections.abc import Callable, Iterable
from dataclasses import asdict
from pathlib import Path
from typing import Any

from .models import SourceBlock, SourceDocument
from .ocr_worker import (
    COMPONENT,
    INSTALL_HINT,
    RecognitionFailed,
    RecognitionUnavailable,
    TextRecognitionWorker,
    component_folder,
)
from .pdf_cache import PDF_INGESTION_VERSION as PDF_INGESTION_VERSION
from .pdf_cache import PDFIngestionConfig as PDFIngestionConfig
from .pdf_cache import _load_cached_document, _source_fingerprint, _write_json
from .pdf_cache import has_ocr_errors as has_ocr_errors
from .pdf_native_layout import (
    _extract_horizontal_rules,
    _extract_native_lines,
    _lines_to_blocks,
    _native_diagnostics,
    _normalize_space,
    _round_bbox,
)
from .pdf_structure import (
    _annotate_layout_continuations,
    _annotate_page_continuations,
    _annotate_structural_roles,
)
from .pdf_text_adapter import _front_matter_metadata
from .source_names import metadata_from_filename

ProgressCallback = Callable[[str], None]
_LATIN_V6_LANGUAGES = {
    "auto",
    "latin",
    "en",
    "af",
    "az",
    "bs",
    "ca",
    "cs",
    "cy",
    "da",
    "de",
    "es",
    "et",
    "eu",
    "fi",
    "fr",
    "ga",
    "gl",
    "hr",
    "hu",
    "id",
    "is",
    "it",
    "ku",
    "la",
    "lb",
    "lt",
    "lv",
    "mi",
    "ms",
    "mt",
    "nl",
    "no",
    "oc",
    "pl",
    "pt",
    "qu",
    "rm",
    "ro",
    "rs_latin",
    "sk",
    "sl",
    "sq",
    "sv",
    "sw",
    "tl",
    "tr",
    "uz",
    "vi",
    "french",
    "german",
    "ch",
    "chinese_cht",
    "japan",
}


class PaddleOCRMediumEngine:
    """Lazy CPU ONNX OCR engine. PP-OCRv6 medium is used whenever it supports the script.

    For an installation without the Manager that has the optional packages.
    """

    def __init__(self):
        self._engines: dict[tuple[str, str], Any] = {}

    def recognize(
        self, page: Any, language: str, dpi: int
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        import numpy as np

        engine, engine_name = self._get_engine(language)
        pixmap = _picture(page, dpi)
        image = np.frombuffer(pixmap.samples, dtype=np.uint8).reshape(
            pixmap.height, pixmap.width, 3
        )
        result = next(iter(engine.predict(image)))
        texts = list(result.get("rec_texts") or [])
        scores = list(result.get("rec_scores") or [])
        polygons = list(result.get("rec_polys") or [])
        if not polygons:
            boxes = list(result.get("rec_boxes") or [])
            polygons = [
                [[box[0], box[1]], [box[2], box[1]], [box[2], box[3]], [box[0], box[3]]]
                for box in boxes
            ]
        lines = _recognized_lines(page, pixmap, zip(polygons, texts, scores, strict=False))
        return lines, _recognition_report(
            lines,
            engine=engine_name,
            model="PP-OCRv6_medium_det + PP-OCRv6_medium_rec"
            if engine_name == "ppocrv6_medium"
            else "PP-OCRv5 language-specific",
            dpi=dpi,
        )

    def _get_engine(self, language: str) -> tuple[Any, str]:
        cache_root = str(os.environ.get("XDG_CACHE_HOME") or "").strip()
        if cache_root:
            os.environ.setdefault("PADDLE_PDX_CACHE_HOME", os.path.join(cache_root, "paddlex"))
        os.environ.setdefault("PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK", "True")
        PaddleOCR = importlib.import_module("paddleocr").PaddleOCR

        normalized = str(language or "auto").lower()
        if normalized in _LATIN_V6_LANGUAGES:
            key = ("v6-medium", "shared")
            if key not in self._engines:
                self._engines[key] = PaddleOCR(
                    text_detection_model_name="PP-OCRv6_medium_det",
                    text_recognition_model_name="PP-OCRv6_medium_rec",
                    use_doc_orientation_classify=False,
                    use_doc_unwarping=False,
                    use_textline_orientation=False,
                    engine="onnxruntime",
                    device="cpu",
                )
            return self._engines[key], "ppocrv6_medium"

        key = ("v5-language", normalized)
        if key not in self._engines:
            self._engines[key] = PaddleOCR(
                lang=normalized,
                ocr_version="PP-OCRv5",
                use_doc_orientation_classify=False,
                use_doc_unwarping=False,
                use_textline_orientation=False,
                engine="onnxruntime",
                device="cpu",
            )
        return self._engines[key], "ppocrv5_language"


class ComponentOCREngine:
    """The Manager's "Text recognition", which reads in a process of its own."""

    def __init__(self, folder: Path, stop_event: Any | None = None) -> None:
        self._worker = TextRecognitionWorker(folder, stop_event)

    def recognize(
        self, page: Any, language: str, dpi: int
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        pixmap = _picture(page, dpi)
        answer = self._worker.read(
            page=page.number + 1,
            width=pixmap.width,
            height=pixmap.height,
            picture=pixmap.samples,
            language=language,
        )
        found = ((item["box"], item["text"], item["confidence"]) for item in answer["lines"])
        lines = _recognized_lines(page, pixmap, found)
        return lines, _recognition_report(
            lines, engine=COMPONENT, model=str(answer.get("model") or ""), dpi=dpi
        )

    def close(self) -> None:
        self._worker.close()


def _picture(page: Any, dpi: int) -> Any:
    """The page as rows of red, green and blue bytes."""
    import pymupdf as fitz

    return page.get_pixmap(dpi=dpi, colorspace=fitz.csRGB, alpha=False)


def _recognized_lines(
    page: Any, pixmap: Any, found: Iterable[tuple[Any, Any, Any]]
) -> list[dict[str, Any]]:
    """What was read on a picture of the page, in the places of the page itself."""
    scale_x = float(page.rect.width) / max(1, pixmap.width)
    scale_y = float(page.rect.height) / max(1, pixmap.height)
    lines: list[dict[str, Any]] = []
    for polygon, text, score in found:
        cleaned = _normalize_space(str(text))
        if not cleaned:
            continue
        xs = [float(point[0]) for point in polygon]
        ys = [float(point[1]) for point in polygon]
        bbox = [
            min(xs) * scale_x,
            min(ys) * scale_y,
            max(xs) * scale_x,
            max(ys) * scale_y,
        ]
        lines.append(
            {
                "text": cleaned,
                "bbox": _round_bbox(bbox),
                "font_size": round(max(5.0, bbox[3] - bbox[1]) * 0.75, 3),
                "font": "PP-OCR",
                "confidence": round(float(score), 4),
            }
        )
    return lines


def _recognition_report(
    lines: list[dict[str, Any]], *, engine: str, model: str, dpi: int
) -> dict[str, Any]:
    return {
        "engine": engine,
        "model": model,
        "dpi": dpi,
        "line_count": len(lines),
        "mean_confidence": round(statistics.fmean(line["confidence"] for line in lines), 4)
        if lines
        else 0.0,
    }


def _recognition_error(error: Exception) -> str:
    """Its own sentence where there is one; the kind of any other error says more."""
    return (
        str(error) if isinstance(error, RecognitionFailed) else f"{type(error).__name__}: {error}"
    )


def _installed_engine(stop_event: Any | None) -> PaddleOCRMediumEngine | ComponentOCREngine:
    folder = component_folder()
    return PaddleOCRMediumEngine() if folder is None else ComponentOCREngine(folder, stop_event)


def build_source_document(
    pdf_path: str,
    config: PDFIngestionConfig | None = None,
    artifact_dir: str | None = None,
    progress_callback: ProgressCallback | None = None,
    ocr_engine: Any | None = None,
    stop_event: Any | None = None,
) -> SourceDocument:
    import pymupdf as fitz

    resolved = (config or PDFIngestionConfig()).normalized()
    normalized_path = os.path.abspath(pdf_path)
    cache_path = os.path.join(artifact_dir, "source_document.json") if artifact_dir else ""
    source_fingerprint = _source_fingerprint(normalized_path)
    if resolved.use_cache and cache_path:
        cached = _load_cached_document(cache_path, source_fingerprint, resolved)
        if cached is not None:
            _emit(progress_callback, "Using cached structured PDF ingestion.")
            return cached

    _emit(progress_callback, "Inspecting PDF text layers and geometry...")
    document = SourceDocument(
        source_type="pdf_structured",
        source_path=normalized_path,
        filename=os.path.basename(normalized_path),
        metadata_candidates=metadata_from_filename(os.path.basename(normalized_path)),
        attributes={
            "pdf_ingestion": {
                "version": PDF_INGESTION_VERSION,
                "config": asdict(resolved),
                "source_fingerprint": source_fingerprint,
                "pages": [],
            }
        },
    )
    provenance_path = f"{normalized_path}.pycroppdf.json"
    if os.path.isfile(provenance_path):
        try:
            with open(provenance_path, "r", encoding="utf-8") as file_handle:
                document.attributes["pycroppdf_provenance"] = json.load(file_handle)
        except (OSError, ValueError) as error:
            document.warnings.append(f"Could not read PyCropPDF provenance manifest: {error}")
    # Found with the first page that needs it; a printed PDF needs none.
    engine = ocr_engine
    missing_ocr: ImportError | RecognitionUnavailable | None = None
    pages_without_ocr: list[int] = []
    pdf = fitz.open(normalized_path)
    line_number = 1
    source_index = 0
    try:
        for page_index, page in enumerate(pdf.pages()):
            if stop_event is not None and stop_event.is_set():
                raise InterruptedError("PDF extraction was canceled.")
            _emit(
                progress_callback,
                f"Ingesting PDF page {page_index + 1}/{pdf.page_count}...",
            )
            if stop_event is not None and stop_event.is_set():
                raise InterruptedError("PDF extraction was canceled.")
            native_lines = _extract_native_lines(page)
            diagnostics = _native_diagnostics(page, native_lines)
            horizontal_rules = _extract_horizontal_rules(page)
            use_ocr = resolved.ocr_mode == "force" or (
                resolved.ocr_mode == "auto" and diagnostics["auto_ocr"]
            )
            source_method = "native"
            ocr_report: dict[str, Any] | None = None
            lines = native_lines
            if use_ocr and missing_ocr is not None:
                source_method = "native_fallback"
                ocr_report = {"error": _recognition_error(missing_ocr)}
                pages_without_ocr.append(page_index + 1)
            elif use_ocr:
                source_method = "ocr"
                try:
                    _emit(
                        progress_callback,
                        f"Running OCR on PDF page {page_index + 1}/{pdf.page_count}...",
                    )
                    if engine is None:
                        engine = _installed_engine(stop_event)
                    lines, ocr_report = engine.recognize(
                        page, resolved.ocr_language, resolved.ocr_dpi
                    )
                    # Recognition that was asked for wins, unless it found nothing.
                    if (resolved.ocr_mode == "auto" or not lines) and _native_text_is_better(
                        native_lines, lines, diagnostics
                    ):
                        source_method = "native"
                        lines = native_lines
                        ocr_report = {**(ocr_report or {}), "retained_native_text": True}
                except InterruptedError:
                    raise
                except (ImportError, RecognitionUnavailable) as error:
                    # The same on every page, so say it once and go on without.
                    _emit(progress_callback, "Going on without text recognition (OCR)...")
                    missing_ocr = error
                    source_method = "native_fallback"
                    lines = native_lines
                    ocr_report = {"error": _recognition_error(error)}
                    pages_without_ocr.append(page_index + 1)
                except Exception as error:  # noqa: BLE001 - OCR backends expose varied failures
                    document.warnings.append(
                        f"OCR failed on page {page_index + 1}; retained native extraction: {error}"
                    )
                    source_method = "native_fallback"
                    lines = native_lines
                    ocr_report = {"error": _recognition_error(error)}
            if stop_event is not None and stop_event.is_set():
                raise InterruptedError("PDF extraction was canceled.")

            page_blocks = _lines_to_blocks(lines, page.rect, source_method)
            for page_block_index, payload in enumerate(page_blocks, start=1):
                text = _normalize_space(payload["text"])
                if not text:
                    continue
                source_index += 1
                block = SourceBlock(
                    block_id=f"pdf:{page_index + 1}:{page_block_index}",
                    text=text,
                    line_start=line_number,
                    line_end=line_number,
                    source_index=source_index,
                    page=page_index + 1,
                    tag="p",
                    attributes={
                        "bbox": payload["bbox"],
                        "page_size": [
                            round(float(page.rect.width), 3),
                            round(float(page.rect.height), 3),
                        ],
                        "source_method": source_method,
                        "font_size": payload.get("font_size", 0.0),
                        "fonts": payload.get("fonts", []),
                        "confidence": payload.get("confidence"),
                        "source_lines": payload.get("source_lines", 1),
                        "reading_order": payload.get("reading_order", "top_to_bottom"),
                        "direction": payload.get("direction", [1.0, 0.0]),
                        "native_block_indexes": payload.get("native_block_indexes", []),
                        "first_line_bbox": payload.get("first_line_bbox"),
                        "last_line_bbox": payload.get("last_line_bbox"),
                        "role_evidence": {},
                    },
                )
                document.blocks.append(block)
                line_number += 1

            document.attributes["pdf_ingestion"]["pages"].append(
                {
                    "page": page_index + 1,
                    "source_method": source_method,
                    "native_diagnostics": diagnostics,
                    "horizontal_rules": horizontal_rules,
                    "ocr": ocr_report,
                    "block_count": len(page_blocks),
                }
            )
    finally:
        pdf.close()
        if isinstance(engine, ComponentOCREngine):
            engine.close()

    if missing_ocr is not None:
        reason, remedy = (
            ("could not be used", str(missing_ocr))
            if isinstance(missing_ocr, RecognitionUnavailable)
            else ("is not installed", INSTALL_HINT)
        )
        document.warnings.append(
            f"Text recognition (OCR) {reason}, so these pages were left as they are: "
            f"{', '.join(map(str, pages_without_ocr))}. {remedy}"
        )

    _emit(progress_callback, "Analyzing PDF structure and layout...")
    _annotate_structural_roles(document)
    _annotate_layout_continuations(document)
    _annotate_page_continuations(document)
    repeated_marginal_count = sum(
        block.role_score("repeated_marginal") >= 0.95 for block in document.blocks
    )
    page_continuation_count = sum(
        block.role_score("page_continuation") >= 0.92 for block in document.blocks
    )
    layout_continuation_count = sum(
        block.role_score("layout_continuation") >= 0.92 for block in document.blocks
    )
    ocr_page_count = sum(
        page.get("source_method") == "ocr" for page in document.attributes["pdf_ingestion"]["pages"]
    )
    recommendations: list[str] = []
    if repeated_marginal_count >= 3:
        recommendations.append(
            "PyCropPDF may improve extraction by removing the repeated marginal region before ingestion."
        )
    if ocr_page_count:
        recommendations.append(
            "PyCropPDF can improve OCR on scans with large borders, gutters, or unwanted marginal content."
        )
    document.attributes["pdf_ingestion"]["summary"] = {
        "page_count": len(document.attributes["pdf_ingestion"]["pages"]),
        "ocr_page_count": ocr_page_count,
        "native_page_count": len(document.attributes["pdf_ingestion"]["pages"]) - ocr_page_count,
        "block_count": len(document.blocks),
        "repeated_marginal_block_count": repeated_marginal_count,
        "page_continuation_count": page_continuation_count,
        "layout_continuation_count": layout_continuation_count,
        "recommendations": recommendations,
    }
    front_matter = _front_matter_metadata(document.blocks)
    for key, values in front_matter.items():
        document.metadata_candidates.setdefault(key, []).extend(values)
    if cache_path:
        _emit(progress_callback, "Saving structured PDF ingestion cache...")
        os.makedirs(artifact_dir or "", exist_ok=True)
        if not has_ocr_errors(document):
            # A failure is not kept: OCR may work the next time.
            _write_json(cache_path, document.to_dict())
        _write_json(
            os.path.join(artifact_dir or "", "ingestion_report.json"),
            document.attributes.get("pdf_ingestion", {}),
        )
    return document


def _native_text_is_better(
    native_lines: list[dict[str, Any]],
    ocr_lines: list[dict[str, Any]],
    diagnostics: dict[str, Any],
) -> bool:
    """Keep the text of the file where recognition found less than it holds."""
    native = sum(char.isalnum() for line in native_lines for char in line["text"])
    recognized = sum(char.isalnum() for line in ocr_lines for char in line["text"])
    if not recognized:
        return native > 0
    # Damaged text may be longer than what the page really says.
    return diagnostics["decision_reasons"] == ["too_little_native_text"] and recognized < native


def propose_deterministic_operations(
    document: SourceDocument,
    remove_footnotes: bool = False,
    remove_toc: bool = True,
    remove_repeated_marginals: bool = True,
) -> list[dict[str, Any]]:
    operations: list[dict[str, Any]] = []
    deletion_groups: list[tuple[str, list[str], float]] = []
    if remove_repeated_marginals:
        page_numbers = [
            block.block_id for block in document.blocks if block.role_score("page_number") >= 0.98
        ]
        # Apart from the numbers, since a reader looks for the two in different places.
        running_heads = [
            block.block_id
            for block in document.blocks
            if block.role_score("page_number") < 0.98
            and (
                block.role_score("repeated_marginal") >= 0.95
                or block.role_score("running_header") >= 0.98
            )
        ]
        if running_heads:
            deletion_groups.append(
                ("high-confidence running heads in the margin", running_heads, 0.98)
            )
        if page_numbers:
            deletion_groups.append(("high-confidence page numbers", page_numbers, 0.98))
        boilerplate = [
            block.block_id for block in document.blocks if block.role_score("boilerplate") >= 0.98
        ]
        if boilerplate:
            deletion_groups.append(
                ("high-confidence front-matter publishing boilerplate", boilerplate, 0.98)
            )
    if remove_toc:
        toc = [block.block_id for block in document.blocks if block.role_score("toc") >= 0.92]
        if toc:
            deletion_groups.append(("high-confidence table of contents", toc, 0.94))
    if remove_footnotes:
        notes = [
            block.block_id for block in document.blocks if block.role_score("footnote") >= 0.92
        ]
        if notes:
            deletion_groups.append(("high-confidence footnotes", notes, 0.93))
    for reason, block_ids, confidence in deletion_groups:
        operations.append(
            {
                "op": "delete_blocks",
                "block_ids": block_ids,
                "reason": reason,
                "confidence": confidence,
            }
        )
    chapter_ids = [
        block.block_id
        for block in document.blocks
        if block.role_score("deterministic_chapter") >= 0.85
    ]
    for block_id in chapter_ids:
        operations.append(
            {
                "op": "mark_chapter",
                "block_id": block_id,
                "reason": "high-confidence PDF heading",
                "confidence": 0.88,
            }
        )
    return operations


def _emit(callback: ProgressCallback | None, message: str) -> None:
    if callback is not None:
        callback(message)
