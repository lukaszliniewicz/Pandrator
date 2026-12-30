"""Every word of the source is in the cleaned text or in the left-out list."""

from __future__ import annotations

import json
import threading
import zipfile
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import pymupdf as fitz
from sqlalchemy import select

from pandrator.logic.source_cleaning import (
    LEFT_OUT_REASONS,
    LeftOut,
    PDFIngestionConfig,
    apply_cleaning_operations,
    build_source_document,
    propose_deterministic_operations,
    read_left_out,
)
from pandrator.logic.source_cleaning.deterministic.parser import unpack_epub_structure
from pandrator.logic.source_cleaning.left_out import (
    human_place,
    leave_out,
    reason_code,
)
from pandrator.logic.source_cleaning.models import PhaseResult, PipelineResult
from pandrator.web.artifacts.artifacts import ArtifactService
from pandrator.web.db.database import Database
from pandrator.web.db.models import Artifact
from pandrator.web.sessions.sessions import SessionService
from pandrator.web.workflow.workflow_handlers import WorkflowHandlers
from tests.left_out_assertions import (
    assert_before_matches_cleaned_text,
    assert_words_accounted_for,
    words,
)
from tests.web_test_support import prepare_web_test_data_root

FILL = "<p>This ordinary paragraph is long enough to be read aloud by the narrator.</p>"


def write_epub(path: Path) -> None:
    body = (
        "<h1>Contents</h1><p>Chapter 1 .... 3</p>"
        "<h1>Chapter 1</h1>"
        "<p>The old harbour was quiet that winter, and the boats stayed at their moorings.</p>"
        '<p>The treaty was signed in the spring.<a epub:type="noteref" href="#fn1">'
        "<sup>1</sup></a> Nobody expected it to hold.</p>"
        '<aside epub:type="footnote" id="fn1"><p>It was in fact signed twice, '
        "because the first copy was lost on the way to the capital.</p></aside>"
    )
    documents = [(f"p{index}.xhtml", FILL * 2) for index in range(3)]
    documents.insert(
        0,
        (
            "front.xhtml",
            "<h1>Title Page</h1><p>Copyright 1901 by Example Press. All rights reserved.</p>",
        ),
    )
    documents.append(("c.xhtml", body))
    documents.extend((f"q{index}.xhtml", FILL * 2) for index in range(3))
    manifest = "".join(
        f'<item id="d{index}" href="{name}" media-type="application/xhtml+xml"/>'
        for index, (name, _) in enumerate(documents)
    )
    spine = "".join(f'<itemref idref="d{index}"/>' for index in range(len(documents)))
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
        for name, text in documents:
            archive.writestr(
                name,
                f'<html xmlns:epub="http://www.idpf.org/2007/ops"><body>{text}</body></html>',
            )


def test_epub_accounts_for_every_word_and_names_reader_reasons(tmp_path):
    from pandrator.logic.file_handler import extract_text_from_epub_with_left_out

    path = tmp_path / "book.epub"
    write_epub(path)
    cleaned, left_out = extract_text_from_epub_with_left_out(str(path), remove_footnotes=True)
    structure = unpack_epub_structure(str(path))
    source = "\n\n".join(
        block["text"] for doc in structure["parsed_documents"].values() for block in doc["blocks"]
    )
    assert_words_accounted_for(source, cleaned, left_out, named_rules=("footnote_marker",))
    assert_before_matches_cleaned_text(cleaned, left_out)
    assert left_out
    assert "boilerplate" not in LEFT_OUT_REASONS.values()
    assert all(entry.reason in LEFT_OUT_REASONS for entry in left_out)
    assert all("/" not in entry.place for entry in left_out), [entry.place for entry in left_out]
    assert {entry.reason for entry in left_out} >= {
        "publishing_details",
        "table_of_contents",
        "note",
    }


