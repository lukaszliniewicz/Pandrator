"""A text preparation that waits for its sentence model says so, and can be cancelled."""

from __future__ import annotations

import concurrent.futures
import threading
import time
from pathlib import Path

import huggingface_hub
import pytest

from pandrator.logic import nemo_normalizer, sentence_segmenter, text_preprocessor
from pandrator.logic import sentence_segmenter_assets as assets
from pandrator.logic.model_acquisition import model_acquisition_scope
from pandrator.logic.preparation_control import (
    PreparationStopped,
    preparation_control,
)
from pandrator.web.artifacts.artifacts import ArtifactService
from pandrator.web.db.database import Database
from pandrator.web.jobs.jobs import JobQueue, Worker
from pandrator.web.sessions.sessions import SessionService
from pandrator.web.workflow.workflow_handlers import WorkflowHandlers
from pandrator.web.workflow.workflow_source import segment_narration
from tests.web_test_support import prepare_web_test_data_root


@pytest.fixture
def slow_download(monkeypatch, tmp_path):
    """A model download that stands at 100 of 556 MB until the test ends."""
    started, finish = threading.Event(), threading.Event()

    def download(*, tqdm_class, **_kwargs):
        bar = tqdm_class(total=556_000_000, initial=0)
        bar.update(100_000_000)
        started.set()
        finish.wait(120)
        return str(tmp_path / "model.onnx")

    monkeypatch.setattr(huggingface_hub, "hf_hub_download", download)
    monkeypatch.setattr(assets, "try_to_load_from_cache", lambda **_kwargs: None)
    monkeypatch.setattr(sentence_segmenter, "_SEGMENTER", None)
    monkeypatch.setattr(sentence_segmenter, "_SEGMENTER_FAILED_AT", None)
    monkeypatch.setattr(sentence_segmenter, "_ONNX_RUNTIME_IMPORT_ERROR", None)
    yield started
    finish.set()


def test_cancelling_a_preparation_does_not_wait_for_the_model(tmp_path, slow_download):
    paths = prepare_web_test_data_root(tmp_path / "data")
    database = Database(paths.database)
    try:
        session = SessionService(database).create("Slow line", source_language="en")
        folder = paths.sessions / session.storage_key
        folder.mkdir(parents=True, exist_ok=True)
        text = folder / "cleaned.txt"
        text.write_text("The first sentence. The second one.", encoding="utf-8")
        source = ArtifactService(database, paths).register(
            text, kind="text", role="clean_text", session_id=session.id
        )
        queue = JobQueue(database)
        prepare = WorkflowHandlers(database, paths).prepare_text

        def may_download(*arguments):
            with model_acquisition_scope(lambda: None):
                return prepare(*arguments)

        worker = Worker(queue, "test-worker", {"text.prepare": may_download})
        job = queue.enqueue(
            "text.prepare",
            {
                "session_id": session.id,
                "source_artifact_id": source.id,
                "settings": {"enable_nemo_normalization": False},
            },
            session_id=session.id,
        )
        running = threading.Thread(target=worker.run_once, daemon=True)
        running.start()
        assert slow_download.wait(20), (queue.get(job.id).status, queue.get(job.id).error_message)
        deadline = time.monotonic() + 10
        while "of 556 MB" not in str(queue.get(job.id).progress_detail):
            assert time.monotonic() < deadline, queue.get(job.id).progress_detail
            time.sleep(0.05)

        queue.request_cancel(job.id)
        running.join(30)

        assert not running.is_alive()
        assert queue.get(job.id).status == "canceled"
    finally:
        database.dispose()


def test_progress_moves_with_the_text(monkeypatch, tmp_path):
    class Segmenter:
        def split(self, paragraph, **_options):
            return [paragraph]

    monkeypatch.setattr(sentence_segmenter, "_SEGMENTER", Segmenter())
    reached: list[float] = []
    segment_narration(
        text="\n\n".join(f"Paragraph number {number} is here." for number in range(400)),
        source_path=tmp_path / "book.txt",
        settings={"enable_nemo_normalization": False},
        captured_tts={},
        budget={"target_chars": 350},
        source_language="en",
        workflow_kind="audiobook",
        supplied_markup=False,
        characters=None,
        text_pipeline_cache_path=tmp_path / "cache.sqlite3",
        progress_callback=lambda value, _message=None: reached.append(value),
    )
    between = [value for value in reached if 0.2 < value < 0.9]
    assert between == sorted(between)
    # A remaining time is worked out from this, so it must not stand still.
    assert 50 <= len(between) <= 100


