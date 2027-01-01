"""A plain text has chapters: what the cleaning marks, and above all what it leaves alone."""

from __future__ import annotations

import io
import json
import threading
from uuid import uuid4

import pytest

from pandrator.logic.source_cleaning import plain_text_chapters
from pandrator.web.artifacts.artifacts import ArtifactService
from pandrator.web.db.database import Database
from pandrator.web.sessions.sessions import SessionService
from pandrator.web.workflow.workflow_handlers import WorkflowHandlers
from tests.test_first_narration_model import KOKORO, Studio, engine  # noqa: F401
from tests.web_test_support import prepare_web_test_data_root

MARK = "[[Chapter]]"


@pytest.fixture(scope="module")
def clean(tmp_path_factory):
    """Clean a text file and, if asked, cut it into the blocks that the narrator gets."""
    paths = prepare_web_test_data_root(tmp_path_factory.mktemp("plain-text"))
    database = Database(paths.database)

    def run(text: str, *, language="en", prepare=False):
        project = SessionService(database).create("Book")
        (paths.sessions / project.storage_key).mkdir(exist_ok=True)
        path = paths.uploads / f"{uuid4()}-book.txt"
        path.write_text(text, encoding="utf-8")
        source = ArtifactService(database, paths).register(
            path, kind="source", role="upload", session_id=project.id
        )
        handlers = WorkflowHandlers(database, paths)
        result = handlers.clean_source(
            {"session_id": project.id, "source_artifact_id": source.id, "settings": {}},
            lambda *_args: None,
            threading.Event(),
        )
        cleaned = paths.managed_path(result["path"]).read_text(encoding="utf-8")
        assert path.read_text(encoding="utf-8") == text
        if not prepare:
            return cleaned, result["report"]
        result = handlers.prepare_text(
            {
                "session_id": project.id,
                "source_artifact_id": result["artifact_id"],
                "settings": {"language": language},
            },
            lambda *_args: None,
            threading.Event(),
        )
        return json.loads(paths.managed_path(result["path"]).read_text(encoding="utf-8"))

    yield run
    database.dispose()


def _marked(cleaned: str) -> list[str]:
    return [
        line.removeprefix(MARK) for line in cleaned.splitlines() if line.lstrip().startswith(MARK)
    ]


ENGLISH = """THE LAST BOAT

by M. Keller


PROLOGUE

Nobody on the quay could say when the last boat had gone out, and the
keeper of the light had stopped writing it down years before.




CHAPTER I.

The Harbour


Morning came slowly over the harbour. The boats lay still, and a dog
barked at the tide until it turned.


He said no more about it.



CHAPTER II
Down to the Water

"Chapter three," she read aloud, "is where it all goes wrong." The boy
laughed, and the old man with him.

Chapter Three: The Storm

It rained for nine days, and on the tenth the river came over the wall.

Epilogue

They left in the spring.
"""
ENGLISH_CHAPTERS = [
    "PROLOGUE",
    "CHAPTER I.",
    "CHAPTER II Down to the Water",
    "Chapter Three: The Storm",
    "Epilogue",
]

# One line for each paragraph, and no blank line between them.
GERMAN = """Vorwort
Dieses Buch hat lange gebraucht, und ich danke allen, die in all den Jahren geduldig geblieben sind.
Kapitel 1: Der See
Der Morgen kam langsam über den See, und die Boote lagen still, bis der Wind sich endlich drehte.
Teil der Abmachung war, dass niemand etwas sagte.
Zweites Kapitel
Im Frühjahr kamen sie zurück, und niemand hatte das Haus betreten, seit sie es verlassen hatten.
Kapitel 3
Ein Buch lag noch auf dem Tisch. Band 2 fehlte, wie immer, und keiner wusste, wer ihn genommen hatte.
"""
GERMAN_CHAPTERS = ["Vorwort", "Kapitel 1: Der See", "Zweites Kapitel", "Kapitel 3"]

