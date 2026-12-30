"""The left-out list through a whole cleaning, and after passages were put back."""

from __future__ import annotations

import threading
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import fitz
import pytest
from sqlalchemy import select

from pandrator.logic.source_cleaning.left_out import (
    LeftOut,
    occurrence_numbers,
    read_left_out,
    words_left_out,
)
from pandrator.logic.source_cleaning.models import PipelineResult
from pandrator.web.artifacts.artifacts import ArtifactService
from pandrator.web.db.database import Database
from pandrator.web.db.models import Artifact, SessionStageSelection
from pandrator.web.sessions.sessions import SessionService
from pandrator.web.sources.source_left_out import (
    LeftOutRevisionConflict,
    _choices_with,
    apply_kept_choices,
    choice_for,
    insert_passages,
    put_back_left_out,
    shift_entries,
)
from pandrator.web.workflow.workflow_handlers import WorkflowHandlers
from pandrator.web.workflow.workflow_prerequisites import WorkflowPrerequisiteService
from tests.left_out_assertions import (
    assert_before_matches_cleaned_text,
    assert_each_goes_back_to_its_own_place,
    assert_words_accounted_for,
)
from tests.test_epub_book_metadata import _write_epub
from tests.test_source_cleaning_keeps_text import write_book
from tests.web_test_support import prepare_web_test_data_root

LEGAL = "<p>Copyright 1901 by Example Press. All rights reserved.</p>"
LEGAL_TEXT = "Copyright 1901 by Example Press. All rights reserved."


def chapter(number: int, *middle: str) -> str:
    return (
        f"<h1>Chapter {number}</h1>"
        f"<p>Morning {number} came slowly over the harbour and the boats lay still.</p>"
        f"{''.join(middle)}"
        f"<p>Evening {number} found the same people on the same quay, talking of rain.</p>"
    )


@pytest.fixture(scope="module")
def services(tmp_path_factory):
    paths = prepare_web_test_data_root(tmp_path_factory.mktemp("left-out-routes"))
    database = Database(paths.database)
    yield SimpleNamespace(
        paths=paths, database=database, artifacts=ArtifactService(database, paths)
    )
    database.dispose()


@pytest.fixture
def book(services):
    return Book(services)


class Book:
    """One project: its source, its cleanings, and what is put back."""

    def __init__(self, services):
        self.services = services
        project = SessionService(services.database).create(f"Book {uuid4().hex[:8]}")
        self.id = project.id
        (services.paths.sessions / project.storage_key).mkdir(parents=True, exist_ok=True)
        self.source_id = ""

    def path(self, name: str):
        folder = self.services.paths.uploads / uuid4().hex
        folder.mkdir(parents=True)
        return folder / name

    def source(self, path) -> str:
        self.source_id = self.services.artifacts.register(
            path, kind="source", role="upload", session_id=self.id
        ).id
        return self.source_id

    def epub(self, *chapters: str, name: str = "book.epub") -> None:
        documents = [(f"c{number}.xhtml", body) for number, body in enumerate(chapters)]
        self.source(write_book(self.path(name), documents))

    def clean(self, operations=None, *, cancel=None, progress=None, **settings):
        def model(document, **_options):
            return PipelineResult(all_operations=operations(document))

        with (
            patch(
                "pandrator.web.providers.provider_settings.build_llm_settings",
                return_value=(None, "openai/test"),
            ),
            patch("pandrator.logic.source_cleaning.run_cleaning_pipeline", side_effect=model),
        ):
            result = WorkflowHandlers(self.services.database, self.services.paths).clean_source(
                {
                    "session_id": self.id,
                    "source_artifact_id": self.source_id,
                    "settings": {**settings, **({"agentic": True} if operations else {})},
                },
                progress or (lambda *_args: None),
                cancel or threading.Event(),
            )
        return self.read(result["artifact_id"], result["report"]) if result else None

    def read(self, artifact_id: str, report=None):
        with self.services.database.session() as session:
            clean = session.get(Artifact, artifact_id)
            left_list = session.scalars(
                select(Artifact).where(
                    Artifact.session_id == self.id, Artifact.role == "left_out_list"
                )
            )
            path = next(
                self.services.paths.managed_path(item.relative_path)
                for item in left_list
                if item.metadata_json["clean_text_artifact_id"] == artifact_id
            )
            extracted = session.scalars(
                select(Artifact)
                .where(Artifact.session_id == self.id, Artifact.role == "extracted_text")
                .order_by(Artifact.created_at.desc())
            ).first()
            managed = self.services.paths.managed_path
            return SimpleNamespace(
                id=artifact_id,
                text=managed(clean.relative_path).read_text(encoding="utf-8"),
                extracted=managed(extracted.relative_path).read_text(encoding="utf-8"),
                left_out=read_left_out(path),
                metadata=dict(clean.metadata_json),
                settings_hash=clean.settings_hash,
                name=clean.relative_path.rsplit("/", 1)[-1],
                report=report,
            )

    def put_back(self, clean, *entries, **options):
        with self.services.database.immediate_session() as session:
            answer = put_back_left_out(
                session,
                self.id,
                clean.id,
                artifacts=self.services.artifacts,
                entry_ids=[entry.entry_id for entry in entries],
                **options,
            )
        return self.read(answer["artifact_id"])


