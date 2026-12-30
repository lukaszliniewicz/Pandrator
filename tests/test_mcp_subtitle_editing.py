"""Finding, replacing and importing subtitles, however long the film."""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from typing import Any

import pytest
from mcp import Client

from pandrator.web.accounts.execution_actor import HostActor, execution_actor_scope
from pandrator_mcp.errors import PandratorMcpError
from pandrator_mcp.schemas.sessions import (
    ImportSubtitlesInput,
    PatchSubtitleCuesInput,
    PreviewSubtitlesInput,
    ReplaceSubtitleTextInput,
)
from pandrator_mcp.server import build_server
from pandrator_mcp.tools import sessions as tools
from pandrator_mcp.tools.sessions import _word_pattern
from tests import test_mcp_next_steps as walks
from tests.test_mcp_next_steps import _parse

# The real application behind the server, cut off from this computer.
cut_off = walks.cut_off
dub_app = walks.dub_app

LIMIT_BYTES = 25_000


def _srt(texts: list[str]) -> str:
    def stamp(ms: int) -> str:
        seconds, ms = divmod(ms, 1000)
        minutes, seconds = divmod(seconds, 60)
        hours, minutes = divmod(minutes, 60)
        return f"{hours:02}:{minutes:02}:{seconds:02},{ms:03}"

    return "\n".join(
        f"{n}\n{stamp(n * 3000)} --> {stamp(n * 3000 + 2000)}\n{text}\n"
        for n, text in enumerate(texts, start=1)
    )


def _project(app) -> str:
    with execution_actor_scope(HostActor("pandrator-cli")):
        return (
            app.extension["services"]
            .sessions.create(
                "Film", workflow_kind="subtitles", source_language="en", target_language="de"
            )
            .id
        )


class _Film:
    def __init__(self, app) -> None:
        self.runtime = app.runtime
        self.session_id = _project(app)
        self.keys = 0

    def key(self) -> str:
        self.keys += 1
        return f"film:{self.keys:06d}"

    def load(self, texts: list[str], stage: str = "transcription", revision: int = 0) -> Any:
        return tools.import_subtitles(
            self.runtime,
            ImportSubtitlesInput(
                session_id=self.session_id,
                stage=stage,
                expected_revision=revision,
                srt_content=_srt(texts),
                idempotency_key=self.key(),
            ),
        )

    def preview(self, **more: Any) -> dict[str, Any]:
        return tools.preview_subtitles(
            self.runtime, PreviewSubtitlesInput(session_id=self.session_id, **more)
        )

    def replace(self, search: str, replacement: str, **more: Any) -> Any:
        values = {
            "session_id": self.session_id,
            "stage": "transcription",
            "expected_revision": 1,
            "search_text": search,
            "replacement_text": replacement,
            "dry_run": True,
            "idempotency_key": self.key(),
            **more,
        }
        return tools.replace_subtitle_text(self.runtime, ReplaceSubtitleTextInput(**values))

    def patch(self, cues: list[dict[str, Any]], revision: int = 1, **more: Any) -> Any:
        return tools.patch_subtitle_cues(
            self.runtime,
            PatchSubtitleCuesInput(
                session_id=self.session_id,
                stage=more.pop("stage", "transcription"),
                expected_revision=revision,
                cues=cues,
                idempotency_key=more.pop("key", self.key()),
            ),
        )


