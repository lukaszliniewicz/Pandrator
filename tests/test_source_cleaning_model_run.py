"""A language model cleans a source: what it is shown, how often it is asked and what that costs."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from uuid import uuid4

import pymupdf as fitz
import pytest
from sqlalchemy import select

from pandrator.logic import llm_handler
from pandrator.web.accounts.identity import initial_personal_workspace
from pandrator.web.artifacts.artifacts import ArtifactService
from pandrator.web.db.database import Database
from pandrator.web.db.models import Provider, ProviderModel, UsageEvent
from pandrator.web.sessions.session_purge import SessionPurgeService
from pandrator.web.sessions.sessions import SessionService
from pandrator.web.workflow.workflow_handlers import WorkflowHandlers
from tests.test_source_cleaning_keeps_text import write_book
from tests.web_test_support import prepare_web_test_data_root

PROSE = (
    "Nobody on the quay could say when the last boat had gone out, and the keeper of the light "
    "had stopped writing it down years before the harbour was given up for good."
)


def _finish(*operations: dict, summary: str = "done") -> dict:
    return {
        "action": "finish",
        "summary": summary,
        "confidence": 0.9,
        "operations": list(operations),
    }


class Model:
    """Answers each request with what ``script`` makes of the messages, and keeps them."""

    def __init__(self, script):
        self.script = script
        self.requests: list[list[dict]] = []

    def __call__(self, **request):
        self.requests.append(request["messages"])
        answer = self.script(len(self.requests), request["messages"])
        return {
            "model": request["model"],
            "choices": [{"message": {"content": json.dumps(answer)}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 10},
            "_hidden_params": {"response_cost": 0.01},
        }

    def shown(self, request: int) -> str:
        return "\n".join(str(message["content"]) for message in self.requests[request - 1])


@pytest.fixture(scope="module")
def library(tmp_path_factory):
    paths = prepare_web_test_data_root(tmp_path_factory.mktemp("model-run"))
    database = Database(paths.database)
    with database.session() as unit:
        provider = Provider(
            workspace_id=initial_personal_workspace(unit).id,
            provider_key="openai",
            label="Scripted",
            base_url="http://127.0.0.1:9/v1",
        )
        unit.add(provider)
        unit.flush()
        unit.add(ProviderModel(provider_id=provider.id, model_id="scripted", is_default=True))
    yield paths, database
    database.dispose()


@pytest.fixture
def clean(library, monkeypatch):
    paths, database = library

    def run(name: str, write, script, *, cancel=None, owned=False, **settings):
        """Clean the file that ``write`` makes, kept as an upload with this name."""
        model = Model(script)
        monkeypatch.setattr(llm_handler, "_get_litellm_clients", lambda: (model, None))
        project = SessionService(database).create("Book")
        (paths.sessions / project.storage_key).mkdir(exist_ok=True)
        # Only a file in the project's own folder goes with the project.
        folder = paths.sessions / project.storage_key if owned else paths.uploads
        path = folder / f"{uuid4()}-{name}"
        write(path)
        source = ArtifactService(database, paths).register(
            path,
            kind="source",
            role="upload",
            session_id=project.id,
            metadata={"original_filename": name},
        )
        result = WorkflowHandlers(database, paths).clean_source(
            {
                "session_id": project.id,
                "source_artifact_id": source.id,
                "settings": {"agentic": True, **settings},
            },
            lambda *_args: None,
            cancel or threading.Event(),
        )
        text = (
            paths.managed_path(result["path"]).read_text(encoding="utf-8")
            if "path" in result
            else ""
        )
        return model, text, result, project.id

    return run


def _write_text(text: str):
    return lambda path: path.write_text(text, encoding="utf-8")


def _write_pdf(path: Path) -> None:
    """Twelve pages with a running head and page numbers; a chapter begins on every third."""
    pdf = fitz.open()
    for number in range(1, 13):
        page = pdf.new_page(width=420, height=595)
        page.insert_text((150, 30), "THE LAST BOAT", fontsize=8)
        top = 90
        if number % 3 == 1:
            page.insert_text((140, 90), f"Chapter {number // 3 + 1}", fontsize=18)
            top = 130
        for paragraph in range(4):
            page.insert_textbox(
                (50, top + paragraph * 90, 370, top + 80 + paragraph * 90),
                f"On day {number * 10 + paragraph} the wind turned. {PROSE}",
                fontsize=11,
            )
        page.insert_text((205, 575), str(number), fontsize=9)
    pdf.save(path)
    pdf.close()


def _phase(messages: list[dict]) -> str:
    """Which of the four passes is asking, by the operations that it accepts."""
    system = messages[0]["content"]
    if "only mark_chapter" in system:
        return "chapter_marking"
    if "elements that repeat" in system:
        return "repeated_elements"
    return "navigation" if "table-of-contents" in system else "boilerplate"


def test_running_heads_that_are_gone_already_do_not_send_a_right_answer_back(clean):
    def script(call, _messages):
        if call == 1:
            return {"action": "analyze_chapter_structure", "arguments": {}}
        return _finish()

    model, text, result, _project = clean(
        "The Last Boat.pdf", _write_pdf, script, phase_names=["chapter_marking"]
    )

    assert "THE LAST BOAT" not in text
    assert text.count("[[Chapter]]Chapter ") == 4
    # One look and one answer: the page numbers and heads that the rules took away
    # are no mistake of the model.
    assert len(model.requests) == 2
    assert result["report"]["pipeline"]["warnings"] == []


def test_a_mark_on_a_heading_that_the_model_deleted_is_no_mistake_later(clean):
    def script(_call, messages):
        phase = _phase(messages)
        if len(messages) == 2:
            return {"action": "preview", "arguments": {"start_line": 1, "end_line": 20}}
        if phase == "boilerplate":
            return _finish(
                {
                    "op": "delete_by_selector",
                    "selector": {"text_regex": "^Chapter 1$"},
                    "reason": "title page",
                }
            )
        return _finish()

    model, text, result, _project = clean("The Last Boat.pdf", _write_pdf, script)

    assert text.count("[[Chapter]]") == 3
    assert [phase["iterations"] for phase in result["report"]["pipeline"]["phases"]] == [2, 2, 2, 2]
    assert len(model.requests) == 8


HEADS = {
    "THE LAST BOAT": 150,
    "Part One: The Harbour (1890-1912)": 100,
    "M. Keller": 70,
    "* harbour press *": 50,
    "www.example.org/boat?page=1": 30,
}


def _write_heads(path: Path) -> None:
    """A text file whose pages kept their running heads, in no order of their number."""
    left = dict(sorted(HEADS.items(), key=lambda item: item[1]))
    lines: list[str] = []
    page = 0
    while left:
        for head in list(left):
            page += 1
            lines += [head, f"On day {page} the wind turned. {PROSE}"]
            left[head] -= 1
            if not left[head]:
                del left[head]
    path.write_text("\n\n".join(lines), encoding="utf-8")


@pytest.mark.parametrize("batched", [False, True])
def test_every_running_head_reaches_the_model_with_a_way_to_delete_it(clean, batched):
    command = {"action": "list_repeated_lines", "arguments": {"min_repeats": 3}}

    def script(call, messages):
        if call == 1 and batched:
            return {"action": "batch", "arguments": {"commands": [command]}}
        if call == 1:
            return command
        answer = messages[-1]["content"]
        found = json.loads(answer[answer.index("{") : answer.rindex("}") + 1])
        if batched:
            found = found["results"][0]["observation"]
        return _finish(
            *(
                {"op": "delete_by_selector", "selector": group["selector"], "reason": "page header"}
                for group in found["groups"]
            )
        )

    model, text, result, _project = clean(
        "boat.txt", _write_heads, script, phase_names=["repeated_elements"]
    )

    shown = model.requests[1][-1]["content"]
    assert "<truncated>" not in shown
    places = [shown.index(json.dumps(head)) for head in HEADS]
    assert places == sorted(places), "the largest groups come first"
    for head, count in HEADS.items():
        assert f'"count": {count}' in shown
        assert head not in text
    assert text.count("the wind turned") == sum(HEADS.values())
    assert result["report"]["skipped_operation_count"] == 0
    assert len(model.requests) == 2


def _write_epub_with_two_missed_chapters(path: Path) -> None:
    """Twenty chapters. Two of the headings carry a class that the rules take for an ornament."""
    write_book(
        path,
        [
            (
                f"c{number}.xhtml",
                f'<p class="{"banner" if number in (7, 15) else "plain"}">Chapter {number}</p>'
                + "".join(f"<p>In year {number * 10 + line} {PROSE}</p>" for line in range(3)),
            )
            for number in range(1, 21)
        ],
    )


def test_the_check_names_the_chapters_of_an_epub_that_have_no_mark(clean):
    def script(call, messages):
        if call == 1:
            return {"action": "analyze_chapter_structure", "arguments": {"max_candidates": 30}}
        if call == 2:
            return _finish()
        review = messages[-1]["content"]
        named = json.loads(review[review.index("{") : review.rindex("}") + 1])["unmarked_headings"]
        return _finish(*({"op": "mark_chapter", "block_id": item["block_id"]} for item in named))

    model, text, result, _project = clean(
        "boat.epub",
        _write_epub_with_two_missed_chapters,
        script,
        phase_names=["chapter_marking"],
    )

    review = model.requests[2][-1]["content"]
    assert "Chapter 7" in review and "Chapter 15" in review
    assert "Chapter 8" not in review
    assert text.count("[[Chapter]]Chapter ") == 20
    assert len(model.requests) == 3
    assert result["report"]["pipeline"]["warnings"] == []


def test_a_model_that_leaves_a_line_unmarked_on_purpose_is_asked_once(clean):
    def script(call, _messages):
        if call == 1:
            return {"action": "find_heading_candidates", "arguments": {}}
        return _finish()

    model, text, result, _project = clean(
        "boat.epub",
        _write_epub_with_two_missed_chapters,
        script,
        phase_names=["chapter_marking"],
    )

    assert text.count("[[Chapter]]") == 18
    assert len(model.requests) == 3
    warnings = result["report"]["pipeline"]["warnings"]
    assert len(warnings) == 1 and "Chapter 7" in warnings[0] and "Chapter 15" in warnings[0]


def test_numbered_notes_at_the_end_of_an_epub_are_not_taken_for_missed_chapters(clean):
    def write(path):
        write_book(
            path,
            [
                *(
                    (f"c{number}.xhtml", f"<h1>Chapter {number}</h1><p>{PROSE}</p>" * 1)
                    for number in range(1, 6)
                ),
                (
                    "sources.xhtml",
                    "".join(f"<p>{number}. Ibid., {number + 40}</p>" for number in range(1, 60)),
                ),
            ],
        )

    def script(call, _messages):
        if call == 1:
            return {"action": "analyze_chapter_structure", "arguments": {}}
        return _finish()

    model, text, _result, _project = clean(
        "boat.epub", write, script, phase_names=["chapter_marking"]
    )

    assert "58. Ibid., 98" in text
    assert len(model.requests) == 2


@pytest.mark.parametrize("kind", ["epub", "txt", "pdf"])
def test_the_prompts_name_only_what_works_on_this_source(clean, kind):
    write = {
        "epub": _write_epub_with_two_missed_chapters,
        "txt": _write_text("\n\n".join([f"{PROSE} {number}" for number in range(60)])),
        "pdf": _write_pdf,
    }[kind]

    def script(_call, messages):
        if len(messages) == 2:
            return {"action": "preview", "arguments": {"start_line": 1, "end_line": 20}}
        return _finish()

    model, _text, _result, _project = clean(f"boat.{kind}", write, script)

    first_of_each = [messages for messages in model.requests if len(messages) == 2]
    assert [_phase(messages) for messages in first_of_each] == [
        "navigation",
        "boilerplate",
        "repeated_elements",
        "chapter_marking",
    ]
    for messages in first_of_each:
        system = messages[0]["content"]
        for useless in ("xhtml", "href", "classes", "element_id", "list_epub_selectors", "EPUB"):
            assert useless not in system, (_phase(messages), useless)
        assert ("source_method" in system) == (kind == "pdf")
        assert "inspect_navigation" not in system
    # A selector in an example finds nothing where no block has its role.
    assert ('"role":"heading"' in first_of_each[-1][0]["content"]) == (kind == "pdf")


@pytest.mark.parametrize("kind", ["epub", "txt", "pdf"])
def test_the_model_sees_the_name_of_the_book_without_the_id_of_the_upload(clean, kind):
    name = f"M. Keller - The Last Boat.{kind}"
    write = {
        "epub": _write_epub_with_two_missed_chapters,
        "txt": _write_text("\n\n".join([PROSE] * 5)),
        "pdf": _write_pdf,
    }[kind]
    stored: list[str] = []

    def keep_name(path):
        stored.append(path.name.removesuffix(f"-{name}"))
        write(path)

    def script(call, _messages):
        if call == 1:
            return {"action": "find_metadata_candidates", "arguments": {}}
        return _finish()

    model, _text, result, _project = clean(name, keep_name, script, phase_names=["navigation"])

    assert name in model.shown(1)
    assert stored[0] not in model.shown(1) + model.shown(2)
    assert stored[0] not in json.dumps(result["report"]["warnings"])


def _spent(database, project_id: str) -> list[tuple]:
    with database.snapshot_session() as unit:
        return [
            (row.input_tokens, row.output_tokens, row.cost_usd)
            for row in unit.scalars(select(UsageEvent).where(UsageEvent.session_id == project_id))
        ]


def test_each_reply_is_counted_when_it_arrives_also_without_an_account(library, clean):
    _paths, database = library
    cancel = threading.Event()

    def script(call, _messages):
        if call == 3:
            cancel.set()
        return {"action": "preview", "arguments": {"start_line": call, "end_line": call + 1}}

    _model, text, result, project_id = clean(
        "boat.txt", _write_text("\n\n".join([PROSE] * 5)), script, cancel=cancel
    )

    assert (text, result) == ("", {})
    # Stop does not wait for the reply that is still being counted.
    for _ in range(300):
        if len(_spent(database, project_id)) >= 3:
            break
        threading.Event().wait(0.1)
    assert _spent(database, project_id) == [(100, 10, 0.01)] * 3


def test_stop_does_not_wait_for_the_model_and_its_reply_is_counted(library, clean):
    _paths, database = library
    cancel, answer_now, answered = threading.Event(), threading.Event(), threading.Event()

    def script(_call, _messages):
        cancel.set()
        answer_now.wait(30)
        answered.set()
        return _finish()

    model, _text, result, project_id = clean(
        "boat.txt", _write_text("\n\n".join([PROSE] * 5)), script, cancel=cancel
    )

    assert result == {}
    assert not answered.is_set(), "the cleaning waited for the reply"
    assert _spent(database, project_id) == []
    answer_now.set()
    for _ in range(300):
        if _spent(database, project_id):
            break
        threading.Event().wait(0.1)
    assert _spent(database, project_id) == [(100, 10, 0.01)]
    assert len(model.requests) == 1


def test_a_reply_is_counted_after_the_stopped_project_was_purged(library, clean):
    paths, database = library
    cancel, answer_now = threading.Event(), threading.Event()

    def script(_call, _messages):
        cancel.set()
        answer_now.wait(30)
        return _finish()

    _model, _text, result, project_id = clean(
        "boat.txt", _write_text("\n\n".join([PROSE] * 5)), script, cancel=cancel, owned=True
    )
    assert result == {}
    with database.snapshot_session() as unit:
        before = set(unit.scalars(select(UsageEvent.id)))
    sessions = SessionService(database)
    sessions.trash(project_id, sessions.get(project_id).revision)
    purge = SessionPurgeService(database, paths)
    preview = purge.preview(project_id)
    assert purge.purge(project_id, preview["revision"], preview["impact_token"])["state"] == (
        "complete"
    )

    answer_now.set()
    added: list[tuple] = []
    for _ in range(300):
        with database.snapshot_session() as unit:
            added = [
                (row.session_id, row.input_tokens, row.output_tokens, row.cost_usd)
                for row in unit.scalars(select(UsageEvent))
                if row.id not in before
            ]
        if added:
            break
        threading.Event().wait(0.1)
    assert added == [(None, 100, 10, 0.01)]


def test_the_model_can_take_back_a_chapter_that_the_rules_found_in_a_plain_text(clean):
    def script(call, messages):
        if call == 1:
            return {"action": "analyze_chapter_structure", "arguments": {}}
        return _finish(
            {"op": "unmark_chapter", "block_id": "pdf:1:5", "reason": "the name of a boat"}
        )

    # No empty line parts the last title from its text.
    text = (
        f"Prologue\n\n{PROSE}\n\nChapter 1\n\n{PROSE}\n\nPart Two\n\n{PROSE}\n\nEpilogue\n{PROSE}\n"
    )

    model, cleaned, result, _project = clean(
        "boat.txt", _write_text(text), script, phase_names=["chapter_marking"]
    )

    assert "deterministic_chapter" in model.shown(1)
    assert result["report"]["chapters"] == ["Prologue", "Chapter 1", "Epilogue"]
    assert [
        paragraph for paragraph in cleaned.split("\n\n") if paragraph.startswith("[[Chapter]]")
    ] == ["[[Chapter]]Prologue", "[[Chapter]]Chapter 1", "[[Chapter]]Epilogue"]
    assert cleaned.replace("[[Chapter]]", "").split() == text.split()


def test_a_selector_that_makes_every_paragraph_a_chapter_is_refused(clean):
    def script(call, _messages):
        if call == 1:
            return {"action": "find_heading_candidates", "arguments": {}}
        pattern = "." if call == 2 else "^Evening"
        return _finish({"op": "mark_chapters_by_selector", "selector": {"text_regex": pattern}})

    paragraphs = [f"Day {number} was quiet. {PROSE}" for number in range(28)]
    text = "\n\n".join([*paragraphs, "Evening fell.", "Evening rose."])
    model, cleaned, result, _project = clean(
        "boat.txt", _write_text(text), script, phase_names=["chapter_marking"]
    )

    assert "30 of the 30 blocks" in model.requests[2][-1]["content"]
    assert cleaned.count("[[Chapter]]") == cleaned.count("[[Chapter]]Evening") == 2
    assert result["report"]["skipped_operation_count"] == 0
