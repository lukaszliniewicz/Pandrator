"""Small books through ``clean_source``: the text of a book must survive the cleaner."""

from __future__ import annotations

import json
import re
import threading
import zipfile
from pathlib import Path
from uuid import uuid4

import pytest

from pandrator.logic.source_cleaning.deterministic.footnotes import strip_note_label
from pandrator.web.artifacts.artifacts import ArtifactService
from pandrator.web.db.database import Database
from pandrator.web.sessions.sessions import SessionService
from pandrator.web.workflow.workflow_handlers import WorkflowHandlers
from tests.web_test_support import prepare_web_test_data_root

FILL = "<p>This ordinary paragraph is long enough to be read aloud by the narrator.</p>"
LONDON = (
    "London was cold that winter, and nobody who lived there will forget how the "
    "river froze from bank to bank before the new year."
)
NOT_YET = "Nobody answered her for a long time, and the kettle went on boiling over the fire."
DEFAULTS = {"epub_table_mode": "headers", "epub_image_mode": "descriptions"}


def write_book(path: Path, documents, *, title="A Book", author="", language="en", ncx=()) -> Path:
    manifest = "".join(
        f'<item id="d{index}" href="{name}" media-type="application/xhtml+xml"/>'
        for index, (name, _body) in enumerate(documents)
    )
    if ncx:
        manifest += '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>'
    spine = "".join(f'<itemref idref="d{index}"/>' for index in range(len(documents)))
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "META-INF/container.xml",
            '<container><rootfiles><rootfile full-path="content.opf"/></rootfiles></container>',
        )
        archive.writestr(
            "content.opf",
            f"<package><metadata><title>{title}</title><creator>{author}</creator>"
            f"<language>{language}</language></metadata>"
            f"<manifest>{manifest}</manifest><spine>{spine}</spine></package>",
        )
        for name, body in documents:
            archive.writestr(name, f"<html><body>{body}</body></html>")
        if ncx:
            points = "".join(
                f"<navPoint><navLabel><text>{label}</text></navLabel>"
                f'<content src="{href}"/></navPoint>'
                for href, label in ncx
            )
            archive.writestr("toc.ncx", f"<ncx><navMap>{points}</navMap></ncx>")
    return path


@pytest.fixture(scope="module")
def cleaner(tmp_path_factory):
    paths = prepare_web_test_data_root(tmp_path_factory.mktemp("books"))
    database = Database(paths.database)

    def clean(documents, *, settings=None, prepare=False, **book) -> list[str]:
        project = SessionService(database).create("Book")
        (paths.sessions / project.storage_key).mkdir(exist_ok=True)
        path = write_book(paths.uploads / f"{uuid4()}.epub", documents, **book)
        source = ArtifactService(database, paths).register(
            path, kind="source", role="upload", session_id=project.id
        )
        handlers = WorkflowHandlers(database, paths)
        result = handlers.clean_source(
            {
                "session_id": project.id,
                "source_artifact_id": source.id,
                "settings": {**DEFAULTS, **(settings or {})},
            },
            lambda *_args: None,
            threading.Event(),
        )
        from sqlalchemy import select

        from pandrator.logic.source_cleaning.deterministic.parser import unpack_epub_structure
        from pandrator.logic.source_cleaning.left_out import read_left_out
        from pandrator.web.db.models import Artifact
        from tests.left_out_assertions import (
            assert_before_matches_cleaned_text,
            assert_each_goes_back_to_its_own_place,
            assert_words_accounted_for,
        )

        cleaned_text = paths.managed_path(result["path"]).read_text(encoding="utf-8")
        structure = unpack_epub_structure(str(path))
        source_text = "\n\n".join(
            block["text"]
            for doc in structure["parsed_documents"].values()
            for block in doc["blocks"]
        )
        with database.snapshot_session() as unit:
            list_artifact = unit.scalar(
                select(Artifact).where(
                    Artifact.session_id == project.id,
                    Artifact.role == "left_out_list",
                )
            )
            assert list_artifact is not None
            left_out = read_left_out(paths.managed_path(list_artifact.relative_path))
        rules = {"named_rules": ("footnote_marker",)}
        assert_words_accounted_for(source_text, cleaned_text, left_out, **rules)
        assert_before_matches_cleaned_text(cleaned_text, left_out)
        assert_each_goes_back_to_its_own_place(source_text, cleaned_text, left_out, **rules)
        if prepare:
            # The blocks as the narrator gets them.
            result = handlers.prepare_text(
                {
                    "session_id": project.id,
                    "source_artifact_id": result["artifact_id"],
                    "settings": {"language": book.get("language", "en")},
                },
                lambda *_args: None,
                threading.Event(),
            )
            rows = json.loads(paths.managed_path(result["path"]).read_text(encoding="utf-8"))
            return [row["original_sentence"] for row in rows]
        return paths.managed_path(result["path"]).read_text(encoding="utf-8").split("\n\n")

    yield clean
    database.dispose()


def paragraphs(*texts: str) -> str:
    return "".join(f"<p>{text}</p>" for text in texts)


def test_a_chapter_may_open_with_a_city(cleaner):
    story = [LONDON, "She walked home.", "New York had been warmer, she said, though not by much."]
    assert cleaner([("c.xhtml", "<h1>Chapter 1</h1>" + paragraphs(*story))]) == [
        "[[Chapter]]Chapter 1",
        *story,
    ]


def test_a_city_in_the_middle_of_a_chapter_takes_nothing_with_it(cleaner):
    story = [LONDON, "“Go home,” she said.", "He went."]
    lines = cleaner([("c.xhtml", "<h1>Chapter 1</h1>" + FILL * 20 + paragraphs(*story))])
    assert lines[-3:] == story