def assert_promises(source: str, clean, **rules) -> None:
    assert clean.left_out
    assert_words_accounted_for(source, clean.text, clean.left_out, **rules)
    assert_before_matches_cleaned_text(clean.text, clean.left_out)
    assert_each_goes_back_to_its_own_place(source, clean.text, clean.left_out, **rules)


def test_a_pdf_cleaned_by_rules_lists_what_they_left_out(book):
    path = book.path("harbour.pdf")
    document = fitz.open()
    for number in range(1, 9):
        page = document.new_page(width=420, height=595)
        page.insert_text((150, 40), "THE OLD HARBOUR", fontsize=9)
        for line in range(12):
            page.insert_text(
                (50, 90 + line * 14),
                f"Line {line} of page {number} goes on to tell of the harbour and rain",
                fontsize=11,
            )
        page.insert_text((205, 570), str(number), fontsize=9)
    document.save(path)
    document.close()
    book.source(path)

    clean = book.clean()

    assert "THE OLD HARBOUR" not in clean.text
    assert_promises(clean.extracted, clean)
    assert clean.metadata["left_out_source_words"] == len(clean.extracted.split())
    assert clean.metadata["left_out_word_share"] > 0

    # A model works on the PDF from its first block, with the rules' own operations.
    def model(source):
        return [
            {
                "op": "delete_blocks",
                "block_ids": [source.blocks[1].block_id],
                "reason": "not narration",
                "confidence": 1.0,
            }
        ]

    clean = book.clean(model)
    assert_promises(clean.extracted, clean)


def test_an_epub_keeps_places_and_share_after_a_models_edits(book):
    book.epub(
        "<h1>A Book</h1>" + LEGAL,
        chapter(1, LEGAL),
        chapter(2, "<p>A passage that the model takes for an advertisement of other books.</p>"),
        chapter(3, LEGAL),
    )
    by_rules = book.clean()
    source = insert_passages(by_rules.text, by_rules.left_out)[0]
    assert len(by_rules.left_out) == 4

    def model(document):
        return [
            {
                "op": "delete_blocks",
                "block_ids": [
                    block.block_id
                    for block in document.blocks
                    if "Morning 1" in block.text or "advertisement" in block.text
                ],
                "reason": "an advertisement",
                "confidence": 1.0,
            }
        ]

    clean = book.clean(model)
    assert_promises(source, clean)
    legal = [entry for entry in clean.left_out if entry.text == LEGAL_TEXT]
    assert ["Evening 1" in entry.before for entry in legal] == [False, True, False]
    assert "Evening 3" in legal[2].before

    # The words of the source are counted once, whoever leaves them out.
    words = len(source.split())
    for cleaning in (by_rules, clean):
        assert cleaning.metadata["left_out_source_words"] == words
        share = round(words_left_out(cleaning.left_out) / words, 4)
        assert cleaning.metadata["left_out_word_share"] == share
        warnings = [text for text in cleaning.report.get("warnings", []) if "left out" in text]
        assert len(warnings) == (share > 0.15)

    restored = book.put_back(clean, *clean.left_out)
    assert restored.metadata["left_out_source_words"] == words
    assert restored.metadata["left_out_word_share"] == 0
    assert (
        restored.text.replace("[[Chapter]]", "").split()
        == source.replace("[[Chapter]]", "").split()
    )


