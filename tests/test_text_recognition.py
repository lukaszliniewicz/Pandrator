"""Scanned pages read by the Manager's "Text recognition", from the PDF to the text."""

import io
import json
import threading
import time
from pathlib import Path

import numpy
import pymupdf
import pytest

from pandrator.logic.source_cleaning import ocr_worker
from pandrator.logic.source_cleaning.pdf_adapter import (
    PaddleOCRMediumEngine,
    PDFIngestionConfig,
    build_source_document,
)
from pandrator_manager.text_recognition import worker
from tests.recognition_test_support import calls, has_ended, install_recognition


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("PANDRATOR_WORKSPACE", str(tmp_path))

    def refuse(*_arguments):
        raise AssertionError("The optional packages were asked although the component is there.")

    monkeypatch.setattr(PaddleOCRMediumEngine, "recognize", refuse)
    return tmp_path


@pytest.fixture
def scan(tmp_path):
    path = tmp_path / "scan.pdf"
    with pymupdf.open() as pdf:
        picture = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 60, 80))
        picture.clear_with(200)
        for _index in range(3):
            page = pdf.new_page(width=595, height=842)
            page.insert_image(page.rect, pixmap=picture)
        pdf.save(path)
    return path


def _pages(document):
    return document.attributes["pdf_ingestion"]["pages"]


def test_one_program_reads_all_pages_in_their_order(workspace, scan):
    slot = install_recognition(workspace)
    messages = []
    document = build_source_document(
        str(scan), PDFIngestionConfig(ocr_language="pl"), progress_callback=messages.append
    )

    text = document.plain_text()
    assert [text.index(f"reading {number}") for number in (1, 2, 3)] == sorted(
        text.index(f"reading {number}") for number in (1, 2, 3)
    )
    made = calls(slot)
    assert [call[1:] for call in made] == [["PP-OCRv6_rec_small", "1653x2339"]] * 3
    assert len({call[0] for call in made}) == 1
    assert has_ended(made[0][0])
    assert [page["ocr"]["engine"] for page in _pages(document)] == ["text_recognition"] * 3
    assert _pages(document)[0]["ocr"]["mean_confidence"] == 0.97
    assert document.warnings == []
    assert sum("OCR" in message for message in messages) >= 3
    # A line lies where it lies on the page: 72 points are 200 pixels here.
    block = document.blocks[0]
    assert block.attributes["source_method"] == "ocr"
    assert block.attributes["bbox"] == pytest.approx([36, 72, 360, 86.4], abs=1)


def test_a_page_that_fails_is_named_and_the_others_are_read(workspace, scan):
    slot = install_recognition(workspace, "read", "fail", "read")
    document = build_source_document(str(scan))

    assert len({call[0] for call in calls(slot)}) == 1
    assert "reading 1" in document.plain_text() and "reading 3" in document.plain_text()
    (warning,) = document.warnings
    assert "page 2" in warning and "the picture is torn" in warning


def test_a_program_that_dies_costs_one_page(workspace, scan):
    slot = install_recognition(workspace, "read", "die", "read")
    document = build_source_document(str(scan))

    made = calls(slot)
    assert made[0][0] == made[1][0] != made[2][0]
    assert "reading 3" in document.plain_text()
    (warning,) = document.warnings
    assert "page 2" in warning and "out of memory" in warning


def test_a_cancelled_job_ends_the_program_in_the_middle_of_a_page(workspace, scan):
    slot = install_recognition(workspace, "read", "wait")
    stop = threading.Event()

    def cancel():
        deadline = time.monotonic() + 30
        while not (slot / "waiting").exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        stop.set()

    watcher = threading.Thread(target=cancel)
    watcher.start()
    with pytest.raises(InterruptedError):
        build_source_document(str(scan), stop_event=stop)
    watcher.join()
    assert len(calls(slot)) == 2
    assert has_ended(calls(slot)[1][0])


def test_a_page_without_text_is_no_failure(workspace, scan):
    install_recognition(workspace, "nothing")
    document = build_source_document(str(scan))

    assert document.plain_text().strip() == ""
    assert document.warnings == []
    assert [page["ocr"]["line_count"] for page in _pages(document)] == [0, 0, 0]


def test_a_program_that_says_nothing_is_stopped(workspace, scan, monkeypatch):
    slot = install_recognition(workspace, "wait")
    # Long enough for it to start on a busy computer, which is the first answer.
    reader = ocr_worker.TextRecognitionWorker(slot)
    request = {"page": 1, "width": 2, "height": 2, "picture": bytes(12), "language": "auto"}
    reader._start()
    monkeypatch.setattr(ocr_worker, "_ANSWER_LIMIT_SECONDS", 0.5)
    with pytest.raises(ocr_worker.RecognitionFailed, match="gave no answer"):
        reader.read(**request)
    assert reader._process is None