POLISH = """Rozdział pierwszy

Ranek wstawał powoli nad jeziorem, a łodzie stały nieruchomo, dopóki wiatr się nie odwrócił.

Rozdział 2. Jezioro

Wiosną wrócili i zastali dom takim, jakim go zostawili, choć minęło dziesięć lat.

Część druga

Rozdział 3

Nikt nie pytał, skąd przyszli. Część osób wiedziała, a reszta wolała nie wiedzieć.

Epilog

Zostali tam do końca życia.
"""
POLISH_CHAPTERS = [
    "Rozdział pierwszy",
    "Rozdział 2. Jezioro",
    "Część druga",
    "Rozdział 3",
    "Epilog",
]


@pytest.mark.parametrize(
    ("text", "language", "chapters"),
    [
        (ENGLISH, "en", ENGLISH_CHAPTERS),
        (GERMAN, "de", GERMAN_CHAPTERS),
        (POLISH, "pl", POLISH_CHAPTERS),
    ],
    ids=["English", "German", "Polish"],
)
def test_the_chapters_of_a_text_are_marked_named_and_narrated(clean, text, language, chapters):
    cleaned, report = clean(text)

    assert _marked(cleaned) == chapters
    assert report["chapters"] == chapters
    # Nothing but the marks is new, and the blank lines are all still there.
    assert cleaned.replace(MARK, "").split() == text.split()
    assert cleaned.count("\n\n\n") == text.count("\n\n\n")
    blocks = clean(text, language=language, prepare=True)
    narrated = [block["original_sentence"] for block in blocks if block.get("chapter") == "yes"]
    # A part and the chapter that follows at once are announced together.
    assert ": ".join(narrated) == ": ".join(chapters)


SEA = "Morning came slowly over the harbour, and nobody went out to sea that day."


@pytest.mark.parametrize(
    "details",
    [
        "Copyright 2026. All rights reserved.",
        "Published by the author, London, 1923.",
        "Published by Example Press, a part of Example Books, in the spring of 1923.",
    ],
)
def test_publishing_details_do_not_make_a_contents_entry_a_chapter(clean, details):
    title = "Chapter 1: The Harbour"
    text = f"Contents\n\n{title}\n\n{details}\n\n{title}\n\n{SEA}\n"

    cleaned, _report = clean(text)

    assert _marked(cleaned) == [title]
    assert cleaned.index(MARK) > cleaned.index(details)


@pytest.mark.parametrize(
    "story",
    [
        "Copyright protects the work of every writer.",
        "All rights reserved for himself, he thought, was no way to love.",
        "Published by the local newspaper, her story soon reached every house in the town.",
        "Published by the local newspaper, in a few days her story reached every house in town.",
        "Published by the local newspaper, in the spring her story reached every house in town.",
        "Published by the local newspaper, with surprising speed her story reached every house.",
    ],
)
def test_a_story_about_rights_keeps_two_chapters_apart(clean, story):
    cleaned, _report = clean(f"Chapter 1\n\n{story}\n\nChapter 2\n\n{SEA}\n")

    assert _marked(cleaned) == ["Chapter 1", "Chapter 2"]


@pytest.mark.parametrize(
    "credit",
    [
        "with illustrations by John Smith and Mary Jones.",
        "with the kind support of the Example Trust and others.",
        "in association with Example Books and the Example Trust.",
        "under licence from Example Books and the Example Trust.",
        "in the spring of 1923 by the local press.",
        "from the original manuscript in the family collection.",
    ],
)
def test_a_notice_of_the_publisher_does_not_end_the_contents(clean, credit):
    notice = f"Published by the author, {credit}"
    text = "\n\n".join(
        ["Contents", "Preface", "Introduction", notice, "Preface", SEA, "Introduction", SEA]
    )

    cleaned, _report = clean(text + "\n")

    assert _marked(cleaned) == ["Preface", "Introduction"]
    assert cleaned.index(MARK) > cleaned.index(notice)


