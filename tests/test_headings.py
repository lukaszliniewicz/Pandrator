"""One table of headings and sentences across eight languages and four users."""

from __future__ import annotations

import re
import tempfile
import zipfile
from pathlib import Path
from unittest.mock import patch

import pymupdf as fitz
import pytest

from pandrator.logic.source_cleaning import headings, propose_deterministic_operations
from pandrator.logic.source_cleaning.agent import SourceCleaningAgentResult
from pandrator.logic.source_cleaning.deterministic import extract_epub_with_diagnostics
from pandrator.logic.source_cleaning.deterministic.chapters import is_explicit_chapter_title
from pandrator.logic.source_cleaning.headings import NUMBERED_HEADING_PATTERN
from pandrator.logic.source_cleaning.operations import apply_cleaning_operations
from pandrator.logic.source_cleaning.pdf_adapter import (
    PDFIngestionConfig,
    build_source_document,
)
from pandrator.logic.source_cleaning.pdf_native_layout import _is_structural_heading_text
from pandrator.logic.source_cleaning.pdf_text_adapter import build_source_document_from_text
from pandrator.logic.source_cleaning.pipeline import (
    SourceCleaningPipelineConfig,
    run_cleaning_pipeline,
)
from pandrator.logic.source_cleaning.tools import SourceCleaningTools, _looks_like_numbered_heading
from pandrator.logic.source_cleaning.validators import (
    _looks_like_chapter_heading,
    validate_cleaning_result,
)

# English, Polish, German, French, Spanish, Russian, Chinese and Japanese.
HEADINGS = [
    "Chapter One",
    "Chapter 1",
    "CHAPTER IV",
    "Part Two",
    "Book III",
    "Section 3",
    "1. The Beginning",
    "IV. The Return",
    "Rozdział pierwszy",
    "Rozdział II",
    "Część trzecia",
    "Księga I",
    "2. Początek",
    "Erstes Kapitel",
    "Kapitel 2",
    "Zweiter Teil",
    "Band III",
    "3. Der Anfang",
    "Chapitre premier",
    "Chapitre 2",
    "Partie deux",
    "Tome III",
    "4. Le Début",
    "Capítulo uno",
    "Capítulo 2",
    "Parte segunda",
    "Libro III",
    "5. El Comienzo",
    "Глава первая",
    "Глава 2",
    "Часть вторая",
    "Книга III",
    "6. Начало",
    "第一章",
    "第二章",
    "一、",
    "二、",
    "第3回",
    "第三章 起程",
    "第一章",
    "第二章",
    "一、",
    "二、",
    "第3回",
]

SENTENCES = [
    "I woke early.",
    "Did she guess?",
    "Mix it.",
    "I said nothing.",
    "He walked home in the rain.",
    "Part one of the plan was never carried out.",
    "The year 1914 changed everything for the town.",
    "Chapter books are often read by children.",
    "The first chapter is shorter than the others.",
    "Czyj to był list, który przyniósł listonosz?",
    "Nie wiedziała, gdzie się podział klucz.",
    "Rozdział książki opisywał dawne miasto.",
    "Pierwszy raz pojechaliśmy nad morze.",
    "Ich ging früh am Morgen durch den Park.",
    "Das erste Kapitel war kurz und klar.",
    "Erste Kapitel sind manchmal schwer zu verstehen.",
    "Der Teil des Berichtes fehlte im Heft.",
    "Je suis allé à la librairie ce matin.",
    "Le premier chapitre raconte une enfance heureuse.",
    "La partie sud de la ville était calme.",
    "Fui al mercado con mi hermana por la mañana.",
    "El primer capítulo habla de un viaje largo.",
    "La parte norte del pueblo quedaba lejos.",
    "Я проснулся рано утром и открыл окно.",
    "Первая глава книги была очень короткой.",
    "Часть письма потерялась в дороге.",
    "朝早く起きて窓を開けました。",
    "第一章を読んだのは昨夜でした。",
    "この本の第一部は静かに始まります。",
    "Listonosz przyniósł dwa listy.",
    "Marta mieszkała przy rzece od wielu lat.",
    "Die Straße war lang und still.",
    "Der Brief lag auf dem Tisch neben der Lampe.",
    "Le café était ouvert depuis six heures.",
    "Elle avait oublié la clé sur la table.",
    "El tren salió antes del amanecer.",
    "Nadie recordaba el nombre del pueblo.",
    "На столе лежала старая газета.",
    "Вечером пошел дождь и улицы опустели.",
    "他把书放在桌上，然后走出了房间。",
    "我们昨天在河边散步，天气很好。",
    "本を読んでから、手紙を書きました。",
    "雨が降ったので、家に帰りました。",
    "Der Himmel war grau und der Wind kalt.",
    "La maison était silencieuse ce soir-là.",
]