def test_a_dateline_and_the_dialogue_after_it_stay(cleaner):
    story = ["London, 1888", "“You came,” he said", "“I did.”", "“Why?”", NOT_YET]
    assert cleaner([("c.xhtml", "<h1>Chapter 1</h1>" + paragraphs(*story))]) == [
        "[[Chapter]]Chapter 1",
        *story,
    ]


def test_dialogue_behind_the_title_of_a_book_without_chapters_stays(cleaner):
    story = ["London, 1888", "“Emma!”", "“You came,” he said", "“Why?”", NOT_YET]
    assert cleaner([("book.xhtml", "<h1>Emma</h1>" + paragraphs(*story))], title="Emma") == story


@pytest.mark.parametrize(
    "passage",
    [
        "He read the small print aloud: all rights reserved, it said, and he laughed for a long "
        "while at the thought of owning a sunset.",
        "She found the old book by its ISBN after two years of looking, and by then she no longer "
        "wanted to read a word of it.",
        "It was Project Gutenberg that brought the novel back, a century after its last printer "
        "had closed his shop for good.",
        "Copyright was the one thing the brothers never spoke about, although both of them lived "
        "on what their father had written.",
        "“Published by Harrow, all rights reserved,” she read.",
    ],
)
def test_prose_may_quote_a_legal_phrase(cleaner, passage):
    body = "<h1>Chapter 1</h1>" + paragraphs(passage, "Then he left.")
    assert cleaner([("c.xhtml", body)]) == ["[[Chapter]]Chapter 1", passage, "Then he left."]


def test_an_introduction_may_tell_the_history_of_its_editions(cleaner):
    story = [
        "The novel was first published by a small house in the north, after six others had "
        "refused it without reading beyond the first page.",
        "Few people noticed it at the time, and fewer still bought a copy.",
        "The second edition, published by the same house, sold rather better, and the author "
        "bought a boat with the money.",
    ]
    lines = cleaner(
        [
            ("intro.xhtml", "<h1>Introduction</h1>" + paragraphs(*story)),
            *[(f"c{number}.xhtml", f"<h1>Chapter {number}</h1>" + FILL) for number in range(1, 9)],
        ]
    )
    assert lines[:4] == ["[[Chapter]]Introduction", *story]


@pytest.mark.parametrize(
    "documents",
    [
        [("index.html", "<h1>Chapter 1</h1>" + FILL * 40)],
        [("titlepage.xhtml", "<p>A Book</p>"), ("index.html", "<h1>Chapter 1</h1>" + FILL * 40)],
    ],
)
def test_a_book_kept_in_one_file_called_index_is_not_empty(cleaner, documents):
    lines = cleaner(documents)
    assert lines == ["[[Chapter]]Chapter 1", *[FILL[3:-4]] * 40]


def test_a_short_sentence_between_imprint_lines_stays(cleaner):
    story = [
        "The second edition was published by them.",
        "The third was never printed at all, and the manuscript lay in a drawer for thirty years "
        "until his daughter found it among the letters of her aunt.",
    ]
    cleaned = cleaner(
        [
            (
                "preface.xhtml",
                "<h2>Preface</h2>"
                + paragraphs(
                    "Copyright 1950 Example Press", story[0], "ISBN 978-0-00-000000-0", story[1]
                ),
            ),
            ("c.xhtml", "<h1>Chapter 1</h1>" + FILL * 3),
        ]
    )
    assert [text for text in cleaned if text in story] == story


def test_a_real_index_and_a_real_imprint_page_still_go(cleaner):
    index = "".join(f"<p>Harbour {number}, {number + 3}, {number + 9}</p>" for number in range(90))
    imprint = paragraphs(
        "First published in 2019 by Example Books",
        "Copyright © 2019 Jane Writer",
        "ISBN 978-0-00-000000-0",
        "This is a work of fiction. Names, characters and places are invented, and any "
        "resemblance to actual persons, living or dead, is a coincidence.",
        "No part of this publication may be reproduced without the prior written permission "
        "of the publisher.",
    )
    lines = cleaner(
        [
            ("front.xhtml", imprint),
            *[
                (f"c{number}.xhtml", f"<h1>Chapter {number}</h1>" + FILL * 4)
                for number in range(1, 9)
            ],
            ("index.xhtml", index),
        ]
    )
    assert lines[0] == "[[Chapter]]Chapter 1"
    assert lines[-1] == FILL[3:-4]
    assert len(lines) == 8 * 5


def test_an_imprint_page_that_shares_its_file_with_a_prologue_goes_alone(cleaner):
    imprint = ["Copyright © 2019 Jane Writer", "12 Example Street", "ISBN 978-0-00-000000-0"]
    lines = cleaner(
        [
            (
                "front.xhtml",
                paragraphs(*imprint) + "<h2>Prologue</h2>" + paragraphs(LONDON, NOT_YET),
            ),
            *[(f"c{number}.xhtml", f"<h1>Chapter {number}</h1>" + FILL) for number in range(1, 9)],
        ]
    )
    assert lines[:3] == ["[[Chapter]]Prologue", LONDON, NOT_YET]


def test_headings_and_paragraphs_with_picture_words_in_their_ids_stay(cleaner):
    lines = cleaner(
        [
            (
                "c.xhtml",
                '<h1 id="the-map">The Map</h1><p>It lay on the table.</p>'
                '<h1 id="the-picture-of-dorian-gray">The Picture of Dorian Gray</h1>'
                '<p id="a-cover-story">It was a cover story.</p><p class="img-text">He believed it.</p>'
                '<p id="fig12">Fig. 12</p><p class="picture">The harbour</p>',
            )
        ]
    )
    assert lines == [
        "[[Chapter]]The Map",
        "It lay on the table.",
        "[[Chapter]]The Picture of Dorian Gray",
        "It was a cover story.",
        "He believed it.",
    ]