def test_three_long_stages_are_previewed_replaced_and_patched(cut_off, capsys) -> None:
    film = _Film(cut_off)
    lines = [f"The tide comes in over the flat sands, number {n}." for n in range(5000)]
    for stage in ("transcription", "correction", "translation"):
        film.load(lines, stage)

    client = cut_off.runtime.application
    measured = {}
    for name, options in (("before", {}), ("after", {"stage": "correction", "rows": False})):
        started = time.perf_counter()
        try:
            payload = client.get_subtitles(film.session_id, **options)
            size: Any = len(json.dumps(payload, separators=(",", ":")))
        except PandratorMcpError as error:
            size = error.code
        measured[name] = (size, round(time.perf_counter() - started, 2))
    review = cut_off.extension["services"].subtitle_review
    with execution_actor_scope(HostActor("pandrator-cli")):
        for name, options in (
            ("server before", {}),
            ("server after", {"stage": "correction", "rows": False}),
        ):
            started = time.perf_counter()
            body = review.documents(film.session_id, **options)
            measured[name] = (
                len(json.dumps(body, separators=(",", ":"))),
                round(time.perf_counter() - started, 2),
            )
    with capsys.disabled():
        print("\nSUBTITLES", measured)

    def small(value: Any) -> None:
        dumped = value if isinstance(value, dict) else value.model_dump(mode="json")
        assert len(json.dumps(dumped, default=str)) < LIMIT_BYTES

    shown = film.preview()
    assert shown["stage"] == "translation" and shown["total_cues"] == 5000
    small(shown)
    dry = film.replace("tide", "flood", stage="correction")
    assert dry.result["modified_count"] == 5000 and len(dry.result["changes"]) == 20
    assert dry.result["changed_ordinals"] == "1-5000"
    with capsys.disabled():
        print("SUBTITLE ANSWER", len(json.dumps(dry.result, separators=(",", ":"))))
    small(dry.result)
    done = film.replace("number 7", "number seven", stage="correction", dry_run=False)
    assert done.result["modified_count"] == 1
    small(done.result)
    patched = film.patch([{"ordinal": 2, "text": "Changed."}], 2, stage="correction")
    small(patched.result)


def test_only_the_asked_stage_is_read(cut_off, monkeypatch) -> None:
    film = _Film(cut_off)
    film.load(["One.", "Two."])
    film.load(["Eins."], "correction")
    review = cut_off.extension["services"].subtitle_review
    read: list[str] = []
    original = type(review)._payload
    monkeypatch.setattr(
        type(review),
        "_payload",
        staticmethod(lambda segment: read.append(segment.text) or original(segment)),
    )
    client = cut_off.runtime.application
    payload = client.get_subtitles(film.session_id, stage="correction", rows=False)
    assert read == ["Eins."] and "rows" not in payload
    assert payload["available_stages"] == ["transcription", "correction"]
    whole = client.get_subtitles(film.session_id)
    assert list(whole) == ["rows", "session_id", "stages"] or list(whole) == [
        "session_id",
        "stages",
        "rows",
    ]
    assert set(whole["stages"]) == {"transcription", "correction"}
    with pytest.raises(PandratorMcpError, match="transcription, correction, translation"):
        client.get_subtitles(film.session_id, stage="dubbing")


def test_a_missing_stage_is_refused_and_a_range_is_paged(cut_off) -> None:
    film = _Film(cut_off)
    film.load([f"Line {n}." for n in range(1, 8)])
    with pytest.raises(PandratorMcpError, match="Stages with subtitles: transcription"):
        film.preview(stage="translation")
    page = film.preview(start_ordinal=2, limit=3)
    assert [cue["ordinal"] for cue in page["cues"]] == [2, 3, 4]
    assert page["next_start_ordinal"] == 5
    last = film.preview(start_ordinal=5, limit=3)
    assert [cue["ordinal"] for cue in last["cues"]] == [5, 6, 7]
    assert "next_start_ordinal" not in last


def test_plain_text_is_found_and_written_as_typed(cut_off) -> None:
    film = _Film(cut_off)
    film.load(
        [
            "A third Dr. Who book.",
            "He writes C++ daily.",
            "これは東京の地図です。",
            "Save it to the folder.",
            "Break here.",
            "Drama and concatenate.",
        ]
    )

    def changed(search: str, replacement: str, **more: Any) -> list[str]:
        outcome = film.replace(search, replacement, **more)
        return [change["after"] for change in outcome.result["changes"]]

    assert changed("Dr.", "Doctor") == ["A third Doctor Who book."]
    assert changed("C++", "Rust") == ["He writes Rust daily."]
    japanese = film.replace("東京", "京都")
    assert japanese.result["modified_count"] == 1
    assert [w.code for w in japanese.warnings] == ["whole_word_not_applied"]
    assert changed("folder", r"C:\Users\new") == [r"Save it to the C:\Users\new."]
    assert changed("here", r"a\nb", match_case=True) == [r"Break a\nb."]
    # A whole word stays a whole word.
    assert film.replace("cat", "dog").result["modified_count"] == 0
    for search, replacement in ((r"(here)", r"\9"), (r"(here)", r"\g<none>"), (r"(", "x")):
        with pytest.raises(PandratorMcpError) as refused:
            film.replace(search, replacement, is_regex=True)
        assert refused.value.code == "validation_error"