def test_a_long_text_stops_between_paragraphs(monkeypatch):
    asked: list[str] = []

    class Segmenter:
        def split(self, paragraph, **_options):
            asked.append(paragraph)
            return [paragraph]

    monkeypatch.setattr(sentence_segmenter, "_SEGMENTER", Segmenter())
    with (
        preparation_control(lambda: len(asked) >= 2),
        pytest.raises(PreparationStopped),
    ):
        sentence_segmenter.split_text("One.\n\nTwo.\n\nThree.\n\nFour.")
    assert asked == ["One.", "Two."]


def test_normalising_stops_between_paragraphs(monkeypatch):
    asked: list[str] = []

    class Normalizer:
        def normalize(self, core, **_options):
            asked.append(core)
            return core

    monkeypatch.setattr(nemo_normalizer, "_get_normalizer", lambda *_args: Normalizer())
    with (
        preparation_control(lambda: len(asked) >= 2),
        pytest.raises(PreparationStopped),
    ):
        nemo_normalizer.normalize_text_for_tts("One.\n\nTwo.\n\nThree.\n\nFour.", "en")
    assert asked == ["One.", "Two."]


def test_a_model_downloaded_before_the_folder_moved_is_still_found(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(huggingface_hub.constants, "HF_HUB_CACHE", str(tmp_path / "new"))
    commit = "a" * 40
    repository = tmp_path / ".cache/huggingface/hub/models--segment-any-text--sat-12l-sm"
    model = repository / "snapshots" / commit / "model_optimized.onnx"
    model.parent.mkdir(parents=True)
    model.write_bytes(b"model")
    (repository / "refs").mkdir()
    (repository / "refs" / "main").write_text(commit)

    found = assets.try_to_load_from_cache(
        repo_id="segment-any-text/sat-12l-sm", filename="model_optimized.onnx"
    )

    assert Path(str(found)) == model
    assert (
        assets.try_to_load_from_cache(repo_id="segment-any-text/sat-12l-sm", filename="other.json")
        is None
    )


def test_a_model_fetched_by_its_commit_is_found_without_a_branch_name(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(huggingface_hub.constants, "HF_HUB_CACHE", str(tmp_path / "new"))
    commit = assets._COMMITS["segment-any-text/sat-12l-sm"]
    model = (
        tmp_path
        / "new/models--segment-any-text--sat-12l-sm/snapshots"
        / commit
        / "model_optimized.onnx"
    )
    model.parent.mkdir(parents=True)
    model.write_bytes(b"model")

    found = assets.try_to_load_from_cache(
        repo_id="segment-any-text/sat-12l-sm", filename="model_optimized.onnx"
    )

    assert Path(str(found)) == model


def test_a_cancelled_normalisation_does_not_wait_for_its_processes(monkeypatch):
    ended: list[bool] = []

    class Pool:
        def __init__(self, **_options):
            pass

        def submit(self, *_args):
            return concurrent.futures.Future()  # Never answers.

        def shutdown(self, *, wait, cancel_futures):
            ended.append(wait)

    monkeypatch.setattr(nemo_normalizer.concurrent.futures, "ProcessPoolExecutor", Pool)
    started = time.monotonic()
    with (
        preparation_control(lambda: time.monotonic() - started > 0.2),
        pytest.raises(PreparationStopped),
    ):
        nemo_normalizer._answers_in_workers("en", ["One.", "Two."], 2)
    assert time.monotonic() - started < 10
    assert ended == [False]


def test_an_empty_passage_can_be_reported_too():
    said: list[object] = []
    with preparation_control(lambda: False, lambda *values: said.append(values)):
        assert text_preprocessor._process_audiobook_chunk("", {"language": "en"}) == []