def test_line_breaks_separate_words_in_headings_verse_and_links(cleaner):
    lines = cleaner(
        [
            (
                "c.xhtml",
                "<h1>Chapter 1<br/>The Beginning</h1><p>Roses are red,<br/>violets are blue,<br />"
                'and <a href="https://example.org/">so<br/>on</a>.</p>',
            )
        ]
    )
    assert lines == [
        "[[Chapter]]Chapter 1 The Beginning",
        "Roses are red, violets are blue, and so on.",
    ]


@pytest.mark.parametrize("mode", ["descriptions", "captions", "skip"])
def test_a_table_keeps_cells_and_a_title_with_the_class_caption(cleaner, mode):
    lines = cleaner(
        [
            (
                "c.xhtml",
                '<h1>Chapter 1</h1><table><caption class="caption">Population by year</caption>'
                "<tr><th>Year</th><th>People</th></tr>"
                '<tr><td class="caption">1900</td><td>Four hundred</td></tr></table>',
            )
        ],
        settings={"epub_image_mode": mode},
    )
    assert lines == [
        "[[Chapter]]Chapter 1",
        "Table. Population by year",
        "Year; People",
        "Row 1. Year: 1900; People: Four hundred",
        "End table.",
    ]


@pytest.mark.parametrize(
    ("language", "title", "chapter", "story", "imprint"),
    [
        (
            "pl",
            "Zima nad Wisłą",
            "Rozdział 1",
            [
                "Londyn był tej zimy zimny, a na okładce starej książki stało drobnym drukiem: "
                "wszystkie prawa zastrzeżone.",
                "Wydawca przyznał po latach, że numer ISBN zmyślił sam, bo drukarz czekał, a posłaniec "
                "z urzędu nie wracał od trzech dni.",
                "— Kto tam? — zapytała.",
            ],
            [
                "Copyright © 2020 Anna Pisarka",
                "Wszelkie prawa zastrzeżone.",
                "ISBN 978-83-00-00000-0",
            ],
        ),
        (
            "de",
            "Winter am Fluss",
            "Kapitel 1",
            [
                "Berlin war kalt in jenem Winter, und niemand vergaß, wie der Fluss von Ufer zu Ufer "
                "zufror.",
                "Der Verleger gestand Jahre später, dass er die ISBN erfunden hatte, weil der Drucker "
                "wartete und der Bote nicht zurückkam.",
                "„Wer ist da?“, fragte sie.",
            ],
            [
                "Copyright © 2020 Anna Autorin",
                "ISBN 978-3-00-000000-0",
                "Das Werk ist urheberrechtlich geschützt. Jede Verwertung ohne Zustimmung des Verlags "
                "ist unzulässig und strafbar.",
            ],
        ),
        (
            "ja",
            "川辺の冬",
            "第1章",
            [
                "その冬のロンドンは寒く、川が岸から岸まで凍ったことを、そこに住んでいた人は誰も忘れないだろう。",
                "出版社の主人は何年もたってから、あの本のISBNは自分で考えたものだと打ち明けた。印刷屋が待っていたのだ。",
                "「誰？」と彼女は聞いた。",
            ],
            ["Copyright © 2020 山田花子", "ISBN 978-4-00-000000-0", "本書の無断転載を禁じます。"],
        ),
    ],
)
def test_books_in_other_languages_lose_their_imprint_and_keep_their_story(
    cleaner,
    language,
    title,
    chapter,
    story,
    imprint,
):
    lines = cleaner(
        [
            ("a.xhtml", f"<h1>{title}</h1>"),
            ("b.xhtml", paragraphs(*imprint)),
            ("index.xhtml", f"<h1>{chapter}</h1>" + paragraphs(*story)),
        ],
        title=title,
        language=language,
    )
    assert lines == [f"[[Chapter]]{chapter}", *story]


NOTE = "It was in fact signed twice, because the first copy was lost on the way to the capital."
SOURCE = "Smith, The Treaty, London 1950, p. 12."


def _sphinx(number: int, text: str) -> str:
    return (
        f'<aside class="footnote brackets" id="id{number + 10}" role="doc-footnote">'
        f'<span class="label"><span>[</span><a role="doc-backlink" href="#id{number}">{number}</a>'
        f"<span>]</span></span><p>{text}</p></aside>"
    )


def _word_marker(kind: str, number: int, file: str = "") -> str:
    """The number in the text, as Word writes it into a page."""
    return (
        f'<a href="{file}#_{kind}{number}" name="_{kind}ref{number}" title="">'
        f'<span class="MsoFootnoteReference"><span>[{number}]</span></span></a>'
    )


def _word_note(kind: str, number: int, text: str, file: str = "") -> str:
    return (
        f'<div id="{kind}{number}"><p class="MsoFootnoteText">'
        f'<a href="{file}#_{kind}ref{number}" name="_{kind}{number}" title="">'
        f'<span class="MsoFootnoteReference">[{number}]</span></a> {text}</p></div>'
    )