def test_pdf_accounts_for_every_word_and_keeps_the_next_paragraph(tmp_path):
    path = tmp_path / "book.pdf"
    pdf = fitz.open()
    page = pdf.new_page(width=420, height=595)
    page.insert_text((50, 60), "Chapter One", fontsize=14)
    page.insert_text((100, 580), "12", fontsize=8)
    for index, line in enumerate(
        [
            "The town was rebuilt slowly after the great fire, and by",
            "1914 nobody remembered the old market square or the",
            "names of the families who had traded there for years.",
        ]
    ):
        page.insert_text((50, 130 + index * 14), line, fontsize=11)
    pdf.save(path)
    pdf.close()
    document = build_source_document(str(path), PDFIngestionConfig(ocr_mode="off", use_cache=False))
    result = apply_cleaning_operations(document, propose_deterministic_operations(document))
    assert_words_accounted_for(document.plain_text(), result.cleaned_text, result.left_out)
    assert_before_matches_cleaned_text(result.cleaned_text, result.left_out)
    assert any(entry.reason == "page_number" and entry.text == "12" for entry in result.left_out)
    assert result.report["left_out_counts"] == {"page_number": 1}
    assert result.report["left_out_word_share"] > 0


def test_model_deletions_and_shortened_paragraphs_are_accounted_for():
    from pandrator.logic.source_cleaning.pdf_text_adapter import build_source_document_from_text

    original = "The treaty was signed in the warm spring of that long forgotten year."
    shortened = "The treaty was signed in the spring."
    text = (
        "Chapter One\n\nThe story begins beside the river.\n\n"
        "Copyright 1901 by Example Press.\n\n" + original + "\n\nThe story ends in the old town.\n"
    )
    document = build_source_document_from_text(text, filename="story.txt")
    target = next(block for block in document.blocks if block.text == original)
    operations = [
        {
            "op": "delete_blocks",
            "block_ids": [document.blocks[2].block_id],
            "reason": "publishing details on the copyright page",
        },
        {
            "op": "replace_block",
            "block_id": target.block_id,
            "replacement": shortened,
            "reason": "remove excessive detail",
        },
    ]
    result = apply_cleaning_operations(document, operations)
    assert_words_accounted_for(text, result.cleaned_text, result.left_out)
    assert_before_matches_cleaned_text(result.cleaned_text, result.left_out)
    deleted = next(entry for entry in result.left_out if entry.text.startswith("Copyright"))
    assert deleted.reason == "publishing_details"
    assert deleted.before in result.cleaned_text
    shortened_entry = next(entry for entry in result.left_out if entry.replaces)
    assert shortened_entry.text == original
    assert shortened_entry.before == shortened
    assert shortened_entry.word_count == len(words(original) - words(shortened))
    assert reason_code("another reason") == "model_left_out"
    assert reason_code("stock list") == "model_left_out"
    assert reason_code("a note at the foot") == "note"
    assert reason_code("footnote marker") == "note"
    assert (
        human_place(chapter_title="Chapter 4: The Porter", page=17)
        == "Chapter 4: The Porter, page 17"
    )
    assert human_place(at_start=True) == "before Chapter 1"
    assert human_place(at_end=True) == "at the end"
    assert "/" not in human_place(file="OEBPS/Text/c05.xhtml")


def test_leave_out_records_place_and_next_paragraph_in_one_pass():
    blocks = [
        {"text": "Running head", "href": "c.xhtml"},
        {"text": "First paragraph of the chapter.", "href": "c.xhtml"},
        {"text": "A publisher's note.", "href": "c.xhtml"},
        {"text": "Second paragraph of the chapter.", "href": "c.xhtml"},
        {"text": "A note at the end.", "href": "c.xhtml"},
    ]
    kept, entries = leave_out(blocks, [0, 2, 4], "publishing details", file="c.xhtml")
    assert [block["text"] for block in kept] == [
        "First paragraph of the chapter.",
        "Second paragraph of the chapter.",
    ]
    assert entries[0].before == "First paragraph of the chapter."
    assert entries[1].before == "Second paragraph of the chapter."
    assert entries[2].before == ""
    assert entries[0].entry_id != entries[1].entry_id
    assert LeftOut.from_dict(entries[0].to_dict()) == entries[0]