def _users(text: str) -> dict[str, bool]:
    """The four heading users: shared, EPUB, tools and PDF, plus the guard."""
    return {
        "shared": headings.is_numbered_heading(text),
        "epub": is_explicit_chapter_title(text),
        "tools": _looks_like_numbered_heading(text),
        "validators": _looks_like_chapter_heading(text),
        "pdf": _is_structural_heading_text(text),
    }


@pytest.mark.parametrize("text", HEADINGS)
def test_headings_are_recognised_by_the_users(text):
    flags = _users(text)
    required = ("shared", "tools", "validators")
    if not text.endswith("、"):
        required = (*required, "pdf")
    assert all(flags[key] for key in required), (text, flags)


# Lines from the old vocabularies and the corrections' prototype, with the
# users that must recognise each one.  A bare numeral is only a heading in the
# tools and completeness guard; PDF judges it by size and place instead.
CORRECTION_CASES = [
    ("Prolog", ("pdf", "epub")),
    ("Epilog", ("pdf", "epub")),
    ("Epilog. Zwanzig Jahre später", ("pdf", "epub")),
    ("Stave One", ("shared", "tools", "validators", "pdf", "epub")),
    ("Stave I: Marley's Ghost", ("shared", "tools", "validators", "pdf", "epub")),
    ("Appendix A", ("shared", "tools", "validators", "pdf", "epub")),
    ("Appendix 2", ("shared", "tools", "validators", "pdf", "epub")),
    ("2 Methods", ("pdf",)),
    ("1 Introduction", ("pdf",)),
    ("12 – The storm", ("shared", "tools", "validators", "pdf")),
    ("III – La tempête", ("shared", "tools", "validators", "pdf")),
    ("12", ("shared", "tools", "validators")),
    ("347", ("shared", "tools", "validators")),
    ("I. The Boy", ("shared", "tools", "validators", "pdf")),
    ("अध्याय 3", ("shared", "tools", "validators", "pdf", "epub")),
    ("Introduzione", ("pdf", "epub")),
    ("Prefazione", ("pdf", "epub")),
    ("Podziękowania", ("pdf", "epub")),
    ("Księgi pierwszej", ("shared", "tools", "validators", "pdf", "epub")),
    ("Act I", ("shared", "tools", "validators", "pdf", "epub")),
    ("Livre premier", ("shared", "tools", "validators", "pdf", "epub")),
    ("Könyv 2", ("shared", "tools", "validators", "pdf", "epub")),
    ("第一章 はじめに", ("shared", "tools", "validators", "pdf", "epub")),
    ("Chapter Thirteen", ("shared", "tools", "validators", "pdf", "epub")),
    ("Chapter Twenty-one", ("shared", "tools", "validators", "pdf", "epub")),
    ("Rozdział dwudziesty", ("shared", "tools", "validators", "pdf", "epub")),
    ("Contents", ("pdf",)),
    ("Spis treści", ("pdf",)),
    ("Section 3", ("shared", "tools", "validators", "pdf", "epub")),
]

PROSE_CORRECTION_CASES = [
    "M. Poirot entered the room.",
    "C. S. Lewis wrote to her.",
    "D. H. Lawrence",
    "I went home that night.",
    "Two days later",
    "One of them laughed.",
    "一、二日で終わる",
    "1 30",
    "1914 nobody remembered",
    "3 men came",
    "did you see",
]