NOTE_BOOKS = {
    "asides in the same file": [
        (
            "c.xhtml",
            '<h1>Chapter 1</h1><p>The treaty was signed in the spring.<a epub:type="noteref" href="#fn1">'
            '<sup>1</sup></a> Nobody expected it to hold.<a epub:type="noteref" href="#fn2"><sup>2</sup></a>'
            "</p><p>He drank H<sub>2</sub>O.</p>"
            f'<aside epub:type="footnote" id="fn1"><p>{NOTE}</p></aside>'
            f'<aside epub:type="footnote" id="fn2"><p>{SOURCE}</p></aside>',
        )
    ],
    "endnotes in a file of their own": [
        (
            "c.xhtml",
            '<h1>Chapter 1</h1><p>The treaty was signed in the spring.<sup><a id="ref1" '
            'href="endmatter.xhtml#note1">[1]</a></sup> Nobody expected it to hold '
            '[<a id="ref2" href="endmatter.xhtml#note2">2</a>].</p><p>He drank H<sub>2</sub>O.</p>',
        ),
        (
            "endmatter.xhtml",
            f'<h2>Notes</h2><h3>Chapter 1</h3><p id="note1"><a href="c.xhtml#ref1">1</a> {NOTE}</p>'
            f'<p id="note2"><a href="c.xhtml#ref2">2</a> {SOURCE}</p>',
        ),
    ],
    "a Sphinx book": [
        (
            "c.xhtml",
            '<h1>Chapter 1</h1><p>The treaty was signed in the spring.<a class="footnote-reference '
            'brackets" href="#id11" id="id1" role="doc-noteref">1</a> Nobody expected it to hold.'
            '<a class="footnote-reference brackets" href="#id12" id="id2">2</a></p>'
            f"<p>He drank H<sub>2</sub>O.</p>{_sphinx(1, NOTE)}{_sphinx(2, SOURCE)}",
        )
    ],
    "footnotes saved by Word": [
        (
            "c.xhtml",
            "<h1>Chapter 1</h1>"
            f'<p class="MsoNormal">The treaty was signed in the spring.{_word_marker("ftn", 1)} '
            f"Nobody expected it to hold.{_word_marker('ftn', 2)}</p><p>He drank H<sub>2</sub>O.</p>"
            '<div><br clear="all"/><hr align="left" size="1" width="33%"/>'
            f"{_word_note('ftn', 1, NOTE)}{_word_note('ftn', 2, SOURCE)}</div>",
        )
    ],
    "endnotes saved by Word, in the next file": [
        (
            "part0001.xhtml",
            "<h1>Chapter 1</h1><p>The treaty was signed in the spring."
            f"{_word_marker('edn', 1, 'part0002.xhtml')} Nobody expected it to hold."
            f"{_word_marker('edn', 2, 'part0002.xhtml')}</p><p>He drank H<sub>2</sub>O.</p>",
        ),
        (
            "part0002.xhtml",
            _word_note("edn", 1, NOTE, "part0001.xhtml")
            + _word_note("edn", 2, SOURCE, "part0001.xhtml"),
        ),
    ],
    "the id on the number of the note": [
        (
            "c.xhtml",
            '<h1>Chapter 1</h1><p>The treaty was signed in the spring.<sup id="r1"><a href="#n1">1</a>'
            '</sup> Nobody expected it to hold.<sup id="r2"><a href="#n2">2</a></sup></p>'
            "<p>He drank H<sub>2</sub>O.</p>"
            f'<p><sup id="n1">1</sup>{NOTE}</p><p><sup id="n2"><a href="#r2">2</a></sup> {SOURCE}</p>',
        )
    ],
}


@pytest.mark.parametrize("prepare", [False, True])
@pytest.mark.parametrize(
    "settings",
    [
        {},
        {"filter_citations": False},
        {"remove_footnotes": True},
    ],
    ids=["filtered", "read", "removed"],
)
@pytest.mark.parametrize("book", NOTE_BOOKS)
def test_notes_follow_their_sentence_without_the_number(cleaner, book, settings, prepare):
    lines = cleaner(NOTE_BOOKS[book], settings=settings, prepare=prepare)
    note = "" if settings.get("remove_footnotes") else f" [Footnote: {NOTE}]"
    source = f" [Footnote: {SOURCE}]" if settings.get("filter_citations") is False else ""
    expected = (
        f"[[Chapter]]Chapter 1 The treaty was signed in the spring.{note} "
        f"Nobody expected it to hold.{source} He drank H2O."
    )
    text = " ".join(" ".join(lines).split())
    if not prepare:
        assert text == expected
        return
    # Preparing the narration may write numbers as words and drop the markup.
    assert not re.search(r"spring\.?\W*(?:1|one)\b|hold\.?\W*(?:2|two)\b", text)
    assert ("signed twice" in text) == bool(note)
    assert ("The Treaty" in text) == bool(source)
    assert text.index("in the spring") < text.index("Nobody expected") < text.index("He drank")
    if note:
        assert (
            text.index("in the spring") < text.index("signed twice") < text.index("Nobody expected")
        )