def test_gutenberg_txt_and_foreword_between_chapters(tmp_path_factory):
    paths = prepare_web_test_data_root(tmp_path_factory.mktemp("left-out-txt"))
    database = Database(paths.database)

    def clean(name: str, text: str, settings: dict | None = None):
        project = SessionService(database).create(name)
        (paths.sessions / project.storage_key).mkdir(exist_ok=True)
        source_path = paths.uploads / f"{uuid4()}.txt"
        source_path.write_text(text, encoding="utf-8")
        source = ArtifactService(database, paths).register(
            source_path, kind="source", role="upload", session_id=project.id
        )
        result = WorkflowHandlers(database, paths).clean_source(
            {
                "session_id": project.id,
                "source_artifact_id": source.id,
                "settings": settings or {},
            },
            lambda *_args: None,
            threading.Event(),
        )
        cleaned = paths.managed_path(result["path"]).read_text(encoding="utf-8")
        with database.snapshot_session() as unit:
            list_artifact = unit.scalar(
                select(Artifact).where(
                    Artifact.session_id == project.id,
                    Artifact.role == "left_out_list",
                )
            )
            assert list_artifact is not None
            assert list_artifact.kind == "json"
            entries = read_left_out(paths.managed_path(list_artifact.relative_path))
        return cleaned, entries, result["report"]

    gutenberg = (
        "*** START OF THE PROJECT GUTENBERG EBOOK MY BOOK ***\n\n"
        "Chapter One\n\nThe old river ran beside the town.\n\n"
        "*** END OF THE PROJECT GUTENBERG EBOOK MY BOOK ***\n"
    )
    cleaned, entries, report = clean("Gutenberg book", gutenberg)
    assert_words_accounted_for(gutenberg, cleaned, entries)
    assert_before_matches_cleaned_text(cleaned, entries)
    assert {entry.reason for entry in entries} == {"publishing_details"}
    assert report["left_out_counts"]["publishing_details"] == 2
    assert report["left_out_word_share"] > 0.15
    assert any("left out" in warning.lower() for warning in report["warnings"])
    database.dispose()


def test_whole_left_out_documents_get_the_paragraph_after_their_place(tmp_path):
    from pandrator.logic.file_handler import extract_text_from_epub_with_left_out

    path = tmp_path / "foreword.epub"
    docs = [
        ("c1.xhtml", "<h1>Chapter 1</h1><p>The first chapter opens here with a quiet river.</p>"),
        (
            "footnotes.xhtml",
            "<h1>Foreword notes</h1><p>The author wrote these lines in the winter of 1901.</p>",
        ),
        ("c2.xhtml", "<h1>Chapter 2</h1><p>The second chapter opens here with a colder wind.</p>"),
        ("c3.xhtml", "<h1>Chapter 3</h1><p>The third chapter ends beside the harbour.</p>"),
        (
            "index.xhtml",
            "<h1>Index</h1><p>These closing remarks were left for the end of the book.</p>",
        ),
    ]
    manifest = "".join(
        f'<item id="d{index}" href="{name}" media-type="application/xhtml+xml"/>'
        for index, (name, _) in enumerate(docs)
    )
    spine = "".join(f'<itemref idref="d{index}"/>' for index in range(len(docs)))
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
        for name, body in docs:
            archive.writestr(name, f"<html><body>{body}</body></html>")
    cleaned, left_out = extract_text_from_epub_with_left_out(str(path))
    assert_before_matches_cleaned_text(cleaned, left_out)
    structure = unpack_epub_structure(str(path))
    source = "\n\n".join(
        block["text"] for doc in structure["parsed_documents"].values() for block in doc["blocks"]
    )
    assert_words_accounted_for(source, cleaned, left_out)
    foreword = next(entry for entry in left_out if "winter of 1901" in entry.text)
    assert foreword.before.startswith("[[Chapter]]Chapter 2"), foreword
    assert "before Chapter 2" in foreword.place, foreword
    assert not foreword.before.startswith("[[Chapter]]Chapter 1")
    closing = next(entry for entry in left_out if "closing remarks" in entry.text)
    assert closing.before == ""
    assert closing.before_index is None


def test_repeated_passage_counts_each_occurrence_once():
    from pandrator.logic.source_cleaning.left_out import (
        counts_by_reason,
        merge_left_out,
        words_left_out,
    )

    entries = [
        LeftOut("Three short words", "publishing_details", "Chapter 1", block_index=idx)
        for idx in range(3)
    ]
    merged = merge_left_out(entries)
    assert len(merged) == 1
    assert merged[0].word_count == 3
    assert merged[0].count == 3
    assert words_left_out(merged) == 9
    assert counts_by_reason(merged) == {"publishing_details": 3}


