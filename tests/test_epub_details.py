"""What an EPUB says about itself, read from its package file."""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

import pytest
from PIL import Image

from pandrator.logic.source_cleaning import epub_details
from pandrator.logic.source_cleaning.epub_details import read_epub_details

PAGE = (
    '<html xmlns="http://www.w3.org/1999/xhtml"><body><svg xmlns:xlink="http://www.w3.org/1999/xlink">'
    '<image width="600" xlink:href="../Images/0001.jpg"/></svg></body></html>'
)


def picture(color: str = "red", kind: str = "JPEG") -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (30, 40), color).save(buffer, kind)
    return buffer.getvalue()


def book(
    path: Path,
    *,
    metadata: str = "",
    items: str = "",
    files: dict[str, str | bytes] | None = None,
    guide: str = "",
    spine: str = '<itemref idref="page"/>',
) -> str:
    """An EPUB whose files lie in OEBPS/, as in most books."""
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("mimetype", "application/epub+zip")
        archive.writestr(
            "META-INF/container.xml",
            '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
            '<rootfile full-path="OEBPS/content.opf"/></rootfiles></container>',
        )
        archive.writestr(
            "OEBPS/content.opf",
            '<package xmlns="http://www.idpf.org/2007/opf" version="2.0">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:opf="http://www.idpf.org/2007/opf">'
            f"<dc:title>Letters</dc:title>{metadata}</metadata>"
            '<manifest><item id="page" href="Text/first.xhtml" media-type="application/xhtml+xml"/>'
            f"{items}</manifest><spine>{spine}</spine>{guide}</package>",
        )
        for name, content in {"Text/first.xhtml": "<p>Text</p>", **(files or {})}.items():
            archive.writestr(f"OEBPS/{name}", content)
    return str(path)


def image_item(address: str, key: str = "img7", more: str = "") -> str:
    return f'<item id="{key}" href="{address}" media-type="image/jpeg" {more}/>'


@pytest.mark.parametrize(
    "parts",
    [
        # EPUB 2 names the cover by the ID of its file, EPUB 3 by a property.
        {"metadata": '<meta name="cover" content="img7"/>'},
        {"items_more": 'properties="cover-image"'},
        # Nobody names it, but the first page or the guide's cover page shows it.
        {"files": {"Text/first.xhtml": PAGE}},
        {
            "files": {"Text/cover.xhtml": PAGE},
            "guide": '<guide><reference type="cover" href="Text/cover.xhtml#top"/></guide>',
        },
    ],
    ids=["epub2", "epub3", "first page", "guide"],
)
def test_the_cover_is_found_where_the_book_names_or_shows_it(tmp_path, parts):
    details = read_epub_details(
        book(
            tmp_path / "book.epub",
            metadata=parts.get("metadata", ""),
            items=image_item("Images/discover-more.jpg", "ad")
            + image_item("Images/0001.jpg", more=parts.get("items_more", "")),
            guide=parts.get("guide", ""),
            files={
                "Images/discover-more.jpg": picture("blue"),
                "Images/0001.jpg": picture(),
                **parts.get("files", {}),
            },
        )
    )
    assert details.cover == picture()
    assert details.cover_suffix == ".jpg"


def test_an_address_with_spaces_and_a_picture_of_another_kind(tmp_path):
    named = '<meta name="cover" content="img7"/>'
    details = read_epub_details(
        book(
            tmp_path / "spaces.epub",
            metadata=named,
            items=image_item("Images/my%20cover%20(1).jpg"),
            files={"Images/my cover (1).jpg": picture(kind="WEBP")},
        )
    )
    # The kind comes from the picture, whatever its name says.
    assert (details.cover, details.cover_suffix) == (picture(kind="WEBP"), ".webp")


def test_a_declared_cover_that_is_no_picture_gives_way_to_the_next(tmp_path):
    items = image_item("Images/gone.jpg") + image_item("Images/cover.jpg", "other")
    named = '<meta name="cover" content="img7"/>'
    files = {"Images/cover.jpg": picture("green")}
    missing = book(tmp_path / "missing.epub", metadata=named, items=items, files=files)
    assert read_epub_details(missing).cover == picture("green")
    broken = book(
        tmp_path / "broken.epub",
        metadata=named,
        items=items,
        files={**files, "Images/gone.jpg": b"\xff\xd8 not a picture"},
    )
    assert read_epub_details(broken).cover == picture("green")


def test_a_cover_that_unpacks_to_more_than_a_picture_is_not_read_whole(tmp_path, monkeypatch):
    monkeypatch.setattr(epub_details, "_COVER_LIMIT", 5_000)
    path = book(
        tmp_path / "bomb.epub",
        metadata='<meta name="cover" content="img7"/>',
        items=image_item("Images/0001.jpg"),
        files={"Images/0001.jpg": picture() + b"\0" * 5_000_000},
    )
    details = read_epub_details(path)
    assert details.title == "Letters"
    assert details.cover is None
    monkeypatch.setattr(epub_details, "_COVER_LIMIT", 20_000_000)
    monkeypatch.setattr(epub_details, "_COVER_PIXELS", 100)
    assert read_epub_details(path).cover is None


def test_authors_are_those_who_wrote_the_book(tmp_path):
    details = read_epub_details(
        book(
            tmp_path / "authors.epub",
            metadata='<dc:creator opf:role="aut">Marta  Lis</dc:creator>'
            '<dc:creator id="i">Ida Ill</dc:creator><meta refines="#i" property="role">ill</meta>'
            '<dc:creator opf:role="trl">Tom Trans</dc:creator>'
            "<dc:creator>Jan Lis</dc:creator><dc:language>pl</dc:language>",
        )
    )
    assert (details.author, details.language) == ("Marta Lis, Jan Lis", "pl")