@pytest.mark.parametrize("remove", [False, True])
@pytest.mark.parametrize(
    ("language", "documents", "expected"),
    [
        (
            "pl",
            [
                (
                    "a.xhtml",
                    '<h1>Rozdział 1</h1><p>Jak pisałem <a href="b.xhtml#page_12">wyżej</a> (s. '
                    '<a href="b.xhtml#page_12">12</a>), to nie jest proste. Zob. '
                    '<a href="b.xhtml#part0003">rozdział trzeci</a>, czyli <a href="b.xhtml#p2">3</a>.</p>',
                ),
                (
                    "b.xhtml",
                    '<h1 id="part0003">Rozdział 3</h1><p id="p2">Pierwszy akapit, dość długi, aby go '
                    'czytać.</p><p id="page_12">To jest zwykły akapit z dalszej części książki.</p>',
                ),
            ],
            [
                "[[Chapter]]Rozdział 1",
                "Jak pisałem wyżej (s. 12), to nie jest proste. Zob. rozdział trzeci, czyli 3.",
                "[[Chapter]]Rozdział 3",
                "Pierwszy akapit, dość długi, aby go czytać.",
                "To jest zwykły akapit z dalszej części książki.",
            ],
        ),
        (
            "en",
            [
                (
                    "a.xhtml",
                    '<h1>Chapter 1</h1><p>See <a href="b.xhtml#ref-ch2">the next part</a>, chapter '
                    '<a href="b.xhtml#ref-ch2">2</a>, and <a href="b.xhtml#ref_section12">below</a>.</p>',
                ),
                (
                    "b.xhtml",
                    '<h1 id="ref-ch2">Chapter 2</h1><p>The second chapter begins here.</p>'
                    '<p id="ref_section12">An ordinary paragraph from a later part of the book.</p>',
                ),
            ],
            [
                "[[Chapter]]Chapter 1",
                "See the next part, chapter 2, and below.",
                "[[Chapter]]Chapter 2",
                "The second chapter begins here.",
                "An ordinary paragraph from a later part of the book.",
            ],
        ),
        (
            "de",
            [
                (
                    "a.xhtml",
                    '<h1>Kapitel 1</h1><p>Mehr dazu auf Seite <a href="#seite_7">7</a>.</p>'
                    '<h2 id="note2">Am Fluss</h2><p>Siehe <a href="#note2">2</a>.</p>'
                    '<p id="seite_7">Hier steht ein gewöhnlicher Absatz.</p>',
                )
            ],
            [
                "[[Chapter]]Kapitel 1",
                "Mehr dazu auf Seite 7.",
                "Am Fluss",
                "Siehe 2.",
                "Hier steht ein gewöhnlicher Absatz.",
            ],
        ),
        (
            # Numbers of figures, chapters and steps, as Word and others link them.
            "en",
            [
                (
                    "a.xhtml",
                    '<h1>Chapter 1</h1><p>The lake is drawn in figure <a href="#n3">3</a>, its depth in '
                    '<a href="#n4">4</a>, and the way there in <a href="#_Ref51234567">5</a>.</p>'
                    '<p>He had said so before, see chapter <a href="b.xhtml#n2">2</a>, or only '
                    '<a href="b.xhtml#n2">2</a>.</p>'
                    '<p id="n3">Figure 3. The lake in winter.</p><p id="n4">The depth was measured '
                    'twice.</p><p><a name="_Ref51234567"></a>5. Walk down to the water and turn left.</p>',
                ),
                (
                    "b.xhtml",
                    '<h1><a id="n2"></a>Chapter 2</h1><p>The second chapter begins here.</p>',
                ),
            ],
            [
                "[[Chapter]]Chapter 1",
                "The lake is drawn in figure 3, its depth in 4, and the way there in 5.",
                "He had said so before, see chapter 2, or only 2.",
                "Figure 3. The lake in winter.",
                "The depth was measured twice.",
                "5. Walk down to the water and turn left.",
                "[[Chapter]]Chapter 2",
                "The second chapter begins here.",
            ],
        ),
    ],
)
def test_links_to_pages_parts_and_headings_are_not_notes(
    cleaner,
    language,
    documents,
    expected,
    remove,
):
    assert cleaner(documents, language=language, settings={"remove_footnotes": remove}) == expected


def test_notes_in_a_japanese_book_follow_their_sentence(cleaner):
    documents = [
        (
            "c.xhtml",
            '<h1>第1章</h1><p>条約は春に結ばれた。<a epub:type="noteref" href="#n1">（注1）</a>'
            "長く続くとは誰も思わなかった。</p>"
            '<h2>注</h2><p id="n1">注1 実際には二度署名された。</p>',
        )
    ]
    lines = cleaner(documents, language="ja")
    assert lines == [
        "[[Chapter]]第1章",
        "条約は春に結ばれた。 [Footnote: 実際には二度署名された。] 長く続くとは誰も思わなかった。",
    ]


def test_a_heading_stays_over_notes_that_no_link_moved(cleaner):
    lines = cleaner(
        [
            (
                "c.xhtml",
                '<h1>Chapter 1</h1><p>One claim<a href="#note1">1</a>.</p><h2>Notes</h2>'
                '<p id="note1">1. The first note is short.</p><p id="note2">2. Nobody points here.</p>',
            )
        ]
    )
    assert lines == [
        "[[Chapter]]Chapter 1",
        "One claim. [Footnote: The first note is short.]",
        "Notes",
        "2. Nobody points here.",
    ]


TREATY = "The treaty was signed in the spring, and nobody expected it to hold."


@pytest.mark.parametrize("remove", [False, True])
@pytest.mark.parametrize(
    "documents",
    [
        [
            (
                "c.xhtml",
                f'<h1>Chapter 1</h1><p id="n1"><a href="#ref1">1</a>. {NOTE}</p>'
                f'<p>{TREATY}<sup id="ref1"><a href="#n1">1</a></sup></p><p>He left.</p>',
            )
        ],
        [
            ("a.xhtml", f'<p id="n1"><a href="c.xhtml#ref1">1</a>. {NOTE}</p>'),
            (
                "c.xhtml",
                f'<h1>Chapter 1</h1><p>{TREATY}<sup id="ref1"><a href="a.xhtml#n1">1</a></sup></p>'
                "<p>He left.</p>",
            ),
        ],
        [
            (
                "c.xhtml",
                f'<h1>Chapter 1</h1><p id="n1"><a class="footnote" href="#ref1">1</a>. {NOTE}</p>'
                f'<p id="ref1">{TREATY}<a href="#n1">1</a></p><p>He left.</p>',
            )
        ],
    ],
    ids=["same file", "a file of notes first", "marked like a reference"],
)
def test_the_link_back_in_a_note_does_not_take_the_sentence_away(cleaner, documents, remove):
    lines = cleaner(documents, settings={"remove_footnotes": remove})
    assert lines[-2:] == [f"{TREATY}1", "He left."]


@pytest.mark.parametrize("remove", [False, True])
def test_a_number_in_running_text_is_not_a_note(cleaner, remove):
    lines = cleaner(
        [
            (
                "c.xhtml",
                '<h1>Chapter 1</h1><p>See chapter <a href="#ref-ch2">2</a>, section <a href="#ref-s3">3</a>'
                ' and <a href="#ref-ch2">2</a>.</p><p id="ref-ch2">Chapter 2</p><p>It begins here.</p>'
                f'<div id="ref-s3">{paragraphs(LONDON, NOT_YET)}</div>',
            )
        ],
        settings={"remove_footnotes": remove},
    )
    assert lines == [
        "[[Chapter]]Chapter 1",
        "See chapter 2, section 3 and 2.",
        "[[Chapter]]Chapter 2",
        "It begins here.",
        LONDON,
        NOT_YET,
    ]