def test_exact_before_index_with_repeated_paragraphs_and_chapter_numbers(tmp_path):
    from pandrator.logic.file_handler import extract_text_from_epub_with_left_out
    from pandrator.logic.source_cleaning.left_out import cleaned_paragraphs

    path = tmp_path / "chapters.epub"
    filler = "<p>This ordinary paragraph is long enough to be read aloud by the narrator.</p>"
    docs = [(f"p{index}.xhtml", filler * 3) for index in range(3)]
    docs.extend(
        [
            (
                "c1.xhtml",
                "<h1>Chapter I</h1><p>Copyright 1901 by Example Press.</p>"
                "<p>Yes. The river was cold that winter and the boats stayed at their moorings.</p>"
                "<p>All rights reserved.</p>"
                "<p>* * * She walked back through the empty market square.</p>",
            ),
            (
                "c2.xhtml",
                "<h1>Chapter II</h1><p>Copyright 1902 by Second Press.</p>"
                "<p>Yes. The wind rose before dawn and carried snow across the harbour.</p>"
                "<p>All rights reserved.</p>"
                "<p>* * * Nobody remembered the old families by the river.</p>",
            ),
        ]
    )
    manifest = "".join(
        f'<item id="d{index}" href="{name}" media-type="application/xhtml+xml"/>'
        for index, (name, _) in enumerate(docs)
    )
    spine = "".join(f'<itemref idref="d{index}"/>' for index in range(len(docs)))
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("mimetype", "application/epub+zip")
        archive.writestr(
            "META-INF/container.xml",
            '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="content.opf" '
            'media-type="application/oebps-package+xml"/></rootfiles></container>',
        )
        archive.writestr(
            "content.opf",
            f'<package xmlns="http://www.idpf.org/2007/opf"><metadata>'
            f"<title>Chapters</title></metadata><manifest>{manifest}</manifest>"
            f"<spine>{spine}</spine></package>",
        )
        for name, body in docs:
            archive.writestr(name, f"<html><body>{body}</body></html>")
    cleaned, left_out = extract_text_from_epub_with_left_out(str(path))
    paragraphs = cleaned_paragraphs(cleaned)
    assert_before_matches_cleaned_text(cleaned, left_out)
    assert_words_accounted_for(
        "\n\n".join(
            block["text"]
            for doc in unpack_epub_structure(str(path))["parsed_documents"].values()
            for block in doc["blocks"]
        ),
        cleaned,
        left_out,
    )
    yes_indexes = [index for index, text in enumerate(paragraphs) if text.startswith("Yes.")]
    star_indexes = [index for index, text in enumerate(paragraphs) if text.startswith("* * *")]
    assert len(yes_indexes) == len(star_indexes) == 2
    by_text: dict[str, list[LeftOut]] = {}
    for entry in left_out:
        by_text.setdefault(entry.text, []).append(entry)
    assert [entry.before_index for entry in by_text["Copyright 1901 by Example Press."]] == [
        yes_indexes[0]
    ]
    assert [entry.before_index for entry in by_text["Copyright 1902 by Second Press."]] == [
        yes_indexes[1]
    ]
    assert sorted(entry.before_index for entry in by_text["All rights reserved."]) == sorted(
        star_indexes
    )


