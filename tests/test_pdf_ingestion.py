import hashlib
import json
import os
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import pymupdf as fitz

from pandrator.logic.source_cleaning import (
    PDFIngestionConfig,
    SourceCleaningTools,
    apply_cleaning_operations,
    build_source_document,
    propose_deterministic_operations,
)
from pandrator.logic.source_cleaning.models import SourceBlock, SourceDocument
from pandrator.logic.source_cleaning.pdf_adapter import (
    build_source_document as build_pdf_source_document,
)
from pandrator.logic.source_cleaning.pdf_native_layout import _geometry_order, _lines_to_blocks
from pandrator.logic.source_cleaning.pdf_structure import (
    _annotate_layout_continuations,
    _annotate_page_continuations,
    _annotate_structural_roles,
)


class _FakeOCREngine:
    def recognize(self, page, language, dpi):
        return (
            [
                {
                    "text": "Chapter I",
                    "bbox": [72, 72, 180, 90],
                    "font_size": 16,
                    "font": "FakeOCR",
                    "confidence": 0.99,
                },
                {
                    "text": "OCR narration begins here.",
                    "bbox": [72, 110, 400, 128],
                    "font_size": 11,
                    "font": "FakeOCR",
                    "confidence": 0.98,
                },
            ],
            {"engine": "fake", "dpi": dpi, "mean_confidence": 0.985},
        )


class _ContinuationOCREngine:
    def recognize(self, page, language, dpi):
        if page.number == 0:
            lines = [
                {
                    "text": "OCR narration continues to",
                    "bbox": [72, 600, 350, 618],
                    "font_size": 11,
                    "font": "FakeOCR",
                    "confidence": 0.99,
                }
            ]
        else:
            lines = [
                {
                    "text": "the next scanned page without a paragraph break.",
                    "bbox": [72, 86, 430, 104],
                    "font_size": 11,
                    "font": "FakeOCR",
                    "confidence": 0.99,
                }
            ]
        return lines, {"engine": "continuation-fake", "dpi": dpi, "mean_confidence": 0.99}