def test_a_note_may_share_the_anchor_of_its_printed_page(cleaner):
    lines = cleaner(
        [
            (
                "c.xhtml",
                f'<h1>Chapter 1</h1><p>{TREATY}<a id="r1" href="Notes.xhtml#page_352">14</a> See page '
                '<a href="Notes.xhtml#page_352">352</a>.</p>',
            ),
            (
                "Notes.xhtml",
                f'<p><a href="c.xhtml#r1"><span id="page_352"></span>14</a>. {NOTE}</p>',
            ),
        ]
    )
    assert lines[1] == f"{TREATY} [Footnote: {NOTE}] See page 352."


@pytest.mark.parametrize("remove", [False, True])
def test_the_story_goes_on_behind_a_note_that_nothing_closes(cleaner, remove):
    lines = cleaner(
        [
            (
                "c.xhtml",
                f'<h1>Chapter 1</h1><p>{TREATY}<a id="r1" href="#note1">1</a></p>'
                f'<p><a id="note1" href="#r1">1</a></p><p>{NOTE}</p>' + paragraphs(LONDON, NOT_YET),
            )
        ],
        settings={"remove_footnotes": remove},
    )
    note = "" if remove else f" [Footnote: {NOTE}]"
    assert lines == ["[[Chapter]]Chapter 1", TREATY + note, LONDON, NOT_YET]


@pytest.mark.parametrize("remove", [False, True])
def test_a_note_without_a_target_takes_no_paragraph_with_a_similar_link(cleaner, remove):
    story = 'See the <a href="c.xhtml#ref9">ninth</a> remark, which she never forgot.'
    lines = cleaner(
        [
            (
                "c.xhtml",
                f'<h1>Chapter 1</h1><p>{TREATY}<a epub:type="noteref" href="#fn9">9</a></p>',
            ),
            ("d.xhtml", f"<h1>Chapter 2</h1><p>{story}</p>"),
        ],
        settings={"remove_footnotes": remove},
    )
    assert lines[-1] == re.sub("<[^>]+>", "", story)


@pytest.mark.parametrize("remove", [False, True])
def test_a_note_in_front_of_its_sentence_is_read_once_or_not_at_all(cleaner, remove):
    lines = cleaner(
        [
            (
                "c.xhtml",
                f'<h1>Chapter 1</h1><aside epub:type="footnote" id="fn1"><p>{NOTE}</p></aside>'
                f'<p>{TREATY}<a epub:type="noteref" href="#fn1">1</a></p>',
            )
        ],
        settings={"remove_footnotes": remove},
    )
    note = "" if remove else f" [Footnote: {NOTE}]"
    assert lines == ["[[Chapter]]Chapter 1", TREATY + note]


def test_a_sentence_about_cataloguing_stays_behind_an_imprint(cleaner):
    story = [
        "She spent the morning cataloging the old letters.",
        LONDON,
        "Printed in red, the last one lay on top.",
    ]
    lines = cleaner(
        [
            (
                "front.xhtml",
                paragraphs(
                    "Copyright © 2019 Jane Writer",
                    "ISBN 978-0-00-000000-0",
                    "Printed in Great Britain",
                )
                + "<h1>Chapter 1</h1>"
                + paragraphs(*story)
                + FILL * 60,
            )
        ]
    )
    assert lines[:4] == ["[[Chapter]]Chapter 1", *story]


def test_the_imprint_goes_on_behind_a_blurb(cleaner):
    imprint = [
        "Copyright © 2020 Jane Writer",
        "ISBN 978-0-00-000000-0",
        "© Example Press 2020",
        "First published 2020",
    ]
    lines = cleaner(
        [
            (
                "front.xhtml",
                paragraphs(*imprint[:2], LONDON, *imprint[2:]) + "<h1>Chapter 1</h1>" + FILL * 60,
            )
        ]
    )
    assert lines[:2] == [LONDON, "[[Chapter]]Chapter 1"]


@pytest.mark.parametrize("role", ["", ' role="presentation"'])
def test_a_layout_cell_with_the_class_caption_is_text(cleaner, role):
    lines = cleaner(
        [
            (
                "c.xhtml",
                f'<h1>Chapter 1</h1><table{role}><tr><td class="caption">She waited.</td>'
                "<td>He came.</td></tr></table>",
            )
        ]
    )
    assert "She waited." in " ".join(lines)


def test_brackets_around_several_markers_go_with_them(cleaner):
    notes = '<p id="fn1">1. The first note.</p><p id="fn2">2. The second note.</p>'
    for marked in (
        '[<a href="#fn1">1</a>,<a href="#fn2">2</a>]',
        '[<a href="#fn1">1</a>][<a href="#fn2">2</a>]',
        ' (<a href="#fn1">1</a>–<a href="#fn2">2</a>)',
    ):
        lines = cleaner(
            [("c.xhtml", f"<h1>Chapter 1</h1><p>A bold claim{marked}. He left.</p>{notes}")]
        )
        assert lines[1] == (
            "A bold claim. [Footnote: The first note.] [Footnote: The second note.] He left."
        ), marked


@pytest.mark.parametrize("remove", [False, True])
def test_a_reference_may_open_its_paragraph(cleaner, remove):
    lines = cleaner(
        [
            ("c.xhtml", f'<h1>Chapter 1</h1><p><a href="footnotes.xhtml#fn1">1</a> {TREATY}</p>'),
            ("footnotes.xhtml", f'<p id="fn1">1. {NOTE}</p>'),
        ],
        settings={"remove_footnotes": remove},
    )
    assert lines[1].startswith("The treaty")
    assert (NOTE in lines[1]) is not remove