@pytest.mark.parametrize(("text", "expected"), CORRECTION_CASES)
def test_old_vocabulary_and_correction_headings(text, expected):
    flags = _users(text)
    assert all(flags[key] for key in expected), (text, flags)


@pytest.mark.parametrize("text", PROSE_CORRECTION_CASES)
def test_correction_prose_is_not_mistaken_for_a_heading(text):
    flags = _users(text)
    assert not any(flags.values()), (text, flags)
    if text == "Part one of the plan":
        return
    assert not re.match(NUMBERED_HEADING_PATTERN, text, re.IGNORECASE), text


@pytest.mark.parametrize(
    "text",
    [
        "Chapter One",
        "Rozdział pierwszy",
        "Erstes Kapitel",
        "Chapitre premier",
        "Capítulo uno",
        "Глава первая",
        "第一章",
    ],
)
def test_explicit_chapter_labels_are_also_recognised_by_the_epub_rules(text):
    assert is_explicit_chapter_title(text)


@pytest.mark.parametrize(
    "text",
    [
        # Compound numbers are read whole, not as their first word.
        "Chapter twenty one",
        "Chapter twenty-first",
        "Rozdział dwadzieścia jeden",
        "Chapitre vingt-deux",
        "Chapitre dix-sept",
        "Chapitre dix-septième",
        # Words the lists had before they were joined.
        "Cap primo",
        "том I",
        "т II",
        "Tomo 2",
        "T 3",
        "Sectie 2",
        "Secção 2",
        "Sekcja 2",
        "Épilogue 2",
        "Prologus 1",
        "Epilogus 1",
        "Introdução 2",
        "第3节",
        "第一巻",
    ],
)
def test_compound_numbers_and_older_words_make_a_chapter_line(text):
    assert headings.is_explicit_chapter_heading_text(text)
    assert re.match(NUMBERED_HEADING_PATTERN, text, re.IGNORECASE)


@pytest.mark.parametrize(
    "text",
    [
        "Chapter twenty-one was missing.",
        "Chapter twenty one was missing.",
        "Chapitre dix-sept est court.",
    ],
)
def test_a_sentence_about_a_compound_numbered_chapter_is_no_heading(text):
    assert not headings.is_explicit_chapter_heading_text(text)


@pytest.mark.parametrize(
    "text",
    [
        "プロローグ",
        "エピローグ",
        "序章",
        "終章",
        "あとがき",
        "后记",
        "Erstes Kapitel",
        "Zweiter Teil",
    ],
)
def test_the_suggested_selector_matches_what_is_counted_as_a_heading(text):
    assert headings.is_numbered_heading(text)
    assert re.match(NUMBERED_HEADING_PATTERN, text, re.IGNORECASE)


def test_a_sentence_that_begins_like_a_chapter_gets_no_chapter_mark():
    for text in ("One part of the story was lost.", "Первая часть рассказа пропала."):
        assert not re.match(NUMBERED_HEADING_PATTERN, text, re.IGNORECASE), text
    for text in ("First Chapter", "First Chapter: Loomings", "First Chapter Loomings"):
        assert re.match(NUMBERED_HEADING_PATTERN, text, re.IGNORECASE), text


@pytest.mark.parametrize("text", SENTENCES)
def test_sentences_are_not_recognised_as_headings(text):
    flags = _users(text)
    assert not any(flags.values()), (text, flags)


def test_there_are_at_least_as_many_sentences_as_headings():
    assert len(SENTENCES) >= len(HEADINGS)