@pytest.mark.parametrize("ending", ["cancelled", "failed", "failed while saving", "done"])
def test_a_cleaning_that_does_not_end_leaves_no_cover_behind(book, ending):
    book.source(
        _write_epub(book.path("covered.epub"), title="A Book", author="A. Writer", language="en")
    )
    uploads = book.services.paths.uploads
    before = set(uploads.glob("epub-cover-*"))
    cancel = threading.Event()

    def progress(fraction, _message):
        if ending == "cancelled" and fraction >= 0.38:
            cancel.set()

    register = ArtifactService.register_in_session

    def fail(*args, **options):
        # When the cleaned text is registered, the cover is in the same transaction.
        if options.get("role") in {None, "clean_text"}:
            raise RuntimeError("The disk is full.")
        return register(*args, **options)

    if ending == "done":
        assert book.clean() is not None
        assert len(set(uploads.glob("epub-cover-*")) - before) == 1
        return
    if ending == "cancelled":
        assert book.clean(cancel=cancel, progress=progress) is None
    else:
        place = {
            "failed": "pandrator.web.sources.source_left_out.get_choices",
            "failed while saving": "pandrator.web.artifacts.artifacts.ArtifactService.register_in_session",
        }[ending]
        with (
            patch(place, autospec=True, side_effect=fail),
            pytest.raises(RuntimeError, match="disk is full"),
        ):
            book.clean()
    assert set(uploads.glob("epub-cover-*")) == before


def test_one_of_two_same_passages_is_put_back_and_stays_there(book):
    first, second = chapter(1, LEGAL), chapter(2, LEGAL)
    book.epub(first, second)
    clean = book.clean()
    same = [entry for entry in clean.left_out if entry.text == LEGAL_TEXT]
    assert len(same) == 2 and same[0].entry_id != same[1].entry_id

    restored = book.put_back(clean, same[1])
    assert restored.text.count(LEGAL_TEXT) == 1
    assert restored.text.index(LEGAL_TEXT) > restored.text.index("Morning 2")

    again = book.clean()
    assert again.text == restored.text
    assert [entry.text for entry in again.left_out] == [entry.text for entry in restored.left_out]

    # In another source there is no second one, and nothing is put back.
    book.epub(first, chapter(2))
    changed = book.clean()
    assert LEGAL_TEXT not in changed.text
    assert [entry.text for entry in changed.left_out] == [LEGAL_TEXT]


def test_saved_choices_move_the_places_of_what_is_still_left_out():
    text = "One.\n\nTwo shortened.\n\nThree.\n\nThree again.\n\nFour."
    entries = [
        LeftOut("Head.\n\nAnd its second line.", "note", "", before_index=0, order=0),
        LeftOut(
            "Two in all its\n\nlength.", "model_left_out", "", before_index=1, replaces=1, order=1
        ),
        LeftOut("Twice.", "note", "", before_index=2, count=2, order=2),
        LeftOut("Three as it was.", "model_left_out", "", before_index=2, replaces=2, order=3),
        LeftOut("The last.", "note", "", before_index=None, order=4),
    ]
    entries = shift_entries(entries, [], text)
    whole = (
        "Head.\n\nAnd its second line.\n\nOne.\n\nTwo in all its\n\nlength.\n\n"
        "Twice.\n\nTwice.\n\nThree as it was.\n\nFour.\n\nThe last."
    )
    assert insert_passages(text, entries)[0] == whole
    for kept in range(1, 2 ** len(entries)):
        chosen = [entry for number, entry in enumerate(entries) if kept >> number & 1]
        saved = [choice for entry in chosen for choice in _choices_with([], entry, 1)]
        partly, remaining = apply_kept_choices(saved, text, entries)
        assert len(remaining) == len(entries) - len(chosen)
        assert_before_matches_cleaned_text(partly, remaining)
        assert insert_passages(partly, remaining)[0] == whole


