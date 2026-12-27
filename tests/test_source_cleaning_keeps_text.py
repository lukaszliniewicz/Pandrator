"""Small books through ``clean_source``: the text of a book must survive the cleaner."""

from __future__ import annotations

import threading
import zipfile
from pathlib import Path
from uuid import uuid4

import pytest

from pandrator.web.artifacts import ArtifactService
from pandrator.web.database import Database
from pandrator.web.sessions import SessionService
from pandrator.web.workflow_handlers import WorkflowHandlers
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

    def clean(documents, *, settings=None, **book) -> list[str]:
        project = SessionService(database).create("Book")
        (paths.sessions / project.storage_key).mkdir(exist_ok=True)
        path = write_book(paths.uploads / f"{uuid4()}.epub", documents, **book)
        source = ArtifactService(database, paths).register(
            path, kind="source", role="upload", session_id=project.id
        )
        result = WorkflowHandlers(database, paths).clean_source(
            {
                "session_id": project.id,
                "source_artifact_id": source.id,
                "settings": {**DEFAULTS, **(settings or {})},
            },
            lambda *_args: None,
            threading.Event(),
        )
        return paths.managed_path(result["path"]).read_text(encoding="utf-8").split("\n\n")

    yield clean
    database.dispose()


def paragraphs(*texts: str) -> str:
    return "".join(f"<p>{text}</p>" for text in texts)


def test_a_chapter_may_open_with_a_city(cleaner):
    story = [LONDON, "She walked home.", "New York had been warmer, she said, though not by much."]
    assert cleaner([("c.xhtml", "<h1>Chapter 1</h1>" + paragraphs(*story))]) == [
        "[[Chapter]]Chapter 1", *story,
    ]


def test_a_city_in_the_middle_of_a_chapter_takes_nothing_with_it(cleaner):
    story = [LONDON, "“Go home,” she said.", "He went."]
    lines = cleaner([("c.xhtml", "<h1>Chapter 1</h1>" + FILL * 20 + paragraphs(*story))])
    assert lines[-3:] == story


def test_a_dateline_and_the_dialogue_after_it_stay(cleaner):
    story = ["London, 1888", "“You came,” he said", "“I did.”", "“Why?”", NOT_YET]
    assert cleaner([("c.xhtml", "<h1>Chapter 1</h1>" + paragraphs(*story))]) == [
        "[[Chapter]]Chapter 1", *story,
    ]


def test_dialogue_behind_the_title_of_a_book_without_chapters_stays(cleaner):
    story = ["London, 1888", "“Emma!”", "“You came,” he said", "“Why?”", NOT_YET]
    assert cleaner([("book.xhtml", "<h1>Emma</h1>" + paragraphs(*story))], title="Emma") == story


@pytest.mark.parametrize("passage", [
    "He read the small print aloud: all rights reserved, it said, and he laughed for a long "
    "while at the thought of owning a sunset.",
    "She found the old book by its ISBN after two years of looking, and by then she no longer "
    "wanted to read a word of it.",
    "It was Project Gutenberg that brought the novel back, a century after its last printer "
    "had closed his shop for good.",
    "Copyright was the one thing the brothers never spoke about, although both of them lived "
    "on what their father had written.",
    "“Published by Harrow, all rights reserved,” she read.",
])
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
    lines = cleaner([
        ("intro.xhtml", "<h1>Introduction</h1>" + paragraphs(*story)),
        *[(f"c{number}.xhtml", f"<h1>Chapter {number}</h1>" + FILL) for number in range(1, 9)],
    ])
    assert lines[:4] == ["[[Chapter]]Introduction", *story]


@pytest.mark.parametrize("documents", [
    [("index.html", "<h1>Chapter 1</h1>" + FILL * 40)],
    [("titlepage.xhtml", "<p>A Book</p>"), ("index.html", "<h1>Chapter 1</h1>" + FILL * 40)],
])
def test_a_book_kept_in_one_file_called_index_is_not_empty(cleaner, documents):
    lines = cleaner(documents)
    assert lines == ["[[Chapter]]Chapter 1", *[FILL[3:-4]] * 40]


def test_a_short_sentence_between_imprint_lines_stays(cleaner):
    story = [
        "The second edition was published by them.",
        "The third was never printed at all, and the manuscript lay in a drawer for thirty years "
        "until his daughter found it among the letters of her aunt.",
    ]
    cleaned = cleaner([
        ("preface.xhtml", "<h2>Preface</h2>" + paragraphs(
            "Copyright 1950 Example Press", story[0], "ISBN 978-0-00-000000-0", story[1])),
        ("c.xhtml", "<h1>Chapter 1</h1>" + FILL * 3),
    ])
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
    lines = cleaner([
        ("front.xhtml", imprint),
        *[(f"c{number}.xhtml", f"<h1>Chapter {number}</h1>" + FILL * 4) for number in range(1, 9)],
        ("index.xhtml", index),
    ])
    assert lines[0] == "[[Chapter]]Chapter 1"
    assert lines[-1] == FILL[3:-4]
    assert len(lines) == 8 * 5


