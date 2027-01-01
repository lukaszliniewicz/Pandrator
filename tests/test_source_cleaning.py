import json
import os
import re
import tempfile
import threading
import time
import unittest
import zipfile
from types import SimpleNamespace
from unittest.mock import patch

from ebooklib import epub

from pandrator.logic import llm_handler
from pandrator.logic.source_cleaning import (
    PHASE_ORDER,
    SourceBlock,
    SourceCleaningAgentConfig,
    SourceCleaningAgentResult,
    SourceCleaningPipelineConfig,
    SourceCleaningTools,
    SourceDocument,
    apply_cleaning_operations,
    build_cleaned_epub_source_document,
    propose_embedded_chapter_operations,
    resolve_phase_max_iterations,
    run_cleaning_pipeline,
    run_source_cleaning_agent,
    validate_cleaning_result,
)
from pandrator.logic.source_cleaning.agent import SourceCleaningModelError, parse_json_command
from pandrator.logic.source_cleaning.epub_adapter import (
    build_source_document as build_epub_source_document,
)
from pandrator.logic.source_cleaning.pdf_text_adapter import (
    build_source_document_from_text,
)
from pandrator.logic.source_cleaning.selectors import blocks_matching_selector
from pandrator.logic.source_cleaning.tools import repeated_line_groups


class SourceCleaningTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)

    def _write_epub_fixture(self) -> str:
        epub_path = os.path.join(self.temp_dir.name, "Example Author - Strange Book.epub")

        book = epub.EpubBook()
        book.set_identifier("fixture-id")
        book.set_title("Strange Book")
        book.set_language("pl")
        book.add_author("Example Author")

        chapter = epub.EpubHtml(title="Rozdzial pierwszy", file_name="chapter01.xhtml", lang="pl")
        chapter.content = """
        <html>
          <body>
            <div class="x7"><span>Rozdzial pierwszy</span></div>
            <p class="bodytext">To jest pierwsze zdanie powiesci.</p>
            <figure>
              <img src="cover.jpg" alt="Mapa starego miasta" />
            </figure>
            <aside id="a12" class="zz-footish">
              1. Przypis, ktory nie powinien byc czytany.
            </aside>
          </body>
        </html>
        """

        second = epub.EpubHtml(title="Drugi rozdzial", file_name="chapter02.xhtml", lang="pl")
        second.content = """
        <html>
          <body>
            <div class="totally-random">Drugi rozdzial</div>
            <p>Dalsza czesc tekstu.</p>
          </body>
        </html>
        """

        book.add_item(chapter)
        book.add_item(second)
        book.add_item(epub.EpubNcx())
        book.add_item(epub.EpubNav())
        book.toc = [
            epub.Link("chapter01.xhtml", "Rozdzial pierwszy", "chapter01"),
            epub.Link("chapter02.xhtml", "Drugi rozdzial", "chapter02"),
        ]
        book.spine = ["nav", chapter, second]

        epub.write_epub(epub_path, book)
        return epub_path

    def test_pipeline_uses_exact_per_phase_turn_limits(self):
        document = build_source_document_from_text(
            "Title\nChapter One\nNarration.", filename="sample.pdf"
        )
        limits = {
            "metadata": 2,
            "navigation": 3,
            "boilerplate": 4,
            "repeated_elements": 5,
            "chapter_marking": 6,
        }

        baseline_operations = [
            {
                "op": "delete_blocks",
                "block_ids": [document.blocks[0].block_id],
                "reason": "deterministic cleanup",
            },
            {
                "op": "mark_chapter",
                "block_id": document.blocks[1].block_id,
                "reason": "deterministic candidate",
            },
        ]

        with patch(
            "pandrator.logic.source_cleaning.pipeline.run_source_cleaning_agent",
            return_value=SourceCleaningAgentResult(
                summary="done",
                confidence=0.9,
                tool_trace=[{"action": "inspect_document_structure"}],
                finish_reviews=[{"accepted": True}],
                raw_final_command={"action": "finish"},
                llm_calls=[{"iteration": 1, "model": "test-model"}],
            ),
        ) as run_agent:
            result = run_cleaning_pipeline(
                document,
                config=SourceCleaningPipelineConfig(
                    phase_max_iterations=limits,
                    baseline_operations=baseline_operations,
                ),
            )

        configured_limits = [
            call.kwargs["config"].max_iterations for call in run_agent.call_args_list
        ]
        configured_baselines = [
            call.kwargs["config"].baseline_operations for call in run_agent.call_args_list
        ]
        self.assertEqual(configured_limits, [limits[name] for name in PHASE_ORDER])
        self.assertTrue(
            all(
                not hasattr(call.kwargs["config"], "temperature")
                for call in run_agent.call_args_list
            )
        )
        self.assertTrue(
            all(
                not hasattr(call.kwargs["config"], "max_tokens")
                for call in run_agent.call_args_list
            )
        )
        self.assertEqual(
            configured_baselines, [[] for _ in PHASE_ORDER[:-1]] + [baseline_operations[1:]]
        )
        self.assertTrue(
            all("Title" not in call.args[0].plain_text() for call in run_agent.call_args_list)
        )
        self.assertEqual(
            [phase.max_iterations for phase in result.phases],
            [limits[name] for name in PHASE_ORDER],
        )
        self.assertEqual(result.phases[0].summary, "done")
        self.assertEqual(result.phases[0].tool_trace, [{"action": "inspect_document_structure"}])
        self.assertEqual(result.phases[0].finish_reviews, [{"accepted": True}])
        self.assertEqual(result.phases[0].raw_final_command, {"action": "finish"})

    def test_cleaned_epub_agent_index_preserves_baseline_and_metadata_hints(self):
        epub_path = self._write_epub_fixture()
        cleaned_text = "[[Chapter]]Rozdzial pierwszy\n\nTo jest pierwsze zdanie powiesci."

        document = build_cleaned_epub_source_document(
            epub_path,
            cleaned_text,
            include_source_inspection=True,
        )
        operations = propose_embedded_chapter_operations(document)

        self.assertEqual(document.source_type, "epub_cleaned_text")
        self.assertEqual(
            apply_cleaning_operations(document, operations).cleaned_text,
            cleaned_text,
        )
        self.assertNotIn("Mapa starego miasta", document.plain_text())
        self.assertIn("deterministic_chapter", document.blocks[0].role_candidates)
        self.assertNotIn("[[Chapter]]", document.blocks[0].text)
        source_inspection = document.attributes["epub_source_inspection_document"]
        self.assertEqual("epub", source_inspection["source_type"])
        self.assertTrue(any(block.get("raw_markup") for block in source_inspection["blocks"]))
        self.assertNotIn(
            "[[Chapter]]",
            apply_cleaning_operations(
                document,
                [
                    *operations,
                    {
                        "op": "unmark_chapter",
                        "block_id": document.blocks[0].block_id,
                    },
                ],
            ).cleaned_text,
        )
        self.assertEqual(document.language, "pl")
        self.assertTrue(document.metadata_candidates.get("title"))
        self.assertTrue(document.attributes["epub_baseline"]["raw_markup_tools_available"])

    def test_destructive_phase_requires_inspection_before_finishing(self):
        document = build_source_document_from_text(
            "Contents\nChapter One\nNarration.",
            filename="sample.epub",
        )
        responses = iter(
            [
                json.dumps(
                    {
                        "action": "finish",
                        "summary": "Remove contents.",
                        "confidence": 0.9,
                        "operations": [
                            {
                                "op": "delete_range",
                                "start_line": 1,
                                "end_line": 1,
                                "reason": "contents heading",
                            }
                        ],
                    }
                ),
                json.dumps({"action": "preview", "arguments": {"start_line": 1, "end_line": 2}}),
                json.dumps(
                    {
                        "action": "finish",
                        "summary": "Remove verified contents heading.",
                        "confidence": 0.9,
                        "operations": [
                            {
                                "op": "delete_range",
                                "start_line": 1,
                                "end_line": 1,
                                "reason": "contents heading verified by preview",
                            }
                        ],
                    }
                ),
            ]
        )

        result = run_source_cleaning_agent(
            document,
            config=SourceCleaningAgentConfig(
                phase_name="navigation",
                max_iterations=3,
                require_verified_finish_for_long_sources=False,
            ),
            completion_func=lambda **_kwargs: next(responses),
        )

        self.assertEqual(len(result.operations), 1)
        self.assertIn("workflow_review", [item["action"] for item in result.tool_trace])
        self.assertIn("preview", [item["action"] for item in result.tool_trace])

    def test_legacy_total_turn_limit_is_distributed_across_phases(self):
        self.assertEqual(
            resolve_phase_max_iterations(total=53),
            {
                "navigation": 12,
                "boilerplate": 12,
                "repeated_elements": 9,
                "chapter_marking": 20,
            },
        )

    def _write_single_file_multilingual_epub_fixture(self) -> str:
        epub_path = os.path.join(self.temp_dir.name, "Yuki Tanaka - 雨の町.epub")

        book = epub.EpubBook()
        book.set_identifier("fixture-cjk")
        book.set_title("雨の町")
        book.set_language("ja")
        book.add_author("Yuki Tanaka")

        chapter = epub.EpubHtml(title="本文", file_name="body.xhtml", lang="ja")
        chapter.content = """
        <html>
          <body>
            <div class="c1">第一章 雨の町</div>
            <div class="c2">雨は静かに屋根を叩いていた。</div>
            <div class="c1">第二章 海辺</div>
            <div class="c2">海から冷たい風が吹いてきた。</div>
            <div class="zz9">© 2026 Example Publisher</div>
          </body>
        </html>
        """

        book.add_item(chapter)
        book.add_item(epub.EpubNcx())
        book.add_item(epub.EpubNav())
        book.toc = [
            epub.Link("body.xhtml", "本文", "body"),
        ]
        book.spine = ["nav", chapter]

        epub.write_epub(epub_path, book)
        return epub_path

    def _write_figure_notes_epub_fixture(self) -> str:
        epub_path = os.path.join(self.temp_dir.name, "Figure Notes.epub")

        book = epub.EpubBook()
        book.set_identifier("fixture-notes")
        book.set_title("Figure Notes")
        book.set_language("en")
        book.add_author("Example Author")

        chapter = epub.EpubHtml(title="Opening", file_name="opening.xhtml", lang="en")
        chapter.content = """
        <html>
          <body>
            <h1>Opening</h1>
            <p>The story begins without ceremony.</p>
            <figure>
              <img src="map.jpg" alt="A map of the valley" />
              <figcaption>Figure 1. The valley at dawn.</figcaption>
            </figure>
            <aside id="note-a" class="opaque">
              1. This is an endnote-like aside.
            </aside>
            <p>The narrator returns to the road.</p>
          </body>
        </html>
        """

        book.add_item(chapter)
        book.add_item(epub.EpubNcx())
        book.add_item(epub.EpubNav())
        book.toc = [
            epub.Link("opening.xhtml", "Opening", "opening"),
        ]
        book.spine = ["nav", chapter]

        epub.write_epub(epub_path, book)
        return epub_path

    def _write_out_of_order_manifest_epub_fixture(self) -> str:
        epub_path = os.path.join(self.temp_dir.name, "Spine Order.epub")

        book = epub.EpubBook()
        book.set_identifier("fixture-spine-order")
        book.set_title("Spine Order")
        book.set_language("en")

        second = epub.EpubHtml(title="Second", file_name="second.xhtml", lang="en")
        second.content = "<html><body><p>Second in reading order.</p></body></html>"
        first = epub.EpubHtml(title="First", file_name="first.xhtml", lang="en")
        first.content = "<html><body><p>First in reading order.</p></body></html>"

        book.add_item(second)
        book.add_item(first)
        book.add_item(epub.EpubNcx())
        book.add_item(epub.EpubNav())
        book.spine = ["nav", first, second]

        epub.write_epub(epub_path, book)
        return epub_path

    def _write_large_toc_epub_fixture(self) -> str:
        epub_path = os.path.join(self.temp_dir.name, "Large Toc.epub")

        book = epub.EpubBook()
        book.set_identifier("fixture-large-toc")
        book.set_title("Large Toc")
        book.set_language("en")
        book.add_author("Example Author")

        # A real book is much longer than its contents list; the body must be too,
        # or deleting the whole list would take more than half of the remaining text.
        body_filler = " ".join(
            ["The river kept its own slow time between the mill and the bridge."] * 10
        )
        chapter = epub.EpubHtml(title="Body", file_name="body.xhtml", lang="en")
        chapter.content = f"""
        <html>
          <body>
            <h1>Chapter One</h1>
            <p>The story begins here. {body_filler}</p>
            <h1>Chapter Two</h1>
            <p>The story continues here.</p>
          </body>
        </html>
        """

        toc_items = "\n".join(
            f'<li class="toc-line"><a href="body.xhtml#c{index}">Chapter {index}</a></li>'
            for index in range(1, 41)
        )
        toc = epub.EpubHtml(title="Contents", file_name="toc.xhtml", lang="en")
        toc.content = f"""
        <html>
          <body>
            <nav id="toc" class="pg-toc">
              <h1>Contents</h1>
              <ol>{toc_items}</ol>
            </nav>
          </body>
        </html>
        """

        book.add_item(chapter)
        book.add_item(toc)
        book.add_item(epub.EpubNcx())
        book.add_item(epub.EpubNav())
        book.toc = [
            epub.Link("body.xhtml#c1", "Chapter One", "chapter-one"),
            epub.Link("body.xhtml#c2", "Chapter Two", "chapter-two"),
        ]
        book.spine = ["nav", toc, chapter]

        epub.write_epub(epub_path, book)
        return epub_path

    def _write_byline_and_by_narrative_epub_fixture(self) -> str:
        epub_path = os.path.join(self.temp_dir.name, "Byline and Narrative.epub")

        book = epub.EpubBook()
        book.set_identifier("fixture-byline-narrative")
        book.set_title("The Invented Clock")
        book.set_language("en")
        book.add_author("Example Author")

        body = epub.EpubHtml(title="Body", file_name="body.xhtml", lang="en")
        body.content = """
        <html>
          <body>
            <h1>The Invented Clock</h1>
            <p>By Example Author</p>
            <h1>Chapter One</h1>
            <p>By midnight the synthetic clock had finished its careful rehearsal.</p>
            <h2>A Turning Point</h2>
            <p>By the river another invented sentence remained ordinary narrative.</p>
            <p>By je zmienić, trzeba zachować ten wymyślony akapit.</p>
          </body>
        </html>
        """

        book.add_item(body)
        book.add_item(epub.EpubNcx())
        book.add_item(epub.EpubNav())
        book.toc = [
            epub.Link("body.xhtml", "Chapter One", "chapter-one"),
        ]
        book.spine = ["nav", body]

        epub.write_epub(epub_path, book)
        return epub_path

    def _write_link_rich_narrative_epub_fixture(self) -> str:
        epub_path = os.path.join(self.temp_dir.name, "Link Rich Narrative.epub")

        book = epub.EpubBook()
        book.set_identifier("fixture-link-rich-narrative")
        book.set_title("The Cross-Referenced Garden")
        book.set_language("en")
        book.add_author("Example Author")

        links = []
        extra_chapters = []
        for index in range(2, 12):
            chapter = epub.EpubHtml(
                title=f"Reference {index}",
                file_name=f"chapter{index:02d}.xhtml",
                lang="en",
            )
            chapter.content = (
                "<html><body>"
                f"<h1>Reference {index}</h1>"
                f"<p>Invented reference material number {index}.</p>"
                "</body></html>"
            )
            book.add_item(chapter)
            extra_chapters.append(chapter)
            links.append(
                f'<p><a href="chapter{index:02d}.xhtml">'
                f"Reference {index} explains an intentionally verbose cross link "
                "used inside this invented narrative chapter</a></p>"
            )

        body = epub.EpubHtml(title="Chapter One", file_name="chapter01.xhtml", lang="en")
        body.content = f"""
        <html>
          <body>
            <h1>Chapter One</h1>
            <p>The gardeners met before sunrise and compared their notes about the
            invented orchard, its changing paths, and the work planned for spring.</p>
            <p>Their conversation continued through breakfast because each careful
            observation affected the next experiment and deserved a complete record.</p>
            {"".join(links)}
            <p>This substantial prose remains part of the chapter even though the
            reference list above links densely to many later documents in the spine.</p>
            <p>When evening arrived, the gardeners closed the ledger and left the
            orchard exactly as the next invented chapter expected to find it.</p>
          </body>
        </html>
        """

        book.add_item(body)
        book.add_item(epub.EpubNcx())
        book.add_item(epub.EpubNav())
        book.toc = list(
            [epub.Link("chapter01.xhtml", "Chapter One", "chapter-one")]
            + [
                epub.Link(
                    f"chapter{index:02d}.xhtml",
                    f"Reference {index}",
                    f"reference-{index}",
                )
                for index in range(2, 12)
            ]
        )
        book.spine = ["nav", body, *extra_chapters]

        epub.write_epub(epub_path, book)
        return epub_path

    def _write_legacy_table_narrative_epub_fixture(self) -> str:
        epub_path = os.path.join(self.temp_dir.name, "Legacy Table Narrative.epub")

        book = epub.EpubBook()
        book.set_identifier("fixture-legacy-table-narrative")
        book.set_title("Legacy Table Narrative")
        book.set_language("en")
        book.add_author("Example Author")

        body = epub.EpubHtml(title="Body", file_name="body.xhtml", lang="en")
        body.content = """
        <html>
          <body>
            <table>
              <tr><td><font>Chapter One</font></td></tr>
              <tr><td><font>The first invented table-cell paragraph survives.</font></td></tr>
              <tr>
                <td>Outer prefix<table><tr><td><font>Nested cell text.</font></td></tr></table>Outer suffix</td>
              </tr>
              <tr><th>Label</th><th>Value</th></tr>
              <tr><td>Alpha</td><td>Beta</td></tr>
            </table>
          </body>
        </html>
        """

        book.add_item(body)
        book.add_item(epub.EpubNcx())
        book.add_item(epub.EpubNav())
        book.toc = [
            epub.Link("body.xhtml", "Chapter One", "chapter-one"),
        ]
        book.spine = ["nav", body]

        epub.write_epub(epub_path, book)
        return epub_path

    def _write_empty_diagnostic_epub_fixture(self, kind: str) -> str:
        epub_path = os.path.join(self.temp_dir.name, f"Diagnostic {kind}.epub")

        book = epub.EpubBook()
        book.set_identifier(f"fixture-diagnostic-{kind}")
        book.set_title(f"Diagnostic {kind}")
        book.set_language("en")

        body = epub.EpubHtml(title="Body", file_name="body.xhtml", lang="en")
        if kind == "image_only":
            body.content = '<html><body><img src="page-001.jpg" alt="" /></body></html>'
        elif kind == "parser_empty":
            body.content = (
                "<html><body><font>"
                + ("Invented readable source text remains outside recognized block tags. " * 8)
                + "</font></body></html>"
            )
        elif kind == "encrypted":
            body.content = (
                "<html><body><p>This placeholder is replaced by opaque bytes.</p></body></html>"
            )
        elif kind == "empty":
            body.content = "<html><body><span></span></body></html>"
        else:
            raise AssertionError(f"Unsupported diagnostic fixture kind: {kind}")

        book.add_item(body)
        book.add_item(epub.EpubNcx())
        book.add_item(epub.EpubNav())
        book.toc = [
            epub.Link("body.xhtml", "Body", "body"),
        ]
        book.spine = ["nav", body]
        epub.write_epub(epub_path, book)

        if kind == "encrypted":
            rewritten_path = f"{epub_path}.rewritten"
            with zipfile.ZipFile(epub_path, "r") as source:
                entries = [(info, source.read(info.filename)) for info in source.infolist()]
            body_name = next(
                info.filename
                for info, _data in entries
                if info.filename.endswith("/body.xhtml") or info.filename == "body.xhtml"
            )
            encryption_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
            <encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container"
                        xmlns:enc="http://www.w3.org/2001/04/xmlenc#">
              <enc:EncryptedData>
                <enc:EncryptionMethod Algorithm="urn:example:opaque" />
                <enc:CipherData><enc:CipherReference URI="{body_name}" /></enc:CipherData>
              </enc:EncryptedData>
            </encryption>
            """
            with zipfile.ZipFile(rewritten_path, "w") as target:
                for info, data in entries:
                    if info.filename == body_name:
                        data = b"\x91\xa4\x00\xffopaque narrative bytes"
                    target.writestr(info, data)
                target.writestr("META-INF/encryption.xml", encryption_xml)
            os.replace(rewritten_path, epub_path)

        return epub_path

    def _write_nav_backed_roman_chapters_epub_fixture(self) -> str:
        epub_path = os.path.join(self.temp_dir.name, "Roman Chapters.epub")

        book = epub.EpubBook()
        book.set_identifier("fixture-roman-chapters")
        book.set_title("Roman Chapters")
        book.set_language("en")

        first = epub.EpubHtml(title="I", file_name="chapter01.xhtml", lang="en")
        first.content = """
        <html><body>
          <h1>Roman Chapters</h1>
          <h2 id="chapter-one" class="h1">I</h2>
          <p>Invented first chapter prose.</p>
        </body></html>
        """
        second = epub.EpubHtml(title="II", file_name="chapter02.xhtml", lang="en")
        second.content = """
        <html><body><h2 class="h1">II</h2><p>Invented second chapter prose.</p></body></html>
        """
        numeric = epub.EpubHtml(title="7", file_name="chapter07.xhtml", lang="en")
        numeric.content = """
        <html><body><h2 class="chapterNumber">7</h2><p>Invented seventh chapter prose.</p></body></html>
        """

        for chapter in (first, second, numeric):
            book.add_item(chapter)
        book.add_item(epub.EpubNcx())
        book.add_item(epub.EpubNav())
        book.toc = [
            epub.Link("chapter01.xhtml#chapter-one", "I", "chapter-one"),
            epub.Link("chapter02.xhtml", "II", "chapter-two"),
            epub.Link("chapter07.xhtml", "7", "chapter-seven"),
        ]
        book.spine = ["nav", first, second, numeric]

        epub.write_epub(epub_path, book)
        return epub_path

    def _write_navigation_endnote_range_epub_fixture(self) -> str:
        epub_path = os.path.join(self.temp_dir.name, "Navigation Endnotes.epub")

        book = epub.EpubBook()
        book.set_identifier("fixture-navigation-endnotes")
        book.set_title("Navigation Endnotes")
        book.set_language("en")

        body = epub.EpubHtml(title="Chapter One", file_name="body.xhtml", lang="en")
        body.content = """
        <html><body><h1>Chapter One</h1><p>Invented narrative prose.</p></body></html>
        """
        note_start = epub.EpubHtml(title="ENDNOTES", file_name="notes-start.xhtml", lang="en")
        note_start.content = """
        <html><body><p>ENDNOTES</p><p>Notes are grouped by source chapter.</p></body></html>
        """
        note_one = epub.EpubHtml(title="Note Chapter I", file_name="notes-01.xhtml", lang="en")
        note_one.content = """
        <html><body><p class="chapter">Chapter I</p><p>1. Invented note one.</p></body></html>
        """
        note_two = epub.EpubHtml(title="Note Chapter II", file_name="notes-02.xhtml", lang="en")
        note_two.content = """
        <html><body><p class="chapter">Chapter II</p><p>2. Invented note two.</p></body></html>
        """
        further = epub.EpubHtml(title="Further Reading", file_name="further.xhtml", lang="en")
        further.content = """
        <html><body><h1>Further Reading</h1><p>Invented bibliography prose.</p></body></html>
        """

        for item in (body, note_start, note_one, note_two, further):
            book.add_item(item)
        book.add_item(epub.EpubNcx())
        book.add_item(epub.EpubNav())
        book.toc = [
            epub.Link("body.xhtml", "Chapter One", "chapter-one"),
            epub.Link("notes-start.xhtml", "ENDNOTES", "endnotes"),
            epub.Link("further.xhtml", "Further Reading", "further"),
        ]
        book.spine = ["nav", body, note_start, note_one, note_two, further]

        epub.write_epub(epub_path, book)
        return epub_path

    def _write_chapter_heading_footnote_epub_fixture(self) -> str:
        epub_path = os.path.join(self.temp_dir.name, "Chapter Heading Footnote.epub")

        book = epub.EpubBook()
        book.set_identifier("fixture-chapter-heading-footnote")
        book.set_title("Chapter Heading Footnote")
        book.set_language("en")

        body = epub.EpubHtml(title="Chapter One", file_name="body.xhtml", lang="en")
        body.content = """
        <html><body>
          <h1 class="chaptertitle">Chapter One<a href="notes.xhtml#note-1" epub:type="noteref">1</a></h1>
          <p>Invented narrative prose follows the heading.</p>
        </body></html>
        """
        notes = epub.EpubHtml(title="Notes", file_name="notes.xhtml", lang="en")
        notes.content = """
        <html><body>
          <aside id="note-1" epub:type="footnote">1. Invented heading note survives.</aside>
        </body></html>
        """

        for item in (body, notes):
            book.add_item(item)
        book.add_item(epub.EpubNcx())
        book.add_item(epub.EpubNav())
        book.toc = [
            epub.Link("body.xhtml", "Chapter One", "chapter-one"),
            epub.Link("notes.xhtml", "Notes", "notes"),
        ]
        book.spine = ["nav", body, notes]

        epub.write_epub(epub_path, book)
        return epub_path

    def _write_gutenberg_noise_epub_fixture(self) -> str:
        epub_path = os.path.join(self.temp_dir.name, "Project Gutenberg Noise.epub")

        book = epub.EpubBook()
        book.set_identifier("fixture-gutenberg-noise")
        book.set_title("A Christmas Carol")
        book.set_language("en")
        book.add_author("Charles Dickens")

        body = epub.EpubHtml(title="Body", file_name="body.xhtml", lang="en")
        body.content = """
        <html>
          <body>
            <h2 id="pg-header-heading">The Project Gutenberg eBook of A Christmas Carol</h2>
            <p>This eBook is for the use of anyone anywhere in the United States.</p>
            <div class="pg-start-separator">*** START OF THE PROJECT GUTENBERG EBOOK A CHRISTMAS CAROL ***</div>
            <h4 id="edition-note">There are several editions of this ebook in the Project Gutenberg collection.</h4>
            <h1 id="titlepage">A Christmas Carol</h1>
            <h2>By Charles Dickens</h2>
            <h2 id="intro">INTRODUCTION</h2>
            <p>The introduction is real text and should remain.</p>
            <h2 id="contents">CONTENTS</h2>
            <p><a href="body.xhtml#intro">INTRODUCTION</a></p>
            <p><a href="body.xhtml#stave1">STAVE ONE</a></p>
            <h2 id="illustrations">ILLUSTRATIONS</h2>
            <p>Frontispiece</p>
            <h1 id="repeat-title">A Christmas Carol</h1>
            <h4>In Prose</h4>
            <h3>BEING A GHOST STORY OF CHRISTMAS</h3>
            <h2 id="stave1">STAVE ONE</h2>
            <h3 id="marley">MARLEY'S GHOST</h3>
            <p>Marley was dead, to begin with.</p>
            <div class="pg-end-separator">*** END OF THE PROJECT GUTENBERG EBOOK A CHRISTMAS CAROL ***</div>
            <h2 id="license">THE FULL PROJECT GUTENBERG LICENSE</h2>
          </body>
        </html>
        """

        book.add_item(body)
        book.add_item(epub.EpubNcx())
        book.add_item(epub.EpubNav())
        book.toc = [
            epub.Link(
                "body.xhtml#edition-note",
                "There are several editions of this ebook in the Project Gutenberg collection.",
                "edition-note",
            ),
            epub.Link("body.xhtml#titlepage", "A Christmas Carol", "titlepage"),
            epub.Link("body.xhtml#intro", "INTRODUCTION", "intro"),
            epub.Link("body.xhtml#contents", "CONTENTS", "contents"),
            epub.Link("body.xhtml#illustrations", "ILLUSTRATIONS", "illustrations"),
            epub.Link("body.xhtml#repeat-title", "A Christmas Carol", "repeat-title"),
            epub.Link("body.xhtml#stave1", "STAVE ONE", "stave1"),
            epub.Link("body.xhtml#marley", "MARLEY'S GHOST", "marley"),
            epub.Link("body.xhtml#license", "THE FULL PROJECT GUTENBERG LICENSE", "license"),
        ]
        book.spine = ["nav", body]

        epub.write_epub(epub_path, book)
        return epub_path

    def _write_illustrated_duplicate_epub_fixture(self) -> str:
        epub_path = os.path.join(self.temp_dir.name, "Illustrated Duplicate.epub")

        book = epub.EpubBook()
        book.set_identifier("fixture-illustrated-duplicate")
        book.set_title("Illustrated Duplicate")
        book.set_language("en")
        book.add_author("Example Author")

        body = epub.EpubHtml(title="Body", file_name="body.xhtml", lang="en")
        body.content = """
        <html>
          <body>
            <h1 id="chapter-1">Chapter One</h1>
            <p>The bell rang once.</p>
            <div class="figcenter">The bell rang once.</div>
            <p>The bell rang once.</p>
            <div class="illustration">Plate I. The road at dawn.</div>
            <div id="fig-2">A caption from a plate.</div>
            <p>The road continued.</p>
          </body>
        </html>
        """

        book.add_item(body)
        book.add_item(epub.EpubNcx())
        book.add_item(epub.EpubNav())
        book.toc = [
            epub.Link("body.xhtml#chapter-1", "Chapter One", "chapter-one"),
        ]
        book.spine = ["nav", body]

        epub.write_epub(epub_path, book)
        return epub_path

    def _write_semantic_chapter_epub_fixture(self) -> str:
        epub_path = os.path.join(self.temp_dir.name, "Semantic Chapters.epub")

        book = epub.EpubBook()
        book.set_identifier("fixture-semantic-chapters")
        book.set_title("Semantic Chapters")
        book.set_language("pl")
        book.add_author("Example Author")

        body = epub.EpubHtml(title="Body", file_name="body.xhtml", lang="pl")
        body.content = """
        <html>
          <body>
            <section epub:type="chapter" id="chapter_1">
              <p class="chaptertitle">Rozdzial pierwszy</p>
              <p>Pierwszy akapit powiesci.</p>
            </section>
            <section role="doc-chapter" id="chapter_2">
              <p class="p_chapters">Drugi rozdzial</p>
              <p>Drugi akapit powiesci.</p>
            </section>
          </body>
        </html>
        """

        book.add_item(body)
        book.add_item(epub.EpubNcx())
        book.add_item(epub.EpubNav())
        book.spine = ["nav", body]

        epub.write_epub(epub_path, book)
        return epub_path

    def _write_structural_chapter_components_epub_fixture(self) -> str:
        epub_path = os.path.join(self.temp_dir.name, "Structural Chapter Components.epub")

        book = epub.EpubBook()
        book.set_identifier("fixture-structural-components")
        book.set_title("Structural Chapter Components")
        book.set_language("en")

        body = epub.EpubHtml(title="Body", file_name="body.xhtml", lang="en")
        body.content = """
        <html>
          <body>
            <section epub:type="chapter" id="chapter-1">
              <div class="page-label">11</div>
              <h1 class="chapnum">1</h1>
              <h1 class="chaptertitle" id="chapter-1-title">Signals and Structure</h1>
              <h2 id="chapter-1-section-1">A nested section</h2>
              <aside id="chapter-1-note-1" class="refnote1">1. A note, not a chapter.</aside>
              <p>The first chapter begins here.</p>
            </section>
            <section epub:type="chapter" id="chapter-2">
              <div class="page-label">29</div>
              <h1 class="chapnum">2</h1>
              <h1 class="chaptertitle" id="chapter-2-title">The Next Signal</h1>
              <h2 id="chapter-2-section-1">Another nested section</h2>
              <p>The second chapter begins here.</p>
            </section>
          </body>
        </html>
        """

        toc = epub.EpubHtml(title="Contents", file_name="toc.xhtml", lang="en")
        toc.content = """
        <html><body><nav id="toc"><ol>
          <li><a href="body.xhtml#page-one">11</a></li>
          <li><a href="body.xhtml#chapter-1-title">Signals and Structure</a></li>
          <li><a href="body.xhtml#chapter-1-section-1">A nested section</a></li>
          <li><a href="body.xhtml#chapter-2-title">The Next Signal</a></li>
          <li><a href="body.xhtml#chapter-2-section-1">Another nested section</a></li>
        </ol></nav></body></html>
        """

        book.add_item(body)
        book.add_item(toc)
        book.add_item(epub.EpubNcx())
        book.add_item(epub.EpubNav())
        book.toc = [
            epub.Link("body.xhtml#page-one", "11", "page-one"),
            epub.Link("body.xhtml#chapter-1-title", "Signals and Structure", "chapter-one"),
            epub.Link("body.xhtml#chapter-1-section-1", "A nested section", "chapter-one-section"),
            epub.Link("body.xhtml#chapter-2-title", "The Next Signal", "chapter-two"),
            epub.Link(
                "body.xhtml#chapter-2-section-1", "Another nested section", "chapter-two-section"
            ),
        ]
        book.spine = ["nav", toc, body]

        epub.write_epub(epub_path, book)
        return epub_path

    def _write_named_matter_epub_fixture(self) -> str:
        epub_path = os.path.join(self.temp_dir.name, "Named Matter.epub")

        book = epub.EpubBook()
        book.set_identifier("fixture-named-matter")
        book.set_title("Named Matter")
        book.set_language("en")

        documents = []
        for file_name, heading, prose in (
            ("preface.xhtml", "Preface", "This preface explains how the book came to be written."),
            (
                "introduction.xhtml",
                "Introduction",
                "This introduction gives the listener essential context.",
            ),
            ("chapter.xhtml", "Chapter One", "The narrative chapter begins with a real event."),
            (
                "acknowledgements.xhtml",
                "Acknowledgements",
                "The author thanks the people who supported the work.",
            ),
        ):
            document = epub.EpubHtml(title=heading, file_name=file_name, lang="en")
            document.content = f"<html><body><h1>{heading}</h1><p>{prose}</p></body></html>"
            documents.append(document)
            book.add_item(document)

        book.add_item(epub.EpubNcx())
        book.add_item(epub.EpubNav())
        book.toc = list(
            epub.Link(document.file_name, document.title, document.file_name)
            for document in documents
        )
        book.spine = ["nav", *documents]
        epub.write_epub(epub_path, book)
        return epub_path

    def _write_pagebreak_and_numeric_toc_epub_fixture(self) -> str:
        epub_path = os.path.join(self.temp_dir.name, "Pagebreak and Numeric TOC.epub")

        book = epub.EpubBook()
        book.set_identifier("fixture-pagebreak-numeric")
        book.set_title("Pagebreak and Numeric TOC")
        book.set_language("en")

        body = epub.EpubHtml(title="Body", file_name="body.xhtml", lang="en")
        body.content = """
        <html><body>
          <div class="pagebreak">
            <h1 id="chapter-one">Chapter One</h1>
            <h3 id="scene-one">1</h3>
            <p>The narrative survives the wrapper <span class="pagenum">19</span> and continues normally.</p>
            <p class="pagebreak _idGenParaOverride-1">A substantive carry-over sentence survives its misleading class.</p>
          </div>
        </body></html>
        """
        toc = epub.EpubHtml(title="Contents", file_name="toc.xhtml", lang="en")
        toc.content = """
        <html><body><nav id="toc"><ol>
          <li><a href="body.xhtml#chapter-one">Chapter One</a></li>
          <li><a href="body.xhtml#scene-one">1</a></li>
        </ol></nav></body></html>
        """

        book.add_item(body)
        book.add_item(toc)
        book.add_item(epub.EpubNcx())
        book.add_item(epub.EpubNav())
        book.toc = [
            epub.Link("body.xhtml#chapter-one", "Chapter One", "chapter-one"),
            epub.Link("body.xhtml#scene-one", "1", "scene-one"),
        ]
        book.spine = ["nav", toc, body]
        epub.write_epub(epub_path, book)
        return epub_path

    def _write_image_only_toc_target_epub_fixture(self) -> str:
        epub_path = os.path.join(self.temp_dir.name, "Image-only TOC Target.epub")

        book = epub.EpubBook()
        book.set_identifier("fixture-image-only-target")
        book.set_title("Image-only TOC Target")
        book.set_language("en")

        body = epub.EpubHtml(title="Recipe One", file_name="recipe.xhtml", lang="en")
        body.content = (
            '<html><body><div id="recipe-one"><img src="recipe.jpg" /></div></body></html>'
        )
        toc = epub.EpubHtml(title="Contents", file_name="toc.xhtml", lang="en")
        toc.content = '<html><body><nav id="toc"><a href="recipe.xhtml#recipe-one">Recipe One</a></nav></body></html>'

        book.add_item(body)
        book.add_item(toc)
        book.add_item(epub.EpubNcx())
        book.add_item(epub.EpubNav())
        book.toc = [
            epub.Link("recipe.xhtml#recipe-one", "Recipe One", "recipe-one"),
        ]
        book.spine = ["nav", toc, body]
        epub.write_epub(epub_path, book)
        return epub_path

    def test_epub_index_preserves_metadata_markup_and_nonsemantic_blocks(self):
        epub_path = self._write_epub_fixture()

        document = build_epub_source_document(epub_path)

        self.assertEqual(document.source_type, "epub")
        self.assertEqual(document.language, "pl")
        self.assertIn("title", document.metadata_candidates)
        self.assertEqual(document.metadata_candidates["title"][0]["value"], "Strange Book")
        self.assertEqual(document.metadata_candidates["author"][0]["value"], "Example Author")
        self.assertIn("Rozdzial pierwszy", document.nav_titles)
        self.assertEqual(document.navigation_entries[0]["href_path"], "chapter01.xhtml")

        block_texts = [block.text for block in document.blocks]
        self.assertIn("Rozdzial pierwszy", block_texts)
        self.assertIn("Mapa starego miasta", block_texts)

        alt_block = next(block for block in document.blocks if block.text == "Mapa starego miasta")
        self.assertIn("image_alt", alt_block.role_candidates)
        self.assertIsNotNone(alt_block.raw_markup)

        tools = SourceCleaningTools(document)
        markup = tools.get_epub_markup_for_text("Rozdzial pierwszy")
        self.assertEqual(markup["match_count"], 2)
        occurrence_markups = [
            tools.get_epub_markup_for_text("Rozdzial pierwszy", occurrence=occurrence)["target"][
                "raw_markup"
            ]
            for occurrence in range(1, markup["match_count"] + 1)
        ]
        self.assertTrue(any('class="x7"' in raw_markup for raw_markup in occurrence_markups))

    def test_epub_index_uses_spine_reading_order_before_manifest_order(self):
        document = build_epub_source_document(self._write_out_of_order_manifest_epub_fixture())
        narrative_blocks = [
            block.text for block in document.blocks if "reading order" in block.text
        ]

        self.assertEqual(
            narrative_blocks,
            ["First in reading order.", "Second in reading order."],
        )

    def test_structure_and_navigation_tools_handle_nonsemantic_epub_headings(self):
        epub_path = self._write_epub_fixture()
        document = build_epub_source_document(epub_path)
        tools = SourceCleaningTools(document)

        overview = tools.inspect_document_structure(scope={"href": "chapter01.xhtml"})
        navigation = tools.inspect_navigation()

        self.assertEqual(overview["heading_tag_count"], 0)
        self.assertTrue(any("No semantic h1-h6" in item for item in overview["diagnostics"]))
        first_entry = next(
            item for item in navigation["entries"] if item["title"] == "Rozdzial pierwszy"
        )
        self.assertGreaterEqual(first_entry["match_count"], 1)
        self.assertIn(
            "normalized_title_match",
            first_entry["matches"][0]["match_reasons"],
        )

    def test_single_file_multilingual_epub_finds_cjk_heading_candidates(self):
        epub_path = self._write_single_file_multilingual_epub_fixture()

        document = build_epub_source_document(epub_path)
        tools = SourceCleaningTools(document)
        headings = tools.find_heading_candidates()
        heading_texts = {item["text"] for item in headings}

        self.assertEqual(document.language, "ja")
        self.assertIn("第一章 雨の町", heading_texts)
        self.assertIn("第二章 海辺", heading_texts)

        first_chapter = next(block for block in document.blocks if block.text == "第一章 雨の町")
        second_chapter = next(block for block in document.blocks if block.text == "第二章 海辺")
        result = apply_cleaning_operations(
            document,
            [
                {
                    "op": "set_metadata",
                    "title": "雨の町",
                    "author": "Yuki Tanaka",
                    "language": "ja",
                },
                {
                    "op": "mark_chapter",
                    "block_id": first_chapter.block_id,
                    "title": first_chapter.text,
                },
                {
                    "op": "mark_chapter",
                    "block_id": second_chapter.block_id,
                    "title": second_chapter.text,
                },
            ],
        )

        self.assertIn("[[Chapter]]第一章 雨の町", result.cleaned_text)
        self.assertIn("[[Chapter]]第二章 海辺", result.cleaned_text)
        self.assertEqual(result.metadata["artist"], "Yuki Tanaka")

    def test_epub_fixture_supports_removing_image_alt_caption_and_note_blocks(self):
        epub_path = self._write_figure_notes_epub_fixture()

        document = build_epub_source_document(epub_path)
        tools = SourceCleaningTools(document)
        footnotes = tools.find_footnote_candidates()
        caption_block = next(
            block for block in document.blocks if block.text.startswith("Figure 1.")
        )
        alt_block = next(block for block in document.blocks if block.text == "A map of the valley")
        note_block = next(block for block in document.blocks if "endnote-like" in block.text)

        self.assertIn("caption", caption_block.role_candidates)
        self.assertIn("image_alt", alt_block.role_candidates)
        self.assertIn(note_block.block_id, {item["block_id"] for item in footnotes})

        result = apply_cleaning_operations(
            document,
            [
                {
                    "op": "delete_blocks",
                    "block_ids": [caption_block.block_id, alt_block.block_id, note_block.block_id],
                    "reason": "non-audiobook figure and note material",
                }
            ],
        )

        self.assertNotIn("A map of the valley", result.cleaned_text)
        self.assertNotIn("Figure 1.", result.cleaned_text)
        self.assertNotIn("endnote-like", result.cleaned_text)
        self.assertIn("The narrator returns to the road.", result.cleaned_text)

    def test_footnote_candidates_prioritize_resolved_relationships_over_numbered_captions(self):
        document = SourceDocument(
            source_type="epub",
            source_path="invented.epub",
            filename="invented.epub",
            blocks=[
                SourceBlock(
                    block_id="reference",
                    text="Invented claim1.",
                    line_start=1,
                    line_end=1,
                    href="Text/body.xhtml",
                    tag="p",
                    raw_markup=(
                        '<p>Invented claim<a epub:type="noteref" '
                        'href="notes.xhtml#Note-A">1</a>.</p>'
                    ),
                ),
                SourceBlock(
                    block_id="caption",
                    text="1. Fragment of an invented castle drawing.",
                    line_start=2,
                    line_end=2,
                    href="Text/body.xhtml",
                    tag="p",
                ),
                SourceBlock(
                    block_id="note",
                    text="1. Invented explanatory note.",
                    line_start=3,
                    line_end=3,
                    href="Text/notes.xhtml",
                    tag="aside",
                    element_id="note-a",
                    attributes={"epub:type": "footnote"},
                    role_candidates=["footnote"],
                    raw_markup='<aside id="note-a" epub:type="footnote">1. Invented explanatory note.</aside>',
                ),
                SourceBlock(
                    block_id="note-image",
                    text="invented_note_image.gif",
                    line_start=4,
                    line_end=4,
                    href="Text/notes.xhtml",
                    tag="img",
                    attributes={"alt": "invented_note_image.gif"},
                    role_candidates=[
                        "footnote",
                        "image_alt",
                        "deterministic_visual",
                    ],
                ),
            ],
        )

        candidates = SourceCleaningTools(document).find_footnote_candidates()

        self.assertEqual(["note"], [item["block_id"] for item in candidates])
        self.assertEqual("high", candidates[0]["evidence_strength"])
        self.assertEqual(1, candidates[0]["relationship"]["reference_count"])
        self.assertEqual(
            "reference",
            candidates[0]["relationship"]["referenced_by"][0]["block_id"],
        )

    def test_footnote_candidates_do_not_treat_every_block_in_note_file_as_note_body(self):
        long_note_text = (
            "An invented unnumbered note with enough explanatory prose to review. "
            + "Additional evidence remains part of the same note body. " * 8
        )
        document = SourceDocument(
            source_type="epub",
            source_path="invented.epub",
            filename="invented.epub",
            blocks=[
                SourceBlock(
                    block_id="heading",
                    text="Notes",
                    line_start=1,
                    line_end=1,
                    href="Text/backmatter.xhtml",
                    tag="h1",
                    role_candidates=["heading", "deterministic_footnote"],
                ),
                SourceBlock(
                    block_id="section",
                    text="CHARACTERS",
                    line_start=2,
                    line_end=2,
                    href="Text/backmatter.xhtml",
                    tag="div",
                    role_candidates=["deterministic_footnote"],
                ),
                SourceBlock(
                    block_id="note",
                    text="1. Invented explanatory note.",
                    line_start=3,
                    line_end=3,
                    href="Text/backmatter.xhtml",
                    tag="p",
                    role_candidates=["deterministic_footnote"],
                ),
                SourceBlock(
                    block_id="prose-note",
                    text=long_note_text,
                    line_start=4,
                    line_end=4,
                    href="Text/backmatter.xhtml",
                    tag="p",
                    role_candidates=["deterministic_footnote"],
                ),
            ],
        )

        candidates = SourceCleaningTools(document).find_footnote_candidates()

        self.assertEqual(
            ["note", "prose-note"],
            [item["block_id"] for item in candidates],
        )
        self.assertTrue(all(item["evidence_strength"] == "medium" for item in candidates))
        self.assertIn("deterministic_note_file", candidates[0]["reasons"])
        self.assertIn("note_file_prose", candidates[1]["reasons"])

    def test_selector_tools_preview_and_delete_entire_epub_toc(self):
        epub_path = self._write_large_toc_epub_fixture()

        document = build_epub_source_document(epub_path)
        tools = SourceCleaningTools(document)
        selectors = tools.list_epub_selectors(min_count=2)
        href_selectors = selectors["selectors"]["href"]
        toc_selector = {"href": "toc.xhtml"}
        toc_preview = tools.preview_selector(toc_selector, max_blocks=5, include_raw_markup=True)
        capped_preview = tools.preview_selector(
            toc_selector, max_blocks=40, include_raw_markup=True
        )
        raw_range = tools.preview_raw_markup_range(
            start_line=toc_preview["first_line"],
            end_line=toc_preview["last_line"],
            max_blocks=5,
        )

        self.assertIn(toc_selector, [item["selector"] for item in href_selectors])
        self.assertGreaterEqual(toc_preview["matched_blocks"], 40)
        self.assertTrue(any("raw_markup" in block for block in toc_preview["blocks"]))
        self.assertTrue(any("raw_markup" in block for block in raw_range["blocks"]))
        self.assertEqual(capped_preview["returned_blocks"], 12)
        self.assertEqual(capped_preview["blocks"][-1]["text"], "Chapter 40")

        result = apply_cleaning_operations(
            document,
            [
                {
                    "op": "delete_by_selector",
                    "selector": toc_selector,
                    "reason": "complete TOC document confirmed by selector preview",
                }
            ],
        )

        self.assertNotIn("Chapter 40", result.cleaned_text)
        self.assertIn("The story begins here.", result.cleaned_text)
        self.assertEqual(
            result.applied_operations[0]["details"]["deleted_blocks"], toc_preview["matched_blocks"]
        )

    def test_bulk_chapter_marking_supports_selector_exclusions(self):
        epub_path = self._write_large_toc_epub_fixture()
        document = build_epub_source_document(epub_path)
        selector = {"tag": "h1", "exclude_hrefs": ["toc.xhtml"]}

        preview = SourceCleaningTools(document).preview_selector(selector)
        result = apply_cleaning_operations(
            document,
            [
                {
                    "op": "mark_chapters_by_selector",
                    "selector": selector,
                    "reason": "body chapter headings, excluding the TOC document",
                }
            ],
        )

        self.assertEqual(preview["matched_blocks"], 2)
        self.assertEqual(result.report["chapter_count"], 2)
        self.assertIn("[[Chapter]]Chapter One", result.cleaned_text)
        self.assertIn("[[Chapter]]Chapter Two", result.cleaned_text)
        self.assertNotIn("[[Chapter]]Contents", result.cleaned_text)

    def test_deterministic_epub_extract_strips_gutenberg_noise_before_chapter_marking(self):
        from tests.epub_text import extract_clean_epub

        text = extract_clean_epub(self._write_gutenberg_noise_epub_fixture())
        markers = re.findall(r"\[\[Chapter\]\]([^\n]+)", text)

        self.assertEqual(markers, ["INTRODUCTION", "STAVE ONE", "MARLEY'S GHOST"])
        self.assertIn("The introduction is real text and should remain.", text)
        self.assertIn("Marley was dead, to begin with.", text)
        self.assertNotIn("Project Gutenberg", text)
        self.assertNotIn("[[Chapter]]CONTENTS", text)
        self.assertNotIn("[[Chapter]]ILLUSTRATIONS", text)
        self.assertNotIn("[[Chapter]]A Christmas Carol", text)
        self.assertNotIn("By Charles Dickens", text)

    def test_deterministic_epub_extract_keeps_by_narrative_but_removes_real_byline(self):
        from tests.epub_text import extract_clean_epub

        text = extract_clean_epub(self._write_byline_and_by_narrative_epub_fixture())

        self.assertNotIn("By Example Author", text)
        self.assertIn(
            "By midnight the synthetic clock had finished its careful rehearsal.",
            text,
        )
        self.assertIn("A Turning Point", text)
        self.assertIn(
            "By the river another invented sentence remained ordinary narrative.",
            text,
        )
        self.assertIn(
            "By je zmienić, trzeba zachować ten wymyślony akapit.",
            text,
        )

    def test_deterministic_epub_extract_keeps_link_rich_narrative_chapter(self):
        from pandrator.logic.source_cleaning.deterministic import parser, toc
        from tests.epub_text import extract_clean_epub

        epub_path = self._write_link_rich_narrative_epub_fixture()
        structure = parser.unpack_epub_structure(epub_path)
        href = "chapter01.xhtml"

        self.assertFalse(
            toc.is_toc_file(
                href,
                structure["parsed_documents"][href],
                structure["spine"],
            )
        )

        text = extract_clean_epub(epub_path)
        self.assertIn("[[Chapter]]Chapter One", text)
        self.assertIn("The gardeners met before sunrise", text)
        self.assertIn("This substantial prose remains part of the chapter", text)
        self.assertIn("When evening arrived", text)

    def test_deterministic_epub_extract_recovers_legacy_table_cell_text_once(self):
        from tests.epub_text import extract_clean_epub

        text = extract_clean_epub(self._write_legacy_table_narrative_epub_fixture())

        for expected in (
            "Chapter One",
            "The first invented table-cell paragraph survives.",
            "Outer prefix",
            "Nested cell text.",
            "Outer suffix",
            "Label",
            "Value",
            "Alpha",
            "Beta",
        ):
            self.assertEqual(text.count(expected), 1, expected)

    def test_epub_extraction_diagnostics_classify_empty_outcomes(self):
        from pandrator.logic.source_cleaning.deterministic import (
            EpubExtractionError,
            extract_epub_with_diagnostics,
        )

        expected = {
            "encrypted": ("encrypted", "epub_encrypted"),
            "image_only": ("image_only", "epub_ocr_required"),
            "parser_empty": ("parser_empty", "epub_parser_empty"),
            "empty": ("empty", "epub_empty"),
        }
        for kind, (category, error_code) in expected.items():
            with self.subTest(kind=kind):
                result = extract_epub_with_diagnostics(
                    self._write_empty_diagnostic_epub_fixture(kind)
                )
                self.assertFalse(result.ok)
                self.assertEqual(category, result.category)
                self.assertEqual(error_code, result.error_code)
                self.assertFalse(result.text)
                with self.assertRaises(EpubExtractionError) as raised:
                    result.require_text()
                self.assertEqual(error_code, raised.exception.code)

    def test_epub_extraction_diagnostics_keep_normal_text(self):
        from pandrator.logic.source_cleaning.deterministic import (
            extract_epub_with_diagnostics,
        )

        result = extract_epub_with_diagnostics(self._write_legacy_table_narrative_epub_fixture())

        self.assertTrue(result.ok)
        self.assertEqual("normal", result.category)
        self.assertIsNone(result.error_code)
        self.assertIn("The first invented table-cell paragraph survives.", result.text)

    def test_deterministic_epub_marks_nav_backed_roman_and_semantic_numeric_chapters(self):
        from tests.epub_text import extract_clean_epub

        text = extract_clean_epub(self._write_nav_backed_roman_chapters_epub_fixture())
        markers = re.findall(r"\[\[Chapter\]\]([^\n]+)", text)

        self.assertEqual(["I", "II", "7"], markers)

    def test_deterministic_epub_preserves_endnotes_without_marking_note_chapters(self):
        from tests.epub_text import extract_clean_epub

        text = extract_clean_epub(self._write_navigation_endnote_range_epub_fixture())

        self.assertIn("[[Chapter]]Chapter One", text)
        self.assertNotIn("[[Chapter]]Chapter I", text)
        self.assertNotIn("[[Chapter]]Chapter II", text)
        self.assertIn("1. Invented note one.", text)
        self.assertIn("2. Invented note two.", text)

    def test_deterministic_epub_chapter_marker_keeps_the_note_of_a_heading_without_its_number(self):
        from tests.epub_text import extract_clean_epub

        text = extract_clean_epub(self._write_chapter_heading_footnote_epub_fixture())

        self.assertIn("[[Chapter]]Chapter One [Footnote:", text)
        self.assertIn("[Footnote: Invented heading note survives.]", text)
        self.assertNotIn("\n\n1. Invented heading note survives.", text)

    def test_chapter_classifier_requires_stronger_evidence_for_ambiguous_structure(self):
        from pandrator.logic.source_cleaning.deterministic import chapters

        self.assertTrue(
            chapters.is_chapter_block(
                {
                    "tag": "h2",
                    "text": "7",
                    "classes": ["chapterNumber"],
                },
                0,
                allow_heading_fallback=False,
            )
        )
        for block in (
            {
                "tag": "h2",
                "text": "A borrowed sentence",
                "classes": ["chapter-epigraph"],
            },
            {
                "tag": "h2",
                "text": "Another Fine Book",
                "classes": ["also-available-title"],
            },
            {
                "tag": "p",
                "text": "An invented epigraph sentence",
                "classes": ["part_ext"],
            },
            {
                "tag": "h2",
                "text": "ALSO BY INVENTED AUTHOR",
                "classes": ["chapter"],
            },
            {
                "tag": "p",
                "text": "Cap i.31",
                "classes": ["noindent"],
            },
            {
                "tag": "h4",
                "text": "3. A nested academic section",
                "classes": [],
            },
        ):
            with self.subTest(block=block):
                self.assertFalse(
                    chapters.is_chapter_block(
                        block,
                        0,
                        allow_heading_fallback=False,
                    )
                )
        self.assertTrue(
            chapters.is_chapter_block(
                {
                    "tag": "h2",
                    "text": "3. A major numbered division",
                    "classes": [],
                },
                0,
                allow_heading_fallback=False,
            )
        )

    def test_deterministic_epub_extract_strips_visual_blocks_without_deduping_body_text(self):
        from tests.epub_text import extract_clean_epub

        text = extract_clean_epub(self._write_illustrated_duplicate_epub_fixture())

        self.assertIn("[[Chapter]]Chapter One", text)
        self.assertEqual(text.count("The bell rang once."), 2)
        self.assertIn("The road continued.", text)
        self.assertNotIn("Plate I.", text)
        self.assertNotIn("A caption from a plate.", text)

    def test_deterministic_epub_extract_uses_semantic_classes_without_toc_or_headings(self):
        from tests.epub_text import extract_clean_epub

        text = extract_clean_epub(self._write_semantic_chapter_epub_fixture())
        markers = re.findall(r"\[\[Chapter\]\]([^\n]+)", text)

        self.assertEqual(markers, ["Rozdzial pierwszy", "Drugi rozdzial"])
        self.assertIn("Pierwszy akapit powiesci.", text)
        self.assertIn("Drugi akapit powiesci.", text)

    def test_deterministic_epub_extract_uses_direct_structure_not_toc_fragments(self):
        from tests.epub_text import extract_clean_epub

        text = extract_clean_epub(self._write_structural_chapter_components_epub_fixture())
        markers = re.findall(r"\[\[Chapter\]\]([^\n]+)", text)

        self.assertEqual(markers, ["1. Signals and Structure", "2. The Next Signal"])
        self.assertNotIn("[[Chapter]]11", text)
        self.assertNotIn("[[Chapter]]A nested section", text)
        self.assertNotIn("[[Chapter]]Another nested section", text)
        self.assertNotIn("[[Chapter]]1. A note", text)

    def test_deterministic_chapter_text_rejects_navigation_labels_and_keeps_embedded_label(self):
        from pandrator.logic.source_cleaning.deterministic import chapters

        self.assertFalse(
            chapters.is_chapter_block(
                {"tag": "p", "text": "13.96 million"},
                0,
                lang="en",
                allow_heading_fallback=False,
            )
        )
        self.assertFalse(
            chapters.is_chapter_block(
                {"tag": "h2", "text": "Page 175"},
                0,
                lang="en",
                allow_heading_fallback=False,
            )
        )
        self.assertFalse(
            chapters.is_chapter_block(
                {"tag": "h2", "text": "translated by François Raffoul"},
                0,
                lang="en",
                allow_heading_fallback=False,
            )
        )
        self.assertTrue(chapters.is_navigation_label("Page 175"))
        self.assertFalse(
            chapters.is_chapter_block(
                {"tag": "p", "text": "Book and Bed Shinjuku Hostel"},
                0,
                lang="en",
                allow_heading_fallback=False,
            )
        )
        self.assertTrue(
            chapters.is_chapter_block(
                {"tag": "h1", "text": "Antidote – Chapter 1"},
                0,
                lang="en",
                allow_heading_fallback=False,
            )
        )
        self.assertTrue(
            chapters.is_chapter_block(
                {"tag": "h1", "text": "10 • WHAT KIND OF MAN WAS MY FATHER?"},
                0,
                lang="en",
                allow_heading_fallback=False,
            )
        )
        self.assertFalse(
            chapters.is_chapter_block(
                {"tag": "p", "text": "10 • This is a numbered prose sentence."},
                0,
                lang="en",
                allow_heading_fallback=False,
            )
        )
        self.assertTrue(
            chapters.is_chapter_block(
                {
                    "tag": "h1",
                    "classes": ["chaptertitle"],
                    "text": "4. Baudolino falls in love with the empress",
                },
                0,
                lang="en",
                allow_heading_fallback=False,
            )
        )
        self.assertTrue(
            chapters.is_chapter_block(
                {"tag": "p", "classes": ["chapter-number"], "text": "4"},
                0,
                lang="en",
                allow_heading_fallback=False,
            )
        )
        self.assertFalse(
            chapters.is_chapter_block(
                {
                    "tag": "p",
                    "classes": ["Body-Text-Group_Body-Text--Chapter-Start"],
                    "text": "In fact, it was not easy.",
                },
                0,
                lang="en",
                allow_heading_fallback=False,
            )
        )

    def test_deterministic_epub_extract_keeps_named_front_and_back_matter(self):
        from tests.epub_text import extract_clean_epub

        text = extract_clean_epub(self._write_named_matter_epub_fixture())
        markers = re.findall(r"\[\[Chapter\]\]([^\n]+)", text)

        self.assertEqual(markers, ["Preface", "Introduction", "Chapter One", "Acknowledgements"])
        self.assertIn("This preface explains", text)
        self.assertIn("The author thanks", text)

    def test_deterministic_epub_extract_keeps_pagebreak_wrapped_prose_not_numeric_toc_entries(self):
        from tests.epub_text import extract_clean_epub

        text = extract_clean_epub(self._write_pagebreak_and_numeric_toc_epub_fixture())
        markers = re.findall(r"\[\[Chapter\]\]([^\n]+)", text)

        self.assertEqual(markers, ["Chapter One"])
        self.assertIn("The narrative survives the wrapper", text)
        self.assertIn("A substantive carry-over sentence", text)
        self.assertNotIn("[[Chapter]]1", text)
        self.assertNotIn("19", text)

    def test_deterministic_boilerplate_rules_require_metadata_line_or_copyright_year(self):
        from pandrator.logic.source_cleaning.deterministic import boilerplate

        self.assertTrue(boilerplate.is_boilerplate_text("Language: English"))
        self.assertFalse(
            boilerplate.is_boilerplate_text(
                "And he has invented a new language: nobody else can understand it."
            )
        )
        self.assertTrue(boilerplate.is_titlepage_metadata_text("(c) 2020 Example Press", {}))
        self.assertFalse(
            boilerplate.is_titlepage_metadata_text(
                "(c) Reasoned Opinion and the Commission's response.",
                {},
            )
        )

    def test_deterministic_titlepage_run_stops_at_numbered_section_heading(self):
        from pandrator.logic.source_cleaning.deterministic import (
            _strip_block_boilerplate,
        )

        blocks = [
            {"tag": "h1", "text": "The World of Parmenides", "parts": []},
            {"tag": "p", "text": "Essays on an Ancient Argument", "parts": []},
            {"tag": "h2", "text": "1 THE SIGNIFICANCE OF COSMOLOGY", "parts": []},
            {"tag": "p", "text": "The substantive discussion begins here.", "parts": []},
        ]

        cleaned = _strip_block_boilerplate(
            blocks,
            metadata={"title": "The World of Parmenides"},
            detected_lang="en",
            doc_href="Text/essay.xhtml",
        )

        self.assertEqual(
            ["1 THE SIGNIFICANCE OF COSMOLOGY", "The substantive discussion begins here."],
            [block["text"] for block in cleaned],
        )

    def test_deterministic_titlepage_run_does_not_promote_marketing_headings(self):
        from pandrator.logic.source_cleaning.deterministic import (
            _strip_block_boilerplate,
        )

        blocks = [
            {"tag": "h1", "text": "Invented Novel", "parts": []},
            {"tag": "h2", "text": "ANOTHER BOOK", "parts": []},
            {"tag": "p", "text": "“Gut-wrenching.”", "parts": []},
            {"tag": "p", "text": "—Invented Review", "parts": []},
            {"tag": "p", "text": "The actual narrative begins in this paragraph.", "parts": []},
        ]

        cleaned = _strip_block_boilerplate(
            blocks,
            metadata={"title": "Invented Novel"},
            detected_lang="en",
            doc_href="Text/frontmatter.xhtml",
        )

        self.assertEqual(
            ["The actual narrative begins in this paragraph."],
            [block["text"] for block in cleaned],
        )

    def test_deterministic_bare_numeric_heading_requires_nearby_matching_toc_target(self):
        from pandrator.logic.source_cleaning.deterministic import (
            _has_divergent_toc_title_for_number,
            _is_toc_validated_numbered_heading,
            _is_toc_validated_parent_heading,
        )

        blocks = [
            {"tag": "h2", "text": "1", "block_index": 23},
            {"tag": "p", "text": "The chapter opens here.", "block_index": 24},
        ]
        ids_by_block_index = {24: ["ch01"]}
        global_toc = {"text/body.xhtml#ch01": "1"}

        self.assertTrue(
            _is_toc_validated_numbered_heading(
                blocks,
                0,
                "Text/body.xhtml",
                ids_by_block_index,
                global_toc,
            )
        )
        self.assertFalse(
            _is_toc_validated_numbered_heading(
                blocks,
                0,
                "Text/body.xhtml",
                ids_by_block_index,
                {"text/body.xhtml#ch01": "Page 1"},
            )
        )
        self.assertTrue(
            _is_toc_validated_numbered_heading(
                [
                    {
                        "tag": "h2",
                        "text": "6",
                        "block_index": 0,
                        "id": "ch06",
                    }
                ],
                0,
                "Text/body.xhtml",
                {},
                {"text/body.xhtml#ch06": "6"},
            )
        )
        self.assertTrue(_has_divergent_toc_title_for_number("3", "Letter to a Hindu"))
        self.assertFalse(_has_divergent_toc_title_for_number("3", "3"))
        self.assertFalse(_has_divergent_toc_title_for_number("3", "3. An Invented Chapter"))
        self.assertTrue(
            _is_toc_validated_parent_heading(
                {"tag": "p", "text": "An Invented Work"},
                0,
                "An Invented Work",
                {2: "I", 10: "II"},
                {"title": "A Larger Collection"},
            )
        )

    def test_deterministic_epub_extract_does_not_create_chapter_for_image_only_toc_target(self):
        from tests.epub_text import extract_clean_epub

        text = extract_clean_epub(self._write_image_only_toc_target_epub_fixture())

        self.assertNotIn("[[Chapter]]Recipe One", text)

    def test_deterministic_chapter_id_and_footnote_filename_rules_require_specific_evidence(self):
        from pandrator.logic.source_cleaning.deterministic import chapters, footnotes

        self.assertFalse(
            chapters.has_direct_chapter_semantics(
                {"tag": "p", "id": "chi0000077", "text": "Dialogue."}
            )
        )
        self.assertTrue(
            chapters.has_direct_chapter_semantics(
                {"tag": "h1", "id": "ch7", "text": "Chapter Seven"}
            )
        )
        self.assertTrue(
            chapters.has_direct_chapter_semantics(
                {"tag": "h1", "id": "ch-iv", "text": "Chapter Four"}
            )
        )
        self.assertFalse(
            footnotes.is_footnote_file("Mihail_Notes_Off_The_Cuff_split_003.htm", 9000)
        )
        self.assertTrue(footnotes.is_footnote_file("chapter-001-fn.xhtml", 9000))
        self.assertFalse(footnotes.is_footnote_file("notes.xhtml", 9000, parsed_doc={"blocks": []}))
        self.assertTrue(
            footnotes.is_footnote_file(
                "notes.xhtml",
                9000,
                parsed_doc={"blocks": [{"id": "note-1"}, {"id": "note-2"}]},
            )
        )

    def test_deterministic_footnote_resolution_uses_relative_path_and_tolerates_fragment_case(self):
        from pandrator.logic.source_cleaning.deterministic.footnotes import (
            reposition_footnotes_in_document,
        )

        source_href = "OPS/Text/chapter.xhtml"
        source_block = {
            "block_index": 0,
            "id": "",
            "text": "Invented claim1.",
            "parts": [
                {"type": "text", "content": "Invented claim"},
                {
                    "type": "anchor",
                    "href": "../Notes/notes.xhtml#Note-1",
                    "id": "",
                    "class": "noteref",
                    "epub_type": "noteref",
                    "content": "1",
                },
                {"type": "text", "content": "."},
            ],
        }
        parsed_documents = {
            source_href: {"blocks": [source_block], "ids": {}},
            "OPS/Wrong/notes.xhtml": {
                "blocks": [
                    {
                        "block_index": 0,
                        "id": "note-1",
                        "text": "1. Wrong duplicate-basename note.",
                        "parts": [],
                    }
                ],
                "ids": {"note-1": 0},
            },
            "OPS/Notes/notes.xhtml": {
                "blocks": [
                    {
                        "block_index": 0,
                        "id": "note-1",
                        "text": "1. Correct invented note body.",
                        "parts": [],
                    }
                ],
                "ids": {"note-1": 0},
            },
        }

        lines = reposition_footnotes_in_document(
            source_href,
            [source_block],
            parsed_documents,
            set(),
            filter_citations=False,
        )

        self.assertEqual(
            ["Invented claim. [Footnote: Correct invented note body.]"],
            lines,
        )

    def test_deterministic_footnote_resolution_accepts_unfragmented_single_note_file(self):
        from pandrator.logic.source_cleaning.deterministic.footnotes import (
            reposition_footnotes_in_document,
        )

        source_href = "Text/chapter.xhtml"
        source_block = {
            "block_index": 0,
            "id": "",
            "text": "The claim1.",
            "parts": [
                {"type": "text", "content": "The claim"},
                {
                    "type": "anchor",
                    "href": "footnote1.html",
                    "id": "footnote1",
                    "class": "",
                    "epub_type": "",
                    "content": "1",
                },
                {"type": "text", "content": "."},
            ],
        }
        note_block = {
            "block_index": 0,
            "id": "footnote1",
            "text": "1. A single-file invented note body.",
            "parts": [],
        }
        parsed_documents = {
            source_href: {"blocks": [source_block], "ids": {}},
            "Text/footnote1.html": {"blocks": [note_block], "ids": {"footnote1": 0}},
        }

        lines = reposition_footnotes_in_document(
            source_href,
            [source_block],
            parsed_documents,
            set(),
            filter_citations=False,
        )

        self.assertEqual(
            ["The claim. [Footnote: A single-file invented note body.]"],
            lines,
        )

    def test_deterministic_footnote_resolution_prefers_duplicate_id_wrapper_with_body(self):
        from pandrator.logic.source_cleaning.deterministic.footnotes import (
            reposition_footnotes_in_document,
        )

        source_href = "Text/chapter.xhtml"
        source_block = {
            "block_index": 0,
            "id": "",
            "text": "The recipe1.",
            "parts": [
                {"type": "text", "content": "The recipe"},
                {
                    "type": "anchor",
                    "href": "notes.xhtml#footnote_1",
                    "id": "",
                    "class": "noteref",
                    "epub_type": "noteref",
                    "content": "1",
                },
                {"type": "text", "content": "."},
            ],
        }
        note_blocks = [
            {"block_index": 0, "id": "footnote_1", "text": "", "parts": []},
            {
                "block_index": 1,
                "id": "",
                "text": "* Cards used for an invented game.",
                "parts": [],
            },
            {"block_index": 2, "id": "footnote_1", "text": "", "parts": []},
        ]
        parsed_documents = {
            source_href: {"blocks": [source_block], "ids": {}},
            "Text/notes.xhtml": {"blocks": note_blocks, "ids": {"footnote_1": 2}},
        }

        lines = reposition_footnotes_in_document(
            source_href,
            [source_block],
            parsed_documents,
            set(),
            filter_citations=False,
        )

        self.assertEqual(
            ["The recipe. [Footnote: Cards used for an invented game.]"],
            lines,
        )

    def test_citation_checks_need_no_year_and_take_no_time(self):
        from pandrator.logic.source_cleaning.deterministic.footnotes import (
            classify_footnote_improved,
        )

        self.assertEqual(
            "reference", classify_footnote_improved("Cf. Plato, Republic.", "en")["class"]
        )
        self.assertEqual(
            "narrative",
            classify_footnote_improved("In 1950 Mary Brown met John Smith and Anne Hall.", "en")[
                "class"
            ],
        )
        started = time.perf_counter()
        classify_footnote_improved(
            "(" + "The distant hills remained silent. " * 2000 + " 1234)", "en"
        )
        self.assertLess(time.perf_counter() - started, 2.0)

    def test_deterministic_citation_filter_keeps_editorial_apparatus_note(self):
        from pandrator.logic.source_cleaning.deterministic.footnotes import (
            classify_footnote_improved,
        )

        editorial = "The Edited Draft has: “First Evenings” (p. 13)."
        bibliography = "Invented Author, Sample Book (Example Press, 2019), p. 13."

        self.assertEqual(
            classify_footnote_improved(editorial, "en")["class"],
            "narrative",
        )
        self.assertEqual(
            classify_footnote_improved(bibliography, "en")["class"],
            "reference",
        )

    def test_deterministic_citation_filter_needs_a_sign_of_a_citation(self):
        from pandrator.logic.source_cleaning.deterministic.footnotes import (
            classify_footnote_improved,
        )

        for language, note in (
            ("en", "Born Maria Salomea Skłodowska in Warsaw, 1867."),
            ("en", "The Battle of Hastings, 14 October 1066."),
            ("en", "King George V, 1910."),
            ("en", "King George V, 12 May 1910."),
            ("pl", "Pogrzeb Fryderyka Chopina, Paryż, 30 października 1849, o 12."),
            ("pl", "Bitwa pod Grunwaldem, 15 lipca 1410."),
            ("de", "Schlacht bei Leipzig, 16. bis 19. Oktober 1813."),
            ("ja", "1867年、ワルシャワ生まれ。"),
        ):
            with self.subTest(note=note):
                self.assertEqual(classify_footnote_improved(note, language)["class"], "narrative")
        for language, note in (
            ("en", "Ibid., 12."),
            ("en", "Smith, The Book (London, 1950)."),
            ("en", "Rawls, A Theory of Justice, 102."),
            ("en", "See Smith, The Book, 1950."),
            ("pl", "Tamże, s. 45."),
            ("pl", "Jan Kowalski, Dzieje Wisły, Warszawa 1999, s. 5."),
            ("de", "Anna Müller, Der Fluss, Berlin 1999, S. 12."),
            ("hu", "Kovács Anna, A folyó, Budapest 1999, 12. o."),
        ):
            with self.subTest(note=note):
                self.assertEqual(classify_footnote_improved(note, language)["class"], "reference")

    def test_epub_internal_noteref_is_not_navigation_or_toc(self):
        from bs4 import BeautifulSoup

        from pandrator.logic.source_cleaning.epub_adapter import _infer_role_candidates

        soup = BeautifulSoup(
            '<html><body><p>The claim<a href="#note-1" epub:type="noteref">1</a> continues.</p>'
            '<nav epub:type="toc"><ol><li><a href="chapter.xhtml">Chapter One</a></li></ol></nav>'
            "</body></html>",
            "html.parser",
        )

        prose = soup.find("p")
        toc_item = soup.find("li")
        assert prose is not None
        assert toc_item is not None
        prose_roles = _infer_role_candidates(
            prose, prose.get_text(" ", strip=True), "chapter.xhtml"
        )
        toc_roles = _infer_role_candidates(
            toc_item, toc_item.get_text(" ", strip=True), "nav.xhtml"
        )

        self.assertNotIn("navigation", prose_roles)
        self.assertNotIn("toc", prose_roles)
        self.assertIn("navigation", toc_roles)
        self.assertIn("toc", toc_roles)

    def test_epub_adapter_inherits_only_strong_ancestor_note_identity(self):
        from bs4 import BeautifulSoup

        from pandrator.logic.source_cleaning.epub_adapter import _infer_role_candidates

        soup = BeautifulSoup(
            '<div class="endnotes"><div class="endnote"><p>A real note body.</p></div></div>'
            '<div class="notes"><p>A generic editorial list.</p></div>',
            "html.parser",
        )
        paragraphs = soup.find_all("p")

        inherited_roles = _infer_role_candidates(
            paragraphs[0],
            paragraphs[0].get_text(" ", strip=True),
            "notes.xhtml",
        )
        generic_roles = _infer_role_candidates(
            paragraphs[1],
            paragraphs[1].get_text(" ", strip=True),
            "notes.xhtml",
        )

        self.assertIn("footnote", inherited_roles)
        self.assertNotIn("footnote", generic_roles)

    def test_epub_index_reserves_chapter_role_for_strong_structure(self):
        document = build_epub_source_document(
            self._write_structural_chapter_components_epub_fixture()
        )
        by_text = {block.text: block for block in document.blocks}

        self.assertIn("deterministic_chapter", by_text["Signals and Structure"].role_candidates)
        self.assertIn("deterministic_chapter", by_text["The Next Signal"].role_candidates)
        self.assertNotIn("deterministic_chapter", by_text["A nested section"].role_candidates)
        self.assertNotIn("deterministic_chapter", by_text["Another nested section"].role_candidates)
        self.assertFalse(
            any(
                "deterministic_chapter" in block.role_candidates
                for block in document.blocks
                if block.href == "toc.xhtml"
            )
        )

    def test_front_legal_detection_does_not_discard_large_mixed_xhtml(self):
        from pandrator.logic.source_cleaning.deterministic.boilerplate import (
            is_front_legal_document,
        )

        legal_page = [
            {"text": "Copyright 2026 Example Press"},
            {"text": "All rights reserved"},
            {"text": "ISBN 978-0-00-000000-0"},
        ]
        mixed_resource = [
            *legal_page,
            *(
                {"text": f"Narrative paragraph {index} with ordinary body text."}
                for index in range(120)
            ),
        ]

        self.assertTrue(is_front_legal_document(legal_page))
        self.assertFalse(is_front_legal_document(mixed_resource))

    def test_chapter_structure_analysis_suggests_complete_narrative_selector(self):
        document = SourceDocument(
            source_type="epub",
            source_path="sample.epub",
            filename="sample.epub",
            nav_titles=["Chapter I", "Chapter II"],
            blocks=[
                SourceBlock(
                    block_id="toc-1",
                    text="Chapter I",
                    line_start=1,
                    line_end=1,
                    tag="p",
                    classes=["toc"],
                    role_candidates=["toc", "heading_candidate"],
                ),
                SourceBlock(
                    block_id="chapter-1",
                    text="Chapter I",
                    line_start=2,
                    line_end=2,
                    tag="h2",
                    role_candidates=["heading", "heading_candidate"],
                ),
                SourceBlock(
                    block_id="chapter-2",
                    text="Chapter II",
                    line_start=3,
                    line_end=3,
                    tag="h2",
                    role_candidates=["heading", "heading_candidate"],
                ),
            ],
        )

        analysis = SourceCleaningTools(document).analyze_chapter_structure()

        self.assertEqual(analysis["numbered_heading_count"], 2)
        self.assertEqual(analysis["selector_suggestions"][0]["matched_blocks"], 2)
        self.assertEqual(analysis["selector_suggestions"][0]["likely_chapter_matches"], 2)

    def test_pdf_chapter_analysis_keeps_sections_and_numbered_notes_advisory(self):
        document = SourceDocument(
            source_type="pdf_structured",
            source_path="sample.pdf",
            filename="sample.pdf",
            blocks=[
                SourceBlock(
                    "chapter",
                    "CHAPTER I",
                    1,
                    1,
                    page=1,
                    role_candidates=["heading", "deterministic_chapter"],
                ),
                SourceBlock(
                    "section",
                    "SECTION 1. General observations",
                    2,
                    2,
                    page=2,
                    role_candidates=["heading", "deterministic_chapter"],
                ),
                SourceBlock(
                    "note",
                    "1. This numbered note was styled like a heading by the PDF.",
                    3,
                    3,
                    page=2,
                    role_candidates=["heading"],
                ),
            ],
        )

        analysis = SourceCleaningTools(document).analyze_chapter_structure()

        self.assertEqual(analysis["likely_chapter_count"], 1)
        self.assertEqual(analysis["numbered_heading_count"], 1)
        self.assertEqual(analysis["section_heading_count"], 1)
        self.assertEqual(
            [item["block_id"] for item in analysis["likely_chapters"]],
            ["chapter"],
        )

    def test_chapter_analysis_uses_indexed_block_lookup(self):
        document = SourceDocument(
            source_type="epub",
            source_path="large.epub",
            filename="large.epub",
            blocks=[
                SourceBlock(
                    block_id=f"block-{index}",
                    text=f"Chapter {index}",
                    line_start=index + 1,
                    line_end=index + 1,
                    source_index=index,
                    tag="h1",
                    role_candidates=["heading", "deterministic_chapter"],
                )
                for index in range(2_000)
            ],
        )
        tools = SourceCleaningTools(document)

        with patch.object(
            document,
            "block_by_id",
            side_effect=AssertionError("chapter analysis performed a linear lookup"),
        ):
            analysis = tools.analyze_chapter_structure(max_candidates=10)

        self.assertEqual(analysis["likely_chapter_count"], 2_000)
        self.assertTrue(analysis["likely_chapters_truncated"])

    def test_chapter_analysis_excludes_deterministic_non_narrative_roles(self):
        document = SourceDocument(
            source_type="epub",
            source_path="roles.epub",
            filename="roles.epub",
            blocks=[
                SourceBlock(
                    block_id="chapter",
                    text="Chapter 1",
                    line_start=1,
                    line_end=1,
                    source_index=0,
                    tag="h1",
                    role_candidates=["heading", "deterministic_chapter"],
                ),
                SourceBlock(
                    block_id="toc",
                    text="Chapter 2",
                    line_start=2,
                    line_end=2,
                    source_index=1,
                    tag="h2",
                    role_candidates=["heading", "deterministic_toc"],
                ),
                SourceBlock(
                    block_id="legal",
                    text="Chapter 3",
                    line_start=3,
                    line_end=3,
                    source_index=2,
                    tag="h2",
                    role_candidates=["heading", "deterministic_boilerplate"],
                ),
            ],
        )

        analysis = SourceCleaningTools(document).analyze_chapter_structure()

        self.assertEqual(analysis["likely_chapter_count"], 1)
        self.assertEqual(analysis["likely_chapters"][0]["block_id"], "chapter")

    def test_pdf_filename_metadata_ignores_managed_upload_uuid_prefix(self):
        document = build_source_document_from_text(
            "Front matter.",
            filename=(
                "738eb431-db64-49c6-bb28-73c68359804e-Schopenhauer, Arthur - Essays, Vol. 1.pdf"
            ),
        )

        self.assertEqual(
            document.metadata_candidates["author"][0]["value"],
            "Schopenhauer, Arthur",
        )
        self.assertEqual(
            document.metadata_candidates["title"][0]["value"],
            "Essays, Vol. 1",
        )

    def test_cleanup_structure_finds_inline_toc_and_complete_license_document(self):
        document = SourceDocument(
            source_type="epub",
            source_path="sample.epub",
            filename="sample.epub",
            blocks=[
                SourceBlock(
                    "title",
                    "Sample Book",
                    1,
                    1,
                    href="body.xhtml",
                    tag="h1",
                    role_candidates=["heading"],
                ),
                SourceBlock(
                    "toc-1",
                    "Chapter I",
                    2,
                    2,
                    href="body.xhtml",
                    tag="p",
                    classes=["toc"],
                    role_candidates=["toc"],
                ),
                SourceBlock(
                    "toc-2",
                    "Chapter II",
                    3,
                    3,
                    href="body.xhtml",
                    tag="p",
                    classes=["toc"],
                    role_candidates=["toc"],
                ),
                SourceBlock(
                    "toc-3",
                    "Chapter III",
                    4,
                    4,
                    href="body.xhtml",
                    tag="p",
                    classes=["toc"],
                    role_candidates=["toc"],
                ),
                SourceBlock(
                    "toc-4",
                    "Chapter IV",
                    5,
                    5,
                    href="body.xhtml",
                    tag="p",
                    classes=["toc"],
                    role_candidates=["toc"],
                ),
                SourceBlock("body", "The story begins.", 6, 6, href="body.xhtml", tag="p"),
                SourceBlock(
                    "license-1", "START: FULL LICENSE", 7, 7, href="license.xhtml", tag="div"
                ),
                SourceBlock(
                    "license-2",
                    "THE FULL PROJECT GUTENBERG LICENSE",
                    8,
                    8,
                    href="license.xhtml",
                    tag="h2",
                ),
                SourceBlock(
                    "license-3",
                    "Project Gutenberg terms of use",
                    9,
                    9,
                    href="license.xhtml",
                    tag="div",
                ),
                SourceBlock(
                    "license-4",
                    "Redistributing Project Gutenberg works",
                    10,
                    10,
                    href="license.xhtml",
                    tag="div",
                ),
            ],
        )

        analysis = SourceCleaningTools(document).analyze_cleanup_structure()
        selectors = [item["selector"] for item in analysis["candidate_groups"]]

        self.assertIn({"class": "toc"}, selectors)
        self.assertIn({"href": "license.xhtml"}, selectors)
        self.assertNotIn({"href": "body.xhtml"}, selectors)
        self.assertEqual(analysis["toc_block_count"], 4)
        self.assertEqual(analysis["likely_boilerplate_block_count"], 4)

    def test_tools_search_preview_repeated_lines_and_footnotes(self):
        text = "\f".join(
            [
                "\n".join(
                    [
                        "Strange Book",
                        "1",
                        "Running Header",
                        "Chapter One",
                        "Story begins here.",
                        "1. A footnote on page one.",
                    ]
                ),
                "\n".join(
                    [
                        "2",
                        "Running Header",
                        "Chapter Two",
                        "Story continues here.",
                        "2. A footnote on page two.",
                    ]
                ),
                "\n".join(
                    [
                        "3",
                        "Running Header",
                        "The end.",
                    ]
                ),
            ]
        )
        document = build_source_document_from_text(text, filename="Author - Strange Book.pdf")
        tools = SourceCleaningTools(document)

        hits = tools.search("begins OR continues")
        self.assertEqual(len(hits), 2)

        preview = tools.preview(around_hit_id=hits[0]["hit_id"], before=1, after=1)
        preview_text = "\n".join(block["text"] for block in preview["blocks"])
        self.assertIn("Chapter One", preview_text)
        self.assertIn("Story begins here.", preview_text)

        repeated = tools.list_repeated_lines(min_repeats=3)
        self.assertEqual(repeated[0]["text"], "Running Header")
        self.assertEqual(repeated[0]["count"], 3)

        self.assertEqual(tools.find_footnote_candidates(), [])
        footnotes = tools.find_footnote_candidates(include_ambiguous=True)
        self.assertEqual(len(footnotes), 2)
        self.assertTrue(
            all(item["candidate_kind"] == "ambiguous_numbered_line" for item in footnotes)
        )
        self.assertTrue(all(item["evidence_strength"] == "low" for item in footnotes))

        headings = tools.find_heading_candidates()
        heading_texts = {item["text"] for item in headings}
        self.assertIn("Chapter One", heading_texts)
        self.assertIn("Chapter Two", heading_texts)

    def test_preview_caps_large_ranges_and_returns_structural_summary(self):
        document = build_source_document_from_text(
            "\n".join(f"Line {index}" for index in range(1, 101)),
            filename="large-preview.txt",
        )

        preview = SourceCleaningTools(document).preview(
            start_line=1,
            end_line=100,
            max_blocks=10,
        )

        self.assertEqual(preview["matched_blocks"], 100)
        self.assertEqual(preview["returned_blocks"], 10)
        self.assertTrue(preview["truncated"])
        self.assertEqual(preview["blocks"][0]["line_start"], 1)
        self.assertEqual(preview["blocks"][-1]["line_start"], 100)
        self.assertEqual(preview["tag_counts"]["<none>"], 100)

    def test_pdf_fixture_detects_page_numbers_repeated_headers_and_removes_them(self):
        text = "\f".join(
            [
                "\n".join(["1", "Le Livre Etrange", "Chapitre I", "Le vent se leva."]),
                "\n".join(["2", "Le Livre Etrange", "Chapitre II", "La porte s'ouvrit."]),
                "\n".join(["3", "Le Livre Etrange", "Fin", "Tout redevint calme."]),
            ]
        )
        document = build_source_document_from_text(text, filename="Auteur - Le Livre Etrange.pdf")
        tools = SourceCleaningTools(document)
        repeated = tools.list_repeated_lines(min_repeats=3)
        page_number_blocks = [
            block for block in document.blocks if "page_number" in block.role_candidates
        ]

        self.assertEqual(repeated[0]["text"], "Le Livre Etrange")
        self.assertEqual(len(page_number_blocks), 3)

        header_blocks = repeated[0]["block_ids"]
        result = apply_cleaning_operations(
            document,
            [
                {"op": "delete_blocks", "block_ids": header_blocks, "reason": "running header"},
                {
                    "op": "delete_blocks",
                    "block_ids": [block.block_id for block in page_number_blocks],
                    "reason": "page numbers",
                },
            ],
        )

        self.assertNotIn("Le Livre Etrange", result.cleaned_text)
        self.assertNotRegex(result.cleaned_text, r"(^|\n\n)[123](\n\n|$)")
        self.assertIn("Chapitre I", result.cleaned_text)

    def test_pdf_output_rejoins_clear_layout_seams_after_marginal_deletion(self):
        prose_attributes = {
            "page_size": [500, 700],
            "font_size": 11,
            "source_lines": 2,
            "source_method": "native",
            "reading_order": "top_to_bottom",
            "direction": [1.0, 0.0],
        }
        document = SourceDocument(
            source_type="pdf_structured",
            source_path="fixture.pdf",
            filename="fixture.pdf",
            blocks=[
                SourceBlock(
                    "pdf:1:1",
                    "The sentence deliberately continues into the next nearby source block",
                    1,
                    1,
                    page=1,
                    attributes={**prose_attributes, "bbox": [72, 100, 430, 150]},
                ),
                SourceBlock(
                    "pdf:1:2",
                    "1",
                    2,
                    2,
                    page=1,
                    role_candidates=["page_number", "repeated_marginal"],
                    attributes={**prose_attributes, "bbox": [245, 680, 255, 690]},
                ),
                SourceBlock(
                    "pdf:1:3",
                    "Running Header",
                    3,
                    3,
                    page=1,
                    role_candidates=["repeated_marginal"],
                    attributes={**prose_attributes, "bbox": [72, 20, 180, 30]},
                ),
                SourceBlock(
                    "pdf:1:4",
                    "the nearby continuation without an audible paragraph break.",
                    4,
                    4,
                    page=1,
                    attributes={
                        **prose_attributes,
                        "bbox": [72, 155, 430, 220],
                        "layout_continuation_from_block_id": "pdf:1:1",
                        "layout_continuation_join": "space",
                    },
                ),
                SourceBlock("pdf:2:3", "Chapter 2", 5, 5, page=2),
                SourceBlock(
                    "pdf:2:4",
                    "lowercase text begins a genuinely new chapter paragraph.",
                    6,
                    6,
                    page=2,
                ),
            ],
        )

        result = apply_cleaning_operations(
            document,
            [
                {
                    "op": "delete_blocks",
                    "block_ids": ["pdf:1:2", "pdf:1:3"],
                    "reason": "verified running margins",
                }
            ],
        )

        self.assertIn(
            "The sentence deliberately continues into the next nearby source block "
            "the nearby continuation without an audible "
            "paragraph break.",
            result.cleaned_text,
        )
        self.assertIn(
            "paragraph break.\n\nChapter 2\n\nlowercase text begins",
            result.cleaned_text,
        )
        self.assertEqual(result.report["layout_continuation_join_count"], 1)

        epub_document = SourceDocument(
            source_type="epub",
            source_path="fixture.epub",
            filename="fixture.epub",
            blocks=[
                SourceBlock("epub:1", "A deliberately open paragraph", 1, 1),
                SourceBlock("epub:2", "lowercase text remains a separate EPUB block.", 2, 2),
            ],
        )
        epub_result = apply_cleaning_operations(epub_document, [])
        self.assertIn(
            "A deliberately open paragraph\n\nlowercase text remains",
            epub_result.cleaned_text,
        )
        self.assertEqual(epub_result.report["layout_continuation_join_count"], 0)

    def test_page_continuation_respects_a_reviewed_chapter_boundary(self):
        cases = (
            (
                "space",
                "A paragraph begins here",
                "and continues on the next page.",
                "A paragraph begins here and continues on the next page.",
            ),
            (
                "remove_hyphen",
                "An inter-",
                "national example continues here.",
                "An international example continues here.",
            ),
            (
                "keep_hyphen",
                "A well-",
                "known example continues here.",
                "A well-known example continues here.",
            ),
        )
        for mode, previous_text, continuation_text, joined_text in cases:
            with self.subTest(mode=mode):
                previous = SourceBlock(
                    block_id="pdf:1:1",
                    text=previous_text,
                    line_start=1,
                    line_end=1,
                    page=1,
                )
                continuation = SourceBlock(
                    block_id="pdf:2:1",
                    text=continuation_text,
                    line_start=2,
                    line_end=2,
                    page=2,
                    attributes={
                        "continuation_from_block_id": previous.block_id,
                        "continuation_join": mode,
                    },
                )
                document = SourceDocument(
                    source_type="pdf_structured",
                    source_path="fixture.pdf",
                    filename="fixture.pdf",
                    blocks=[previous, continuation],
                )
                original = document.to_dict()
                control = apply_cleaning_operations(document, [])
                self.assertEqual(control.cleaned_text, joined_text)
                self.assertEqual(control.report["page_continuation_join_count"], 1)

                mark = {
                    "op": "mark_chapter",
                    "block_id": previous.block_id,
                    "title": "Chapter One",
                }
                result = apply_cleaning_operations(document, [mark])
                self.assertEqual(
                    result.cleaned_text,
                    f"[[Chapter]]Chapter One\n\n{continuation_text}",
                )
                self.assertEqual(result.report["page_continuation_join_count"], 0)
                self.assertEqual(result.report["chapter_count"], 1)
                self.assertEqual(result.report["cleaned_block_count"], 2)
                self.assertEqual(len(result.applied_operations), 1)
                self.assertEqual(result.skipped_operations, [])

                unmarked = apply_cleaning_operations(
                    document,
                    [mark, {"op": "unmark_chapter", "block_id": previous.block_id}],
                )
                self.assertEqual(unmarked.cleaned_text, joined_text)
                self.assertEqual(unmarked.report["page_continuation_join_count"], 1)
                self.assertEqual(unmarked.report["chapter_count"], 0)
                self.assertEqual(document.to_dict(), original)

    def test_apply_cleaning_operations_writes_artifacts_and_diff(self):
        document = build_source_document_from_text(
            "\n".join(
                [
                    "Copyright 2026 Publisher",
                    "Chapter One",
                    "Narration begins.",
                    "1. Footnote to remove.",
                    "Typoo line.",
                ]
            ),
            filename="Author - Title.pdf",
        )
        output_dir = os.path.join(self.temp_dir.name, "_source_cleaning")
        chapter_block = next(block for block in document.blocks if block.text == "Chapter One")
        typo_block = next(block for block in document.blocks if block.text == "Typoo line.")

        operations = [
            {"op": "set_metadata", "title": "Title", "author": "Author", "language": "en"},
            {"op": "delete_range", "start_line": 1, "end_line": 1, "reason": "copyright"},
            {"op": "mark_chapter", "block_id": chapter_block.block_id, "title": "Chapter One"},
            {
                "op": "delete_blocks",
                "block_ids": [document.blocks[3].block_id],
                "reason": "footnote",
            },
            {
                "op": "replace_range",
                "start_line": typo_block.line_start,
                "end_line": typo_block.line_end,
                "replacement": "Typo line.",
                "reason": "small OCR typo",
            },
        ]
        result = apply_cleaning_operations(document, operations)
        from pandrator.logic.source_cleaning import write_cleaning_artifacts

        write_cleaning_artifacts(document, operations, result, output_dir)

        self.assertIn("[[Chapter]]Chapter One", result.cleaned_text)
        self.assertIn("Narration begins.", result.cleaned_text)
        self.assertIn("Typo line.", result.cleaned_text)
        self.assertNotIn("Copyright", result.cleaned_text)
        self.assertNotIn("Footnote", result.cleaned_text)
        self.assertEqual(result.metadata["artist"], "Author")
        with open(os.path.join(output_dir, "diff.patch"), encoding="utf-8") as handle:
            diff_text = handle.read()
        self.assertIn("-Copyright 2026 Publisher", diff_text)
        self.assertIn("+[[Chapter]]Chapter One", diff_text)

        expected_files = {
            "raw_text.txt",
            "cleaned_text.txt",
            "cleaning_rules.json",
            "cleaning_report.json",
            "diff.patch",
        }
        self.assertTrue(expected_files.issubset(set(os.listdir(output_dir))))
        self.assertNotIn("raw_index.json", os.listdir(output_dir))
        with open(
            os.path.join(output_dir, "cleaning_report.json"), "r", encoding="utf-8"
        ) as file_handle:
            report = json.load(file_handle)
        self.assertEqual(report["chapter_count"], 1)
        self.assertEqual(report["deleted_block_count"], 2)

    def test_large_replace_operation_is_guarded(self):
        document = build_source_document_from_text(
            "\n".join(["line 1", "line 2", "line 3", "line 4", "line 5", "line 6"]),
            filename="sample.pdf",
        )

        result = apply_cleaning_operations(
            document,
            [
                {
                    "op": "replace_range",
                    "start_line": 1,
                    "end_line": 6,
                    "replacement": "too much",
                }
            ],
            max_replace_lines=2,
        )

        self.assertEqual(len(result.applied_operations), 0)
        self.assertEqual(len(result.skipped_operations), 1)
        self.assertIn("exceeds guard", result.skipped_operations[0]["reason"])
        self.assertIn("line 6", result.cleaned_text)

    def test_replace_block_repairs_a_confirmed_extraction_defect(self):
        document = build_source_document_from_text(
            "The narra tive begins here.",
            filename="sample.pdf",
        )
        block = document.blocks[0]

        result = apply_cleaning_operations(
            document,
            [
                {
                    "op": "replace_block",
                    "block_id": block.block_id,
                    "replacement": "The narrative begins here.",
                    "reason": "word split during extraction",
                }
            ],
        )

        self.assertEqual("The narrative begins here.", result.cleaned_text)
        self.assertEqual(1, len(result.applied_operations))

    def test_unmark_chapter_reverses_an_earlier_deterministic_marker(self):
        document = build_source_document_from_text(
            "Running Header\nNarration.", filename="sample.pdf"
        )
        header = document.blocks[0]
        result = apply_cleaning_operations(
            document,
            [
                {
                    "op": "mark_chapter",
                    "block_id": header.block_id,
                    "reason": "deterministic candidate",
                },
                {
                    "op": "unmark_chapter",
                    "block_id": header.block_id,
                    "reason": "reviewed as a running header",
                },
            ],
        )

        self.assertNotIn("[[Chapter]]", result.cleaned_text)
        self.assertEqual(result.report["chapter_count"], 0)
        self.assertTrue(result.applied_operations[-1]["details"]["unmarked_chapter"])

    def test_chapter_agent_can_unmark_a_deterministic_baseline_marker(self):
        document = build_source_document_from_text(
            "Running Header\nNarration.", filename="sample.pdf"
        )
        header = document.blocks[0]
        response = json.dumps(
            {
                "action": "finish",
                "summary": "The scheduled marker is a running header, not a chapter.",
                "confidence": 0.95,
                "operations": [
                    {
                        "op": "unmark_chapter",
                        "block_id": header.block_id,
                        "reason": "reviewed as a running header",
                    }
                ],
            }
        )

        agent_result = run_source_cleaning_agent(
            document,
            config=SourceCleaningAgentConfig(
                phase_name="chapter_marking",
                max_iterations=1,
                require_verified_finish_for_long_sources=False,
                baseline_operations=[
                    {
                        "op": "mark_chapter",
                        "block_id": header.block_id,
                        "reason": "deterministic candidate",
                    }
                ],
            ),
            completion_func=lambda **_kwargs: response,
        )
        cleaned = apply_cleaning_operations(
            document,
            [
                {
                    "op": "mark_chapter",
                    "block_id": header.block_id,
                    "reason": "deterministic candidate",
                },
                *agent_result.operations,
            ],
        )

        self.assertEqual(agent_result.operations[0]["op"], "unmark_chapter")
        self.assertEqual(cleaned.report["chapter_count"], 0)

    def test_agent_runs_json_tool_loop_with_fake_completion(self):
        document = build_source_document_from_text(
            "\n".join(
                [
                    "Copyright 2026 Publisher",
                    "Chapter One",
                    "Narration begins.",
                ]
            ),
            filename="Author - Title.pdf",
        )
        chapter_block = next(block for block in document.blocks if block.text == "Chapter One")
        responses = iter(
            [
                '{"action":"search","arguments":{"query":"Copyright OR Chapter","max_hits":5}}',
                (
                    "```json\n"
                    "{"
                    '"action":"finish",'
                    '"summary":"Found copyright and chapter heading.",'
                    '"confidence":0.82,'
                    '"operations":['
                    '{"op":"delete_range","start_line":1,"end_line":1,"reason":"copyright"},'
                    '{"op":"mark_chapter","block_id":"'
                    + chapter_block.block_id
                    + '","title":"Chapter One"}'
                    "]"
                    "}\n"
                    "```"
                ),
            ]
        )

        def fake_completion(**_kwargs):
            return next(responses)

        result = run_source_cleaning_agent(
            document,
            config=SourceCleaningAgentConfig(max_iterations=4),
            completion_func=fake_completion,
        )

        self.assertEqual(len(result.tool_trace), 1)
        self.assertEqual(result.tool_trace[0]["action"], "search")
        self.assertEqual(len(result.operations), 2)
        self.assertAlmostEqual(result.confidence, 0.82)

    def test_agent_dispatches_selector_preview_tool(self):
        document = build_source_document_from_text(
            "\n".join(["Contents", "Chapter One", "Story."]),
            filename="sample.pdf",
        )
        responses = iter(
            [
                '{"action":"preview_selector","arguments":{"selector":{"text_regex":"Chapter"},"max_blocks":5}}',
                '{"action":"finish","summary":"done","confidence":0.5,"operations":[]}',
            ]
        )

        def fake_completion(**_kwargs):
            return next(responses)

        result = run_source_cleaning_agent(
            document,
            config=SourceCleaningAgentConfig(max_iterations=3),
            completion_func=fake_completion,
        )

        self.assertEqual(result.tool_trace[0]["action"], "preview_selector")
        self.assertEqual(result.tool_trace[0]["observation"]["matched_blocks"], 1)

    def test_agent_rejects_incomplete_chapter_finish_then_accepts_bulk_selector(self):
        document = build_source_document_from_text(
            "\n".join(
                [
                    "Chapter I",
                    "Story one.",
                    "Chapter II",
                    "Story two.",
                    "Chapter III",
                    "Story three.",
                    "Chapter IV",
                    "Story four.",
                ]
            ),
            filename="sample.pdf",
        )
        first_chapter = next(block for block in document.blocks if block.text == "Chapter I")
        responses = iter(
            [
                (
                    '{"action":"finish","summary":"sampled chapters","confidence":0.5,"operations":['
                    '{"op":"mark_chapter","block_id":"'
                    + first_chapter.block_id
                    + '","title":"Chapter I"}'
                    "]}"
                ),
                (
                    '{"action":"finish","summary":"complete chapter pattern","confidence":0.9,"operations":['
                    '{"op":"mark_chapters_by_selector","selector":{"text_regex":"^Chapter [IV]+$"},'
                    '"reason":"all narrative chapter headings"}'
                    "]}"
                ),
            ]
        )

        result = run_source_cleaning_agent(
            document,
            config=SourceCleaningAgentConfig(phase_name="chapter_marking", max_iterations=3),
            completion_func=lambda **_kwargs: next(responses),
        )
        cleaned = apply_cleaning_operations(document, result.operations)

        self.assertEqual(len(result.finish_reviews), 2)
        self.assertIn("finish_review", [item["action"] for item in result.tool_trace])
        self.assertEqual(cleaned.report["chapter_count"], 4)

    def test_agent_rejects_finish_with_remaining_toc_and_license(self):
        document = SourceDocument(
            source_type="epub",
            source_path="sample.epub",
            filename="sample.epub",
            blocks=[
                SourceBlock(
                    "toc-1",
                    "Chapter I",
                    1,
                    1,
                    href="body.xhtml",
                    classes=["toc"],
                    role_candidates=["toc"],
                ),
                SourceBlock(
                    "toc-2",
                    "Chapter II",
                    2,
                    2,
                    href="body.xhtml",
                    classes=["toc"],
                    role_candidates=["toc"],
                ),
                SourceBlock(
                    "toc-3",
                    "Chapter III",
                    3,
                    3,
                    href="body.xhtml",
                    classes=["toc"],
                    role_candidates=["toc"],
                ),
                SourceBlock(
                    "toc-4",
                    "Chapter IV",
                    4,
                    4,
                    href="body.xhtml",
                    classes=["toc"],
                    role_candidates=["toc"],
                ),
                SourceBlock(
                    "body",
                    "The story begins here, in a long enough passage that the license is only a small part of the book.",
                    5,
                    5,
                    href="body.xhtml",
                ),
                SourceBlock("license-1", "START: FULL LICENSE", 6, 6, href="license.xhtml"),
                SourceBlock(
                    "license-2", "THE FULL PROJECT GUTENBERG LICENSE", 7, 7, href="license.xhtml"
                ),
                SourceBlock(
                    "license-3", "Project Gutenberg terms of use", 8, 8, href="license.xhtml"
                ),
                SourceBlock(
                    "license-4",
                    "Redistributing Project Gutenberg works",
                    9,
                    9,
                    href="license.xhtml",
                ),
            ],
        )
        responses = iter(
            [
                '{"action":"finish","summary":"done","confidence":0.8,"operations":[]}',
                (
                    '{"action":"finish","summary":"complete cleanup","confidence":0.9,"operations":['
                    '{"op":"delete_by_selector","selector":{"role":"toc"},"reason":"all TOC variants"},'
                    '{"op":"delete_by_selector","selector":{"href":"license.xhtml"},"reason":"complete license document"}'
                    "]}"
                ),
            ]
        )

        result = run_source_cleaning_agent(
            document,
            config=SourceCleaningAgentConfig(phase_name="chapter_marking", max_iterations=3),
            completion_func=lambda **_kwargs: next(responses),
        )
        cleaned = apply_cleaning_operations(document, result.operations)

        self.assertEqual(len(result.finish_reviews), 2)
        self.assertEqual(
            cleaned.cleaned_text,
            "The story begins here, in a long enough passage that the license is only a small part of the book.",
        )

    def test_long_source_requires_inspection_then_auto_evaluates_finish(self):
        document = build_source_document_from_text(
            "\n".join(f"Line {index}" for index in range(1, 51)),
            filename="long-source.txt",
        )
        operations = [{"op": "mark_chapter", "start_line": 1, "title": "Line 1"}]
        operations_json = json.dumps(operations)
        responses = iter(
            [
                '{"action":"finish","summary":"too soon","confidence":0.2,"operations":'
                + operations_json
                + "}",
                '{"action":"inspect_document_structure","arguments":{"max_documents":10}}',
                '{"action":"finish","summary":"inspected and evaluated","confidence":0.8,"operations":'
                + operations_json
                + "}",
            ]
        )
        result = run_source_cleaning_agent(
            document,
            config=SourceCleaningAgentConfig(max_iterations=4, max_finish_reviews=0),
            completion_func=lambda **_kwargs: next(responses),
        )

        actions = [item["action"] for item in result.tool_trace]
        self.assertEqual(actions, ["workflow_review", "inspect_document_structure"])
        self.assertEqual(result.operations, operations)
        self.assertEqual(result.summary, "inspected and evaluated")

    def test_long_source_batch_inspection_reduces_turns_and_satisfies_workflow(self):
        document = build_source_document_from_text(
            "\n".join(f"Line {index}" for index in range(1, 101)),
            filename="long-source.txt",
        )
        operations = [{"op": "mark_chapter", "start_line": 1, "title": "Line 1"}]
        operations_json = json.dumps(operations)
        responses = iter(
            [
                (
                    '{"action":"batch","arguments":{"commands":['
                    '{"action":"preview","arguments":{"start_line":1,"end_line":100,"max_blocks":8}},'
                    '{"action":"regex_search","arguments":{"pattern":"^Line (1|100)$","max_hits":5}}'
                    "]}}"
                ),
                '{"action":"finish","summary":"batched and evaluated","confidence":0.8,"operations":'
                + operations_json
                + "}",
            ]
        )
        request_messages = []

        def fake_completion(**kwargs):
            request_messages.append(kwargs["messages"])
            return next(responses)

        result = run_source_cleaning_agent(
            document,
            config=SourceCleaningAgentConfig(max_iterations=4, max_finish_reviews=0),
            completion_func=fake_completion,
        )

        self.assertEqual(result.iterations, 2)
        self.assertEqual(result.operations, operations)
        batch = result.tool_trace[0]["observation"]
        self.assertEqual(batch["executed_commands"], 2)
        self.assertEqual(batch["results"][0]["observation"]["returned_blocks"], 8)
        batch_feedback = request_messages[1][-1]["content"]
        self.assertNotIn("<truncated>", batch_feedback)
        self.assertIn('"action": "preview"', batch_feedback)
        self.assertIn('"action": "regex_search"', batch_feedback)

    def test_agent_compacts_older_tool_turns_into_bounded_evidence_ledger(self):
        document = build_source_document_from_text(
            "\n".join(f"Line {index} " + ("narrative " * 20) for index in range(1, 101)),
            filename="long-source.txt",
        )
        responses = iter(
            [
                '{"action":"preview","arguments":{"start_line":1,"end_line":100,"max_blocks":16}}',
                '{"action":"preview","arguments":{"start_line":1,"end_line":50,"max_blocks":16}}',
                '{"action":"preview","arguments":{"start_line":51,"end_line":100,"max_blocks":16}}',
                '{"action":"preview","arguments":{"start_line":20,"end_line":80,"max_blocks":16}}',
                '{"action":"finish","summary":"done","confidence":0.5,"operations":[]}',
            ]
        )
        request_sizes = []

        def fake_completion(**kwargs):
            request_sizes.append(
                sum(len(str(item.get("content") or "")) for item in kwargs["messages"])
            )
            return next(responses)

        result = run_source_cleaning_agent(
            document,
            config=SourceCleaningAgentConfig(
                max_iterations=5,
                require_verified_finish_for_long_sources=False,
                recent_detailed_turns=1,
                max_evidence_ledger_chars=1800,
                max_finish_reviews=0,
            ),
            completion_func=fake_completion,
        )

        self.assertEqual(len(request_sizes), 5)
        self.assertLess(max(request_sizes), request_sizes[0] + 16000)
        self.assertEqual(result.llm_usage["max_request_context_chars"], max(request_sizes))

    def test_long_source_does_not_accept_unverified_finish_at_iteration_limit(self):
        document = build_source_document_from_text(
            "\n".join(f"Line {index}" for index in range(1, 51)),
            filename="long-source.txt",
        )

        result = run_source_cleaning_agent(
            document,
            config=SourceCleaningAgentConfig(max_iterations=1),
            completion_func=lambda **_kwargs: (
                '{"action":"finish","summary":"too soon","confidence":0.2,'
                '"operations":[{"op":"delete_range","start_line":1,"end_line":20}]}'
            ),
        )

        self.assertFalse(result.operations)
        self.assertEqual(result.tool_trace[0]["action"], "workflow_review")
        self.assertTrue(any("inspection tool" in warning for warning in result.warnings))

    def test_agent_aggregates_litellm_usage_and_cost(self):
        document = build_source_document_from_text("Title\nNarration.", filename="sample.pdf")
        responses = iter(
            [
                llm_handler.ChatCompletionResult(
                    content='{"action":"find_metadata_candidates","arguments":{}}',
                    model="openai/test-model",
                    usage={"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
                    cost=0.001,
                    cost_source="litellm_hidden_params",
                ),
                llm_handler.ChatCompletionResult(
                    content='{"action":"finish","summary":"done","confidence":0.8,"operations":[]}',
                    model="openai/test-model",
                    usage={"prompt_tokens": 140, "completion_tokens": 10, "total_tokens": 150},
                    cost=0.002,
                    cost_source="litellm_hidden_params",
                ),
            ]
        )

        result = run_source_cleaning_agent(
            document,
            config=SourceCleaningAgentConfig(max_iterations=3),
            completion_func=lambda **_kwargs: next(responses),
        )

        self.assertEqual(result.llm_usage["call_count"], 2)
        self.assertEqual(result.llm_usage["prompt_tokens"], 240)
        self.assertEqual(result.llm_usage["completion_tokens"], 30)
        self.assertEqual(result.llm_usage["total_tokens"], 270)
        self.assertEqual(result.llm_usage["uncached_prompt_tokens"], 240)
        self.assertAlmostEqual(result.llm_usage["cost_usd"], 0.003)
        self.assertEqual(result.llm_usage["cost_available_calls"], 2)

    def test_parse_json_command_extracts_fenced_json(self):
        command, error = parse_json_command(
            'Here is the command:\n```json\n{"action":"find_metadata_candidates","arguments":{}}\n```'
        )

        self.assertFalse(error)
        self.assertEqual(command["action"], "find_metadata_candidates")

    def test_parse_json_command_accepts_extra_text_and_adjacent_objects(self):
        command, error = parse_json_command(
            '{"action":"search","arguments":{"query":"chapter"}}\n'
            '{"action":"find_heading_candidates","arguments":{"max_candidates":20}}'
        )

        self.assertFalse(error)
        self.assertEqual(command["action"], "search")

        command_with_tail, tail_error = parse_json_command(
            '```json\n{"action":"preview","arguments":{"start_line":1,"end_line":5}}\n```\n'
            "I will inspect this before deciding."
        )

        self.assertFalse(tail_error)
        self.assertEqual(command_with_tail["action"], "preview")

    def test_parse_json_command_rejects_object_without_action(self):
        command, error = parse_json_command('{"summary":"missing action","operations":[]}')

        self.assertEqual(command, {})
        self.assertIn("non-empty action", error)

    def test_parse_json_command_infers_finish_for_complete_final_payload(self):
        command, error = parse_json_command(
            '{"summary":"done","confidence":0.9,"operations":[{"op":"delete_range","start_line":1,"end_line":2}]}'
        )

        self.assertFalse(error)
        self.assertEqual(command["action"], "finish")

    def test_litellm_response_metadata_extracts_usage_and_hidden_cost(self):
        class _FakeResponse:
            _hidden_params = {"response_cost": 0.0123}

            def model_dump(self, mode=None):
                return {
                    "id": "response-1",
                    "model": "openai/test-model",
                    "choices": [{"message": {"content": "hello"}}],
                    "usage": {
                        "prompt_tokens": 11,
                        "completion_tokens": 4,
                        "total_tokens": 15,
                    },
                }

        result = llm_handler._extract_chat_completion_result(_FakeResponse())

        self.assertEqual(result.content, "hello")
        self.assertEqual(result.usage["total_tokens"], 15)
        assert result.cost is not None
        self.assertAlmostEqual(result.cost, 0.0123)
        self.assertEqual(result.cost_source, "litellm_hidden_params")

    def test_validator_warns_about_high_deletion_and_missing_chapters(self):
        document = build_source_document_from_text(
            "\n".join(f"line {index}" for index in range(1, 51)),
            filename="sample.pdf",
        )
        result = apply_cleaning_operations(
            document,
            [{"op": "delete_range", "start_line": 1, "end_line": 25, "reason": "test"}],
        )

        validation = validate_cleaning_result(document, result, remove_footnotes=False)

        self.assertFalse(validation.errors)
        joined_warnings = "\n".join(validation.warnings)
        self.assertIn("deletion ratio", joined_warnings.lower())
        self.assertIn("No chapter markers", joined_warnings)
        self.assertFalse(validation.blocking_warnings)

    def test_validator_warns_about_suspiciously_low_chapter_count(self):
        document = build_source_document_from_text(
            "\n".join(["Chapter One"] + [f"line {index}" for index in range(2, 401)]),
            filename="sample.pdf",
        )
        document.nav_titles = ["Chapter One", "Chapter Two", "Chapter Three", "Chapter Four"]
        result = apply_cleaning_operations(
            document,
            [{"op": "mark_chapter", "start_line": 1, "title": "Chapter One"}],
        )

        validation = validate_cleaning_result(document, result, remove_footnotes=False)

        joined_warnings = "\n".join(validation.warnings)
        self.assertIn("Only one chapter marker", joined_warnings)
        self.assertIn("EPUB navigation title", joined_warnings)

    def test_validator_does_not_treat_structured_pdf_footnotes_as_a_toc(self):
        document = SourceDocument(
            source_type="pdf_structured",
            source_path="article.pdf",
            filename="article.pdf",
            blocks=[
                SourceBlock(
                    f"note-{index}",
                    f"{index}. This numbered note is deliberately long enough to be prose rather than a section title.",
                    index,
                    index,
                    page=2,
                    role_candidates=["footnote"],
                )
                for index in range(1, 6)
            ],
        )
        result = apply_cleaning_operations(document, [])

        validation = validate_cleaning_result(document, result)

        self.assertNotIn("table-of-contents-like", "\n".join(validation.warnings))

    def test_validator_treats_verified_pdf_toc_and_boilerplate_pages_as_expected_deletions(self):
        document = SourceDocument(
            source_type="pdf_structured",
            source_path="book.pdf",
            filename="book.pdf",
            blocks=[
                SourceBlock(
                    "notice",
                    "Publishing notice",
                    1,
                    1,
                    page=1,
                    role_candidates=["boilerplate"],
                ),
                SourceBlock(
                    "contents",
                    "Contents",
                    2,
                    2,
                    page=2,
                    role_candidates=["heading", "toc"],
                ),
                SourceBlock("body-1", "Narrative page one.", 3, 3, page=3),
                SourceBlock("body-2", "Narrative page two.", 4, 4, page=4),
            ],
        )
        result = apply_cleaning_operations(
            document,
            [
                {
                    "op": "delete_blocks",
                    "block_ids": ["notice", "contents"],
                    "reason": "verified front matter",
                }
            ],
        )

        validation = validate_cleaning_result(document, result)

        self.assertEqual(validation.stats["fully_deleted_pdf_pages"], [1, 2])
        self.assertEqual(
            validation.stats["expected_fully_deleted_pdf_pages"],
            [1, 2],
        )
        self.assertEqual(validation.stats["substantive_fully_deleted_pdf_pages"], [])
        self.assertEqual(validation.stats["substantive_deleted_blocks"], 0)
        self.assertNotIn("substantive extracted text", "\n".join(validation.warnings))

        destructive = apply_cleaning_operations(
            document,
            [
                {
                    "op": "delete_blocks",
                    "block_ids": ["notice", "contents", "body-1"],
                    "reason": "overbroad deletion",
                }
            ],
        )
        destructive_validation = validate_cleaning_result(document, destructive)
        self.assertEqual(
            destructive_validation.stats["substantive_fully_deleted_pdf_pages"],
            [3],
        )
        self.assertIn(
            "All substantive extracted text was removed",
            "\n".join(destructive_validation.warnings),
        )

        relocated = apply_cleaning_operations(
            document,
            [
                {
                    "op": "replace_block",
                    "block_id": "body-2",
                    "replacement": "Narrative page one. Narrative page two.",
                    "reason": "repair a page seam",
                },
                {
                    "op": "delete_blocks",
                    "block_ids": ["notice", "contents", "body-1"],
                    "reason": "remove copied source blocks after the repair",
                },
            ],
        )
        relocated_validation = validate_cleaning_result(document, relocated)
        self.assertEqual(
            relocated_validation.stats["relocated_fully_deleted_pdf_pages"],
            [3],
        )
        self.assertEqual(
            relocated_validation.stats["substantive_fully_deleted_pdf_pages"],
            [],
        )
        self.assertNotIn(
            "All substantive extracted text was removed",
            "\n".join(relocated_validation.warnings),
        )

    def test_validator_keeps_unstructured_numeric_toc_detection(self):
        document = SourceDocument(
            source_type="pdf_structured",
            source_path="contents.pdf",
            filename="contents.pdf",
            blocks=[
                SourceBlock(f"toc-{index}", f"{index}. Section {index}", index, index, page=1)
                for index in range(1, 6)
            ],
        )
        result = apply_cleaning_operations(document, [])

        validation = validate_cleaning_result(document, result)

        self.assertIn("table-of-contents-like", "\n".join(validation.warnings))

    def test_validator_warns_about_remaining_structured_cleanup_and_removed_bookends(self):
        document = SourceDocument(
            source_type="epub",
            source_path="sample.epub",
            filename="sample.epub",
            metadata_candidates={"title": [{"value": "Sample Book"}]},
            blocks=[
                SourceBlock(
                    "title",
                    "Sample Book",
                    1,
                    1,
                    href="body.xhtml",
                    tag="h1",
                    role_candidates=["heading"],
                ),
                SourceBlock(
                    "toc-1",
                    "Chapter I",
                    2,
                    2,
                    href="body.xhtml",
                    tag="p",
                    classes=["toc"],
                    role_candidates=["toc"],
                ),
                SourceBlock(
                    "toc-2",
                    "Chapter II",
                    3,
                    3,
                    href="body.xhtml",
                    tag="p",
                    classes=["toc"],
                    role_candidates=["toc"],
                ),
                SourceBlock(
                    "toc-3",
                    "Chapter III",
                    4,
                    4,
                    href="body.xhtml",
                    tag="p",
                    classes=["toc"],
                    role_candidates=["toc"],
                ),
                SourceBlock(
                    "toc-4",
                    "Chapter IV",
                    5,
                    5,
                    href="body.xhtml",
                    tag="p",
                    classes=["toc"],
                    role_candidates=["toc"],
                ),
                SourceBlock("body", "The story begins.", 6, 6, href="body.xhtml", tag="p"),
                SourceBlock(
                    "end", "THE END", 7, 7, href="body.xhtml", tag="h3", role_candidates=["heading"]
                ),
                SourceBlock(
                    "license-1", "START: FULL LICENSE", 8, 8, href="license.xhtml", tag="div"
                ),
                SourceBlock(
                    "license-2",
                    "THE FULL PROJECT GUTENBERG LICENSE",
                    9,
                    9,
                    href="license.xhtml",
                    tag="h2",
                ),
                SourceBlock(
                    "license-3",
                    "Project Gutenberg terms of use",
                    10,
                    10,
                    href="license.xhtml",
                    tag="div",
                ),
                SourceBlock(
                    "license-4",
                    "Redistributing Project Gutenberg works",
                    11,
                    11,
                    href="license.xhtml",
                    tag="div",
                ),
            ],
        )
        result = apply_cleaning_operations(
            document,
            [
                {
                    "op": "delete_blocks",
                    "block_ids": ["title", "end"],
                    "reason": "bad broad cleanup",
                },
            ],
        )

        validation = validate_cleaning_result(document, result)
        joined_warnings = "\n".join(validation.warnings).lower()

        self.assertIn("structured toc/navigation", joined_warnings)
        self.assertIn("boilerplate/license", joined_warnings)
        self.assertIn("book title heading", joined_warnings)
        self.assertIn("narrative closing marker", joined_warnings)
        self.assertEqual(validation.blocking_warnings, validation.warnings)

    @patch("pandrator.logic.source_cleaning.epub_adapter.epub.read_epub")
    @patch("pandrator.logic.source_cleaning.deterministic.parser.unpack_epub_structure")
    def test_epub_adapter_pre_annotations(self, mock_unpack, mock_read_epub):
        from unittest.mock import MagicMock

        # Setup mock book
        import ebooklib

        mock_item = MagicMock()
        mock_item.get_name.return_value = "text/chap1.xhtml"
        mock_item.get_type.return_value = ebooklib.ITEM_DOCUMENT
        mock_item.get_id.return_value = "chap1"
        mock_item.get_content.return_value = (
            b"<html><body><h1>Chapter 1</h1><p class='footnote'>Footnote text</p></body></html>"
        )

        mock_book = MagicMock()
        mock_book.get_items.return_value = [mock_item]
        mock_book.spine = [("chap1", "yes")]
        mock_book.toc = []
        mock_read_epub.return_value = mock_book

        # Setup mock unpacked EPUB structure
        mock_unpack.return_value = {
            "spine": [
                {
                    "href": "text/chap1.xhtml",
                    "media_type": "application/xhtml+xml",
                    "linear": "yes",
                },
                {"href": "text/notes.xhtml", "media_type": "application/xhtml+xml", "linear": "no"},
            ],
            "parsed_documents": {
                "text/chap1.xhtml": {
                    "size": 100,
                    "blocks": [{"tag": "h1", "text": "Chapter 1", "classes": []}],
                },
                "text/notes.xhtml": {"size": 500, "blocks": []},
            },
        }

        from pandrator.logic.source_cleaning.epub_adapter import build_source_document

        doc = build_source_document("dummy.epub")

        # Verify the blocks got their deterministic roles
        self.assertTrue(len(doc.blocks) > 0)
        # Find chapter block
        chapter_block = next((b for b in doc.blocks if b.tag == "h1"), None)
        assert chapter_block is not None
        self.assertIn("deterministic_chapter", chapter_block.role_candidates)


class SourceCleaningContractTests(unittest.TestCase):
    @staticmethod
    def documents(text):
        return {"chapter.xhtml": {"blocks": [{"text": text}]}}

    def test_language_fallback_identifies_metadata_free_latin_prose(self):
        from pandrator.logic.source_cleaning.deterministic.footnotes import detect_book_language

        samples = {
            "en": "This is a book which has a story that was told because we have been there.",
            "pl": "To jest książka, która ma opowieść, ponieważ była ważna, ale jest długa i ma sens.",
            "de": "Das ist ein Buch, das eine Geschichte hat, weil die Menschen da sind, aber es wird wichtig.",
            "nl": "Dit is een boek dat een verhaal heeft, omdat mensen zijn gekomen, maar wie waren zij?",
            "es": "Este es un libro que tiene historias, porque son importantes, aunque era tarde, pero quien ha venido?",
            "it": "Questo è un libro che ha una storia, perché sono importanti, tuttavia era tardi e hanno fatto bene.",
            "fr": "Ceci est un livre qui a une histoire, puisque les gens sont venus, mais dont on avait parlé.",
            "pt": "Este é um livro que tem histórias, porque são importantes, embora era tarde, mas quem havia chegado?",
            "hu": "Ez egy könyv, amely van és volt, mert fontos, bár azonban lesz, ezért hogy szól a történet.",
        }
        for language, sentence in samples.items():
            with self.subTest(language=language):
                self.assertEqual(language, detect_book_language({}, self.documents(sentence * 4)))

    def test_language_metadata_scripts_threshold_and_ties_keep_precedence(self):
        from pandrator.logic.source_cleaning.deterministic.footnotes import detect_book_language

        for metadata, text, expected in (
            ({"language": "fra-FR"}, "ist " * 20, "fr"),
            ({}, "本の物語です", "ja"),
            ({}, "这是一本书", "zh"),
            ({}, "Это книга", "ru"),
            ({}, "यह पुस्तक है", "hi"),
            ({}, "ist " * 10, "en"),
            ({}, "ist " * 11, "de"),
            ({}, "is " * 11, "en"),
            ({}, "", "en"),
        ):
            with self.subTest(expected=expected, text=text[:15]):
                self.assertEqual(expected, detect_book_language(metadata, self.documents(text)))

    def test_visible_text_probe_accepts_base_keyword_interface_and_keeps_suppression(self):
        from pandrator.logic.source_cleaning.deterministic.diagnostics import _VisibleTextProbe

        probe = _VisibleTextProbe()
        probe.handle_starttag(tag="script", attrs=[])
        probe.handle_data("Hidden")
        probe.handle_endtag("script")
        probe.feed("<body>Visible<style>Hidden</style>Tail</body>")
        self.assertEqual(["Visible", "Tail"], probe.parts)

    def test_completion_usage_accepts_current_and_legacy_models_and_missing_usage(self):
        from types import SimpleNamespace

        from pandrator.logic.source_cleaning.agent import (
            _normalize_completion_response,
            _record_llm_call,
        )

        calls = []

        class CurrentUsage:
            def model_dump(self, *, mode):
                calls.append(mode)
                return {"prompt_tokens": 7, "prompt_tokens_details": {"cached_tokens": 2}}

        class LegacyUsage:
            def model_dump(self):
                calls.append("legacy")
                return {"completion_tokens": 3}

        result = SourceCleaningAgentResult()
        for index, usage in enumerate((CurrentUsage(), LegacyUsage(), None)):
            response = SimpleNamespace(content="kept", usage=usage, model="fixture")
            content, metadata = _normalize_completion_response(response)
            self.assertEqual("kept", content)
            _record_llm_call(result, index, metadata)
        _record_llm_call(result, 3, {"usage": None})
        self.assertEqual(["json", "legacy"], calls)
        self.assertEqual(4, result.llm_usage["call_count"])
        self.assertEqual(7, result.llm_usage["prompt_tokens"])
        self.assertEqual(3, result.llm_usage["completion_tokens"])
        self.assertEqual(5, result.llm_usage["uncached_prompt_tokens"])
        self.assertEqual(2, result.llm_usage["usage_unavailable_calls"])

    def test_toc_lookup_keeps_real_indices_ids_and_missing_index_defaults(self):
        from pandrator.logic.source_cleaning.deterministic import _matched_toc_title

        toc = {"chapter.xhtml#heading": "Chapter", "chapter.xhtml": "File chapter"}
        ids = {0: ["heading"]}
        self.assertEqual(
            "Chapter", _matched_toc_title("chapter.xhtml", {"block_index": 0}, ids, toc)
        )
        self.assertEqual(
            "Chapter", _matched_toc_title("chapter.xhtml", {"id": "heading"}, ids, toc)
        )
        self.assertIsNone(_matched_toc_title("chapter.xhtml", {}, ids, toc))


class SourceCleaningGuardTests(unittest.TestCase):
    """A faulty model answer or a dead provider cannot empty a book."""

    def _document(self, lines: list[str] | None = None):
        return build_source_document_from_text(
            "\n".join(
                lines or [f"Story line {number} with some words." for number in range(1, 41)]
            ),
            filename="sample.pdf",
        )

    def test_selector_without_a_known_narrowing_key_deletes_nothing(self):
        document = self._document()
        refused = [
            {"file": "toc.xhtml"},
            {"hrefs": ["toc.xhtml"]},
            {"class_name": "toc"},
            {"roles": []},
            {"href": ""},
            {"exclude_tags": ["p"]},
        ]
        for selector in refused:
            with self.subTest(selector=selector):
                result = apply_cleaning_operations(
                    document,
                    [{"op": "delete_by_selector", "selector": selector}],
                )
                self.assertEqual([], result.deleted_block_ids)
                self.assertEqual(1, len(result.skipped_operations))
                self.assertTrue(result.skipped_operations[0]["reason"])

    def test_chapter_selector_without_a_narrowing_key_marks_nothing(self):
        document = self._document()
        result = apply_cleaning_operations(
            document,
            [{"op": "mark_chapters_by_selector", "selector": {"href": ""}}],
        )
        self.assertEqual(0, result.report["chapter_count"])
        self.assertEqual(1, len(result.skipped_operations))

    def test_preview_selector_explains_a_refused_selector(self):
        tools = SourceCleaningTools(self._document())
        observation = tools.preview_selector({"file": "toc.xhtml"})
        self.assertEqual(0, observation["matched_blocks"])
        self.assertIn("unknown selector key", observation["refused"])

    def test_delete_covering_more_than_half_of_the_text_is_refused(self):
        lines = [f"Alpha beta gamma {number}." for number in range(1, 11)]
        document = self._document(lines)

        too_much = apply_cleaning_operations(
            document,
            [{"op": "delete_range", "start_line": 1, "end_line": 6}],
        )
        self.assertEqual([], too_much.deleted_block_ids)
        self.assertIn("half", too_much.skipped_operations[0]["reason"])

        too_much_by_selector = apply_cleaning_operations(
            document,
            [{"op": "delete_by_selector", "selector": {"text_regex": "^Alpha"}}],
        )
        self.assertEqual([], too_much_by_selector.deleted_block_ids)

        half = apply_cleaning_operations(
            document,
            [{"op": "delete_range", "start_line": 1, "end_line": 5}],
        )
        self.assertEqual(5, len(half.deleted_block_ids))

    def test_naming_every_block_does_not_empty_the_book(self):
        document = self._document([f"Alpha beta gamma {number}." for number in range(1, 21)])
        ids = [block.block_id for block in document.blocks]

        def delete(block_ids):
            return apply_cleaning_operations(
                document, [{"op": "delete_blocks", "block_ids": block_ids}]
            )

        everything = delete(ids)
        self.assertEqual([], everything.deleted_block_ids)
        self.assertIn("9 tenths", everything.skipped_operations[0]["reason"])
        # Notes may be more than half of a book.
        self.assertEqual(14, len(delete(ids[:14]).deleted_block_ids))

    def test_the_share_counts_the_text_as_it_stands(self):
        document = self._document([" ".join(["word"] * 100), " ".join(["other"] * 100)])
        first, second = [block.block_id for block in document.blocks]
        shorten = {"op": "replace_block", "block_id": first, "replacement": "Short."}
        delete = {"op": "delete_blocks", "block_ids": [second]}

        self.assertEqual([second], apply_cleaning_operations(document, [delete]).deleted_block_ids)
        refused = apply_cleaning_operations(document, [shorten, delete])
        self.assertEqual([], refused.deleted_block_ids)
        self.assertIn("100 of 101", refused.skipped_operations[0]["reason"])

    def test_the_share_does_not_hold_for_trusted_operations(self):
        document = self._document([f"Alpha beta gamma {number}." for number in range(1, 21)])
        delete = {"op": "delete_range", "start_line": 1, "end_line": 19}

        result = apply_cleaning_operations(document, [delete], trusted_operations=1)
        self.assertEqual(19, len(result.deleted_block_ids))
        later = apply_cleaning_operations(document, [{}, delete], trusted_operations=1)
        self.assertEqual([], later.deleted_block_ids)

    def test_a_newline_at_the_end_does_not_join_the_lines(self):
        def texts(text):
            return [block.text for block in build_source_document_from_text(text).blocks]

        self.assertEqual(["Chapter One", "Story text."], texts("Chapter One\nStory text.\n"))
        self.assertEqual(
            ["Chapter One", "Story text goes on."],
            texts("Chapter One\n\nStory text\ngoes on.\n"),
        )
        self.assertEqual(["标题", "这是北京。"], texts("标题\n\n这是北\n京。\n"))

    def test_malformed_operation_fields_are_skipped_not_fatal(self):
        document = self._document(["Alpha one.", "Beta two.", "Gamma three."])
        result = apply_cleaning_operations(
            document,
            [
                {"op": "delete_range", "start_line": "L1", "end_line": 1},
                {"op": "delete_blocks", "block_ids": None},
                {"op": "delete_by_selector", "selector": {"page": "first"}},
                {"op": "delete_range", "start_line": 2, "end_line": 2},
            ],
        )
        self.assertEqual(3, len(result.skipped_operations))
        self.assertEqual(1, len(result.applied_operations))
        self.assertNotIn("Beta two.", result.cleaned_text)
        self.assertIn("Alpha one.", result.cleaned_text)

    def test_finish_with_null_operations_counts_as_none(self):
        result = run_source_cleaning_agent(
            self._document(),
            config=SourceCleaningAgentConfig(
                phase_name="navigation",
                max_iterations=2,
                require_verified_finish_for_long_sources=False,
            ),
            completion_func=lambda **_kwargs: (
                '{"action":"finish","summary":"nothing to remove","confidence":0.5,"operations":null}'
            ),
        )
        self.assertEqual([], result.operations)

    def test_empty_reply_stops_the_run(self):
        with self.assertRaisesRegex(SourceCleaningModelError, "returned no text"):
            run_source_cleaning_agent(
                self._document(),
                config=SourceCleaningAgentConfig(phase_name="navigation", max_iterations=3),
                completion_func=lambda **_kwargs: llm_handler.ChatCompletionResult(),
            )

    def test_empty_reply_after_stop_request_is_not_an_error(self):
        stop_event = threading.Event()

        def stopped_while_waiting(**_kwargs):
            stop_event.set()
            return llm_handler.ChatCompletionResult()

        result = run_source_cleaning_agent(
            self._document(),
            config=SourceCleaningAgentConfig(phase_name="navigation", max_iterations=3),
            completion_func=stopped_while_waiting,
            stop_event=stop_event,
        )
        self.assertEqual([], result.operations)
        self.assertEqual(["Stopped by user request."], result.warnings)

    def test_empty_reply_carries_the_provider_message(self):
        def rejected(**_kwargs):
            raise llm_handler.LLMRequestError("AuthenticationError: invalid API key")

        with self.assertRaisesRegex(SourceCleaningModelError, "invalid API key"):
            run_source_cleaning_agent(
                self._document(),
                config=SourceCleaningAgentConfig(phase_name="navigation", max_iterations=3),
                completion_func=rejected,
            )

    def test_empty_reply_as_a_dictionary_carries_the_provider_message(self):
        with self.assertRaisesRegex(SourceCleaningModelError, "returned no text"):
            run_source_cleaning_agent(
                self._document(),
                config=SourceCleaningAgentConfig(phase_name="navigation", max_iterations=3),
                completion_func=lambda **_kwargs: {"content": ""},
            )

    def test_rejected_key_stops_a_later_phase_of_the_pipeline(self):
        responses = iter(
            [
                '{"action":"finish","summary":"nothing","confidence":0.5,"operations":[]}',
                llm_handler.LLMRequestError("401 Unauthorized"),
            ]
        )

        def completion(**_kwargs):
            value = next(responses)
            if isinstance(value, BaseException):
                raise value
            return value

        with self.assertRaisesRegex(SourceCleaningModelError, "401 Unauthorized"):
            run_cleaning_pipeline(
                self._document(),
                config=SourceCleaningPipelineConfig(
                    phase_names=["navigation", "repeated_elements"],
                ),
                completion_func=completion,
            )

    def test_provider_error_is_kept_in_the_chat_result(self):
        class ProviderError(Exception):
            status_code = 401

        def failing_completion(**_kwargs):
            raise ProviderError("Invalid API key provided")

        with (
            patch(
                "pandrator.logic.llm_handler._get_litellm_clients",
                return_value=(failing_completion, None),
            ),
            patch(
                "pandrator.logic.llm_handler._resolve_model_request_details",
                return_value={
                    "model": "openai/test-model",
                    "request_overrides": {},
                    "model_record": None,
                },
            ),
        ):
            with self.assertRaises(llm_handler.LLMRequestError) as raised:
                llm_handler.chat_completion_with_metadata(
                    messages=[{"role": "user", "content": "hi"}],
                    model_name="openai/test-model",
                    llm_settings=SimpleNamespace(llm_max_attempts=3),
                )

        self.assertIn("Invalid API key provided", str(raised.exception))
        self.assertEqual(401, raised.exception.status_code)

    def test_a_saved_choice_of_phases_is_read_without_the_retired_one(self):
        chosen = ["metadata", "navigation", "boilerplate", "repeated_elements"]

        budgets = resolve_phase_max_iterations({}, total=13, phase_names=chosen)

        self.assertEqual(chosen[1:], list(budgets))
        self.assertEqual(13, sum(budgets.values()), budgets)

    def test_phase_budget_of_an_empty_mapping_is_the_legacy_total(self):
        self.assertEqual(
            resolve_phase_max_iterations(total=10),
            resolve_phase_max_iterations({}, total=10),
        )
        self.assertNotEqual(
            resolve_phase_max_iterations({}, total=10),
            resolve_phase_max_iterations({}, total=200),
        )

    def test_phases_never_get_more_turns_than_the_total(self):
        for total in range(1, 90):
            budgets = resolve_phase_max_iterations({}, total=total)
            self.assertEqual(total, sum(budgets.values()), budgets)
        self.assertEqual(
            {"navigation": 1, "boilerplate": 1, "repeated_elements": 1, "chapter_marking": 2},
            resolve_phase_max_iterations({}, total=5),
        )

    def test_a_phase_without_a_turn_is_skipped_and_named(self):
        calls = []

        def complete(**_kwargs):
            calls.append(1)
            return '{"action": "finish", "operations": [], "confidence": 1}'

        result = run_cleaning_pipeline(
            build_source_document_from_text("One line.\nAnother line."),
            config=SourceCleaningPipelineConfig(total_max_iterations=2),
            completion_func=complete,
        )
        self.assertLessEqual(len(calls), 2)
        self.assertEqual(2, sum("was skipped: the limit of 2" in item for item in result.warnings))

    def _finish_after(self, *responses, **config):
        replies = iter([*responses, '{"action": "finish", "operations": [], "confidence": 1}'])
        document = build_source_document_from_text(
            "\n".join(f"Line {number} of the story goes on." for number in range(10))
        )
        return document, run_source_cleaning_agent(
            document,
            config=SourceCleaningAgentConfig(max_iterations=4, **config),
            completion_func=lambda **_kwargs: next(replies),
        )

    def test_operations_that_are_no_list_get_another_turn(self):
        for reply in (
            '{"action": "finish", "operations": 5, "confidence": 0.5}',
            '{"action": "evaluate_operations", "arguments": {"operations": true}}',
        ):
            _document, result = self._finish_after(reply, phase_name="navigation")
            self.assertEqual(2, result.iterations)
            self.assertIn("not a list", result.warnings[0])

    def test_a_deletion_that_is_too_large_is_returned_once(self):
        inspect = '{"action": "preview", "arguments": {"start_line": 1, "end_line": 10}}'
        large = json.dumps(
            {
                "action": "finish",
                "confidence": 1,
                "operations": [{"op": "delete_range", "start_line": 1, "end_line": 10}],
            }
        )
        small = large.replace('"end_line": 10', '"end_line": 2')
        _document, result = self._finish_after(inspect, large, small, phase_name="navigation")
        self.assertEqual(2, result.operations[0]["end_line"])
        self.assertIn("deletion_review", [item["action"] for item in result.tool_trace])
        _document, insisted = self._finish_after(inspect, large, large, phase_name="navigation")
        self.assertEqual(3, insisted.iterations)

    def test_a_selector_may_mark_half_of_a_text_and_all_of_a_short_one(self):
        def marked(text, pattern, trusted=0):
            operation = {"op": "mark_chapters_by_selector", "selector": {"text_regex": pattern}}
            result = apply_cleaning_operations(
                build_source_document_from_text(text), [operation], trusted_operations=trusted
            )
            return result.cleaned_text.count("[[Chapter]]"), result.skipped_operations

        lines = [f"{'Day' if number % 2 else 'Night'} {number}" for number in range(24)]
        self.assertEqual((12, []), marked("\n".join(lines), "^Day"))
        self.assertEqual((20, []), marked("\n".join(lines[:20]), "."))
        count, skipped = marked("\n".join([*lines, "Day 25"]), "^Day")
        self.assertEqual(0, count)
        self.assertEqual(
            "13 of the 25 blocks would become chapters; a selector may mark at most half of a text",
            skipped[0]["reason"],
        )

    def test_line_bounds_beyond_every_number_are_skipped(self):
        document = build_source_document_from_text("One line.\nAnother line.")
        operation = json.loads('{"op": "delete_range", "start_line": 1e999, "end_line": 2}')
        result = apply_cleaning_operations(document, [operation])
        self.assertIn("could not read operation", result.skipped_operations[0]["reason"])

    def test_chapter_marks_by_selector_count_only_the_blocks_that_are_left(self):
        texts = [f"Chapter {number}" for number in range(1, 31)] * 2
        texts += ["The wind turned and nobody went out to sea."] * 40
        document = SourceDocument(
            source_type="pdf_structured",
            source_path="book.pdf",
            filename="book.pdf",
            blocks=[
                SourceBlock(f"b{index}", text, index, index, source_index=index)
                for index, text in enumerate(texts, start=1)
            ],
        )

        result = apply_cleaning_operations(
            document,
            [
                {"op": "delete_blocks", "block_ids": [f"b{index}" for index in range(1, 31)]},
                {"op": "mark_chapters_by_selector", "selector": {"text_regex": r"^Chapter \d+$"}},
            ],
        )

        self.assertEqual(result.cleaned_text.count("[[Chapter]]"), 30)

    def test_a_repeated_line_selector_takes_only_its_own_group(self):
        texts = ["KIR", "KIR", "KIR", "K\u0130R", "The wind turned."]
        document = SourceDocument(
            source_type="pdf_structured",
            source_path="book.pdf",
            filename="book.pdf",
            blocks=[
                SourceBlock(f"b{index}", text, index, index, source_index=index)
                for index, text in enumerate(texts, start=1)
            ],
        )
        groups = repeated_line_groups(SourceCleaningTools(document).list_repeated_lines())

        matched = blocks_matching_selector(document.blocks, groups["groups"][0]["selector"])

        self.assertEqual([block.block_id for block in matched], ["b1", "b2", "b3"])


class WrappedPlainTextIndexTests(unittest.TestCase):
    WRAPPED = (
        "It was a truth universally\n"
        "acknowledged, that a single man in\n"
        "possession of a good fortune.\n"
        "\n"
        "Second paragraph\n"
        "here.\n"
    )

    def test_wrapped_lines_form_one_block_per_paragraph_when_the_file_has_blank_lines(self):
        document = build_source_document_from_text(self.WRAPPED, filename="book.txt")

        self.assertEqual(
            [block.text for block in document.blocks],
            [
                "It was a truth universally acknowledged, that a single man in possession of a good fortune.",
                "Second paragraph here.",
            ],
        )

    def test_a_file_without_blank_lines_keeps_one_block_per_line(self):
        document = build_source_document_from_text("First line\nSecond line", filename="notes.txt")

        self.assertEqual([block.text for block in document.blocks], ["First line", "Second line"])

    def test_headings_and_page_numbers_keep_their_own_blocks_among_wrapped_lines(self):
        narrative = (
            "It had rained since the morning, and nobody in the house could say\n"
            "when the carriage would come."
        )
        joined = narrative.replace("\n", " ")
        document = build_source_document_from_text(
            f"One.\n\nTwo.\fCHAPTER TWO\n42\n{narrative}\f43\n{narrative}\f{narrative}\n44"
            "\fCHAPTER III.\nThe Pool of Tears\n\nIn the year\n1984 it ended.",
            filename="book.pdf",
        )
        self.assertEqual(
            [block.text for block in document.blocks],
            [
                "One.",
                "Two.",
                "CHAPTER TWO",
                "42",
                joined,
                "43",
                joined,
                joined,
                "44",
                "CHAPTER III. The Pool of Tears",
                "In the year 1984 it ended.",
            ],
        )
        self.assertIn("page_number", document.blocks[3].role_candidates)

    def test_korean_lines_keep_the_space_where_they_were_wrapped(self):
        document = build_source_document_from_text(
            '"그는 말했다\n끝났다."\n그리고 떠났다.\n\n그는「行く」と\n言った。',
            filename="book.txt",
        )
        self.assertEqual(document.blocks[0].text, '"그는 말했다 끝났다." 그리고 떠났다.')

    def test_tabs_separate_words_instead_of_joining_them(self):
        document = build_source_document_from_text(
            "They walked\talong the road.\n\nNext.", filename="book.txt"
        )

        self.assertEqual(document.blocks[0].text, "They walked along the road.")

    def test_cleaning_without_operations_keeps_wrapped_paragraphs_whole(self):
        document = build_source_document_from_text(self.WRAPPED, filename="book.txt")

        result = apply_cleaning_operations(document, [])

        self.assertEqual(
            result.cleaned_text,
            "It was a truth universally acknowledged, that a single man in possession of a good fortune.\n\n"
            "Second paragraph here.",
        )


if __name__ == "__main__":
    unittest.main()