def test_an_unnumbered_opening_after_the_contents_is_a_chapter(clean):
    text = "\n\n".join(
        ["Contents", "Chapter 1", "Chapter 2", "Prologue", SEA, "Chapter 1", SEA, "Chapter 2", SEA]
    )

    cleaned, _report = clean(text + "\n")

    assert _marked(cleaned) == ["Prologue", "Chapter 1", "Chapter 2"]
    assert cleaned.index(f"{MARK}Prologue") > cleaned.index("Chapter 2")


CHAPTERS = "\n\n".join(
    f"Chapter {number}: {title}\n\nOn day {number} the wind turned, and nobody went out to sea."
    for number, title in enumerate(["The Harbour", "The Lake", "The Storm"], start=1)
)
THREE = ["Chapter 1: The Harbour", "Chapter 2: The Lake", "Chapter 3: The Storm"]


@pytest.mark.parametrize(
    "contents",
    [
        "Contents\n\nChapter 1: The Harbour\n\nChapter 2: The Lake\n\nChapter 3: The Storm",
        "CONTENTS\n\nChapter 1: The Harbour ... 5\nChapter 2: The Lake ... 9\nChapter 3: The Storm ... 14",
        "Chapter 1\n\nThe Harbour\n\nChapter 2\n\nThe Lake\n\nChapter 3\n\nThe Storm",
        "Chapter 1: The Harbour\nChapter 2: The Lake\nChapter 3: The Storm\n\nTHE LAST BOAT\n\nby M. Keller",
        "Table of Contents\n\nPrologue\n\nChapter 1\n\nChapter 2\n\nChapter 3\n\nEpilogue\n\nAbout the author",
    ],
    ids=["paragraphs", "lines with pages", "titles apart", "before the title", "with an epilogue"],
)
def test_a_table_of_contents_has_no_chapters(clean, contents):
    cleaned, report = clean(f"{contents}\n\n{CHAPTERS}\n")

    assert report["chapters"] == THREE
    assert cleaned.split(MARK)[0].split() == contents.split()


PROSE = [
    # Hard-wrapped: the line begins with a chapter, the sentence does not.
    "The committee met twice. What it found is in the second part, and as\n"
    "Chapter 3 of the report says, nobody had been asked. He sent it back\n"
    "Chapter 4 and all, and never heard of it again from anyone who knew.",
    "Chapter 3 of the report says that nobody had been asked.",
    "Chapter 3, she thought, was the worst of them.",
    "Chapter 4. He read it twice. Nothing in it was true.",
    "Part one was over.",
    "Part Two Peter had never read.",
    "“Chapter three,” he said.",
    "“Chapter Three”",
    "Chapter three,",
    "Introduction, he thought, was too grand a word for it.",
    "Act one way and talk another, his mother used to say.",
    "In the end there was only the prologue.",
    "1. Bread, salt and a candle",
    "XII",
]


def test_a_sentence_that_speaks_of_a_chapter_is_no_chapter(clean):
    text = "\n\n".join(PROSE) + "\n"

    cleaned, report = clean(text)

    assert cleaned == text
    assert "chapters" not in report


PLAY = """THE KEEPER

A play in two acts

ACT I

SCENE 1. A quay at night.

KELLER
Who goes there?

ANNA
Nobody. A friend.

KELLER. That is what they all say.

ACT II

The same. Ten years later.

KELLER
You came back.

ANNA
Part of me never left.

CURTAIN
"""


def test_the_names_in_a_play_are_no_chapters(clean):
    cleaned, report = clean(PLAY)

    assert _marked(cleaned) == report["chapters"] == ["ACT I", "ACT II"]


def test_a_text_with_marks_of_its_own_gets_no_others(clean):
    text = f"{MARK}The Harbour\n\n{CHAPTERS}\n"

    cleaned, report = clean(text)

    assert cleaned == text
    assert report["chapters"] == ["The Harbour"]