class PDFIngestionTests(unittest.TestCase):
    def test_unavailable_optional_ocr_retains_native_text_and_failure_provenance(self):
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "native.pdf"
            with fitz.open() as pdf:
                page = pdf.new_page()
                page.insert_text((72, 110), "Native narration survives unavailable OCR.")
                pdf.save(source)
            error = ModuleNotFoundError("No module named 'paddleocr'", name="paddleocr")
            with patch(
                "pandrator.logic.source_cleaning.pdf_adapter.importlib.import_module",
                side_effect=error,
            ) as load:
                document = build_pdf_source_document(
                    str(source), PDFIngestionConfig(ocr_mode="force")
                )
            load.assert_called_once_with("paddleocr")
            self.assertTrue(
                any("Native narration survives" in block.text for block in document.blocks)
            )
            self.assertTrue(
                all(
                    block.attributes["source_method"] == "native_fallback"
                    for block in document.blocks
                )
            )
            self.assertTrue(
                any(
                    "left as they are: 1." in warning and "Install Text recognition" in warning
                    for warning in document.warnings
                )
            )

    def test_optional_ocr_resolution_retains_constructor_contracts_and_engine_cache(self):
        from types import SimpleNamespace
        from unittest.mock import Mock, patch

        from pandrator.logic.source_cleaning.pdf_adapter import PaddleOCRMediumEngine

        factory = Mock(side_effect=[object(), object()])
        with patch(
            "pandrator.logic.source_cleaning.pdf_adapter.importlib.import_module",
            return_value=SimpleNamespace(PaddleOCR=factory),
        ) as load:
            engine = PaddleOCRMediumEngine()
            english, english_name = engine._get_engine("en")
            german, german_name = engine._get_engine("de")
            japanese, japanese_name = engine._get_engine("ja")
            same_japanese, _ = engine._get_engine("ja")
        self.assertEqual([("paddleocr",)] * 4, [call.args for call in load.call_args_list])
        self.assertIs(english, german)
        self.assertIs(japanese, same_japanese)
        self.assertEqual(
            ("ppocrv6_medium", "ppocrv6_medium", "ppocrv5_language"),
            (english_name, german_name, japanese_name),
        )
        self.assertEqual(2, factory.call_count)
        common = dict(
            use_doc_orientation_classify=False,
            use_doc_unwarping=False,
            use_textline_orientation=False,
            engine="onnxruntime",
            device="cpu",
        )
        self.assertEqual(
            {
                **common,
                "text_detection_model_name": "PP-OCRv6_medium_det",
                "text_recognition_model_name": "PP-OCRv6_medium_rec",
            },
            factory.call_args_list[0].kwargs,
        )
        self.assertEqual(
            {**common, "lang": "ja", "ocr_version": "PP-OCRv5"}, factory.call_args_list[1].kwargs
        )

    def test_ocr_mode_normalization_accepts_ui_and_canonical_values(self):
        self.assertEqual(PDFIngestionConfig(ocr_mode="always").normalized().ocr_mode, "force")
        self.assertEqual(PDFIngestionConfig(ocr_mode="never").normalized().ocr_mode, "off")
        self.assertEqual(PDFIngestionConfig(ocr_mode="force").normalized().ocr_mode, "force")
        self.assertEqual(PDFIngestionConfig(ocr_mode="off").normalized().ocr_mode, "off")
        self.assertEqual(PDFIngestionConfig(ocr_mode="unknown").normalized().ocr_mode, "auto")

    def test_native_line_grouping_keeps_margins_and_headings_separate_from_body(self):
        def line(text, bbox, font_size):
            return {
                "text": text,
                "bbox": bbox,
                "block_index": 0,
                "font_size": font_size,
                "font": "Fixture",
                "confidence": None,
            }

        payloads = _lines_to_blocks(
            [
                line("JOURNAL TITLE", [72, 20, 180, 32], 10),
                line("12", [420, 20, 432, 32], 10),
                line("A Study of Extraction", [72, 82, 300, 106], 19),
                line("Ada Example", [72, 132, 170, 148], 13),
                line("I. INTRODUCTION", [72, 170, 200, 184], 11),
                line(
                    "Narration begins on this line and continues through a substantial explanation",
                    [72, 196, 430, 209],
                    11,
                ),
                line(
                    "without becoming a separate paragraph, preserving the complete argument for narration.",
                    [72, 210, 410, 223],
                    11,
                ),
            ],
            fitz.Rect(0, 0, 500, 700),
            "native",
        )
        self.assertEqual(
            [payload["text"] for payload in payloads],
            [
                "JOURNAL TITLE",
                "12",
                "A Study of Extraction",
                "Ada Example",
                "I. INTRODUCTION",
                "Narration begins on this line and continues through a substantial explanation without becoming a separate paragraph, preserving the complete argument for narration.",
            ],
        )

        document = SourceDocument(
            source_type="pdf_structured", source_path="fixture.pdf", filename="fixture.pdf"
        )
        for index, payload in enumerate(payloads, start=1):
            document.blocks.append(
                SourceBlock(
                    block_id=f"b:{index}",
                    text=payload["text"],
                    line_start=index,
                    line_end=index,
                    source_index=index,
                    page=1,
                    tag="p",
                    attributes={
                        "bbox": payload["bbox"],
                        "page_size": [500, 700],
                        "font_size": payload["font_size"],
                        "role_evidence": {},
                    },
                )
            )
        _annotate_structural_roles(document)
        by_text = {block.text: block for block in document.blocks}
        self.assertGreaterEqual(by_text["JOURNAL TITLE"].role_score("running_header"), 0.98)
        self.assertGreaterEqual(by_text["12"].role_score("page_number"), 0.99)
        self.assertGreaterEqual(
            by_text["I. INTRODUCTION"].role_score("deterministic_chapter"), 0.85
        )
        self.assertLess(by_text["A Study of Extraction"].role_score("deterministic_chapter"), 0.85)

    def _write_native_fixture(self, path):
        document = fitz.open()
        for page_number in range(1, 4):
            page = document.new_page(width=500, height=700)
            page.insert_text((72, 30), "Running Header", fontsize=8)
            page.insert_text((230, 680), str(page_number), fontsize=8)
            page.insert_text((72, 90), f"Chapter {page_number}", fontsize=18)
            page.insert_text((72, 130), f"Narration on page {page_number}.", fontsize=11)
        document.save(path)
        document.close()

    def test_native_pdf_preserves_geometry_and_proposes_safe_cleanup(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "book.pdf")
            artifacts = os.path.join(directory, "artifacts")
            progress_messages = []
            self._write_native_fixture(path)

            document = build_source_document(
                path,
                pdf_config=PDFIngestionConfig(ocr_mode="off"),
                artifact_dir=artifacts,
                progress_callback=progress_messages.append,
            )

            header_blocks = [block for block in document.blocks if block.text == "Running Header"]
            self.assertEqual(len(header_blocks), 3)
            self.assertTrue(all(block.attributes.get("bbox") for block in header_blocks))
            self.assertTrue(
                all(block.role_score("repeated_marginal") >= 0.95 for block in header_blocks)
            )
            operations = propose_deterministic_operations(document)
            cleaned = apply_cleaning_operations(document, operations)
            self.assertNotIn("Running Header", cleaned.cleaned_text)
            self.assertIn("[[Chapter]]Chapter 1", cleaned.cleaned_text)
            self.assertTrue(os.path.isfile(os.path.join(artifacts, "source_document.json")))

            with open(
                os.path.join(artifacts, "ingestion_report.json"), "r", encoding="utf-8"
            ) as file_handle:
                report = json.load(file_handle)
            self.assertEqual(len(report["pages"]), 3)
            self.assertIn("Ingesting PDF page 1/3...", progress_messages)
            self.assertIn("Analyzing PDF structure and layout...", progress_messages)
            self.assertIn("Saving structured PDF ingestion cache...", progress_messages)

    def test_force_ocr_uses_injected_engine_and_records_provenance(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "scan.pdf")
            progress_messages = []
            document = fitz.open()
            document.new_page(width=500, height=700)
            document.save(path)
            document.close()

            structured = build_pdf_source_document(
                path,
                config=PDFIngestionConfig(ocr_mode="force"),
                ocr_engine=_FakeOCREngine(),
                progress_callback=progress_messages.append,
            )

            self.assertIn("OCR narration begins here.", structured.plain_text())
            self.assertTrue(
                all(block.attributes["source_method"] == "ocr" for block in structured.blocks)
            )
            self.assertEqual(
                structured.attributes["pdf_ingestion"]["pages"][0]["ocr"]["engine"],
                "fake",
            )
            self.assertIn("Running OCR on PDF page 1/1...", progress_messages)

    def test_page_continuations_reflow_cleaned_native_and_ocr_text_without_crossing_sentences(self):
        with tempfile.TemporaryDirectory() as directory:
            native_path = os.path.join(directory, "native-continuations.pdf")
            native = fitz.open()
            for page_number in range(1, 5):
                page = native.new_page(width=500, height=700)
                if page_number == 1:
                    page.insert_textbox(
                        fitz.Rect(72, 540, 430, 630),
                        "This deliberately long narration carries an unfinished thought across the physical "
                        "page boundary without ending its paragraph at the artificial PDF",
                        fontsize=11,
                    )
                elif page_number == 2:
                    page.insert_textbox(
                        fitz.Rect(72, 80, 430, 240),
                        "boundary and preserves the single paragraph for the audiobook "
                        "listener instead of creating an artificial pause.",
                        fontsize=11,
                    )
                    page.insert_textbox(
                        fitz.Rect(72, 540, 430, 630),
                        "This separate and deliberately long paragraph ends here with a complete sentence.",
                        fontsize=11,
                    )
                elif page_number == 3:
                    page.insert_textbox(
                        fitz.Rect(72, 80, 430, 240),
                        "A fresh and deliberately long paragraph starts on a new page after the complete "
                        "sentence, so it must remain separate in the cleaned output.",
                        fontsize=11,
                    )
                    page.insert_textbox(
                        fitz.Rect(72, 540, 430, 630),
                        "This deliberately long explanatory line reaches the page edge and carries a single "
                        "unbroken international term from the previous line fragment inter-",
                        fontsize=11,
                    )
                else:
                    page.insert_textbox(
                        fitz.Rect(72, 80, 430, 240),
                        "national example that remains one word after the page continuation is reflowed "
                        "for the audiobook listener and remains continuous in the final narration output.",
                        fontsize=11,
                    )
            native.save(native_path)
            native.close()

            structured = build_source_document(
                native_path, pdf_config=PDFIngestionConfig(ocr_mode="off")
            )
            by_text = {block.text: block for block in structured.blocks}
            self.assertEqual(
                by_text[
                    "boundary and preserves the single paragraph for the audiobook listener "
                    "instead of creating an artificial pause."
                ].attributes["continuation_from_block_id"],
                by_text[
                    "This deliberately long narration carries an unfinished thought across the physical page "
                    "boundary without ending its paragraph at the artificial PDF"
                ].block_id,
            )
            self.assertEqual(
                by_text[
                    "national example that remains one word after the page continuation is reflowed for "
                    "the audiobook listener and remains continuous in the final narration output."
                ].attributes["continuation_join"],
                "remove_hyphen",
            )
            cleaned = apply_cleaning_operations(
                structured, propose_deterministic_operations(structured)
            )
            self.assertIn(
                "This deliberately long narration carries an unfinished thought across the physical page boundary "
                "without ending its paragraph at the artificial PDF "
                "boundary and preserves the single "
                "paragraph",
                cleaned.cleaned_text,
            )
            self.assertIn("international example that remains one word", cleaned.cleaned_text)
            self.assertIn(
                "This separate and deliberately long paragraph ends here with a complete sentence.\n\n"
                "A fresh and deliberately long paragraph starts on a new page",
                cleaned.cleaned_text,
            )
            self.assertEqual(cleaned.report["page_continuation_join_count"], 2)

            ocr_path = os.path.join(directory, "ocr-continuations.pdf")
            ocr = fitz.open()
            ocr.new_page(width=500, height=700)
            ocr.new_page(width=500, height=700)
            ocr.save(ocr_path)
            ocr.close()
            ocr_document = build_pdf_source_document(
                ocr_path,
                config=PDFIngestionConfig(ocr_mode="force"),
                ocr_engine=_ContinuationOCREngine(),
            )
            ocr_cleaned = apply_cleaning_operations(ocr_document, [])
            self.assertIn(
                "OCR narration continues to the next scanned page without a paragraph break.",
                ocr_cleaned.cleaned_text,
            )
            self.assertEqual(ocr_cleaned.report["page_continuation_join_count"], 1)

    def test_page_continuation_does_not_cross_a_chapter_heading_at_a_page_boundary(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "chapter-boundary.pdf")
            document = fitz.open()
            first_page = document.new_page(width=500, height=700)
            first_page.insert_textbox(
                fitz.Rect(72, 500, 430, 610),
                "This deliberately long paragraph reaches the end of the page without terminal punctuation "
                "but must not continue beyond the chapter heading",
                fontsize=11,
            )
            first_page.insert_text((72, 660), "Chapter 2", fontsize=16)
            second_page = document.new_page(width=500, height=700)
            second_page.insert_textbox(
                fitz.Rect(72, 80, 430, 220),
                "lowercase text begins a deliberately long new chapter paragraph and should remain separate "
                "from the previous chapter despite its lowercase first letter.",
                fontsize=11,
            )
            document.save(path)
            document.close()

            structured = build_source_document(path, pdf_config=PDFIngestionConfig(ocr_mode="off"))
            next_page_text = next(
                block
                for block in structured.blocks
                if block.text.startswith("lowercase text begins")
            )
            self.assertNotIn("continuation_from_block_id", next_page_text.attributes)

            cleaned = apply_cleaning_operations(structured, [])
            self.assertIn(
                "chapter heading\n\nChapter 2\n\nlowercase text begins",
                cleaned.cleaned_text,
            )
            self.assertEqual(cleaned.report["page_continuation_join_count"], 0)

    def test_page_continuation_does_not_reflow_an_identified_abbreviations_section(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "abbreviations-boundary.pdf")
            document = fitz.open()
            first_page = document.new_page(width=500, height=700)
            first_page.insert_text((72, 90), "List of Abbreviations", fontsize=16)
            first_page.insert_textbox(
                fitz.Rect(72, 500, 430, 610),
                "This deliberately long abbreviations entry reaches the end of the page without terminal "
                "punctuation but is not narrative prose",
                fontsize=11,
            )
            second_page = document.new_page(width=500, height=700)
            second_page.insert_textbox(
                fitz.Rect(72, 80, 430, 220),
                "lowercase continuation-like text represents another abbreviations entry and must remain "
                "separate even though its geometry resembles a prose page continuation.",
                fontsize=11,
            )
            document.save(path)
            document.close()

            structured = build_source_document(path, pdf_config=PDFIngestionConfig(ocr_mode="off"))
            next_page_text = next(
                block
                for block in structured.blocks
                if block.text.startswith("lowercase continuation-like text")
            )
            self.assertNotIn("continuation_from_block_id", next_page_text.attributes)
            self.assertGreaterEqual(
                next(
                    block for block in structured.blocks if block.text == "List of Abbreviations"
                ).role_score("non_narrative_section"),
                0.85,
            )

    def test_page_continuation_does_not_join_a_bilingual_translation(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "bilingual-boundary.pdf")
            document = fitz.open()
            french_page = document.new_page(width=500, height=700)
            french_page.insert_textbox(
                fitz.Rect(72, 500, 430, 610),
                "Cette longue phrase française est poursuivie jusqu'à la page suivante sans ponctuation "
                "finale afin de vérifier que la traduction reste séparée",
                fontsize=11,
            )
            english_page = document.new_page(width=500, height=700)
            english_page.insert_textbox(
                fitz.Rect(72, 80, 430, 220),
                "this English translation begins on the next page and must remain separate from the French "
                "original even though its geometry resembles a prose continuation.",
                fontsize=11,
            )
            document.save(path)
            document.close()

            structured = build_source_document(path, pdf_config=PDFIngestionConfig(ocr_mode="off"))
            english_text = next(
                block
                for block in structured.blocks
                if block.text.startswith("this English translation")
            )
            self.assertNotIn("continuation_from_block_id", english_text.attributes)

    def test_page_continuation_skips_a_short_running_header(self):
        base = {
            "page_size": [500, 700],
            "font_size": 11,
            "source_method": "native",
            "reading_order": "top_to_bottom",
            "direction": [1.0, 0.0],
            "role_evidence": {},
        }
        previous = SourceBlock(
            "pdf:1:1",
            "This deliberately long sentence reaches the physical page boundary without ending its thought",
            1,
            1,
            page=1,
            attributes={
                **base,
                "bbox": [72, 590, 430, 630],
                "source_lines": 3,
            },
        )
        header = SourceBlock(
            "pdf:2:1",
            "x Book Title",
            2,
            2,
            page=2,
            attributes={
                **base,
                "bbox": [72, 35, 180, 48],
                "source_lines": 1,
            },
        )
        continuation = SourceBlock(
            "pdf:2:2",
            "and continues as ordinary prose below the running header with enough words to be narrative.",
            3,
            3,
            page=2,
            attributes={
                **base,
                "bbox": [72, 80, 430, 150],
                "source_lines": 5,
            },
        )
        document = SourceDocument(
            source_type="pdf_structured",
            source_path="running-header.pdf",
            filename="running-header.pdf",
            blocks=[previous, header, continuation],
        )

        _annotate_page_continuations(document)

        self.assertNotIn("continuation_from_block_id", header.attributes)
        self.assertEqual(continuation.attributes["continuation_from_block_id"], previous.block_id)

    def test_page_continuation_does_not_cross_an_acknowledgments_heading(self):
        base = {
            "page_size": [500, 700],
            "font_size": 11,
            "source_method": "native",
            "reading_order": "top_to_bottom",
            "direction": [1.0, 0.0],
            "role_evidence": {},
        }
        previous = SourceBlock(
            "pdf:1:1",
            "The previous section reaches the physical page boundary without terminal punctuation",
            1,
            1,
            page=1,
            attributes={**base, "bbox": [72, 590, 430, 630], "source_lines": 3},
        )
        heading = SourceBlock(
            "pdf:2:1",
            "x Acknowledgments",
            2,
            2,
            page=2,
            attributes={**base, "bbox": [72, 35, 180, 48], "source_lines": 2},
        )
        body = SourceBlock(
            "pdf:2:2",
            "acknowledgment prose begins here and belongs to a new section of the book.",
            3,
            3,
            page=2,
            attributes={**base, "bbox": [72, 80, 430, 150], "source_lines": 5},
        )
        document = SourceDocument(
            source_type="pdf_structured",
            source_path="acknowledgments.pdf",
            filename="acknowledgments.pdf",
            blocks=[previous, heading, body],
        )

        _annotate_structural_roles(document)
        _annotate_page_continuations(document)

        self.assertLess(heading.role_score("non_narrative_section"), 0.85)
        self.assertNotIn("continuation_from_block_id", body.attributes)

    def test_page_continuation_rejects_a_german_to_english_language_switch(self):
        base = {
            "page_size": [500, 700],
            "font_size": 11,
            "source_lines": 6,
            "source_method": "native",
            "reading_order": "top_to_bottom",
            "direction": [1.0, 0.0],
            "role_evidence": {},
        }
        previous = SourceBlock(
            "pdf:1:1",
            "Der Gedanke ist in dem deutschen Text und wird mit einer langen Erklärung fortgeführt",
            1,
            1,
            page=1,
            attributes={**base, "bbox": [72, 560, 430, 630]},
        )
        translation = SourceBlock(
            "pdf:2:1",
            "in the English translation the argument begins again and must remain a separate paragraph",
            2,
            2,
            page=2,
            attributes={**base, "bbox": [72, 80, 430, 150]},
        )
        document = SourceDocument(
            source_type="pdf_structured",
            source_path="translation.pdf",
            filename="translation.pdf",
            blocks=[previous, translation],
        )

        _annotate_page_continuations(document)

        self.assertNotIn("continuation_from_block_id", translation.attributes)

    def test_two_column_native_text_is_grouped_in_column_reading_order(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "columns.pdf")
            document = fitz.open()
            page = document.new_page(width=600, height=700)
            page.insert_textbox(
                fitz.Rect(20, 60, 285, 300),
                "Left one.\nLeft two.\nLeft three.\nLeft four.",
                fontsize=11,
            )
            page.insert_textbox(
                fitz.Rect(315, 60, 580, 300),
                "Right one.\nRight two.\nRight three.\nRight four.",
                fontsize=11,
            )
            document.save(path)
            document.close()

            structured = build_source_document(path, pdf_config=PDFIngestionConfig(ocr_mode="off"))

            text = structured.plain_text()
            self.assertLess(text.index("Left two."), text.index("Right one."))
            self.assertTrue(
                any(
                    block.attributes["reading_order"] == "two_columns"
                    for block in structured.blocks
                )
            )

    def test_word_fragmented_native_rows_are_not_mistaken_for_columns(self):
        words = [
            ["Theorists", "and", "practitioners", "commonly", "assume", "that"],
            ["rights", "remain", "part", "of", "one", "paragraph"],
            ["although", "the", "native", "layer", "split", "each"],
            ["word", "into", "a", "separate", "line", "record."],
        ]
        lines = []
        for row_index, row in enumerate(words):
            x = 80.0
            y = 100.0 + row_index * 14.0
            for word in row:
                width = max(12.0, len(word) * 5.5)
                lines.append(
                    {
                        "text": word,
                        "bbox": [x, y, x + width, y + 10.0],
                        "block_index": 5,
                        "direction": [1.0, 0.0],
                        "font_size": 10.0,
                        "font": "Fixture",
                        "confidence": None,
                    }
                )
                x += width + 8.0

        blocks = _lines_to_blocks(lines, fitz.Rect(0, 0, 468, 700), "native")

        self.assertEqual(len(blocks), 1)
        self.assertEqual(blocks[0]["reading_order"], "top_to_bottom")
        self.assertIn(
            "Theorists and practitioners commonly assume that rights remain",
            blocks[0]["text"],
        )

    def test_two_columns_can_reach_slightly_into_the_nominal_gutter(self):
        lines = []
        for row_index in range(5):
            y = 100.0 + row_index * 14.0
            lines.extend(
                [
                    {
                        "text": f"Left line {row_index} continues near center",
                        "bbox": [40.0, y, 304.0, y + 10.0],
                        "block_index": 1,
                        "direction": [1.0, 0.0],
                        "font_size": 10.0,
                        "font": "Fixture",
                        "confidence": None,
                    },
                    {
                        "text": f"Right line {row_index} starts near center",
                        "bbox": [307.0, y, 560.0, y + 10.0],
                        "block_index": 2,
                        "direction": [1.0, 0.0],
                        "font_size": 10.0,
                        "font": "Fixture",
                        "confidence": None,
                    },
                ]
            )

        blocks = _lines_to_blocks(lines, fitz.Rect(0, 0, 600, 700), "native")
        text = "\n".join(block["text"] for block in blocks)

        self.assertTrue(blocks)
        self.assertTrue(all(block["reading_order"] == "two_columns" for block in blocks))
        self.assertLess(text.index("Left line 4"), text.index("Right line 0"))

    def test_multi_column_order_supports_more_than_two_text_lanes(self):
        lines = [
            {
                "text": "Notes",
                "bbox": [40.0, 20.0, 560.0, 34.0],
                "block_index": 0,
                "direction": [1.0, 0.0],
                "font_size": 14.0,
            }
        ]
        for column, (x0, x1) in enumerate(((40.0, 170.0), (225.0, 355.0), (410.0, 540.0)), start=1):
            for row in range(4):
                lines.append(
                    {
                        "text": f"Column {column} line {row}",
                        "bbox": [x0, 60.0 + row * 14.0, x1, 70.0 + row * 14.0],
                        "block_index": column,
                        "direction": [1.0, 0.0],
                        "font_size": 10.0,
                    }
                )

        ordered, reading_order = _geometry_order(lines, 600.0)
        texts = [line["text"] for line in ordered]

        self.assertEqual(reading_order, "multi_columns")
        self.assertEqual(texts[0], "Notes")
        self.assertLess(texts.index("Column 1 line 3"), texts.index("Column 2 line 0"))
        self.assertLess(texts.index("Column 2 line 3"), texts.index("Column 3 line 0"))

    def test_spanning_heading_splits_two_column_reading_regions(self):
        lines = []
        for region, top in (("upper", 40.0), ("lower", 140.0)):
            for column, (x0, x1) in enumerate(((40.0, 275.0), (325.0, 560.0)), 1):
                for row in range(4):
                    lines.append(
                        {
                            "text": f"{region} column {column} line {row}",
                            "bbox": [
                                x0,
                                top + row * 12.0,
                                x1,
                                top + row * 12.0 + 9.0,
                            ],
                            "block_index": column + (10 if region == "lower" else 0),
                            "direction": [1.0, 0.0],
                            "font_size": 10.0,
                        }
                    )
        lines.append(
            {
                "text": "A Full Width Section",
                "bbox": [50.0, 105.0, 550.0, 122.0],
                "block_index": 20,
                "direction": [1.0, 0.0],
                "font_size": 16.0,
            }
        )

        ordered, reading_order = _geometry_order(lines, 600.0)
        texts = [line["text"] for line in ordered]
        heading_index = texts.index("A Full Width Section")

        self.assertEqual(reading_order, "two_columns")
        self.assertLess(texts.index("upper column 2 line 3"), heading_index)
        self.assertLess(heading_index, texts.index("lower column 1 line 0"))

    def test_layout_continuations_are_explicit_and_do_not_cross_footnotes(self):
        base = {
            "page_size": [500, 700],
            "font_size": 11,
            "source_lines": 2,
            "source_method": "native",
            "reading_order": "top_to_bottom",
            "direction": [1.0, 0.0],
            "role_evidence": {},
        }
        document = SourceDocument(
            source_type="pdf_structured",
            source_path="fixture.pdf",
            filename="fixture.pdf",
            blocks=[
                SourceBlock(
                    "pdf:1:1",
                    "This deliberately long sentence reaches the end of its visual line",
                    1,
                    1,
                    source_index=1,
                    page=1,
                    attributes={
                        **base,
                        "bbox": [72, 100, 430, 135],
                        "last_line_bbox": [72, 120, 430, 135],
                        "native_block_indexes": [4],
                    },
                ),
                SourceBlock(
                    "pdf:1:2",
                    "Quoted continuation remains part of that sentence",
                    2,
                    2,
                    source_index=2,
                    page=1,
                    attributes={
                        **base,
                        "bbox": [72, 136, 430, 170],
                        "first_line_bbox": [72, 136, 430, 150],
                        "native_block_indexes": [4],
                    },
                ),
                SourceBlock(
                    "pdf:1:3",
                    "1 A source note that must remain a separator.",
                    3,
                    3,
                    source_index=3,
                    page=1,
                    role_candidates=["footnote"],
                    attributes={
                        **base,
                        "bbox": [72, 180, 430, 200],
                        "first_line_bbox": [72, 180, 430, 200],
                        "last_line_bbox": [72, 180, 430, 200],
                        "native_block_indexes": [5],
                        "role_evidence": {"footnote": {"score": 0.9}},
                    },
                ),
                SourceBlock(
                    "pdf:1:4",
                    "lowercase prose after the note starts a separate block.",
                    4,
                    4,
                    source_index=4,
                    page=1,
                    attributes={
                        **base,
                        "bbox": [72, 201, 430, 230],
                        "first_line_bbox": [72, 201, 430, 215],
                        "native_block_indexes": [6],
                    },
                ),
            ],
        )

        _annotate_layout_continuations(document)

        self.assertEqual(
            document.blocks[1].attributes["layout_continuation_from_block_id"],
            "pdf:1:1",
        )
        self.assertNotIn("layout_continuation_from_block_id", document.blocks[3].attributes)

    def test_layout_continuations_preserve_clear_paragraph_and_verse_boundaries(self):
        base = {
            "page_size": [500, 700],
            "font_size": 11,
            "source_method": "native",
            "reading_order": "top_to_bottom",
            "direction": [1.0, 0.0],
            "role_evidence": {},
        }

        def pair(
            left: str,
            right: str,
            *,
            current_first_x: float = 72,
            left_lines: int = 3,
            right_lines: int = 3,
        ) -> SourceDocument:
            return SourceDocument(
                source_type="pdf_structured",
                source_path="boundaries.pdf",
                filename="boundaries.pdf",
                blocks=[
                    SourceBlock(
                        "pdf:1:1",
                        left,
                        1,
                        1,
                        page=1,
                        attributes={
                            **base,
                            "bbox": [72, 100, 430, 145],
                            "last_line_bbox": [72, 130, 430, 145],
                            "native_block_indexes": [1],
                            "source_lines": left_lines,
                        },
                    ),
                    SourceBlock(
                        "pdf:1:2",
                        right,
                        2,
                        2,
                        page=1,
                        attributes={
                            **base,
                            "bbox": [72, 144, 430, 210],
                            "first_line_bbox": [current_first_x, 144, 430, 159],
                            "native_block_indexes": [2],
                            "source_lines": right_lines,
                        },
                    ),
                ],
            )

        fixtures = [
            pair(
                "The preceding paragraph happens to end without terminal punctuation",
                "the indented next paragraph must remain separate despite starting lowercase",
                current_first_x=84,
            ),
            pair(
                "My love for you",
                "has driven me insane",
                left_lines=2,
                right_lines=1,
            ),
            pair(
                "Institute of Physics and Cosmology",
                "author@example.org",
                right_lines=1,
            ),
            pair(
                "KOREA IN GLOBAL PERSPECTIVE",
                "modern readers begin a separate body paragraph here",
                left_lines=1,
            ),
        ]

        for document in fixtures:
            _annotate_layout_continuations(document)
            self.assertNotIn("layout_continuation_from_block_id", document.blocks[1].attributes)

    def test_dense_short_prose_needs_repeated_columns_to_be_tabular(self):
        def document(left_positions: list[float]) -> SourceDocument:
            blocks = []
            for index, x0 in enumerate(left_positions, start=1):
                blocks.append(
                    SourceBlock(
                        f"pdf:1:{index}",
                        f"short prose fragment {index}",
                        index,
                        index,
                        page=1,
                        attributes={
                            "bbox": [x0, 50 + index * 20, x0 + 160, 64 + index * 20],
                            "page_size": [500, 700],
                            "font_size": 10,
                            "source_lines": 1,
                            "source_method": "native",
                            "reading_order": "top_to_bottom",
                            "direction": [1.0, 0.0],
                            "role_evidence": {},
                        },
                    )
                )
            return SourceDocument(
                source_type="pdf_structured",
                source_path="records.pdf",
                filename="records.pdf",
                blocks=blocks,
            )

        prose = document([72] * 18)
        table = document([72 if index % 2 else 280 for index in range(18)])

        _annotate_structural_roles(prose)
        _annotate_structural_roles(table)

        self.assertTrue(all(block.role_score("tabular_region") < 0.90 for block in prose.blocks))
        self.assertTrue(all(block.role_score("tabular_region") >= 0.90 for block in table.blocks))

    def test_tabular_rows_are_not_annotated_as_cross_block_continuations(self):
        attributes = {
            "page_size": [500, 700],
            "font_size": 10,
            "source_lines": 1,
            "source_method": "native",
            "reading_order": "two_columns",
            "direction": [1.0, 0.0],
            "role_evidence": {"tabular_region": {"score": 0.9}},
        }
        document = SourceDocument(
            source_type="pdf_structured",
            source_path="table.pdf",
            filename="table.pdf",
            blocks=[
                SourceBlock(
                    "pdf:1:1",
                    "par about and several other words in this dictionary entry",
                    1,
                    1,
                    source_index=1,
                    page=1,
                    attributes={
                        **attributes,
                        "bbox": [72, 100, 250, 120],
                        "last_line_bbox": [72, 100, 250, 120],
                        "native_block_indexes": [1],
                    },
                ),
                SourceBlock(
                    "pdf:1:2",
                    "as a separate dictionary lemma",
                    2,
                    2,
                    source_index=2,
                    page=1,
                    attributes={
                        **attributes,
                        "bbox": [72, 121, 250, 140],
                        "first_line_bbox": [72, 121, 250, 140],
                        "native_block_indexes": [1],
                    },
                ),
            ],
        )

        _annotate_layout_continuations(document)

        self.assertNotIn("layout_continuation_from_block_id", document.blocks[1].attributes)

    def test_centered_multiline_heading_across_native_blocks_stays_one_block(self):
        lines = [
            {
                "text": "4",
                "bbox": [250, 70, 270, 92],
                "block_index": 0,
                "direction": [1.0, 0.0],
                "font_size": 22.0,
                "font": "Fixture",
                "confidence": None,
            },
            {
                "text": "Understanding a Command",
                "bbox": [125, 96, 395, 118],
                "block_index": 1,
                "direction": [1.0, 0.0],
                "font_size": 22.0,
                "font": "Fixture",
                "confidence": None,
            },
            {
                "text": "the Condition for Our Being Able to Obey It.",
                "bbox": [80, 122, 440, 144],
                "block_index": 2,
                "direction": [1.0, 0.0],
                "font_size": 22.0,
                "font": "Fixture",
                "confidence": None,
            },
        ]

        blocks = _lines_to_blocks(lines, fitz.Rect(0, 0, 520, 700), "native")

        self.assertEqual(len(blocks), 1)
        self.assertEqual(
            blocks[0]["text"],
            "4 Understanding a Command the Condition for Our Being Able to Obey It.",
        )

    def test_a_quantity_at_the_start_of_two_lines_is_no_list(self):
        def blocks(*texts):
            return _lines_to_blocks(
                [
                    {
                        "text": text,
                        "bbox": [80, 100 + 14 * index, 440, 112 + 14 * index],
                        "block_index": 1,
                        "direction": [1.0, 0.0],
                        "font_size": 11.0,
                        "font": "Fixture",
                        "confidence": None,
                    }
                    for index, text in enumerate(texts)
                ],
                fitz.Rect(0, 0, 520, 700),
                "native",
            )

        self.assertEqual(
            len(blocks("3.14 was the first value, followed by", "3.15 as the next value.")), 1
        )
        self.assertEqual(len(blocks("3. The first of the two items", "5. The second item")), 2)
        self.assertEqual(len(blocks("1)2024 went better", "3)2025 went worse")), 2)

    def test_rotated_edge_text_is_kept_separate_and_removed_as_a_marginal(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "rotated-margin.pdf")
            document = fitz.open()
            page = document.new_page(width=500, height=700)
            page.insert_textbox(
                fitz.Rect(72, 120, 430, 300),
                "Ordinary body narration remains intact and must never absorb a vertical download stamp.",
                fontsize=11,
            )
            page.insert_text((10, 560), "Downloaded by Example University", fontsize=9, rotate=90)
            document.save(path)
            document.close()

            structured = build_source_document(path, pdf_config=PDFIngestionConfig(ocr_mode="off"))
            rotated = next(
                block for block in structured.blocks if block.text.startswith("Downloaded by")
            )
            cleaned = apply_cleaning_operations(
                structured, propose_deterministic_operations(structured)
            )

            self.assertGreaterEqual(rotated.role_score("repeated_marginal"), 0.95)
            self.assertNotIn("Downloaded by Example University", cleaned.cleaned_text)
            self.assertIn("Ordinary body narration remains intact", cleaned.cleaned_text)

    def test_short_horizontal_rule_marks_the_lower_footnote_area(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "ruled-footnote.pdf")
            document = fitz.open()
            page = document.new_page(width=500, height=700)
            page.insert_textbox(
                fitz.Rect(72, 280, 430, 380),
                "The main paragraph ends above the conventional footnote rule",
                fontsize=11,
            )
            page.draw_line((72, 400), (140, 400), width=0.5)
            page.insert_textbox(
                fitz.Rect(72, 410, 430, 520),
                "published by his followers. This is source-note material, not a continuation of the body.",
                fontsize=9,
            )
            document.save(path)
            document.close()

            structured = build_source_document(path, pdf_config=PDFIngestionConfig(ocr_mode="off"))
            note = next(
                block
                for block in structured.blocks
                if block.text.startswith("published by his followers")
            )

            self.assertGreaterEqual(note.role_score("footnote"), 0.90)
            self.assertNotIn("layout_continuation_from_block_id", note.attributes)

    def test_page_rotation_is_applied_to_native_body_geometry(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "rotated-page.pdf")
            document = fitz.open()
            page = document.new_page(width=447, height=286)
            page.insert_text(
                (200, 250),
                "Rotated metadata body remains narrative.",
                fontsize=9,
                rotate=90,
            )
            page.set_rotation(90)
            document.save(path)
            document.close()

            structured = build_source_document(path, pdf_config=PDFIngestionConfig(ocr_mode="off"))
            body = next(
                block for block in structured.blocks if block.text.startswith("Rotated metadata")
            )
            cleaned = apply_cleaning_operations(
                structured, propose_deterministic_operations(structured)
            )

            self.assertEqual(body.attributes["direction"], [1.0, 0.0])
            self.assertLess(body.role_score("repeated_marginal"), 0.95)
            self.assertIn("metadata body remains narrative", cleaned.cleaned_text)

    def test_page_rotation_is_applied_before_classifying_horizontal_rules(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "rotated-rule.pdf")
            document = fitz.open()
            page = document.new_page(width=447, height=286)
            page.insert_text((72, 80), "Ordinary body text.", fontsize=11)
            page.draw_line((72, 180), (140, 180), width=0.5)
            page.set_rotation(90)
            document.save(path)
            document.close()

            structured = build_source_document(path, pdf_config=PDFIngestionConfig(ocr_mode="off"))
            page_record = structured.attributes["pdf_ingestion"]["pages"][0]

            self.assertEqual(page_record["horizontal_rules"], [])

    def test_short_table_entries_are_not_cross_page_prose_continuations(self):
        document = SourceDocument(
            source_type="pdf_structured",
            source_path="table.pdf",
            filename="table.pdf",
            blocks=[
                SourceBlock(
                    "pdf:1:1",
                    "they are (non-human)",
                    1,
                    1,
                    page=1,
                    attributes={
                        "bbox": [72, 600, 260, 615],
                        "page_size": [500, 700],
                        "font_size": 10,
                        "source_lines": 1,
                        "source_method": "native",
                        "reading_order": "top_to_bottom",
                    },
                ),
                SourceBlock(
                    "pdf:2:1",
                    "forms of address",
                    2,
                    2,
                    page=2,
                    attributes={
                        "bbox": [72, 80, 240, 95],
                        "page_size": [500, 700],
                        "font_size": 10,
                        "source_lines": 1,
                        "source_method": "native",
                        "reading_order": "top_to_bottom",
                    },
                ),
            ],
        )

        _annotate_page_continuations(document)

        self.assertNotIn("continuation_from_block_id", document.blocks[1].attributes)

    def test_decimal_ocr_artifact_is_not_marked_as_chapter(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "decimal.pdf")
            document = fitz.open()
            page = document.new_page(width=500, height=700)
            page.insert_text((72, 80), "1478.455", fontsize=20)
            page.insert_text((72, 130), "Ordinary body narration follows here.", fontsize=11)
            document.save(path)
            document.close()

            structured = build_source_document(path, pdf_config=PDFIngestionConfig(ocr_mode="off"))
            decimal = next(block for block in structured.blocks if block.text == "1478.455")

            self.assertLess(decimal.role_score("deterministic_chapter"), 0.85)

    def test_multiline_large_heading_creates_one_chapter_marker(self):
        document = SourceDocument(
            source_type="pdf_structured",
            source_path="multiline-heading.pdf",
            filename="multiline-heading.pdf",
        )
        fixtures = [
            ("Understanding a Command", [120, 90, 390, 112], 22),
            ("15", [50, 105, 60, 115], 10),
            ("the Condition for Our Being", [125, 114, 385, 136], 22),
            ("Able to Obey It.", [180, 138, 330, 160], 22),
            (
                (
                    "This deliberately long body paragraph establishes ordinary "
                    "typography below the heading and continues with enough narrative "
                    "text to make the page's content-opening structure unambiguous."
                ),
                [72, 190, 430, 300],
                10,
            ),
        ]
        for index, (text, bbox, font_size) in enumerate(fixtures, start=1):
            document.blocks.append(
                SourceBlock(
                    block_id=f"heading:{index}",
                    text=text,
                    line_start=index,
                    line_end=index,
                    source_index=index,
                    page=1,
                    tag="p",
                    attributes={
                        "bbox": bbox,
                        "page_size": [500, 700],
                        "font_size": font_size,
                        "source_lines": 10 if font_size == 10 and len(text) > 40 else 1,
                        "role_evidence": {},
                    },
                )
            )

        _annotate_structural_roles(document)
        marked = [
            block for block in document.blocks if block.role_score("deterministic_chapter") >= 0.85
        ]

        self.assertEqual([block.text for block in marked], ["Understanding a Command"])

    def test_spaced_ocr_folio_is_page_number_not_chapter(self):
        document = SourceDocument(
            source_type="pdf_structured",
            source_path="ocr-folio.pdf",
            filename="ocr-folio.pdf",
        )
        for index, (text, y, font_size) in enumerate(
            [
                ("I 86", 12, 10.3),
                ("Ordinary body narration establishes the document typography.", 80, 8.2),
                ("More ordinary body narration follows on the same page.", 130, 8.2),
                ("The page continues with enough prose to establish the body font.", 180, 8.2),
            ],
            start=1,
        ):
            document.blocks.append(
                SourceBlock(
                    block_id=f"folio:{index}",
                    text=text,
                    line_start=index,
                    line_end=index,
                    source_index=index,
                    page=1,
                    tag="p",
                    attributes={
                        "bbox": [15, y, 430, y + 12],
                        "page_size": [500, 700],
                        "font_size": font_size,
                        "source_lines": 1,
                        "role_evidence": {},
                    },
                )
            )

        _annotate_structural_roles(document)
        folio = document.blocks[0]

        self.assertGreaterEqual(folio.role_score("page_number"), 0.98)
        self.assertLess(folio.role_score("deterministic_chapter"), 0.85)

    def test_small_top_act_heading_is_a_boundary_but_cast_name_is_not(self):
        document = SourceDocument(
            source_type="pdf_structured",
            source_path="play.pdf",
            filename="play.pdf",
        )
        for index, (text, y, font_size) in enumerate(
            [
                ("ACT TWO", 56, 9.1),
                ("The scene opens with ordinary dialogue and stage directions.", 82, 8.3),
                ("ANDREW PROZOROV", 156, 10.3),
                ("The character enters and begins an ordinary line of dialogue.", 180, 8.3),
            ],
            start=1,
        ):
            document.blocks.append(
                SourceBlock(
                    block_id=f"play:{index}",
                    text=text,
                    line_start=index,
                    line_end=index,
                    source_index=index,
                    page=1,
                    tag="p",
                    attributes={
                        "bbox": [72, y, 430, y + 12],
                        "page_size": [500, 700],
                        "font_size": font_size,
                        "source_lines": 1,
                        "role_evidence": {},
                    },
                )
            )

        _annotate_structural_roles(document)
        by_text = {block.text: block for block in document.blocks}

        self.assertGreaterEqual(by_text["ACT TWO"].role_score("deterministic_chapter"), 0.85)
        self.assertLess(by_text["ACT TWO"].role_score("running_header"), 0.95)
        self.assertLess(by_text["ANDREW PROZOROV"].role_score("deterministic_chapter"), 0.85)
        analysis = SourceCleaningTools(document).analyze_chapter_structure()
        self.assertEqual(
            [item["text"] for item in analysis["likely_chapters"]],
            ["ACT TWO"],
        )

    def test_a_section_title_under_a_chapter_label_is_not_read_as_a_byline(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "label.pdf")
            document = fitz.open()
            page = document.new_page(width=500, height=700)
            page.insert_text((72, 90), "Chapter 1", fontsize=18)
            page.insert_text((72, 115), "Introduction to Biology", fontsize=12)
            page.insert_textbox(
                fitz.Rect(72, 150, 430, 400),
                "Narration begins after the chapter heading and continues with enough body "
                "text to establish that this is a genuine content opening page.",
                fontsize=11,
            )
            document.save(path)
            document.close()
            structured = build_source_document(path, pdf_config=PDFIngestionConfig(ocr_mode="off"))
            chapter = next(block for block in structured.blocks if block.text == "Chapter 1")

        self.assertGreaterEqual(chapter.role_score("deterministic_chapter"), 0.85)

    def test_pdf_heading_policy_promotes_content_openers_without_promoting_title_or_notes_pages(
        self,
    ):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "headings.pdf")
            document = fitz.open()

            title_page = document.new_page(width=500, height=700)
            title_page.insert_text((72, 90), "EXAMPLE ANTHOLOGY", fontsize=20)

            chapter_page = document.new_page(width=500, height=700)
            chapter_page.insert_text((72, 90), "Chapter 1", fontsize=12)
            chapter_page.insert_text(
                (72, 140),
                "Narration begins after the chapter heading and continues with enough body text to establish "
                "that this is a genuine content-opening page rather than a title page.",
                fontsize=11,
            )

            story_page = document.new_page(width=500, height=700)
            story_page.insert_text((72, 90), "A Short Story", fontsize=18)
            story_page.insert_textbox(
                fitz.Rect(72, 140, 430, 280),
                "Narration begins after the story title and continues with enough body text to establish "
                "that this is a genuine content-opening page rather than a title page.",
                fontsize=11,
            )

            noisy_page = document.new_page(width=500, height=700)
            noisy_page.insert_text((72, 80), "13 INTRODUCTION", fontsize=8)
            noisy_page.insert_text(
                (72, 130), "I was thinking about ordinary narration.", fontsize=11
            )
            noisy_page.insert_text((230, 680), "1 30", fontsize=8)

            bibliography_page = document.new_page(width=500, height=700)
            bibliography_page.insert_text((72, 90), "Select Bibliography", fontsize=18)
            bibliography_page.insert_text(
                (72, 140),
                "A list of sources follows this non-narrative heading and is deliberately long enough to "
                "look like ordinary page content to the geometry-aware extractor.",
                fontsize=11,
            )

            abbreviations_page = document.new_page(width=500, height=700)
            abbreviations_page.insert_text((72, 90), "List of Abbreviations", fontsize=18)
            abbreviations_page.insert_textbox(
                fitz.Rect(72, 140, 430, 280),
                "A list of abbreviations follows this non-narrative heading and is deliberately long enough "
                "to look like ordinary page content to the geometry-aware extractor.",
                fontsize=11,
            )

            works_page = document.new_page(width=500, height=700)
            works_page.insert_text((72, 90), "Works by Chekhov", fontsize=18)
            works_page.insert_textbox(
                fitz.Rect(72, 140, 430, 280),
                "A publication list follows this non-narrative heading and is deliberately long enough "
                "to look like ordinary page content to the geometry-aware extractor.",
                fontsize=11,
            )

            fragment_page = document.new_page(width=500, height=700)
            fragment_page.insert_text((72, 90), "in Public Address", fontsize=18)
            fragment_page.insert_textbox(
                fitz.Rect(72, 140, 430, 280),
                "A lowercase continuation split from the preceding title must not become a second "
                "chapter boundary merely because the PDF gives it title-sized typography.",
                fontsize=11,
            )

            document.save(path)
            document.close()

            structured = build_source_document(path, pdf_config=PDFIngestionConfig(ocr_mode="off"))
            by_text = {block.text: block for block in structured.blocks}

            self.assertLess(by_text["EXAMPLE ANTHOLOGY"].role_score("deterministic_chapter"), 0.85)
            self.assertGreaterEqual(by_text["Chapter 1"].role_score("deterministic_chapter"), 0.85)
            self.assertLess(by_text["Chapter 1"].role_score("toc_candidate"), 0.85)
            self.assertGreaterEqual(
                by_text["A Short Story"].role_score("deterministic_chapter"), 0.85
            )
            self.assertLess(
                by_text["I was thinking about ordinary narration."].role_score("heading"), 0.45
            )
            self.assertLess(by_text["1 30"].role_score("heading"), 0.45)
            self.assertGreaterEqual(by_text["13 INTRODUCTION"].role_score("running_header"), 0.98)
            self.assertGreaterEqual(
                by_text["Select Bibliography"].role_score("non_narrative_section"), 0.85
            )
            self.assertLess(
                by_text["Select Bibliography"].role_score("deterministic_chapter"), 0.85
            )
            self.assertGreaterEqual(
                by_text["List of Abbreviations"].role_score("non_narrative_section"), 0.85
            )
            self.assertLess(
                by_text["List of Abbreviations"].role_score("deterministic_chapter"), 0.85
            )
            self.assertGreaterEqual(
                by_text["Works by Chekhov"].role_score("non_narrative_section"), 0.85
            )
            self.assertLess(by_text["Works by Chekhov"].role_score("deterministic_chapter"), 0.85)
            self.assertLess(by_text["in Public Address"].role_score("deterministic_chapter"), 0.85)

            likely_titles = {
                item["text"]
                for item in SourceCleaningTools(structured).analyze_chapter_structure()[
                    "likely_chapters"
                ]
            }
            self.assertIn("Chapter 1", likely_titles)
            self.assertIn("A Short Story", likely_titles)

            deleted = {
                block_id
                for operation in propose_deterministic_operations(structured)
                if operation["op"] == "delete_blocks"
                for block_id in operation["block_ids"]
            }
            self.assertIn(by_text["13 INTRODUCTION"].block_id, deleted)

    def test_front_toc_entry_with_dot_leader_is_not_a_chapter_boundary(self):
        document = SourceDocument(
            source_type="pdf_structured",
            source_path="toc-entry.pdf",
            filename="toc-entry.pdf",
        )
        for index, (text, y, font_size) in enumerate(
            [
                ("Section V ....134", 90, 16),
                ("A dot-leader entry must not become a narration boundary.", 140, 11),
                ("Ordinary body-sized text establishes the document typography.", 190, 11),
            ],
            start=1,
        ):
            document.blocks.append(
                SourceBlock(
                    block_id=f"toc-entry:{index}",
                    text=text,
                    line_start=index,
                    line_end=index,
                    source_index=index,
                    page=1,
                    tag="p",
                    attributes={
                        "bbox": [72, y, 430, y + 18],
                        "page_size": [500, 700],
                        "font_size": font_size,
                        "source_lines": 1,
                        "role_evidence": {},
                    },
                )
            )

        _annotate_structural_roles(document)
        toc_entry = document.blocks[0]

        self.assertGreaterEqual(toc_entry.role_score("toc_candidate"), 0.7)
        self.assertLess(toc_entry.role_score("deterministic_chapter"), 0.85)

    def test_front_prose_mentioning_table_of_contents_is_not_toc(self):
        document = SourceDocument(
            source_type="pdf_structured",
            source_path="preface.pdf",
            filename="preface.pdf",
        )
        texts = [
            "This edition includes a comprehensive table of contents, a glossary, and notes for readers.",
            "The preface continues with ordinary narrative prose that must remain available for narration.",
        ]
        for index, text in enumerate(texts, start=1):
            document.blocks.append(
                SourceBlock(
                    block_id=f"preface:{index}",
                    text=text,
                    line_start=index,
                    line_end=index,
                    source_index=index,
                    page=2,
                    tag="p",
                    attributes={
                        "bbox": [72, 80 + index * 60, 430, 110 + index * 60],
                        "page_size": [500, 700],
                        "font_size": 11,
                        "source_lines": 3,
                        "role_evidence": {},
                    },
                )
            )

        _annotate_structural_roles(document)

        self.assertTrue(all(block.role_score("toc") < 0.92 for block in document.blocks))
        self.assertTrue(all(block.role_score("toc_candidate") < 0.70 for block in document.blocks))

    def test_pdf_chapter_references_in_prose_are_not_chapter_boundaries(self):
        document = SourceDocument(
            source_type="pdf_structured",
            source_path="references.pdf",
            filename="references.pdf",
        )
        texts = [
            "Ordinary body narration establishes the document's normal typography and reading flow.",
            "Chapter 4 shifts its perspective by focusing on an important conflict.",
            "Book 1 results from the fact that the editor included this passage in the final text.",
            "Further ordinary narration follows the references and continues the same discussion at length.",
            "Chapter 9: Inferences are things that have happened in the cited discussion.",
        ]
        for index, text in enumerate(texts, start=1):
            document.blocks.append(
                SourceBlock(
                    block_id=f"reference:{index}",
                    text=text,
                    line_start=index,
                    line_end=index,
                    source_index=index,
                    page=1,
                    tag="p",
                    attributes={
                        "bbox": [72, 180 + index * 70, 430, 205 + index * 70],
                        "page_size": [500, 700],
                        "font_size": 8 if index == 5 else 11,
                        "source_lines": 1,
                        "role_evidence": {},
                    },
                )
            )

        _annotate_structural_roles(document)

        for block in document.blocks[1:3]:
            self.assertLess(block.role_score("deterministic_chapter"), 0.85)
        footnote_reference = document.blocks[4]
        self.assertGreaterEqual(footnote_reference.role_score("footnote"), 0.6)
        self.assertLess(footnote_reference.role_score("deterministic_chapter"), 0.85)

    def test_repeated_small_chapter_labels_keep_first_boundary_only(self):
        document = SourceDocument(
            source_type="pdf_structured",
            source_path="running-headers.pdf",
            filename="running-headers.pdf",
        )

        def add_block(page, suffix, text, y, font_size):
            index = len(document.blocks) + 1
            document.blocks.append(
                SourceBlock(
                    block_id=f"page-{page}:{suffix}",
                    text=text,
                    line_start=index,
                    line_end=index,
                    source_index=index,
                    page=page,
                    tag="p",
                    attributes={
                        "bbox": [72, y, 430, y + 20],
                        "page_size": [500, 700],
                        "font_size": font_size,
                        "source_lines": 1,
                        "role_evidence": {},
                    },
                )
            )

        add_block(1, "title", "Chapter 1", 70, 18)
        add_block(
            1,
            "body",
            "The actual chapter begins with substantial ordinary narration that establishes the body font.",
            130,
            11,
        )
        for page in range(2, 5):
            add_block(page, "header", "Chapter 18 \x08", 40, 11)
            add_block(
                page,
                "body",
                "Narration continues on this page with enough prose to represent an ordinary book page.",
                100,
                11,
            )
        add_block(20, "header", "Chapter 18 \x08", 40, 11)
        add_block(
            20,
            "body",
            "A later part restarts chapter numbering and must retain its first boundary.",
            100,
            11,
        )

        _annotate_structural_roles(document)
        actual_title = next(block for block in document.blocks if block.text == "Chapter 1")
        repeated_headers = [
            block for block in document.blocks if block.text.startswith("Chapter 18")
        ]

        self.assertGreaterEqual(actual_title.role_score("deterministic_chapter"), 0.85)
        self.assertLess(actual_title.role_score("repeated_marginal"), 0.95)
        self.assertGreaterEqual(repeated_headers[0].role_score("deterministic_chapter"), 0.85)
        self.assertLess(repeated_headers[0].role_score("repeated_marginal"), 0.95)
        self.assertTrue(
            all(block.role_score("repeated_marginal") >= 0.95 for block in repeated_headers[1:3])
        )
        self.assertTrue(
            all(block.role_score("deterministic_chapter") < 0.85 for block in repeated_headers[1:3])
        )
        self.assertGreaterEqual(repeated_headers[3].role_score("deterministic_chapter"), 0.85)
        self.assertLess(repeated_headers[3].role_score("repeated_marginal"), 0.95)

    def test_chapter_outline_entries_are_not_chapter_boundaries(self):
        document = SourceDocument(
            source_type="pdf_structured",
            source_path="outline.pdf",
            filename="outline.pdf",
        )
        for index, text in enumerate(
            [
                "Chapter 1: The Beginning",
                "Chapter 2: The Middle",
                "Chapter 3: The End",
                "The chapter-by-chapter outline explains the organization of the complete work.",
            ],
            start=1,
        ):
            document.blocks.append(
                SourceBlock(
                    block_id=f"outline:{index}",
                    text=text,
                    line_start=index,
                    line_end=index,
                    source_index=index,
                    page=1,
                    tag="p",
                    attributes={
                        "bbox": [72, 80 + index * 50, 430, 100 + index * 50],
                        "page_size": [500, 700],
                        "font_size": 11,
                        "source_lines": 1,
                        "role_evidence": {},
                    },
                )
            )

        _annotate_structural_roles(document)
        outline_entries = document.blocks[:3]

        self.assertTrue(
            all(block.role_score("chapter_outline") >= 0.95 for block in outline_entries)
        )
        self.assertTrue(
            all(block.role_score("deterministic_chapter") < 0.85 for block in outline_entries)
        )

    def test_large_contents_entries_do_not_make_the_heading_a_running_head(self):
        document = SourceDocument(
            source_type="pdf_structured",
            source_path="book.pdf",
            filename="book.pdf",
        )
        prose = "The wind turned in the night, and nobody in the harbour went out to sea."
        lines = [
            (1, "Contents", 90, 18),
            (1, "Chapter 1", 150, 16),
            (1, "Chapter 2", 190, 16),
            (2, "Chapter 1", 40, 11),
            *[(2, prose, 140 + row * 40, 11) for row in range(8)],
        ]
        for index, (page, text, y, size) in enumerate(lines, start=1):
            document.blocks.append(
                SourceBlock(
                    block_id=f"line:{index}",
                    text=text,
                    line_start=index,
                    line_end=index,
                    source_index=index,
                    page=page,
                    tag="p",
                    attributes={
                        "bbox": [72, y, 430, y + 20],
                        "page_size": [500, 700],
                        "font_size": size,
                        "source_lines": 1,
                        "role_evidence": {},
                    },
                )
            )

        _annotate_structural_roles(document)

        self.assertLess(document.blocks[3].role_score("repeated_marginal"), 0.95)

    def test_pdf_toc_boilerplate_and_roman_footnotes_are_safe_to_remove(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "front-matter.pdf")
            document = fitz.open()

            toc_page = document.new_page(width=500, height=700)
            toc_page.insert_text((72, 90), "Contents", fontsize=18)
            toc_page.insert_text((72, 140), "First Story 7", fontsize=11)
            toc_page.insert_text((72, 170), "Second Story 21", fontsize=11)

            continuation_page = document.new_page(width=500, height=700)
            continuation_page.insert_text((72, 90), "Third Story 43", fontsize=11)
            continuation_page.insert_text((72, 120), "Fourth Story 67", fontsize=11)

            copyright_page = document.new_page(width=500, height=700)
            copyright_page.insert_text((72, 90), "Copyright 2026 Example Press", fontsize=9)
            copyright_page.insert_text((72, 120), "All rights reserved.", fontsize=9)
            copyright_page.insert_text((72, 150), "ISBN 978-1-2345-6789-0", fontsize=9)

            body_page = document.new_page(width=500, height=700)
            body_page.insert_text((72, 90), "Chapter 1", fontsize=15)
            body_page.insert_text(
                (72, 140), "Narration continues here with ordinary body text.", fontsize=11
            )
            body_page.insert_text(
                (72, 620), "I A textual note for the printed edition.", fontsize=7
            )

            document.save(path)
            document.close()

            structured = build_source_document(path, pdf_config=PDFIngestionConfig(ocr_mode="off"))
            toc_blocks = [block for block in structured.blocks if block.page in {1, 2}]
            copyright_blocks = [block for block in structured.blocks if block.page == 3]
            note = next(
                block for block in structured.blocks if block.text.startswith("I A textual note")
            )

            self.assertTrue(all(block.role_score("toc") >= 0.92 for block in toc_blocks))
            self.assertTrue(
                all(block.role_score("boilerplate") >= 0.98 for block in copyright_blocks)
            )
            self.assertGreaterEqual(note.role_score("footnote"), 0.92)

            operations = propose_deterministic_operations(structured, remove_footnotes=True)
            deleted = {
                block_id
                for operation in operations
                if operation["op"] == "delete_blocks"
                for block_id in operation["block_ids"]
            }
            self.assertTrue({block.block_id for block in toc_blocks}.issubset(deleted))
            self.assertTrue({block.block_id for block in copyright_blocks}.issubset(deleted))
            self.assertIn(note.block_id, deleted)

    def test_pycroppdf_sidecar_is_preserved_in_document_provenance(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "cropped.pdf")
            document = fitz.open()
            page = document.new_page()
            page.insert_text((72, 72), "Narration.")
            document.save(path)
            document.close()
            sidecar = {
                "schema": "pycroppdf.provenance",
                "source": {"path": "original.pdf", "sha256": "a" * 64},
                "page_map": [{"output_page": 1, "original_page": 3}],
            }
            with open(f"{path}.pycroppdf.json", "w", encoding="utf-8") as file_handle:
                json.dump(sidecar, file_handle)

            structured = build_source_document(path, pdf_config=PDFIngestionConfig(ocr_mode="off"))

            self.assertEqual(
                structured.attributes["pycroppdf_provenance"]["page_map"][0]["original_page"],
                3,
            )

    def test_large_roman_heading_is_not_removed_as_page_number(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "roman-heading.pdf")
            document = fitz.open()
            page = document.new_page(width=500, height=700)
            page.insert_text((230, 80), "III", fontsize=24)
            page.insert_text((72, 130), "Ordinary body narration follows here.", fontsize=11)
            document.save(path)
            document.close()

            structured = build_source_document(path, pdf_config=PDFIngestionConfig(ocr_mode="off"))
            roman = next(block for block in structured.blocks if block.text == "III")

            self.assertLess(roman.role_score("page_number"), 0.98)