def test_the_same_call_again_says_it_may_have_been_applied(cut_off) -> None:
    film = _Film(cut_off)
    film.load(["The cat sat."])
    film.patch([{"ordinal": 1, "text": "The cats sat."}], 1, key="patch:0000001")
    with pytest.raises(PandratorMcpError, match="may already have been applied") as moved:
        film.patch([{"ordinal": 1, "text": "The cats sat."}], 1, key="patch:0000001")
    action = moved.value.next_actions[0]
    assert action.tool == "pandrator_preview_subtitles"
    shown = tools.preview_subtitles(film.runtime, PreviewSubtitlesInput(**action.arguments))
    assert shown["cues"][0]["text"] == "The cats sat."


def test_a_file_replaces_an_edited_document_and_the_old_one_stays(cut_off) -> None:
    film = _Film(cut_off)
    film.load(["Welcome.", "We begin."])
    film.patch([{"ordinal": 1, "text": "Welcome, all.", "speaker": "Ann"}], 1)
    # A doubt and its note, as the pages save them.
    client = cut_off.runtime.application
    marked = client.get_subtitles(film.session_id, stage="transcription")
    source = client.get_subtitle_catalog(film.session_id)["items"][0]
    rows = marked["stages"]["transcription"]["segments"]
    client.save_subtitle_review(
        film.session_id,
        "transcription",
        expected_revision=2,
        source_artifact_id=source["artifact_id"],
        idempotency_key="film:doubt:0001",
        segments=[
            {
                "id": row["id"],
                "start_ms": row["start_ms"],
                "end_ms": row["end_ms"],
                "text": row["text"],
                "speaker": row["speaker"],
                **(
                    {"review_state": "uncertain", "review_note": "Check the name."}
                    if row is rows[0]
                    else {}
                ),
            }
            for row in rows
        ],
    )
    old = film.preview(stage="transcription")
    assert old["cues"][0]["review_state"] == "uncertain"
    translated = film.load(["Willkommen.", "Wir beginnen."], "translation")

    imported = film.load(["Welcome.", "A moment.", "We begin."], revision=3)
    assert imported.result["revision"] == 4 and imported.result["imported_cues"] == 3
    assert "translation" in imported.result["out_of_date"], translated.result
    new = film.preview(stage="transcription")
    assert [cue["text"] for cue in new["cues"]] == ["Welcome.", "A moment.", "We begin."]
    # What hung on the replaced captions is not carried over.
    assert [cue["speaker"] for cue in new["cues"]] == [None, None, None]
    assert {cue.get("review_state") or "clear" for cue in new["cues"]} == {"clear"}
    assert not any(cue.get("review_note") for cue in new["cues"])
    # The new document takes edits as a first import does, and a translation
    # can be made from it.
    edited = film.patch([{"ordinal": 2, "text": "One moment."}], 4)
    redone = tools.import_subtitles(
        film.runtime,
        ImportSubtitlesInput(
            session_id=film.session_id,
            stage="translation",
            expected_revision=1,
            srt_content=_srt(["Willkommen.", "Einen Moment.", "Wir beginnen."]),
            translation_of_artifact_id=edited.result["artifact_id"],
            idempotency_key="film:translation:0002",
        ),
    )
    assert redone.result["revision"] == 2

    catalog = client.get_subtitle_catalog(film.session_id)["items"]
    earlier = next(
        item
        for item in catalog
        if item["stage"] == "transcription" and item["revision"] == old["revision"]
    )
    kept = client.review_subtitles(film.session_id, artifact_ids=[earlier["artifact_id"]])
    assert [cue["text"] for cue in kept["columns"][0]["segments"]] == ["Welcome, all.", "We begin."]

    async def choose() -> None:
        async with Client(
            build_server(cut_off.runtime), mode="auto", raise_exceptions=False
        ) as mcp:
            _failed, manifest = _parse(
                await mcp.call_tool(
                    "pandrator_get_workflow_inputs", {"session_id": film.session_id}
                ),
                "pandrator_get_workflow_inputs",
            )
            consumer = manifest["result"]["consumers"]["translation"]
            failed, chosen = _parse(
                await mcp.call_tool(
                    "pandrator_select_workflow_input",
                    {
                        "session_id": film.session_id,
                        "consumer": "translation",
                        "role": "source",
                        "artifact_id": earlier["artifact_id"],
                        "expected_outcome_revision": manifest["result"]["outcome_revision"],
                        "expected_selection_revision": consumer["producer_selection_revision"],
                        "expected_translation_settings_revision": manifest["result"][
                            "translation_settings_revision"
                        ],
                        "idempotency_key": "film:choose:0001",
                    },
                ),
                "pandrator_select_workflow_input",
            )
            assert not failed, (chosen, manifest)

    asyncio.run(choose())


