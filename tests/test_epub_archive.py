"""One small file cannot fill the memory: what a book may unpack to is limited."""

from __future__ import annotations

import zipfile

import pytest

from pandrator.logic.source_cleaning import epub_archive
from pandrator.logic.source_cleaning.deterministic.diagnostics import inspect_epub_source
from pandrator.logic.source_cleaning.deterministic.parser import unpack_epub_structure
from pandrator.logic.source_cleaning.epub_archive import EpubTooLarge
from pandrator.logic.source_cleaning.epub_details import read_epub_details

_NCX = '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>'


def _epub(path, *, chapters=1, large="", kilobytes=400):
    """A book of short chapters, in which the file named ``large`` unpacks to more."""
    padding = " " * (kilobytes * 1024)
    names = [f"chapter{number}.xhtml" for number in range(chapters)]
    manifest = "".join(
        f'<item id="c{number}" href="{name}" media-type="application/xhtml+xml"/>'
        for number, name in enumerate(names)
    )
    spine = "".join(f'<itemref idref="c{number}"/>' for number in range(chapters))
    files = {
        "META-INF/container.xml": '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
        '<rootfiles><rootfile full-path="book.opf"/></rootfiles>{}</container>',
        "META-INF/encryption.xml": '<encryption xmlns="urn:x">{}</encryption>',
        "book.opf": '<package xmlns="http://www.idpf.org/2007/opf"><metadata/>'
        f"<manifest>{manifest}{_NCX}</manifest><spine>{spine}</spine>{{}}</package>",
        "toc.ncx": "<ncx>{}</ncx>",
        **dict.fromkeys(names, "<html><body><p>Some text.{}</p></body></html>"),
    }
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for name, content in files.items():
            archive.writestr(name, content.replace("{}", padding if large in {name, "all"} else ""))
    return str(path)


@pytest.fixture
def small_limits(monkeypatch):
    monkeypatch.setattr(epub_archive, "_MEGABYTE", 1024)
    monkeypatch.setattr(epub_archive, "FILE_LIMIT", 300 * 1024)
    monkeypatch.setattr(epub_archive, "BOOK_LIMIT", 700 * 1024)


@pytest.mark.parametrize(
    "large", ["META-INF/container.xml", "book.opf", "chapter0.xhtml", "toc.ncx"]
)
def test_no_file_of_a_book_may_unpack_to_more_than_the_limit(tmp_path, small_limits, large):
    path = _epub(tmp_path / "book.epub", large=large)
    assert zipfile.ZipFile(path).getinfo(large).compress_size < 2_000
    with pytest.raises(EpubTooLarge, match=f"too large to read: {large} unpacks to more than 300"):
        unpack_epub_structure(path)


@pytest.mark.parametrize(
    "large", ["META-INF/container.xml", "META-INF/encryption.xml", "book.opf", "chapter0.xhtml"]
)
def test_the_inspection_of_a_book_has_the_same_limit(tmp_path, small_limits, large):
    path = _epub(tmp_path / "book.epub", large=large)
    with pytest.raises(EpubTooLarge, match=large):
        inspect_epub_source(path, analyze_content=True)


def test_many_files_below_the_limit_are_too_large_together(tmp_path, small_limits):
    path = _epub(tmp_path / "book.epub", chapters=4, large="all", kilobytes=150)
    with pytest.raises(EpubTooLarge, match="its text unpacks to more than 700"):
        unpack_epub_structure(path)


def test_an_ordinary_book_is_read_as_before(tmp_path):
    path = _epub(tmp_path / "book.epub", chapters=3, large="all", kilobytes=2_000)
    book = unpack_epub_structure(path)
    assert len(book["parsed_documents"]) == 3
    assert not any(document["error"] for document in book["parsed_documents"].values())
    assert inspect_epub_source(path, analyze_content=True).narrative_document_count == 3
    assert read_epub_details(path).title == ""


def test_pictures_do_not_count(tmp_path, small_limits):
    path = _epub(tmp_path / "book.epub")
    with zipfile.ZipFile(path, "a") as archive:
        for number in range(5):
            archive.writestr(f"images/{number}.jpg", b"x" * 400 * 1024)
    assert unpack_epub_structure(path)["parsed_documents"]