class PDFKeepsTextTests(unittest.TestCase):
    """The shape of a line alone must not delete text from a page."""

    TOP = (
        "The day had been a long one and the road ran on ahead of us",
        "past the mill and the low fields where the cattle stood.",
    )

    def _clean(self, draw, pages=1, **options):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "book.pdf")
            document = fitz.open()
            for index in range(pages):
                draw(document.new_page(width=420, height=595), index)
            document.save(path)
            document.close()
            structured = build_source_document(path, pdf_config=PDFIngestionConfig(ocr_mode="off"))
        operations = propose_deterministic_operations(structured, **options)
        cleaned = apply_cleaning_operations(
            structured, operations, trusted_operations=len(operations)
        )
        return cleaned.cleaned_text.split("\n\n")

    @staticmethod
    def _write(page, y, *lines, x=50, size=11.0):
        for number, line in enumerate(lines):
            page.insert_text((x, y + number * 13.5), line, fontsize=size)

    def test_an_article_keeps_its_first_page_beside_a_copyright_line(self):
        def draw(page, index):
            if index:
                self._write(page, 100, "Second page body.")
                return
            self._write(
                page,
                80,
                "Abstract. This study looks at how people read aloud and",
                "what they remember of it afterwards in daily life.",
            )
            self._write(
                page,
                200,
                "Introduction text that carries the argument of the paper",
                "and must be narrated in full to the listener.",
            )
            self._write(page, 520, "(c) The Author(s) 2021. All rights reserved.", size=8)
            self._write(page, 540, "12 Example Street", size=8)
            self._write(page, 560, "Published by Example Press. ISBN 978-0-00-000000-0", size=8)

        self.assertEqual(
            self._clean(draw, pages=2),
            [
                "Abstract. This study looks at how people read aloud and what they remember of it "
                "afterwards in daily life.",
                "Introduction text that carries the argument of the paper and must be narrated in full "
                "to the listener.",
                "Second page body.",
            ],
        )

    def test_an_introduction_may_tell_when_the_book_was_published(self):
        story = [
            "The novel was first published in 1911 by a small house in the north, after six "
            "others had refused it.",
            "It was the best thing he ever wrote, and he knew it.",
            "A second impression, printed in Leeds, sold rather better.",
        ]

        def draw(page, index):
            if index == 2:
                self._write(
                    page,
                    60,
                    "The novel was first published in 1911 by a small house in the",
                    "north, after six others had refused it.",
                )
                self._write(page, 150, story[1])
                self._write(page, 250, story[2])
            else:
                self._write(page, 100, *self.TOP)

        self.assertEqual(self._clean(draw, pages=4)[2:5], story)

    def test_a_contents_box_leaves_the_summary_below_it(self):
        def draw(page, index):
            if index:
                self._write(page, 100, "Second page body.")
                return
            self._write(page, 60, "Contents", size=13)
            self._write(page, 90, "1. Scope 2", "2. Method 2")
            self._write(
                page,
                220,
                "This report opens with a summary that the listener needs",
                "to hear before anything else is said about the work.",
            )

        self.assertEqual(
            self._clean(draw, pages=2),
            [
                "This report opens with a summary that the listener needs to hear before anything else "
                "is said about the work.",
                "Second page body.",
            ],
        )

    def test_a_contents_page_with_spaced_dots_still_goes(self):
        def draw(page, index):
            if index == 2:
                self._write(page, 100, *self.TOP)
                return
            if index == 0:
                self._write(page, 60, "Contents", size=13)
            for number, title in enumerate(
                ("The Mill", "The River and the Long Road", "The House")
            ):
                self._write(
                    page,
                    100 + number * 40,
                    f"{title} {'. ' * 40}{index * 10 + number + 101}",
                    size=8,
                )

        self.assertEqual(self._clean(draw, pages=3), [" ".join(self.TOP)])

    def test_a_speaker_on_top_of_two_pages_is_no_running_header(self):
        def draw(page, index):
            self._write(page, 50, "HAMLET")
            self._write(
                page,
                72,
                f"Speech number {index} begins here and goes on for a little while",
                "so that the page has some real text on it to read.",
            )

        self.assertEqual(self._clean(draw, pages=2)[::2], ["HAMLET", "HAMLET"])

    def test_a_speaker_who_returns_on_a_few_pages_is_no_running_header(self):
        def draw(page, index):
            if index in {1, 6, 11, 15}:
                self._write(page, 50, "HAMLET")
            self._write(page, 72, *self.TOP)

        self.assertEqual(self._clean(draw, pages=20).count("HAMLET"), 4)

    def test_a_book_title_on_some_pages_in_body_type_still_goes(self):
        def draw(page, index):
            if index % 4 == 0:
                self._write(page, 40, "naoroji: pioneer of indian nationalism")
            self._write(page, 100, *self.TOP)

        self.assertEqual(self._clean(draw, pages=20), [" ".join(self.TOP)] * 20)

    def test_a_long_copyright_page_still_goes_as_a_whole(self):
        def draw(page, index):
            if index:
                self._write(page, 100, *self.TOP)
                return
            self._write(page, 60, "ISBN 978-0-00-000000-0")
            self._write(
                page,
                100,
                "This work is subject to copyright. All rights are solely and",
                "exclusively licensed by the Publisher, whether the whole or part",
                "of the material is concerned, specifically the rights of",
                "translation, recitation and broadcasting.",
            )
            self._write(page, 220, "Copyright 2021 by the Author, Example City")

        self.assertEqual(self._clean(draw, pages=2), [" ".join(self.TOP)])

    def test_a_passage_that_breaks_off_on_a_front_page_stays(self):
        passage = [
            "She had carried the small brown case across the whole city and",
            "still had not told anyone what was in it, because the man at the",
            "station had asked her not to and because she",
        ]

        def draw(page, index):
            if index:
                self._write(page, 100, *self.TOP)
                return
            self._write(page, 60, "ISBN 978-0-00-000000-0")
            self._write(page, 90, "Copyright 2021 by the Author, Example City")
            self._write(page, 200, *passage)

        self.assertIn(" ".join(passage), " ".join(self._clean(draw, pages=2)))

    def test_chapter_numerals_and_short_words_in_the_margin_stay(self):
        lines = ["II", "did", "7", "mill"]

        def draw(page, index):
            self._write(page, 70, lines[index], x=200, size=12)
            self._write(page, 150, *self.TOP)
            self._write(page, 570, str(index + 31), x=200, size=11)

        cleaned = self._clean(draw, pages=4)
        self.assertEqual(cleaned[::2], lines)
        self.assertEqual(len(cleaned), 8)

    def test_headers_in_body_type_and_roman_page_numbers_still_go(self):
        titles = ["THE RIVER", "THE MILL", "THE ROAD", "THE HOUSE", "THE LETTER"]
        numerals = ["iii", "iv", "v", "vi", "vii"]

        def draw(page, index):
            self._write(page, 40, titles[index])
            self._write(page, 100, *self.TOP)
            self._write(page, 570, numerals[index], x=200)

        self.assertEqual(self._clean(draw, pages=5), [" ".join(self.TOP)] * 5)

    def test_the_first_running_head_after_a_chapter_heading_goes_like_the_others(self):
        def draw(page, index):
            if index in (0, 5):
                self._write(page, 120, "STAVE ONE" if index == 0 else "STAVE TWO", x=120, size=17)
                self._write(
                    page, 150, "MARLEY'S GHOST" if index == 0 else "The First Visitor", x=120
                )
                self._write(page, 200, *self.TOP)
                return
            if index % 2 == 0:
                self._write(page, 36, "STAVE ONE" if index < 5 else "STAVE TWO", x=150, size=8.5)
            self._write(page, 80, *self.TOP)

        cleaned = self._clean(draw, pages=10)
        titles = [line for line in cleaned if "STAVE" in line]
        self.assertEqual(titles, ["[[Chapter]]STAVE ONE", "[[Chapter]]STAVE TWO"])
        self.assertEqual(cleaned[:2], ["[[Chapter]]STAVE ONE", "MARLEY'S GHOST"])

    def test_only_a_bare_label_above_a_smaller_line_opens_a_chapter(self):
        for title, opens in (
            ("Chapter One", True),
            ("STAVE II.", True),
            ("Conclusion", True),
            ("Inhoud", False),
            ("Appendix A - Work Log 03 / 24", False),
            ("The Last Boat", False),
        ):

            def draw(page, _index, title=title):
                self._write(page, 90, title, size=17)
                self._write(page, 118, "The Old House", size=12)
                self._write(page, 170, *self.TOP)

            with self.subTest(title=title):
                self.assertEqual(self._clean(draw)[0].startswith("[[Chapter]]"), opens)

    def test_a_small_chapter_heading_after_a_list_of_chapters_stays(self):
        def draw(page, index):
            if index == 0:
                for number in range(1, 4):
                    self._write(page, 80 + number * 60, f"Chapter {number}", x=150, size=16)
                return
            self._write(page, 60, f"Chapter {index}", x=150, size=11)
            self._write(page, 120, *self.TOP)

        cleaned = self._clean(draw, pages=4)
        for number in range(1, 4):
            self.assertIn(f"[[Chapter]]Chapter {number}", cleaned)

    def test_a_centred_rule_between_two_scenes_starts_no_footnotes(self):
        second = "The second scene begins in the morning when the post came."

        def draw(page, _index):
            self._write(page, 100, *self.TOP)
            page.draw_line((168, 330), (252, 330), width=0.5)
            self._write(page, 360, second)

        self.assertEqual(self._clean(draw, remove_footnotes=True), [" ".join(self.TOP), second])

    def test_an_ornament_below_a_large_heading_starts_no_footnotes(self):
        opening = "It had rained since the morning when the post came."

        def draw(page, index):
            if index:
                self._write(page, 100, *self.TOP)
                return
            self._write(page, 200, "The Letter", size=24)
            page.draw_line((168, 330), (252, 330), width=0.5)
            self._write(page, 360, opening, size=12)

        self.assertIn(opening, self._clean(draw, pages=4, remove_footnotes=True))

    def test_notes_below_a_rule_go_when_asked(self):
        for note, size in (
            ("A note in smaller type.", 8.5),
            ("1 A note in body type.", 11),
            ("ii This note explains the word.", 11),
        ):
            with self.subTest(note=note):

                def draw(page, _index, note=note, size=size):
                    self._write(page, 100, *self.TOP)
                    page.draw_line((50, 480), (130, 480), width=0.5)
                    self._write(page, 500, note, size=size)

                self.assertEqual(self._clean(draw, remove_footnotes=True), [" ".join(self.TOP)])

    def test_a_first_person_paragraph_runs_on_over_the_page_break(self):
        for word in ("I", "We", "Did he say he"):
            with self.subTest(word=word):

                def draw(page, index, word=word):
                    if index == 0:
                        self._write(page, 100, *self.TOP)
                        self._write(
                            page,
                            470,
                            f"{word} walked on through the long and narrow streets",
                            "until the lamps were lit and the shops had shut their",
                            "doors, and still could not decide whether to go back to the",
                        )
                    else:
                        self._write(
                            page,
                            60,
                            "house where the letters lay or to take the last train and",
                            "never see it again.",
                        )

                self.assertEqual(
                    self._clean(draw, pages=2)[1:],
                    [
                        f"{word} walked on through the long and narrow streets until the lamps were lit "
                        "and the shops had shut their doors, and still could not decide whether to go "
                        "back to the house where the letters lay or to take the last train and never see "
                        "it again.",
                    ],
                )

    def test_a_small_paragraph_that_begins_with_i_is_not_removed_as_a_note(self):
        letter = "I walked home and said nothing of it to anybody there."

        def draw(page, _index):
            self._write(page, 100, *self.TOP)
            self._write(page, 500, letter, size=9.5)

        self.assertEqual(self._clean(draw, remove_footnotes=True), [" ".join(self.TOP), letter])