def test_first_person_text_marks_twenty_chapters_without_false_warnings():
    chapter = [
        "CHAPTER {n}",
        "I woke early.",
        "I dressed in the dark and went down to the kitchen, where the stove had gone out in the night.",
        "I lit it again.",
        "I did not hear my sister until she was at my shoulder, asking what I meant to do about the letter.",
        "I said nothing.",
        "Did she guess?",
        "I think she did.",
    ]
    lines = [line.format(n=index + 1) for index in range(20) for line in chapter]
    document = build_source_document_from_text("\n".join(lines), filename="first-person.txt")
    analysis = SourceCleaningTools(document).analyze_chapter_structure(max_candidates=5)
    assert analysis["likely_chapter_count"] == 20
    assert analysis["numbered_heading_count"] == 20
    operations = [
        {"op": "mark_chapter", "block_id": block.block_id}
        for block in document.blocks
        if block.text.startswith("CHAPTER ")
    ]
    result = apply_cleaning_operations(document, operations)
    validation = validate_cleaning_result(document, result)
    assert validation.blocking_warnings == []
    assert not any("chapter" in warning.lower() for warning in validation.warnings)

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
    ):
        pipeline = run_cleaning_pipeline(
            document, config=SourceCleaningPipelineConfig(total_max_iterations=1)
        )
    assert not any("chapter" in warning.lower() for warning in pipeline.warnings)


def test_pdf_marks_chapter_one_at_fourteen_over_eleven_points():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "chapter-one.pdf"
        page = fitz.open().new_page(width=420, height=595)
        page.insert_text((140, 100), "Chapter One", fontsize=14)
        for index, line in enumerate(
            [
                "The body of the chapter starts here and runs on for some",
                "lines so that the heading counts as an opener of content,",
                "which the rule needs before it will mark a chapter at all.",
            ]
        ):
            page.insert_text((50, 180 + index * 13.5), line, fontsize=11)
        page.parent.save(path)
        page.parent.close()
        document = build_source_document(
            str(path), PDFIngestionConfig(ocr_mode="off", use_cache=False)
        )
        operations = propose_deterministic_operations(document)
        cleaned = apply_cleaning_operations(document, operations)
        assert "[[Chapter]]Chapter One" in cleaned.cleaned_text


def test_epub3_navigation_outside_the_spine_gives_one_chapter():
    nav = (
        '<html xmlns:epub="http://www.idpf.org/2007/ops"><body>'
        '<nav epub:type="toc"><ol><li><a href="c.xhtml">The First Day</a></li></ol></nav>'
        "</body></html>"
    )
    fill = "<p>This ordinary paragraph is long enough to be read aloud by the narrator.</p>"
    documents = [(f"p{index}.xhtml", fill * 3) for index in range(6)]
    documents.append(
        (
            "c.xhtml",
            "<h1>The First Day</h1><p>MARK Text.</p><h3>a letter</h3><p>Body of letter.</p><h4>Postscript note</h4><p>More.</p>",
        )
    )
    documents.extend((f"q{index}.xhtml", fill * 3) for index in range(6))
    manifest = "".join(
        f'<item id="d{index}" href="{name}" media-type="application/xhtml+xml"/>'
        for index, (name, _) in enumerate(documents)
    )
    manifest += (
        '<item id="nav" href="nav.xhtml" properties="nav" media-type="application/xhtml+xml"/>'
    )
    spine = "".join(f'<itemref idref="d{index}"/>' for index in range(len(documents)))
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "nav-outside.epub"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("mimetype", "application/epub+zip")
            archive.writestr(
                "META-INF/container.xml",
                '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                '<rootfiles><rootfile full-path="content.opf"/></rootfiles></container>',
            )
            archive.writestr(
                "content.opf",
                f'<package xmlns="http://www.idpf.org/2007/opf">'
                f'<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
                f"<dc:title>A Book</dc:title><dc:language>en</dc:language></metadata>"
                f"<manifest>{manifest}</manifest><spine>{spine}</spine></package>",
            )
            for name, body in documents:
                archive.writestr(
                    name,
                    f'<html xmlns:epub="http://www.idpf.org/2007/ops"><body>{body}</body></html>',
                )
            archive.writestr("nav.xhtml", nav)
        result = extract_epub_with_diagnostics(path)
        assert result.text.count("[[Chapter]]") == 1
        assert "[[Chapter]]The First Day" in result.text