def test_a_program_that_takes_no_picture_can_be_cancelled(workspace):
    slot = install_recognition(workspace)
    (slot / "worker.py").write_text(
        "import time\nprint('{}', flush=True)\ntime.sleep(600)\n", encoding="utf-8"
    )
    stop = threading.Event()
    reader = ocr_worker.TextRecognitionWorker(slot, stop)
    reader._start()
    process = reader._process
    failures: list[BaseException] = []

    def read():
        try:
            reader.read(page=1, width=2000, height=2000, picture=bytes(12_000_000), language="auto")
        except BaseException as error:  # noqa: BLE001 - looked at below
            failures.append(error)

    reading = threading.Thread(target=read, daemon=True)
    reading.start()
    stop.set()
    reading.join(timeout=20)
    stuck = reading.is_alive()
    if stuck:
        process.kill()
        reading.join(timeout=20)

    assert not stuck, "the picture was still being written after Stop"
    assert [type(error) for error in failures] == [InterruptedError]
    assert process.poll() is not None


@pytest.mark.parametrize(
    ("receipt", "reason"),
    [
        ({"python": "not-there/python"}, "could not be started"),
        ({"worker": "plan.txt"}, "ended unexpectedly"),
        ({"protocol": 2}, "do not fit together"),
    ],
)
def test_a_damaged_installation_says_what_to_do_and_is_started_once(
    workspace, scan, monkeypatch, receipt, reason
):
    install_recognition(workspace, **receipt)
    started = []
    popen = ocr_worker.subprocess.Popen
    monkeypatch.setattr(
        ocr_worker.subprocess,
        "Popen",
        lambda *arguments, **options: started.append(1) or popen(*arguments, **options),
    )
    document = build_source_document(str(scan))

    assert len(started) <= 1
    errors = [page["ocr"]["error"] for page in _pages(document)]
    assert len(errors) == 3
    assert all(reason in error and "in the Manager" in error for error in errors)
    # Once for the book, not once for each of its pages.
    (warning,) = document.warnings
    assert "1, 2, 3" in warning and reason in warning


def test_a_pointer_that_cannot_be_read_is_not_an_absent_component(workspace, scan):
    install_recognition(workspace)
    pointer = workspace / "Pandrator/services/text_recognition/current.json"
    pointer.write_text("{", encoding="utf-8")
    document = build_source_document(str(scan))

    assert all("Repair Text recognition" in page["ocr"]["error"] for page in _pages(document))


def test_a_language_nobody_knows_is_named(workspace, scan):
    slot = install_recognition(workspace)
    document = build_source_document(str(scan), PDFIngestionConfig(ocr_language="klingon"))

    assert calls(slot) == []
    assert "does not know the language 'klingon'" in _pages(document)[0]["ocr"]["error"]


def test_a_printed_pdf_does_not_start_it(workspace, tmp_path):
    slot = install_recognition(workspace)
    path = tmp_path / "printed.pdf"
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((72, 110), "A printed page with a text layer of its own.")
        pdf.save(path)
    document = build_source_document(str(path))

    assert "text layer" in document.plain_text()
    assert calls(slot) == []


@pytest.mark.parametrize(
    ("language", "model"),
    [
        ("auto", "PP-OCRv6_rec_small"),
        ("pl", "PP-OCRv6_rec_small"),
        ("pt-BR", "PP-OCRv6_rec_small"),
        ("ja", "PP-OCRv6_rec_small"),
        ("zh_CN", "PP-OCRv6_rec_small"),
        ("ru", "eslav_PP-OCRv5_mobile_rec"),
        ("bg", "cyrillic_PP-OCRv5_mobile_rec"),
        ("el", "el_PP-OCRv5_mobile_rec"),
        ("ko", "korean_PP-OCRv5_mobile_rec"),
        ("ar", "arabic_PP-OCRv5_mobile_rec"),
        ("hi", "devanagari_PP-OCRv5_mobile_rec"),
    ],
)
def test_the_model_follows_the_language(tmp_path, language, model):
    reader = worker.PageReader(install_recognition(tmp_path))
    assert Path(reader._recogniser(language)["file"]).stem == model


def test_the_program_answers_page_by_page_and_goes_on_after_a_failure():
    source = io.BytesIO()
    for page in (4, 5, 6):
        header = {"page": page, "width": 2, "height": 1, "language": "pl"}
        source.write(json.dumps(header).encode() + b"\n" + bytes([page] * 6))
    source.seek(0)
    answers = []

    def read(picture, language):
        assert language == "pl" and picture.shape == (1, 2, 3)
        if picture[0, 0, 0] == 5:
            raise OSError("no more room")
        return {"model": "stand-in", "lines": [{"text": str(numpy.ravel(picture)[0])}]}

    worker.serve(source, answers.append, read)
    assert answers == [
        {"ready": True, "protocol": 1},
        {"page": 4, "model": "stand-in", "lines": [{"text": "4"}]},
        {"page": 5, "error": "OSError: no more room"},
        {"page": 6, "model": "stand-in", "lines": [{"text": "6"}]},
    ]


def test_half_a_picture_is_not_read():
    header = {"page": 1, "width": 20, "height": 20, "language": "auto"}
    source = io.BytesIO(json.dumps(header).encode() + b"\n" + bytes(10))
    answers = []
    with pytest.raises(EOFError):
        worker.serve(source, answers.append, lambda *_: pytest.fail("It was read."))
    assert answers == [{"ready": True, "protocol": 1}]