class PDFIngestionCacheTests(unittest.TestCase):
    def _write_native_pdf(self, path: Path) -> None:
        document = fitz.open()
        try:
            page = document.new_page(width=500, height=700)
            page.insert_text((72, 130), "Native narration remains identical across cache reads.")
            document.save(path)
        finally:
            document.close()

    def _fingerprint(self, path: Path) -> tuple[int, int, str]:
        stat = path.stat()
        return stat.st_size, stat.st_mtime_ns, hashlib.sha256(path.read_bytes()).hexdigest()

    def _sidecar(self, path: Path, original_page: int = 3) -> Path:
        sidecar = Path(f"{path}.pycroppdf.json")
        sidecar.write_text(
            json.dumps(
                {
                    "schema": "pycroppdf.provenance",
                    "source": {"path": "original.pdf", "sha256": "a" * 64},
                    "page_map": [{"output_page": 1, "original_page": original_page}],
                }
            ),
            encoding="utf-8",
        )
        return sidecar

    def _ingest(
        self,
        path: Path,
        cache_dir: Path,
        *,
        use_cache: bool = True,
        messages: list[str] | None = None,
    ) -> SourceDocument:
        return build_source_document(
            str(path),
            pdf_config=PDFIngestionConfig(ocr_mode="off", use_cache=use_cache),
            artifact_dir=str(cache_dir),
            progress_callback=messages.append if messages is not None else None,
        )

    def _rows(self, document: SourceDocument) -> list[tuple[str, int | None, str]]:
        return [(block.block_id, block.page, block.text) for block in document.blocks]

    def _observe(self, case: str, **documents: SourceDocument) -> None:
        print(
            "PDF_CACHE_OBSERVATION "
            + json.dumps(
                {
                    "case": case,
                    "documents": {
                        name: {
                            "source_path": document.source_path,
                            "filename": document.filename,
                            "metadata_candidates": document.metadata_candidates,
                            "provenance": document.attributes.get("pycroppdf_provenance"),
                            "warnings": document.warnings,
                            "blocks": self._rows(document),
                        }
                        for name, document in documents.items()
                    },
                },
                sort_keys=True,
            )
        )

    def test_identical_copy_uses_current_source_path_filename_and_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source_a = root / "Alpha_Author_2020_Original_Title.pdf"
            source_b = root / "Beta_Author_2025_Alternate_Title.pdf"
            self._write_native_pdf(source_a)
            original_bytes = source_a.read_bytes()
            shutil.copy2(source_a, source_b)
            fingerprint = self._fingerprint(source_a)
            self.assertEqual(fingerprint, self._fingerprint(source_b))
            self.assertEqual(original_bytes, source_b.read_bytes())

            warm = self._ingest(source_a, root / "shared-cache")
            reused = self._ingest(source_b, root / "shared-cache")
            fresh = self._ingest(source_b, root / "fresh-b-cache", use_cache=False)
            self._observe("identical_copy", warm=warm, reused=reused, fresh=fresh)

            self.assertEqual(original_bytes, source_a.read_bytes())
            self.assertEqual(original_bytes, source_b.read_bytes())
            self.assertEqual(fingerprint, self._fingerprint(source_a))
            self.assertEqual(fingerprint, self._fingerprint(source_b))
            self.assertEqual(self._rows(warm), self._rows(reused))
            self.assertEqual(self._rows(fresh), self._rows(reused))
            fresh_source_path = Path(fresh.source_path)
            self.assertTrue(fresh_source_path.is_absolute())
            self.assertEqual(fresh_source_path.resolve(), source_b.resolve())
            self.assertEqual(source_b.name, fresh.filename)
            self.assertNotEqual(warm.metadata_candidates, fresh.metadata_candidates)
            reused_source_path = Path(reused.source_path)
            self.assertTrue(reused_source_path.is_absolute())
            self.assertEqual(reused_source_path.resolve(), source_b.resolve())
            self.assertEqual(source_b.name, reused.filename)
            self.assertEqual(fresh.metadata_candidates, reused.metadata_candidates)

    def test_changed_sidecar_uses_current_provenance(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "cropped.pdf"
            self._write_native_pdf(source)
            self._sidecar(source)
            original_bytes = source.read_bytes()
            fingerprint = self._fingerprint(source)
            warm = self._ingest(source, root / "shared-cache")
            self._sidecar(source, original_page=7)

            reused = self._ingest(source, root / "shared-cache")
            fresh = self._ingest(source, root / "fresh-cache", use_cache=False)
            self._observe("changed_sidecar", warm=warm, reused=reused, fresh=fresh)

            self.assertEqual(original_bytes, source.read_bytes())
            self.assertEqual(fingerprint, self._fingerprint(source))
            self.assertEqual(self._rows(warm), self._rows(reused))
            self.assertEqual(self._rows(fresh), self._rows(reused))
            self.assertEqual(
                7, fresh.attributes["pycroppdf_provenance"]["page_map"][0]["original_page"]
            )
            self.assertEqual(
                fresh.attributes["pycroppdf_provenance"],
                reused.attributes.get("pycroppdf_provenance"),
            )

    def test_added_sidecar_uses_current_provenance(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "cropped.pdf"
            self._write_native_pdf(source)
            original_bytes = source.read_bytes()
            fingerprint = self._fingerprint(source)
            warm = self._ingest(source, root / "shared-cache")
            self.assertNotIn("pycroppdf_provenance", warm.attributes)
            self._sidecar(source)

            reused = self._ingest(source, root / "shared-cache")
            fresh = self._ingest(source, root / "fresh-cache", use_cache=False)
            self._observe("added_sidecar", warm=warm, reused=reused, fresh=fresh)

            self.assertEqual(original_bytes, source.read_bytes())
            self.assertEqual(fingerprint, self._fingerprint(source))
            self.assertEqual(self._rows(warm), self._rows(reused))
            self.assertEqual(self._rows(fresh), self._rows(reused))
            self.assertIn("pycroppdf_provenance", fresh.attributes)
            self.assertEqual(
                fresh.attributes["pycroppdf_provenance"],
                reused.attributes.get("pycroppdf_provenance"),
            )

    def test_removed_sidecar_does_not_retain_provenance(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "cropped.pdf"
            self._write_native_pdf(source)
            sidecar = self._sidecar(source)
            original_bytes = source.read_bytes()
            fingerprint = self._fingerprint(source)
            warm = self._ingest(source, root / "shared-cache")
            self.assertIn("pycroppdf_provenance", warm.attributes)
            sidecar.unlink()

            reused = self._ingest(source, root / "shared-cache")
            fresh = self._ingest(source, root / "fresh-cache", use_cache=False)
            self._observe("removed_sidecar", warm=warm, reused=reused, fresh=fresh)

            self.assertEqual(original_bytes, source.read_bytes())
            self.assertEqual(fingerprint, self._fingerprint(source))
            self.assertEqual(self._rows(warm), self._rows(reused))
            self.assertEqual(self._rows(fresh), self._rows(reused))
            self.assertNotIn("pycroppdf_provenance", fresh.attributes)
            self.assertNotIn("pycroppdf_provenance", reused.attributes)

    def test_malformed_sidecar_reports_current_warning_without_old_provenance(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "cropped.pdf"
            self._write_native_pdf(source)
            sidecar = self._sidecar(source)
            original_bytes = source.read_bytes()
            fingerprint = self._fingerprint(source)
            warm = self._ingest(source, root / "shared-cache")
            sidecar.write_text('{"schema":', encoding="utf-8")

            reused = self._ingest(source, root / "shared-cache")
            fresh = self._ingest(source, root / "fresh-cache", use_cache=False)
            self._observe("malformed_sidecar", warm=warm, reused=reused, fresh=fresh)

            self.assertEqual(original_bytes, source.read_bytes())
            self.assertEqual(fingerprint, self._fingerprint(source))
            self.assertEqual(self._rows(warm), self._rows(reused))
            self.assertEqual(self._rows(fresh), self._rows(reused))
            self.assertNotIn("pycroppdf_provenance", fresh.attributes)
            warning_prefix = "Could not read PyCropPDF provenance manifest:"
            self.assertTrue(any(warning.startswith(warning_prefix) for warning in fresh.warnings))
            self.assertNotIn("pycroppdf_provenance", reused.attributes)
            self.assertEqual(fresh.warnings, reused.warnings)

    def test_unchanged_source_and_sidecar_reuse_complete_cached_document(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "cropped.pdf"
            self._write_native_pdf(source)
            sidecar = self._sidecar(source)
            original_bytes = source.read_bytes()
            original_sidecar_bytes = sidecar.read_bytes()
            fingerprint = self._fingerprint(source)
            cache_dir = root / "shared-cache"
            warm = self._ingest(source, cache_dir)
            messages: list[str] = []
            reused = self._ingest(source, cache_dir, messages=messages)
            repeat_messages: list[str] = []
            repeated = self._ingest(source, cache_dir, messages=repeat_messages)
            self._observe("unchanged_control", warm=warm, reused=reused, repeated=repeated)
            print("PDF_CACHE_HIT_MESSAGES " + json.dumps([messages, repeat_messages]))

            self.assertEqual(original_bytes, source.read_bytes())
            self.assertEqual(original_sidecar_bytes, sidecar.read_bytes())
            self.assertEqual(fingerprint, self._fingerprint(source))
            self.assertTrue((cache_dir / "source_document.json").is_file())
            self.assertIn("Using cached structured PDF ingestion.", messages)
            self.assertIn("Using cached structured PDF ingestion.", repeat_messages)
            self.assertEqual(warm.to_dict(), reused.to_dict())
            self.assertEqual(warm.to_dict(), repeated.to_dict())

    def _assert_malformed_cache_rebuilt(
        self,
        bad_value: list[object] | int | str | None,
        *,
        bad_ingestion: bool = False,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "cropped.pdf"
            self._write_native_pdf(source)
            sidecar = self._sidecar(source)
            original_bytes = source.read_bytes()
            original_sidecar_bytes = sidecar.read_bytes()
            fingerprint = self._fingerprint(source)
            cache_dir = root / "warm-cache"
            warm = self._ingest(source, cache_dir)
            fresh = self._ingest(source, root / "fresh-cache")
            self.assertEqual(warm.to_dict(), fresh.to_dict())

            if bad_ingestion:
                payload = warm.to_dict()
                payload["attributes"]["pdf_ingestion"] = bad_value
            else:
                payload = bad_value
            cache_path = cache_dir / "source_document.json"
            cache_path.write_text(json.dumps(payload), encoding="utf-8")
            stored = json.loads(cache_path.read_text(encoding="utf-8"))
            shape = stored["attributes"]["pdf_ingestion"] if bad_ingestion else stored
            self.assertEqual(bad_value, shape)
            self.assertIs(type(bad_value), type(shape))
            self.assertEqual(original_bytes, source.read_bytes())
            self.assertEqual(fingerprint, self._fingerprint(source))

            repaired = self._ingest(source, cache_dir)

            self.assertEqual(original_bytes, source.read_bytes())
            self.assertEqual(original_sidecar_bytes, sidecar.read_bytes())
            self.assertEqual(fingerprint, self._fingerprint(source))
            repaired_source_path = Path(repaired.source_path)
            self.assertTrue(repaired_source_path.is_absolute())
            self.assertEqual(repaired_source_path.resolve(), source.resolve())
            self.assertEqual(source.name, repaired.filename)
            self.assertEqual(
                fresh.attributes["pycroppdf_provenance"],
                repaired.attributes["pycroppdf_provenance"],
            )
            self.assertEqual(fresh.warnings, repaired.warnings)
            self.assertEqual(self._rows(fresh), self._rows(repaired))
            self.assertEqual(fresh.to_dict(), repaired.to_dict())
            self.assertEqual(repaired.to_dict(), json.loads(cache_path.read_text(encoding="utf-8")))

            messages: list[str] = []
            reused = self._ingest(source, cache_dir, messages=messages)
            self.assertIn("Using cached structured PDF ingestion.", messages)
            self.assertEqual(repaired.to_dict(), reused.to_dict())
            self.assertEqual(original_bytes, source.read_bytes())
            self.assertEqual(original_sidecar_bytes, sidecar.read_bytes())
            self.assertEqual(fingerprint, self._fingerprint(source))

    def test_list_cache_root_is_rebuilt(self) -> None:
        self._assert_malformed_cache_rebuilt([])

    def test_integer_cache_root_is_rebuilt(self) -> None:
        self._assert_malformed_cache_rebuilt(7)

    def test_null_cache_root_is_rebuilt(self) -> None:
        self._assert_malformed_cache_rebuilt(None)

    def test_string_cache_root_is_rebuilt(self) -> None:
        self._assert_malformed_cache_rebuilt("bad-cache-root")

    def test_list_ingestion_metadata_is_rebuilt(self) -> None:
        self._assert_malformed_cache_rebuilt([], bad_ingestion=True)

    def test_integer_ingestion_metadata_is_rebuilt(self) -> None:
        self._assert_malformed_cache_rebuilt(7, bad_ingestion=True)

    def test_null_ingestion_metadata_is_rebuilt(self) -> None:
        self._assert_malformed_cache_rebuilt(None, bad_ingestion=True)

    def test_string_ingestion_metadata_is_rebuilt(self) -> None:
        self._assert_malformed_cache_rebuilt("bad-ingestion", bad_ingestion=True)


class RecognitionAndRomanNotesTests(unittest.TestCase):
    def test_recognition_that_was_asked_for_wins_over_longer_hidden_text(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "title.pdf")
            document = fitz.open()
            page = document.new_page()
            page.insert_text((72, 100), "Old hidden title from a prior edition of this book")
            page.insert_image(
                fitz.Rect(0, 0, 595, 842),
                pixmap=fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 20, 20), False),
            )
            document.save(path)
            document.close()
            engine = _FakeOCREngine()
            forced = build_pdf_source_document(
                path, config=PDFIngestionConfig(ocr_mode="force"), ocr_engine=engine
            )
        text = forced.plain_text()
        self.assertNotIn("Old hidden title", text)
        self.assertTrue(text)

    def test_long_roman_notes_and_names_that_look_like_numerals(self):
        from pandrator.logic.source_cleaning.pdf_structure import _has_roman_note_marker

        self.assertTrue(_has_roman_note_marker("ii This note explains " + "more " * 60, 0.77))
        self.assertTrue(_has_roman_note_marker("I This note is short.", 0.77))
        for text in ("I walked on.", "Li Wei said nothing.", "ii Body text."):
            self.assertFalse(_has_roman_note_marker(text, 1.0 if text.startswith("ii") else 0.77))


class SourceWithoutTextTests(unittest.TestCase):
    """A source that gives no text is an error with a reason, through ``clean_source``."""

    def setUp(self):
        from pandrator.web.db.database import Database
        from pandrator.web.sessions.sessions import SessionService
        from pandrator.web.workflow.workflow_handlers import WorkflowHandlers
        from tests.web_test_support import prepare_web_test_data_root

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.paths = prepare_web_test_data_root(directory.name)
        self.database = Database(self.paths.database)
        self.addCleanup(self.database.dispose)
        self.handlers = WorkflowHandlers(self.database, self.paths)
        self.project = SessionService(self.database).create("Scan")
        self.project_dir = self.paths.sessions / self.project.storage_key
        self.project_dir.mkdir()

    def _register(self, path):
        from pandrator.web.artifacts.artifacts import ArtifactService

        return ArtifactService(self.database, self.paths).register(
            path, kind="source", role="upload", session_id=self.project.id
        )

    def _clean(self, source, **settings):
        result = self.handlers.clean_source(
            {
                "session_id": self.project.id,
                "source_artifact_id": source.id,
                "settings": settings,
            },
            lambda *_args: None,
            threading.Event(),
        )
        text = self.paths.managed_path(result["path"]).read_text(encoding="utf-8")
        return text, result["report"]

    def _scan(self, *, text_page=False, pages=1):
        path = self.paths.uploads / "scan.pdf"
        with fitz.open() as pdf:
            picture = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 60, 80))
            picture.clear_with(200)
            for _index in range(pages):
                page = pdf.new_page()
                page.insert_image(page.rect, pixmap=picture)
            if text_page:
                pdf.new_page().insert_text(
                    (72, 110), "A printed page with a text layer of its own."
                )
            pdf.save(path)
        return self._register(path)

    def _without_ocr(self):
        error = ModuleNotFoundError("No module named 'paddleocr'", name="paddleocr")
        return patch(
            "pandrator.logic.source_cleaning.pdf_adapter.importlib.import_module", side_effect=error
        )

    def _with_ocr(self):
        return patch(
            "pandrator.logic.source_cleaning.pdf_adapter.PaddleOCRMediumEngine.recognize",
            side_effect=_FakeOCREngine().recognize,
        )

    def test_a_scan_without_ocr_fails_and_works_once_ocr_is_there(self):
        source = self._scan()
        with (
            self._without_ocr(),
            self.assertRaisesRegex(
                ValueError,
                r"text recognition \(OCR\) is not installed\. Install Text recognition in the Manager, "
                "under Local components",
            ),
        ):
            self._clean(source)
        with self._with_ocr() as recognize:
            text, _report = self._clean(source)
            self.assertIn("OCR narration begins here.", text)
            recognize.assert_called_once()
            # What worked is remembered.
            self._clean(source)
            recognize.assert_called_once()

    def test_pages_that_were_not_read_stay_known_with_the_text(self):
        from pandrator.web.db.models import Artifact

        def told():
            with self.database.session() as session:
                texts = session.query(Artifact).filter_by(role="clean_text")
                newest = texts.order_by(Artifact.created_at.desc()).first()
                return newest.metadata_json.get("source_warnings")

        source = self._scan(text_page=True)
        with self._without_ocr():
            text, report = self._clean(source)
        self.assertIn("A printed page", text)
        (warning,) = told()
        self.assertIn("left as they are: 1. Install Text recognition", warning)
        self.assertIn(warning, report["warnings"])
        with self._with_ocr():
            self._clean(source)
        self.assertIsNone(told())

    def test_a_failed_recognition_is_named_and_tried_again(self):
        source = self._scan()
        with (
            patch(
                "pandrator.logic.source_cleaning.pdf_adapter.PaddleOCRMediumEngine.recognize",
                side_effect=OSError("the models could not be downloaded"),
            ),
            self.assertRaisesRegex(ValueError, "the models could not be downloaded"),
        ):
            self._clean(source)
        with self._with_ocr():
            self.assertIn("OCR narration begins here.", self._clean(source)[0])

    def test_running_heads_and_page_numbers_are_listed_apart(self):
        path = self.paths.uploads / "heads.pdf"
        document = fitz.open()
        for number in range(1, 9):
            page = document.new_page(width=420, height=595)
            page.insert_text((150, 30), "THE LAST BOAT", fontsize=8)
            for row in range(8):
                page.insert_text(
                    (50, 90 + row * 15), f"On day {number}{row} the boat was late.", fontsize=11
                )
            page.insert_text((205, 575), str(number), fontsize=9)
        document.save(path)
        document.close()
        _text, report = self._clean(self._register(path))
        self.assertEqual(report["left_out_counts"], {"running_head": 8, "page_number": 8})

    def test_a_switched_off_recognition_is_named(self):
        with self.assertRaisesRegex(ValueError, "switched off"):
            self._clean(self._scan(), pdf_ocr_mode="off")

    def test_pages_that_recognition_left_out_are_counted(self):
        path = self.paths.uploads / "mixed.pdf"
        document = fitz.open()
        document.new_page()
        document.new_page().insert_image(
            fitz.Rect(0, 0, 595, 842),
            pixmap=fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 20, 20), False),
        )
        document.save(path)
        document.close()
        nothing = patch(
            "pandrator.logic.source_cleaning.pdf_adapter.PaddleOCRMediumEngine.recognize",
            return_value=([], {"engine": "fake"}),
        )
        with nothing, self.assertRaisesRegex(ValueError, "left out 1 of 2 pages.*to always"):
            self._clean(self._register(path))

    def test_recognition_that_was_not_tried_is_named(self):
        path = self.paths.uploads / "blank.pdf"
        document = fitz.open()
        document.new_page()
        document.save(path)
        document.close()
        with (
            self._with_ocr() as recognize,
            self.assertRaisesRegex(
                ValueError, r"did not try text recognition \(OCR\)\. Set PDF OCR to always"
            ),
        ):
            self._clean(self._register(path))
        recognize.assert_not_called()

    def test_pages_that_were_not_read_are_in_the_report(self):
        source = self._scan(text_page=True, pages=3)
        with self._without_ocr() as load:
            text, report = self._clean(source)
        self.assertEqual(text, "A printed page with a text layer of its own.")
        load.assert_called_once_with("paddleocr")
        self.assertEqual(len(report["warnings"]), 1)
        self.assertIn("not installed", report["warnings"][0])
        self.assertIn("1, 2, 3", report["warnings"][0])
        self.assertIn(
            "Install Text recognition in the Manager, under Local components.",
            report["warnings"][0],
        )

    def test_a_printed_book_with_blank_and_short_pages_asks_for_no_ocr(self):
        path = self.paths.uploads / "book.pdf"
        with fitz.open() as pdf:
            pdf.new_page()
            pdf.new_page().insert_text((72, 200), "For Anna")
            pdf.new_page().insert_text(
                (72, 110), "The first page of the book has enough text on it."
            )
            pdf.save(path)
        with self._with_ocr() as recognize:
            text, report = self._clean(self._register(path))
        recognize.assert_not_called()
        self.assertEqual(text, "For Anna\n\nThe first page of the book has enough text on it.")
        self.assertNotIn("warnings", report)

    def test_short_text_beside_a_picture_survives_an_ocr_that_finds_less(self):
        path = self.paths.uploads / "part.pdf"
        with fitz.open() as pdf:
            page = pdf.new_page()
            page.draw_line((72, 220), (200, 220))
            page.insert_text((72, 200), "Part One: The River")
            pdf.save(path)
        source = self._register(path)
        for found in ([], [{"text": "Part", "bbox": [72, 190, 90, 202], "font_size": 11}]):
            with (
                self.subTest(found=found),
                patch(
                    "pandrator.logic.source_cleaning.pdf_adapter.PaddleOCRMediumEngine.recognize",
                    return_value=(found, {"engine": "fake"}),
                ) as recognize,
            ):
                text, _report = self._clean(source, pdf_ocr_dpi=200 + len(found))
                recognize.assert_called_once()
                self.assertIn("Part One: The River", text)

    def test_an_empty_text_file_fails_with_a_reason(self):
        path = self.paths.uploads / "empty.txt"
        path.write_text(" \n\n", encoding="utf-8")
        source = self._register(path)
        for settings in ({}, {"agentic": True}):
            with (
                self.subTest(settings=settings),
                self.assertRaisesRegex(ValueError, r"empty\.txt holds no text"),
            ):
                self._clean(source, **settings)

    def test_rules_that_remove_everything_are_named(self):
        path = self.paths.uploads / "words.pdf"
        document = fitz.open()
        document.new_page().insert_text((72, 100), "Only this line is in the book.")
        document.save(path)
        document.close()

        def everything(document, **_options):
            return [
                {"op": "delete_blocks", "block_ids": [block.block_id for block in document.blocks]}
            ]

        with (
            patch(
                "pandrator.logic.source_cleaning.propose_deterministic_operations",
                side_effect=everything,
            ),
            self.assertRaisesRegex(ValueError, "removed all the text of words.pdf"),
        ):
            self._clean(self._register(path))

    def test_a_model_may_not_remove_everything_and_its_audit_is_kept(self):
        from pandrator.logic.source_cleaning.models import PipelineResult

        path = self.paths.uploads / "book.txt"
        path.write_text("Chapter One\n\nA beginning.", encoding="utf-8")
        source = self._register(path)

        def remove_all(document, **_options):
            return PipelineResult(
                all_operations=[
                    {
                        "op": "delete_blocks",
                        "block_ids": [block.block_id for block in document.blocks],
                        "reason": "all of it",
                        "confidence": 1.0,
                    }
                ]
            )

        with (
            patch(
                "pandrator.web.providers.provider_settings.build_llm_settings",
                return_value=(None, "openai/test"),
            ),
            patch("pandrator.logic.source_cleaning.run_cleaning_pipeline", side_effect=remove_all),
        ):
            text = self._clean(source, agentic=True)[0]
        self.assertIn("A beginning.", text)
        self.assertTrue(any((self.project_dir / "source_cleaning").iterdir()))