def test_an_imprint_page_that_shares_its_file_with_a_prologue_goes_alone(cleaner):
    imprint = ["Copyright © 2019 Jane Writer", "12 Example Street", "ISBN 978-0-00-000000-0"]
    lines = cleaner([
        ("front.xhtml", paragraphs(*imprint) + "<h2>Prologue</h2>" + paragraphs(LONDON, NOT_YET)),
        *[(f"c{number}.xhtml", f"<h1>Chapter {number}</h1>" + FILL) for number in range(1, 9)],
    ])
    assert lines[:3] == ["[[Chapter]]Prologue", LONDON, NOT_YET]


def test_headings_and_paragraphs_with_picture_words_in_their_ids_stay(cleaner):
    lines = cleaner([(
        "c.xhtml",
        '<h1 id="the-map">The Map</h1><p>It lay on the table.</p>'
        '<h1 id="the-picture-of-dorian-gray">The Picture of Dorian Gray</h1>'
        '<p id="a-cover-story">It was a cover story.</p><p class="img-text">He believed it.</p>'
        '<p id="fig12">Fig. 12</p><p class="picture">The harbour</p>',
    )])
    assert lines == [
        "[[Chapter]]The Map", "It lay on the table.",
        "[[Chapter]]The Picture of Dorian Gray", "It was a cover story.", "He believed it.",
    ]


def test_line_breaks_separate_words_in_headings_verse_and_links(cleaner):
    lines = cleaner([(
        "c.xhtml",
        "<h1>Chapter 1<br/>The Beginning</h1><p>Roses are red,<br/>violets are blue,<br />"
        'and <a href="https://example.org/">so<br/>on</a>.</p>',
    )])
    assert lines == ["[[Chapter]]Chapter 1 The Beginning", "Roses are red, violets are blue, and so on."]


@pytest.mark.parametrize("mode", ["descriptions", "captions", "skip"])
def test_a_table_keeps_cells_and_a_title_with_the_class_caption(cleaner, mode):
    lines = cleaner(
        [(
            "c.xhtml",
            '<h1>Chapter 1</h1><table><caption class="caption">Population by year</caption>'
            "<tr><th>Year</th><th>People</th></tr>"
            '<tr><td class="caption">1900</td><td>Four hundred</td></tr></table>',
        )],
        settings={"epub_image_mode": mode},
    )
    assert lines == [
        "[[Chapter]]Chapter 1", "Table. Population by year", "Year; People",
        "Row 1. Year: 1900; People: Four hundred", "End table.",
    ]


@pytest.mark.parametrize(("language", "title", "chapter", "story", "imprint"), [
    (
        "pl", "Zima nad Wisłą", "Rozdział 1",
        [
            "Londyn był tej zimy zimny, a na okładce starej książki stało drobnym drukiem: "
            "wszystkie prawa zastrzeżone.",
            "Wydawca przyznał po latach, że numer ISBN zmyślił sam, bo drukarz czekał, a posłaniec "
            "z urzędu nie wracał od trzech dni.",
            "— Kto tam? — zapytała.",
        ],
        ["Copyright © 2020 Anna Pisarka", "Wszelkie prawa zastrzeżone.", "ISBN 978-83-00-00000-0"],
    ),
    (
        "de", "Winter am Fluss", "Kapitel 1",
        [
            "Berlin war kalt in jenem Winter, und niemand vergaß, wie der Fluss von Ufer zu Ufer "
            "zufror.",
            "Der Verleger gestand Jahre später, dass er die ISBN erfunden hatte, weil der Drucker "
            "wartete und der Bote nicht zurückkam.",
            "„Wer ist da?“, fragte sie.",
        ],
        [
            "Copyright © 2020 Anna Autorin", "ISBN 978-3-00-000000-0",
            "Das Werk ist urheberrechtlich geschützt. Jede Verwertung ohne Zustimmung des Verlags "
            "ist unzulässig und strafbar.",
        ],
    ),
    (
        "ja", "川辺の冬", "第1章",
        [
            "その冬のロンドンは寒く、川が岸から岸まで凍ったことを、そこに住んでいた人は誰も忘れないだろう。",
            "出版社の主人は何年もたってから、あの本のISBNは自分で考えたものだと打ち明けた。印刷屋が待っていたのだ。",
            "「誰？」と彼女は聞いた。",
        ],
        ["Copyright © 2020 山田花子", "ISBN 978-4-00-000000-0", "本書の無断転載を禁じます。"],
    ),
])
def test_books_in_other_languages_lose_their_imprint_and_keep_their_story(
    cleaner, language, title, chapter, story, imprint,
):
    lines = cleaner(
        [
            ("a.xhtml", f"<h1>{title}</h1>"),
            ("b.xhtml", paragraphs(*imprint)),
            ("index.xhtml", f"<h1>{chapter}</h1>" + paragraphs(*story)),
        ],
        title=title, language=language,
    )
    assert lines == [f"[[Chapter]]{chapter}", *story]