REPEATED = {
    # The title stands again at the head of every page.
    "running heads": (
        ["Part One", "Chapter 1", "Part One", "Chapter 1", "Chapter 2", "Part Two", "Chapter 1"],
        ["Part One", "Chapter 1", "Chapter 2", "Part Two", "Chapter 1"],
    ),
    "notes at the end": (
        ["Chapter 1", "Chapter 2", "Epilogue", "NOTES\n\nChapter 1", "Chapter 2"],
        ["Chapter 1", "Chapter 2", "Epilogue"],
    ),
    "contents at the end": (
        ["Chapitre 1", "Chapitre 2", "TABLE DES MATIÈRES\n\nChapitre 1\n\nChapitre 2"],
        ["Chapitre 1", "Chapitre 2"],
    ),
    "one of something": (["Ein Teil", "Une partie", "One part", "ACT NOW", "Act One"], ["Act One"]),
}


@pytest.mark.parametrize("name", REPEATED)
def test_a_title_that_only_comes_again_begins_no_chapter(clean, name):
    headings, chapters = REPEATED[name]
    story = "Morning came slowly over the harbour, and nobody went out to sea that day."

    _cleaned, report = clean("\n\n".join(f"{heading}\n\n{story}" for heading in headings))

    assert report["chapters"] == chapters


@pytest.fixture
def studio(tmp_path, engine, monkeypatch):  # noqa: F811
    result = Studio(tmp_path, engine, monkeypatch)
    yield result
    result.services["tts_catalogue"].close()
    result.services["tts_catalogue"].providers.close()
    result.database.dispose()


def _book(studio, name: str) -> str:
    created = studio.post(
        "/sessions", {"name": name, "workflow_kind": "audiobook", "source_language": "en"}
    )
    assert created.status_code == 201, created.get_json()
    session_id = created.get_json()["id"]
    upload = studio.client.post(
        "/api/v1/uploads",
        data={"session_id": session_id, "file": (io.BytesIO(CHAPTERS.encode()), "a.txt")},
        headers=studio.headers,
    )
    assert upload.status_code == 201, upload.get_json()
    return session_id


def _run(studio, session_id: str, stage: str) -> list[dict]:
    response = studio.post(
        f"/sessions/{session_id}/stages/{stage}/run",
        {
            # The stage itself reads its settings here, the ones before it below.
            "enable_nemo_normalization": False,
            "stage_settings": {
                "clean_source": {"agentic": False},
                "prepare_text": {"enable_nemo_normalization": False},
                "generate_audio": {"service": "audio_cpp", "model": "", "voice": ""},
            },
        },
    )
    assert response.status_code == 202, response.get_json()
    studio.engine.spoken.clear()
    studio.work()
    assert studio.last_job()[0] == "succeeded", studio.last_job()
    return studio.segments(session_id)


def test_a_project_from_before_keeps_its_plan_and_its_recordings(studio, monkeypatch):
    studio.engine.models = [KOKORO]
    with monkeypatch.context() as earlier:
        earlier.setattr(plain_text_chapters, "mark_plain_text_chapters", lambda text: (text, []))
        old = _book(studio, "An old project")
        before = _run(studio, old, "generate_audio")
    assert studio.engine.spoken
    assert "chapter_marker" not in {item["node_kind"] for item in before}

    def kept(segments):
        return [
            (
                item["text"],
                item["node_kind"],
                [take["artifact_id"] for take in item["takes"] if take["is_active"]],
            )
            for item in segments
        ]

    after = _run(studio, old, "prepare_text")

    assert studio.engine.spoken == []
    assert kept(after) == kept(before)
    assert all(studio.sounds(item) for item in after)
    # Nor does the text change when all of it is read again.
    again = _run(studio, old, "generate_audio")
    assert [item["text"] for item in again] == [item["text"] for item in before]
    assert "chapter_marker" not in {item["node_kind"] for item in again}
    # The same text in a new project has its chapters.
    new = _run(studio, _book(studio, "A new project"), "generate_audio")
    assert [item["text"] for item in new if item["node_kind"] == "chapter_marker"] == THREE
