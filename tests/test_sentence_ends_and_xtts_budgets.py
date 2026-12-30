"""Shared sentence ends, XTTS per-language budgets and inferred 'auto' language."""

from __future__ import annotations

import math
import time
from types import SimpleNamespace

import pytest

from pandrator.logic.audio_cpp_segmentation import XTTS_CHARACTER_LIMITS
from pandrator.logic.audiobook_chunking import audiobook_chunk_budget
from pandrator.logic.dubbing.natural_boundaries import natural_split_candidates
from pandrator.logic.sentence_ends import AFTER_SENTENCE_RE, SENTENCE_ENDS
from pandrator.logic.text_preprocessor import (
    _ensure_line_terminal_punctuation,
    _join_chapter_titles,
    strip_latin_accents,
)
from pandrator.web.generation.generation_review import resolve_split_boundary


def test_native_sentence_ends_never_get_a_second_full_stop():
    cases = [
        ("hi", "वह घर गया।"),
        ("ar", "هل أنت بخير؟"),
        ("ur", "وہ گھر گیا۔"),
        ("hy", "Նա տուն գնաց։"),
        ("am", "ወደ ቤት ሄደ።"),
        ("my", "သူက အိမ်သို့ သွားသည်။"),
        ("km", "គាត់បានទៅផ្ទះ។"),
        ("el", "Είσαι καλά;"),
    ]
    for language, sentence in cases:
        assert _ensure_line_terminal_punctuation(sentence, language) == sentence
        assert _join_chapter_titles([sentence]) == sentence
    for mark in ("।", "॥", "؟", "۔", "։", "።", "။", "។"):
        assert mark in SENTENCE_ENDS


def test_prepare_text_keeps_hindi_and_arabic_sentences_whole():
    from unittest.mock import patch

    from pandrator.logic.text_preprocessor import preprocess_text

    settings = {
        "audiobook_preparation": True,
        "enable_nemo_normalization": False,
        "enable_sentence_appending": False,
        "audiobook_dialogue_flow": "off",
        "max_sentence_length": 400,
        "tts_service": "XTTS",
    }
    hindi = "वह घर गया। " * 12
    arabic = "هل أنت بخير؟ " * 12
    with patch(
        "pandrator.logic.text_preprocessor.sentence_segmenter.split_text", return_value=None
    ):
        hindi_rows = preprocess_text(hindi.strip(), {**settings, "language": "hi"})
        arabic_rows = preprocess_text(arabic.strip(), {**settings, "language": "ar"})
    assert all("।." not in row["original_sentence"] for row in hindi_rows)
    assert all(
        "؟." not in row["original_sentence"] and "۔." not in row["original_sentence"]
        for row in arabic_rows
    )
    assert "".join(row["original_sentence"] for row in hindi_rows) == hindi.strip()
    assert "".join(row["original_sentence"] for row in arabic_rows) == arabic.strip()


def test_remove_diacritics_keeps_other_scripts_and_maps_non_decomposing_letters():
    assert strip_latin_accents("Zażółć gęślą jaźń") == "Zazolc gesla jazn"
    assert (
        strip_latin_accents("Łódź, Søren, Đorđe, Straße, æœ") == "Lodz, Soren, Dorde, Strasse, aeoe"
    )
    assert strip_latin_accents("Москва — столица.") == "Москва — столица."
    assert strip_latin_accents("वह घर गया।") == "वह घर गया।"


def test_after_sentence_finds_full_width_ends_without_whitespace():
    japanese = SimpleNamespace(
        text="今日は雨です。明日は晴れです。午後は風が吹きます。", optimized_text=None
    )
    assert resolve_split_boundary(japanese, {"after_sentence": 1}, text_layer="display") == 7
    assert resolve_split_boundary(japanese, {"after_sentence": 2}, text_layer="display") == 15
    chinese = SimpleNamespace(text="今天下雨。明天晴天。", optimized_text=None)
    assert resolve_split_boundary(chinese, {"after_sentence": 1}, text_layer="display") == 5
    english = SimpleNamespace(text="One. Two.", optimized_text=None)
    assert resolve_split_boundary(english, {"after_sentence": 1}, text_layer="display") == 4
    assert len(list(AFTER_SENTENCE_RE.finditer(japanese.text))) == 3


@pytest.mark.parametrize(
    ("text", "ends"),
    [
        # A full-width decimal point is no sentence end.
        ("金額は３．１４です。次です。", [10, 14]),
        # An opening quote stays with the sentence it opens.
        ("今日は雨です。「明日は晴れです。」", [7, 17]),
        ("他来了。《书》很好。", [4, 10]),
    ],
)
def test_full_width_numbers_and_opening_quotes_are_not_split(text, ends):
    assert [match.end() for match in AFTER_SENTENCE_RE.finditer(text)] == ends
    assert [end for end, _ in natural_split_candidates(text)] == ends


def test_after_sentence_counts_a_run_of_marks_as_one_ending():
    cases = [
        ("本当？！そうだ。", ["？！", "。"]),
        ("え？？？なに。", ["？？？", "。"]),
        ("هل هذا صحيح؟! نعم.", ["؟!", "."]),
        ("。。。次。", ["。。。", "。"]),
        ("What?! Yes.", ["?!", "."]),
        ("Wait... no.", ["...", "."]),
        ("3.5 and v2.0 end.", ["."]),
        ("「行く。」と言った。", ["。」", "。"]),
    ]
    for text, expected in cases:
        assert [match.group(0) for match in AFTER_SENTENCE_RE.finditer(text)] == expected, text
    from pandrator.web.generation.generation_review import resolve_split_boundary

    japanese = SimpleNamespace(text="本当？！そうだ。", optimized_text=None)
    assert resolve_split_boundary(japanese, {"after_sentence": 1}, text_layer="display") == 4