@pytest.mark.parametrize("remove", [False, True])
def test_a_note_may_have_a_heading_of_its_own(cleaner, remove):
    lines = cleaner(
        [
            (
                "c.xhtml",
                f'<h1>Chapter 1</h1><p>{TREATY}<a epub:type="noteref" href="footnotes.xhtml#fn1">1</a></p>',
            ),
            (
                "footnotes.xhtml",
                '<aside id="fn1" epub:type="footnote"><h3>Notes — Chapter 1</h3>'
                '<h4>Background</h4><p>The two kings had met before. <a href="c.xhtml">↩</a></p></aside>',
            ),
        ],
        settings={"remove_footnotes": remove},
    )
    note = "" if remove else " [Footnote: Background The two kings had met before.]"
    assert lines == ["[[Chapter]]Chapter 1", TREATY + note]


@pytest.mark.parametrize("remove", [False, True])
@pytest.mark.parametrize(
    "behind", ['<h2 id="s2">The Garden</h2>', '<p id="s2">The garden was quiet.</p>']
)
def test_an_id_further_on_does_not_make_the_story_a_note(cleaner, remove, behind):
    lines = cleaner(
        [
            (
                "c.xhtml",
                f'<h1>Chapter 1</h1><p>{TREATY}<a id="r1" epub:type="noteref" href="#note1">1</a></p>'
                f'<p><a id="note1" href="#r1">1</a></p><p>{NOTE}</p>'
                + paragraphs(LONDON, NOT_YET)
                + behind,
            )
        ],
        settings={"remove_footnotes": remove},
    )
    assert lines[2:4] == [LONDON, NOT_YET]
    assert "arden" in lines[4]


@pytest.mark.parametrize("remove", [False, True])
def test_the_arrow_behind_a_note_is_not_the_note(cleaner, remove):
    """As Carlina writes them: a numbered section with the arrow beside its paragraph."""
    note = (
        '<div><h3 id="g">Notes — Chapter 1</h3><section epub:type="footnote" id="n1"><h2 id="n1-h">1</h2>'
        f'<p>{NOTE}</p><a epub:type="backlink" role="doc-backlink" href="c.xhtml#r1">↩</a></section></div>'
    )
    lines = cleaner(
        [
            (
                "c.xhtml",
                f'<h1>Chapter 1</h1><p>{TREATY}<a id="r1" epub:type="noteref" href="notes.xhtml#n1">[1]</a></p>',
            ),
            (
                "notes.xhtml",
                f'<section epub:type="endnotes" id="all"><h1 id="t">Notes</h1>{note}</section>',
            ),
        ],
        settings={"remove_footnotes": remove},
    )
    assert lines[1] == TREATY + ("" if remove else f" [Footnote: {NOTE}]")
    assert lines[2:] == []


def test_an_introduction_on_rights_is_not_an_imprint_page(cleaner):
    introduction = [
        "The debate about moral rights continued through the evening, and the speakers stayed until "
        "the last train had left the station.",
        "She explained creative commons to the students that morning, using the stories they had "
        "written together during the long winter.",
    ]
    lines = cleaner(
        [
            ("intro.xhtml", "<h1>Introduction</h1>" + paragraphs(*introduction)),
            ("c1.xhtml", "<h1>Chapter 1</h1>" + FILL * 9),
        ]
    )
    assert lines[1:3] == introduction


def test_the_first_sentence_under_a_heading_stays_behind_an_imprint(cleaner):
    lines = cleaner(
        [
            (
                "front.xhtml",
                paragraphs(
                    "Copyright © 2019 Jane Writer",
                    "ISBN 978-0-00-000000-0",
                    "A catalogue record for this book is available from the British Library.",
                )
                + "<h1>Chapter 1</h1>"
                + paragraphs("Printed in the rain, she waited.")
                + FILL * 60,
            )
        ]
    )
    assert lines[:2] == ["[[Chapter]]Chapter 1", "Printed in the rain, she waited."]


@pytest.mark.parametrize("marker", ["II", "ii", "IV."])
def test_notes_may_have_roman_numbers(cleaner, marker):
    lines = cleaner(
        [
            (
                "c.xhtml",
                f'<h1>Chapter 1</h1><p>{TREATY}<a href="footnotes.xhtml#fn2">{marker}</a></p>'
                '<p>See chapter <a href="#ref-ch2">II</a>.</p><p id="ref-ch2">It begins here.</p>',
            ),
            ("footnotes.xhtml", f'<p id="fn2">{marker} {NOTE}</p>'),
        ]
    )
    assert NOTE in lines[1] and f"{TREATY}{marker}" not in lines[1]
    assert lines[2:] == ["See chapter II.", "It begins here."]


@pytest.mark.parametrize("remove", [False, True])
@pytest.mark.parametrize("back", ["", ' <a href="#ref1">↩</a>'])
def test_a_reference_may_open_its_paragraph_in_the_same_file(cleaner, remove, back):
    lines = cleaner(
        [
            (
                "c.xhtml",
                f'<h1>Chapter 1</h1><p id="ref1"><a href="#fn1">1</a> {TREATY}</p><p>{LONDON}</p>'
                f'<p id="fn1">1. {NOTE}{back}</p>',
            )
        ],
        settings={"remove_footnotes": remove},
    )
    assert lines[1].startswith("The treaty")
    assert (NOTE in lines[1]) is not remove
    assert lines[2:] == [LONDON]


@pytest.mark.parametrize(
    "note",
    [
        "1. 1 January 1900 was a Monday.",
        # The page shows the number with a style sheet, so the note begins with a year.
        "1914. It was the summer in which the war began.",
    ],
)
def test_only_the_label_of_a_note_goes_and_not_its_date(cleaner, note):
    lines = cleaner(
        [
            (
                "c.xhtml",
                f'<h1>Chapter 1</h1><p>{TREATY}<a epub:type="noteref" href="#fn1">1</a></p>'
                f'<aside epub:type="footnote" id="fn1"><p class="heading">{note}</p></aside>',
            )
        ]
    )
    assert lines[1] == f"{TREATY} [Footnote: {note.removeprefix('1. ')}]"