def _twice(count: int) -> list[LeftOut]:
    return shift_entries(
        [LeftOut("Twice.", "note", "", before_index=1, count=count, order=0)], [], "One.\n\nTwo."
    )


def test_passages_listed_together_are_chosen_one_by_one():
    text, both = "One.\n\nTwo.", _twice(2)
    for number in (1, 2):
        partly, remaining = apply_kept_choices([choice_for(both[0], number)], text, both)
        assert partly == "One.\n\nTwice.\n\nTwo."
        assert [(entry.text, entry.count) for entry in remaining] == [("Twice.", 1)]
        # The other one goes back later, and the next cleaning keeps both.
        first = occurrence_numbers(partly, remaining)[remaining[0].entry_id]
        kept = _choices_with([choice_for(both[0], number)], remaining[0], first)
        whole, left = apply_kept_choices(kept, text, both)
        assert whole == "One.\n\nTwice.\n\nTwice.\n\nTwo." and left == []

    # Put back together: each of them stays, also when only one is left out again.
    kept = _choices_with([], both[0], 1)
    assert len(kept) == 2
    second = shift_entries(_twice(1), [], "One.\n\nTwice.\n\nTwo.")
    second = [replace(second[0], before_index=2)]
    assert apply_kept_choices(kept, "One.\n\nTwice.\n\nTwo.", second)[0] == (
        "One.\n\nTwice.\n\nTwice.\n\nTwo."
    )


def test_two_people_cannot_put_back_from_the_same_list(book):
    book.epub(chapter(1, LEGAL), chapter(2, LEGAL))
    clean = book.clean()
    with book.services.database.session() as session:
        content_hash = session.get(Artifact, clean.id).content_hash
    # Both have the list of the same cleaned text open.
    seen = {"expected_clean_text_artifact_id": clean.id, "expected_content_hash": content_hash}
    first = book.put_back(clean, clean.left_out[0], **seen)
    with pytest.raises(LeftOutRevisionConflict, match="already changed"):
        book.put_back(clean, clean.left_out[1], **seen)
    both = book.put_back(first, *first.left_out)
    assert both.text.count(LEGAL_TEXT) == 2
    with book.services.database.session() as session:
        assert session.get(SessionStageSelection, (book.id, "clean_source")).artifact_id == both.id


def test_file_names_stay_short_however_often_passages_go_back(book):
    book.epub(*(chapter(number, LEGAL) for number in range(1, 15)), name=f"{'港' * 60}.epub")
    clean = book.clean()
    for _click in range(14):
        clean = book.put_back(clean, clean.left_out[0])
        assert len(clean.name.encode("utf-8")) < 255
    assert not clean.left_out
    assert clean.text.count(LEGAL_TEXT) == 14


def test_a_text_with_a_passage_put_back_keeps_what_later_stages_ask_of_it(book):
    book.epub(chapter(1, LEGAL), chapter(2, LEGAL))
    clean = book.clean(epub_table_mode="skip")
    assert clean.metadata["requested_settings"] == {"epub_table_mode": "skip"}
    restored = book.put_back(clean, clean.left_out[0])
    changed = {
        key
        for key in {*clean.metadata, *restored.metadata}
        if clean.metadata.get(key) != restored.metadata.get(key)
    }
    assert changed == {"left_out_counts", "left_out_word_share", "restored_from_artifact_id"}
    assert restored.settings_hash == clean.settings_hash

    # So a continuation can say that the settings changed since the cleaning.
    with book.services.database.session() as session:
        existing = session.get(Artifact, restored.id)
        source = session.get(Artifact, book.source_id)
        session.expunge_all()
    service = WorkflowPrerequisiteService(book.services.database, book.services.paths)
    for mode, reasons in (("skip", []), ("rows", ["settings_changed"])):
        found = service._continuation_freshness(
            book.id, "clean_source", {"epub_table_mode": mode}, existing, source
        )
        assert found["reasons"] == reasons, found