class PDFParagraphReflowTests(unittest.TestCase):
    """Paragraphs must not break at a wrapped year, a 'Note' sentence or a page."""

    def _clean(self, pages, *, width=420, height=595):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "cases.pdf")
            pdf = fitz.open()
            for draw in pages:
                draw(pdf.new_page(width=width, height=height))
            pdf.save(path)
            pdf.close()
            document = build_source_document(
                path, pdf_config=PDFIngestionConfig(ocr_mode="off", use_cache=False)
            )
            operations = propose_deterministic_operations(document)
            from tests.left_out_assertions import (
                assert_before_matches_cleaned_text,
                assert_each_goes_back_to_its_own_place,
                assert_words_accounted_for,
            )

            result = apply_cleaning_operations(document, operations)
            source = document.plain_text()
            assert_words_accounted_for(source, result.cleaned_text, result.left_out)
            assert_before_matches_cleaned_text(result.cleaned_text, result.left_out)
            assert_each_goes_back_to_its_own_place(source, result.cleaned_text, result.left_out)
            return result.cleaned_text

    def test_a_line_wrapping_onto_a_year_stays_in_its_paragraph(self):
        def draw(page):
            for index, line in enumerate(
                [
                    "The town was rebuilt slowly after the great fire, and by",
                    "1914 nobody remembered the old market square or the",
                    "names of the families who had traded there for years.",
                ]
            ):
                page.insert_text((50, 150 + index * 13.5), line, fontsize=11)

        text = self._clean([draw])
        self.assertIn(
            "The town was rebuilt slowly after the great fire, and by 1914 nobody "
            "remembered the old market square or the names of the families who had "
            "traded there for years.",
            text,
        )

    def test_a_chapter_heading_is_not_joined_to_its_first_sentence(self):
        def draw(page):
            page.insert_text((50, 150), "CHAPTER I: THE LONG ROAD HOME", fontsize=11)
            page.insert_text((50, 163.5), "He arrived at dawn.", fontsize=11)

        paragraphs = self._clean([draw]).split("\n\n")

        self.assertIn("He arrived at dawn.", paragraphs)

    def test_note_the_time_does_not_stop_page_reflow(self):
        def draw_first(page):
            page.insert_text((50, 100), "Note the time, she said.", fontsize=11)

        def draw_second(page):
            for index, line in enumerate(
                [
                    "He kept on walking through the long and narrow streets of the",
                    "old town until the lamps were lit and he still could not",
                ]
            ):
                page.insert_text((50, 480 + index * 13.5), line, fontsize=11)

        def draw_third(page):
            for index, line in enumerate(
                [
                    "decide whether to go back to the house where he was born",
                    "or to take the last train and never see it again.",
                ]
            ):
                page.insert_text((50, 100 + index * 13.5), line, fontsize=11)

        with_note = self._clean([draw_first, draw_second, draw_third])
        self.assertIn(
            "and he still could not decide whether to go back to the house",
            with_note,
        )

    def test_soft_hyphens_and_cyrillic_greek_and_capital_letters_join_correctly(self):
        from pandrator.logic.source_cleaning.pdf_native_layout import _join_lines

        self.assertEqual(_join_lines([{"text": "сло-"}, {"text": "во"}]), "слово")
        self.assertEqual(_join_lines([{"text": "λέ-"}, {"text": "ξη"}]), "λέξη")
        self.assertEqual(_join_lines([{"text": "exam\u00ad"}, {"text": "ple"}]), "example")
        self.assertEqual(_join_lines([{"text": "Stani-"}, {"text": "Ławski"}]), "Stani-Ławski")

    def test_page_break_hyphen_stays_when_the_book_also_prints_it_inside_a_line(self):
        def draw_first(page):
            page.insert_text((50, 100), "Recreation was not allowed in the yard,", fontsize=11)
            page.insert_text((50, 113.5), "and a re-creation of it was shown.", fontsize=11)
            page.insert_text((50, 500), "He called the whole thing a careful re-", fontsize=11)

        def draw_second(page):
            page.insert_text((50, 80), "creation of the original painting by the sea.", fontsize=11)

        text = self._clean([draw_first, draw_second])

        self.assertIn("a careful re-creation of the original", text)

    def test_a_long_run_of_letters_does_not_hold_up_the_page_joins(self):
        import time

        from pandrator.logic.source_cleaning.models import SourceBlock, SourceDocument
        from pandrator.logic.source_cleaning.pdf_structure import _annotate_page_continuations

        document = SourceDocument(
            source_type="pdf",
            source_path="letters.pdf",
            filename="letters.pdf",
            blocks=[SourceBlock("b1", "a" * 60_000, line_start=1, line_end=1, page=1)],
        )
        started = time.perf_counter()
        _annotate_page_continuations(document)
        # It took over a minute when each letter began the search anew.
        self.assertLess(time.perf_counter() - started, 10)

    def test_page_break_hyphen_stays_when_the_joined_word_is_unknown(self):
        def draw_first(page):
            page.insert_text((50, 500), "He had never seen such a lst-", fontsize=11)

        def draw_second(page):
            page.insert_text((50, 80), "ring thing in all his years of travel.", fontsize=11)

        text = self._clean([draw_first, draw_second])
        self.assertIn("lst-ring thing", text)

    def test_non_narrative_headings_and_prose_table(self):
        from pandrator.logic.source_cleaning.pdf_structure import _is_non_narrative_heading

        # (text, font_ratio, y0, is_content_opener, has_weight)
        headings = [
            ("Notes", 1.0, 0.12, False, False),
            ("Notes:", 1.0, 0.12, False, False),
            ("Index", 1.3, 0.60, False, False),
            ("Glossary", 1.0, 0.60, True, False),
            ("Select Bibliography", 1.6, 0.12, False, False),
            ("Notes on the Text", 1.3, 0.60, False, False),
            ("Index of Names", 1.0, 0.60, False, True),
            ("Glossary of Terms", 1.0, 0.60, False, True),
            ("Bibliography and Further Reading", 1.4, 0.60, False, False),
            ("References cited", 1.0, 0.60, False, True),
            ("Works by Chekhov", 1.6, 0.12, False, False),
            ("List of Abbreviations", 1.6, 0.12, False, False),
        ]
        prose = [
            ("Note the time, she said.", 1.0, 0.16, False, False),
            ("Notes were passed along the bench.", 1.0, 0.60, False, False),
            ("The index was compiled with great care.", 1.0, 0.60, False, False),
            ("She read the glossary before the chapter.", 1.0, 0.60, False, False),
            ("A bibliography of the articles followed.", 1.0, 0.60, False, False),
            ("References to earlier letters are common here.", 1.0, 0.60, False, False),
            ("Another note lay under the door.", 1.0, 0.60, False, False),
            ("The stock of paper was running low.", 1.0, 0.60, False, False),
            ("Notes on the text were handed round in class.", 1.0, 0.60, False, False),
            ("Index cards filled the bottom drawer.", 1.0, 0.60, False, False),
            ("He wrote a note and left it on the table.", 1.0, 0.60, False, False),
        ]
        assert len(headings) >= 8 and len(prose) >= 8
        for text, ratio, y0, opener, weight in headings:
            with self.subTest(heading=text):
                self.assertTrue(
                    _is_non_narrative_heading(
                        text,
                        font_ratio=ratio,
                        y0=y0,
                        is_content_opener=opener,
                        has_weight=weight,
                    )
                )
        for text, ratio, y0, opener, weight in prose:
            with self.subTest(prose=text):
                self.assertFalse(
                    _is_non_narrative_heading(
                        text,
                        font_ratio=ratio,
                        y0=y0,
                        is_content_opener=opener,
                        has_weight=weight,
                    )
                )

    def test_numbered_list_items_stay_separate_paragraphs(self):
        for items in (
            ["1 Flour", "2 Sugar", "3 Butter"],
            ["1. Pack", "2. Leave"],
            ["1 Flour", "3 Butter", "7 Eggs"],
            ["1000. First requirement", "1001. Next requirement"],
        ):
            with self.subTest(items=items):

                def draw(page, items=items):
                    for index, line in enumerate(items):
                        page.insert_text((50, 110 + index * 14), line, fontsize=11)

                text = self._clean([draw])
                lines = [line for line in text.split("\n\n") if line.strip()]
                self.assertEqual(lines, items)


if __name__ == "__main__":
    unittest.main()