def test_xtts_budget_changes_only_for_the_six_limited_languages():
    changed = {"ja", "zh", "ko", "ru", "ar", "hi"}
    direct = {"service": "XTTS"}
    audio_cpp = {
        "service": "audio_cpp",
        "model": "m",
        "model_catalog": [{"id": "m", "family": "xtts_v2"}],
    }
    for tts, old in ((direct, 200), (audio_cpp, 230)):
        for language, table_limit in XTTS_CHARACTER_LIMITS.items():
            new = audiobook_chunk_budget({"audiobook_chunking": "model"}, tts, language)[
                "target_chars"
            ]
            if language in changed:
                assert new == math.floor(table_limit * 0.9), (tts["service"], language, new)
                assert new < old
            else:
                assert new == old, (tts["service"], language, new)


def test_auto_language_recording_keeps_a_prepared_korean_plan_current():
    from pandrator.web.plans.speech_plan_state import (
        INFERRED_LANGUAGE_KEY,
        PREPARATION_SETTINGS_KEY,
        changed_preparation_settings,
        narration_preparation_settings,
    )

    tts = {"service": "XTTS"}
    settings = {"audiobook_chunking": "model", "_audiobook_tts_settings": tts}
    inferred = "ko"
    budget = audiobook_chunk_budget(settings, tts, inferred)
    stored = narration_preparation_settings(settings, tts, budget, inferred, "audiobook")
    existing = SimpleNamespace(
        metadata_json={
            PREPARATION_SETTINGS_KEY: stored,
            INFERRED_LANGUAGE_KEY: inferred,
        }
    )
    record = SimpleNamespace(source_language="auto", workflow_kind="audiobook")
    session = SimpleNamespace(get=lambda _model, _key: record)
    assert changed_preparation_settings(session, "s", settings, existing) == []


def test_auto_language_is_inferred_once_at_preparation(tmp_path, monkeypatch):
    import re
    import threading

    from pandrator.web.artifacts.artifacts import ArtifactService
    from pandrator.web.db.database import Database
    from pandrator.web.db.models import Artifact
    from pandrator.web.jobs.jobs import JobQueue
    from pandrator.web.plans.speech_plan_state import (
        INFERRED_LANGUAGE_KEY,
        PREPARATION_SETTINGS_KEY,
        changed_preparation_settings,
        prepare_text_settings,
    )
    from pandrator.web.sessions.sessions import SessionService
    from pandrator.web.settings.workspace_settings import WorkspaceSettingsService
    from pandrator.web.workflow.workflow_handlers import WorkflowHandlers
    from pandrator.web.workflow.workflows import WorkflowService
    from tests.web_test_support import prepare_web_test_data_root

    monkeypatch.setattr(
        "pandrator.logic.sentence_segmenter.split_text",
        lambda text, *_args, **_kwargs: re.split(r"(?<=[.!?。])\s*", text),
    )
    paths = prepare_web_test_data_root(tmp_path)
    database = Database(paths.database)
    try:
        record = SessionService(database).create(
            "Korean auto", workflow_kind="audiobook", source_language="auto"
        )
        settings = WorkspaceSettingsService(database)
        settings.update(
            record.id,
            "text",
            0,
            {"enable_nemo_normalization": False, "audiobook_chunking": "model"},
        )
        settings.update(record.id, "tts", 0, {"service": "XTTS"})
        directory = paths.sessions / record.storage_key
        directory.mkdir(parents=True, exist_ok=True)
        source_path = directory / "clean.txt"
        source_path.write_text("오늘은 비가 옵니다. 내일은 맑겠습니다. " * 10, encoding="utf-8")
        ArtifactService(database, paths).register(
            source_path, kind="text", role="clean_text", session_id=record.id
        )
        workflows = WorkflowService(database, JobQueue(database))
        handlers = WorkflowHandlers(database, paths)
        payload = workflows.resolve_stage(record.id, "prepare_text").payload
        result = handlers.prepare_text(payload, lambda *_: None, threading.Event())
        with database.session() as session:
            prepared = session.get(Artifact, result["artifact_id"])
            assert prepared.metadata_json[INFERRED_LANGUAGE_KEY] == "ko"
            assert prepared.metadata_json["segmentation"]["budget"]["target_chars"] == 85
            assert prepared.metadata_json[PREPARATION_SETTINGS_KEY]["language"] == "ko"
            resolved, _digest = settings.resolve_in_session(
                session, record.id, ["text", "audio", "tts"]
            )
            assert (
                changed_preparation_settings(
                    session,
                    record.id,
                    prepare_text_settings(resolved),
                    prepared,
                    language="auto",
                    workflow_kind="audiobook",
                )
                == []
            )
    finally:
        database.dispose()


def test_a_row_of_dots_in_a_table_of_contents_is_read_at_once():
    text = f"Chapter 1 {'.' * 200_000}5. The End? “Really？！” Yes."
    started = time.perf_counter()
    endings = [match.group() for match in AFTER_SENTENCE_RE.finditer(text)]
    assert endings == [".", "?", "？！”", "."]
    assert time.perf_counter() - started < 5