def test_removed_notes_stand_after_the_paragraph_with_their_marker(tmp_path):
    from pandrator.logic.file_handler import extract_text_from_epub_with_left_out

    path = tmp_path / "two-notes.epub"
    docs = [
        (
            "c.xhtml",
            "<h1>Chapter 1</h1>"
            '<p>The treaty was signed in the spring.<a epub:type="noteref" href="#fn1">1</a>'
            '<a epub:type="noteref" href="#fn2">（注1）</a> Nobody expected it to hold.</p>'
            '<aside epub:type="footnote" id="fn1"><p>It was signed twice in the capital.</p></aside>'
            '<aside epub:type="footnote" id="fn2"><p>The copy was lost on the way.</p></aside>'
            "<p>The river froze early that year.</p>"
            '<p>The last note stood here.<a epub:type="noteref" href="#fn3">3</a></p>'
            '<aside epub:type="footnote" id="fn3"><p>A last remark at the end.</p></aside>',
        )
    ]
    manifest = "".join(
        f'<item id="d{index}" href="{name}" media-type="application/xhtml+xml"/>'
        for index, (name, _) in enumerate(docs)
    )
    spine = "".join(f'<itemref idref="d{index}"/>' for index in range(len(docs)))
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("mimetype", "application/epub+zip")
        archive.writestr(
            "META-INF/container.xml",
            '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="content.opf" '
            'media-type="application/oebps-package+xml"/></rootfiles></container>',
        )
        archive.writestr(
            "content.opf",
            f'<package xmlns="http://www.idpf.org/2007/opf"><metadata>'
            f"<title>Notes</title></metadata><manifest>{manifest}</manifest>"
            f"<spine>{spine}</spine></package>",
        )
        for name, body in docs:
            archive.writestr(
                name,
                f'<html xmlns:epub="http://www.idpf.org/2007/ops"><body>{body}</body></html>',
            )
    cleaned, left_out = extract_text_from_epub_with_left_out(str(path), remove_footnotes=True)
    assert_before_matches_cleaned_text(cleaned, left_out)
    source = "\n\n".join(
        block["text"]
        for doc in unpack_epub_structure(str(path))["parsed_documents"].values()
        for block in doc["blocks"]
    )
    assert_words_accounted_for(source, cleaned, left_out, named_rules=("footnote_marker",))
    from pandrator.logic.source_cleaning.left_out import cleaned_paragraphs

    paragraphs = cleaned_paragraphs(cleaned)
    marker_paragraph = next(i for i, text in enumerate(paragraphs) if "treaty was signed" in text)
    notes = [
        entry
        for entry in left_out
        if "signed twice" in entry.text or "lost on the way" in entry.text
    ]
    assert len(notes) == 2
    assert all(entry.before_index == marker_paragraph + 1 for entry in notes)
    assert all("Chapter 1" in entry.place for entry in notes)
    last_note = next(entry for entry in left_out if "last remark" in entry.text)
    assert last_note.before_index is None
    assert last_note.before == ""
    parts = [entry for entry in left_out if entry.part]
    assert any("注" in entry.text for entry in parts)
    assert not any("signed twice" in entry.text and entry.part for entry in left_out)


def test_full_model_trace_stays_out_of_the_artifact_and_job_result(tmp_path_factory):
    paths = prepare_web_test_data_root(tmp_path_factory.mktemp("trace-size"))
    database = Database(paths.database)
    project = SessionService(database).create(" traced book")
    (paths.sessions / project.storage_key).mkdir(exist_ok=True)
    source_path = paths.uploads / f"{uuid4()}.txt"
    source_path.write_text("Chapter One\n\nA quiet paragraph beside the river.", encoding="utf-8")
    source = ArtifactService(database, paths).register(
        source_path, kind="source", role="upload", session_id=project.id
    )
    huge = "PRIVATE BOOK TEXT " * 40000

    def fake_pipeline(*_args, **_kwargs):
        return PipelineResult(
            phases=[
                PhaseResult(
                    phase_name="clean",
                    phase_description="Clean the book",
                    tool_trace=[{"observation": huge}],
                    operations=[{"op": "delete_blocks", "block_ids": []}],
                )
            ],
            warnings=["A warning."],
            llm_usage={"prompt_tokens": 10, "completion_tokens": 4},
        )

    with (
        patch("pandrator.logic.source_cleaning.run_cleaning_pipeline", side_effect=fake_pipeline),
        patch(
            "pandrator.web.providers.provider_settings.build_llm_settings",
            return_value=(None, "openai/test"),
        ),
    ):
        result = WorkflowHandlers(database, paths).clean_source(
            {
                "session_id": project.id,
                "source_artifact_id": source.id,
                "settings": {"agentic": True},
            },
            lambda *_args: None,
            threading.Event(),
        )
    result_size = len(json.dumps(result["report"]))
    with database.snapshot_session() as unit:
        artifact = unit.get_one(Artifact, result["artifact_id"])
        metadata_size = len(json.dumps(artifact.metadata_json))
    assert "PRIVATE BOOK TEXT" not in json.dumps(result["report"])
    assert "PRIVATE BOOK TEXT" not in json.dumps(artifact.metadata_json)
    assert result_size < 20_000
    assert metadata_size < 5_000
    database.dispose()