def test_an_older_app_that_answers_with_everything_still_works() -> None:
    segments = [{"ordinal": 0, "start_ms": 0, "end_ms": 1000, "text": "Hello."}]

    class Older:
        def get_subtitles(self, _session_id, **_ignored):
            return {
                "stages": {
                    "transcription": {"revision": 1, "segments": segments},
                    "correction": {"revision": 2, "segments": segments},
                },
                "rows": [],
            }

    runtime = SimpleNamespace(require_application=lambda: Older())
    shown = tools.preview_subtitles(runtime, PreviewSubtitlesInput(session_id="s"))
    assert shown["stage"] == "correction" and shown["revision"] == 2
    with pytest.raises(PandratorMcpError, match="transcription, correction"):
        tools.preview_subtitles(runtime, PreviewSubtitlesInput(session_id="s", stage="translation"))


def test_an_import_still_reaches_an_app_that_does_not_know_the_new_field(
    cut_off, monkeypatch
) -> None:
    film = _Film(cut_off)
    film.load(["One.", "Two."])
    client = cut_off.runtime.application
    # How a server names a field it does not know.
    with pytest.raises(PandratorMcpError, match="no_such_field") as refused:
        client._request_json(
            f"/api/v1/sessions/{film.session_id}/subtitles/transcription/review",
            method="POST",
            body={"expected_revision": 1, "segments": [], "no_such_field": True},
        )
    assert refused.value.code == "validation_error"
    save = client.save_subtitle_review
    sent: list[bool] = []

    def older(*args: Any, replace_document: bool = False, **more: Any) -> Any:
        sent.append(replace_document)
        if replace_document:
            raise PandratorMcpError(
                "validation_error", "replace_document: Extra inputs are not permitted"
            )
        return save(*args, **more)

    monkeypatch.setattr(client, "save_subtitle_review", older)
    imported = film.load(["One, again.", "Two."], revision=1)
    assert imported.result["revision"] == 2 and sent == [True, False]


@pytest.mark.parametrize(
    ("term", "text", "found"),
    [
        ("_", "foo_bar", 0),
        ("_", "a _ b", 1),
        ("foo", "foo_bar and foo", 1),
        ("foo_bar", "foo_bar, foo_bars, a_foo_bar", 1),
        ("Dr.", "Dr. Who, MrDr. Who", 1),
        ("C++", "C++ and ABC++", 1),
        ("café", "café, cafés, décafé", 1),
        ("cafe", "cafe\u0301 is one word", 0),
        ("cafe\u0301", "cafe\u0301 and cafe\u0301s", 1),
    ],
)
def test_a_whole_word_ends_where_a_word_ends(term, text, found) -> None:
    pattern, unspaced = _word_pattern(term, match_case=True, whole_word=True)
    assert (len(pattern.findall(text)), unspaced) == (found, False)


def test_a_chinese_word_is_found_inside_its_sentence() -> None:
    pattern, unspaced = _word_pattern("北京", match_case=False, whole_word=True)
    assert (pattern.findall("我在北京大学"), unspaced) == (["北京"], True)