@pytest.mark.parametrize("remove", [False, True])
def test_numbered_paragraphs_do_not_close_a_note(cleaner, remove):
    lines = cleaner(
        [
            (
                "c.xhtml",
                f'<h1>Chapter 1</h1><p>{TREATY}<a id="r1" epub:type="noteref" href="#p1">1</a></p>'
                f'<p id="p1"></p><p><a epub:type="backlink" href="#r1">↩</a></p><p>{NOTE}</p>'
                f'<p>{LONDON}</p><p id="p2">{NOT_YET}</p>',
            )
        ],
        settings={"remove_footnotes": remove},
    )
    note = "" if remove else f" [Footnote: {NOTE}]"
    assert lines == ["[[Chapter]]Chapter 1", TREATY + note, LONDON, NOT_YET]


def test_a_story_may_quote_a_notice_with_two_legal_phrases(cleaner):
    story = (
        "The notice read “Copyright © 1950”, but he knew the date was false. “This is a work of "
        "fiction” was printed underneath, although every person in the village could recognize the "
        "people in its pages."
    )
    notice = "Copyright © 2020 by Jane Writer. All rights reserved."
    lines = cleaner(
        [
            ("c1.xhtml", f"<h1>Chapter 1</h1><p>{story}</p>" + FILL),
            ("c2.xhtml", f"<h1>Chapter 2</h1><p>{notice}</p>" + FILL),
        ]
    )
    assert story in lines
    assert notice not in lines


@pytest.mark.parametrize("remove", [False, True])
def test_the_section_of_a_chapter_does_not_close_a_note(cleaner, remove):
    lines = cleaner(
        [
            (
                "c.xhtml",
                f'<section epub:type="chapter"><h1>Chapter 1</h1><p>{TREATY}<a id="r1" epub:type="noteref" '
                f'href="#note1">1</a></p><p><a id="note1" href="#r1">1</a></p><p>{NOTE}</p>'
                f"<p>{LONDON}</p></section><p>{NOT_YET}</p>",
            )
        ],
        settings={"remove_footnotes": remove},
    )
    note = "" if remove else f" [Footnote: {NOTE}]"
    assert lines == ["[[Chapter]]Chapter 1", TREATY + note, LONDON, NOT_YET]


@pytest.mark.parametrize("remove", [False, True])
@pytest.mark.parametrize(
    "behind", ["", f"<p>{NOT_YET}</p>"], ids=["at the end", "with text behind"]
)
def test_a_wrapper_for_a_note_closes_it(cleaner, remove, behind):
    lines = cleaner(
        [
            (
                "c.xhtml",
                f'<h1>Chapter 1</h1><p>{TREATY}<a id="ref1" epub:type="noteref" href="#note1">1</a></p>'
                '<aside epub:type="footnote"><p id="note1"><a epub:type="backlink" href="#ref1">1</a></p>'
                f"<p>First explanation.</p><p>Further explanation.</p></aside>{behind}",
            )
        ],
        settings={"remove_footnotes": remove},
    )
    note = "" if remove else " [Footnote: First explanation. Further explanation.]"
    assert lines[1:] == [TREATY + note, *([NOT_YET] if behind else [])]


def test_a_note_may_have_a_capital_letter(cleaner):
    lines = cleaner(
        [
            ("c.xhtml", f'<h1>Chapter 1</h1><p>{TREATY}<a href="footnotes.xhtml#fn1">A</a></p>'),
            ("footnotes.xhtml", f'<p id="fn1">A. {NOTE}</p>'),
        ]
    )
    assert NOTE in lines[1] and f"{TREATY}A" not in lines[1]


def test_a_link_back_to_another_file_does_not_make_an_instruction_a_note(cleaner):
    instruction = "1. Walk down to the water"
    lines = cleaner(
        [
            (
                "c.xhtml",
                f'<h1>Chapter 1</h1><p id="p1">{TREATY}<a href="#n1">1</a></p>'
                f'<p id="n1">{instruction} <a href="appendix.xhtml#p1">and look</a>.</p>',
            ),
            ("appendix.xhtml", '<p id="p1">The map.</p>'),
        ],
        settings={"remove_footnotes": True},
    )
    assert f"{instruction} and look." in lines


@pytest.mark.parametrize("note", ["I’m not certain.", "NASA sent another probe."])
def test_a_raised_number_goes_before_a_contraction_and_an_acronym(note):
    assert strip_note_label(f"1{note}", "1") == note
    for kept in ("3D models", "3rd", "3GHz is a frequency"):
        assert strip_note_label(kept, "3") == kept


def test_a_note_may_begin_with_the_number_of_its_marker(cleaner):
    note = "3D models show the structure."
    lines = cleaner(
        [
            (
                "c.xhtml",
                f'<h1>Chapter 1</h1><p>{TREATY}<a epub:type="noteref" href="#n3">3</a></p>'
                f'<aside epub:type="footnote" id="n3"><p>{note}</p></aside>',
            )
        ]
    )
    assert lines[1] == f"{TREATY} [Footnote: {note}]"


@pytest.mark.parametrize("attributes", ["", ' class="caption"'])
def test_a_layout_table_keeps_its_caption(cleaner, attributes):
    lines = cleaner(
        [
            (
                "c.xhtml",
                f'<h1>Chapter 1</h1><table role="presentation"><caption{attributes}>Population by year</caption>'
                "<tr><td>She waited.</td></tr></table>",
            )
        ]
    )
    assert lines == ["[[Chapter]]Chapter 1", "Population by year", "She waited."]
