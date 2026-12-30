"""Pure routing and bounded detector tests; no model acquisition or inference."""

import json
import subprocess
import sys
import threading
import time
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from pandrator.logic.cancellable_process import ProcessCancelled
from pandrator.logic.dubbing import crispasr, transcription
from pandrator.logic.dubbing import stt_language_detection as detection
from pandrator.logic.dubbing.stt_backends import CrispASRRuntimeStatus, normalize_stt_backend
from pandrator.logic.dubbing.stt_routing import STTRoutingError, resolve_stt_route
from pandrator.web.jobs.stt_resources import stt_resource_keys

READY = {
    key: {"installed": True, "version": "0.8.40", "cached": False}
    for key in ("parakeet", "qwen3", "whisper")
}
RUNTIME = CrispASRRuntimeStatus(True, "fake-crispasr", "0.8.40", ("cpu",), "ready")


@pytest.mark.parametrize(
    "language,engine,alignment",
    [
        ("en", "parakeet", "native"),
        ("pl", "parakeet", "native"),
        ("ja", "qwen3", "qwen3_forced_aligner"),
        ("zh", "qwen3", "qwen3_forced_aligner"),
        ("ar", "whisper", "dtw"),
        ("th", "whisper", "dtw"),
    ],
)
def test_timed_auto_language_order(language, engine, alignment):
    route = resolve_stt_route(
        {"stt_engine": "auto", "stt_language": language}, runtime_statuses=READY
    )
    assert (route.engine, route.alignment_route) == (engine, alignment)
    assert route.require_word_timestamps


@pytest.mark.parametrize("language", ["ar", "th"])
def test_untimed_qwen_has_full_recognizer_coverage(language):
    route = resolve_stt_route(
        {"stt_engine": "auto", "stt_language": language},
        runtime_statuses=READY,
        require_word_timestamps=False,
    )
    assert (route.engine, route.alignment_route) == ("qwen3", "none")


@pytest.mark.parametrize(
    "qwen", [None, {"installed": False}, {"installed": True, "version": "0.8.35"}]
)
def test_missing_or_old_qwen_falls_to_whisper(qwen):
    statuses = {**READY, "qwen3": qwen}
    route = resolve_stt_route(
        {"stt_engine": "auto", "stt_language": "ja"}, runtime_statuses=statuses
    )
    assert route.engine == "whisper"
    assert "qwen_runtime_unavailable" in route.fallback_reason


@pytest.mark.parametrize(
    "confidence,reason",
    [(0.69, "low_confidence"), (None, "invalid_confidence"), (float("nan"), "invalid_confidence")],
)
def test_detection_confidence_is_conservative(confidence, reason):
    route = resolve_stt_route(
        {"stt_engine": "auto"},
        resolved_language="en",
        language_source="detected",
        confidence=confidence,
        runtime_statuses=READY,
    )
    assert (route.engine, route.resolved_language) == ("whisper", "auto")
    assert reason in route.fallback_reason


def test_parakeet_routes_without_a_language_and_records_the_reason():
    failed = resolve_stt_route(
        {"stt_engine": "parakeet"},
        resolved_language="auto",
        language_source="unresolved",
        detection_reason="language_detection_failed:RuntimeError:boom",
    )
    assert (failed.engine, failed.resolved_language) == ("parakeet", "auto")
    assert failed.fallback_reason == "language_detection_failed:RuntimeError:boom"

    low = resolve_stt_route(
        {"stt_engine": "parakeet"},
        resolved_language="en",
        language_source="detected",
        confidence=0.5,
    )
    assert (low.engine, low.resolved_language) == ("parakeet", "auto")
    assert low.fallback_reason == "language_detection_low_confidence"

    bare = resolve_stt_route({"stt_engine": "parakeet"}, resolved_language="auto")
    assert bare.fallback_reason == "source_language_unresolved"


def test_qwen3_still_refuses_an_unresolved_language():
    with pytest.raises(STTRoutingError, match="qwen3 needs a validated source language"):
        resolve_stt_route({"stt_engine": "qwen3"}, resolved_language="auto")


def test_detector_failure_and_unknown_language_do_not_need_tiny_for_fallback():
    route = resolve_stt_route(
        {"stt_engine": "auto"}, detection_reason="tiny_unavailable", runtime_statuses=READY
    )
    assert route.engine == "whisper"
    route = resolve_stt_route(
        {"stt_engine": "auto", "stt_language": "unknown"}, runtime_statuses=READY
    )
    assert route.resolved_language == "auto"
    with pytest.raises(STTRoutingError, match="explicit source language"):
        resolve_stt_route({"stt_engine": "auto"}, runtime_statuses={})


@pytest.mark.parametrize(
    "engine", ["whisper", "parakeet", "qwen3", "moss", "azure_mai_transcribe_2"]
)
def test_explicit_choice_ignores_other_engines_availability(engine):
    route = resolve_stt_route({"stt_engine": engine, "stt_language": "en"}, runtime_statuses={})
    assert route.engine == engine
    assert route.fallback_reason == ""


def test_explicit_quantization_is_strict_only_for_marked_requests():
    legacy = resolve_stt_route(
        {
            "stt_engine": "whisper",
            "stt_language": "en",
            "stt_model_quantization": "q8_0",
        },
        runtime_statuses={},
    )
    assert legacy.model == "ggml-large-v3.bin"

    valid = resolve_stt_route(
        {
            "stt_engine": "whisper",
            "stt_language": "en",
            "stt_model_quantization": "q5",
            "_strict_stt_model_quantization": True,
        },
        runtime_statuses={},
    )
    assert valid.model == "ggml-large-v3-q5_0.bin"

    with pytest.raises(STTRoutingError, match="whisper.*f16, q5_0"):
        resolve_stt_route(
            {
                "stt_engine": "auto",
                "stt_language": "en",
                "stt_model_quantization": "q8_0",
                "_strict_stt_model_quantization": True,
            },
            runtime_statuses={
                "whisper": {"installed": True, "version": "0.8.40"},
                "parakeet": {"installed": False},
                "qwen3": {"installed": False, "version": "0.8.40"},
            },
        )


def test_regional_tag_preserved_in_route_and_copy_is_detached():
    settings = {"stt_engine": "automatic", "stt_language": "pt-BR"}
    route = resolve_stt_route(settings, runtime_statuses=READY)
    settings["stt_language"] = "ja"
    metadata = route.as_dict()
    metadata["runtime_requirements"].append("changed")
    assert route.requested_language == "pt-BR"
    assert route.resolved_language == "pt"
    assert "changed" not in route.runtime_requirements
    assert normalize_stt_backend("parakeet_preferred") == "auto"
    assert normalize_stt_backend(None) == "whisper"


@pytest.mark.parametrize(
    "output",
    [
        "",
        "whisper_full_with_state: auto-detected language: xx (p = 0.99)",
        "whisper_full_with_state: auto-detected language: en (p = nan)",
        "whisper_full_with_state: auto-detected language: en (p = 1.01)",
        "whisper_full_with_state: auto-detected language: en (p = 0.91)\nwhisper_full_with_state: auto-detected language: pl (p = 0.95)",
        "whisper_full_with_state: auto-detected language: en (p = 0.91)\nwhisper_full_with_state: auto-detected language: en (p = 0.91)",
    ],
)
def test_detector_rejects_missing_unknown_invalid_and_duplicate_reports(output):
    with pytest.raises(detection.LanguageDetectionError):
        detection.parse_language_detection(output)


def write_wave(path, seconds):
    with wave.open(str(path), "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(16000)
        output.writeframes(b"\0\0" * int(seconds * 16000))


@pytest.mark.parametrize("seconds,expected_ms", [(1, 1000), (3.5, 3500), (25, 15000)])
def test_detector_sample_cpu_flags_watchdog_and_cleanup(
    tmp_path, monkeypatch, seconds, expected_ms
):
    audio = tmp_path / "source.wav"
    write_wave(audio, seconds)
    seen = {}

    def excerpt(_audio, scratch, _name, start, end, **_kwargs):
        seen.update(scratch=scratch, start=start, end=end)
        return str(Path(scratch) / "sample.wav")

    def run(command, **kwargs):
        seen.update(command=command, kwargs=kwargs)
        return SimpleNamespace(
            stdout=b"",
            stderr=b"whisper_full_with_state: auto-detected language: pl (p = 0.920000)\n",
        )

    monkeypatch.setattr(transcription, "extract_audio_excerpt", excerpt)
    monkeypatch.setattr(
        detection.crispasr_qwen_assets, "ensure_asset", lambda *a, **k: tmp_path / "ggml-tiny.bin"
    )
    from pandrator.logic.dubbing import qwen_asr

    monkeypatch.setattr(qwen_asr, "_run_tool", run)
    result = detection.detect_source_language(
        audio, settings={}, excerpt_func=excerpt, runtime_status=RUNTIME
    )
    assert result == detection.LanguageDetectionResult("pl", 0.92)
    assert (seen["start"], seen["end"]) == (0, expected_ms)
    assert "--detect-language" in seen["command"]
    assert "--no-gpu" in seen["command"]
    assert "-of" not in seen["command"]
    assert seen["kwargs"]["timeout"] == 120
    assert seen["kwargs"]["backend"] == "cpu"
    assert not Path(seen["scratch"]).exists()


def test_detector_old_runtime_does_not_acquire_asset(tmp_path, monkeypatch):
    acquire = Mock(side_effect=AssertionError("download must not run"))
    monkeypatch.setattr(detection.crispasr_qwen_assets, "ensure_asset", acquire)
    with pytest.raises(detection.LanguageDetectionError, match="0.8.40"):
        detection.detect_source_language(
            tmp_path / "audio.wav",
            settings={},
            excerpt_func=Mock(),
            runtime_status=CrispASRRuntimeStatus(True, "fake", "0.8.36", (), "ready"),
        )
    acquire.assert_not_called()


@pytest.mark.parametrize("during", [False, True])
def test_detector_cancellation_never_becomes_fallback(tmp_path, monkeypatch, during):
    audio = tmp_path / "source.wav"
    write_wave(audio, 1)
    event = threading.Event()
    seen = {}
    if not during:
        event.set()

    def excerpt(_audio, scratch, *_args, **_kwargs):
        seen["scratch"] = scratch
        event.set()
        return str(Path(scratch) / "sample.wav")

    monkeypatch.setattr(transcription, "extract_audio_excerpt", excerpt)
    with pytest.raises(ProcessCancelled):
        detection.detect_source_language(
            audio, settings={}, excerpt_func=excerpt, runtime_status=RUNTIME, cancel_event=event
        )
    assert "scratch" not in seen or not Path(seen["scratch"]).exists()


@pytest.mark.parametrize(
    "duration_ms,expected",
    [
        (119_999, 0),
        (120_000, 2),
        (179_999, 2),
        (300_000, 5),
        (600_000, 8),
        (3_600_000, 8),
    ],
)
def test_language_check_window_count_follows_full_minutes(duration_ms, expected):
    segments = [(ms, ms + 10_000) for ms in range(0, duration_ms, 20_000)]
    windows = detection.select_language_check_windows(segments, duration_ms)
    assert len(windows) == expected
    assert all(end - start <= detection.DETECTOR_MAX_SAMPLE_MS for start, end in windows)


def test_language_check_window_skips_less_than_four_seconds_of_speech():
    assert detection.select_language_check_windows([(0, 1_000)], 120_000) == []


def test_language_check_window_extends_over_following_segments_to_fifteen_seconds():
    windows = detection.select_language_check_windows(
        [(0, 5_000), (5_000, 12_000), (12_000, 20_000), (60_000, 120_000)], 120_000
    )
    assert windows == [(12_000, 20_000), (60_000, 75_000)]


def test_language_check_windows_never_repeat_one_stretch_of_speech():
    # Ten minutes with speech only near the end: most target points are
    # nearest the same segment, which must still be checked once.
    windows = detection.select_language_check_windows(
        [(30_000, 40_000), (590_000, 600_000)], 600_000
    )
    assert windows == [(30_000, 40_000), (590_000, 600_000)]


def test_language_check_windows_never_overlap():
    # Two short passages, each split into two segments: the target point
    # nearest the second segment of a passage must not sample it again.
    windows = detection.select_language_check_windows(
        [(25_000, 35_000), (35_000, 40_000), (145_000, 155_000), (155_000, 160_000)],
        240_000,
    )
    assert windows == [(25_000, 40_000), (145_000, 160_000)]


def test_window_detection_verifies_the_asset_once_for_several_windows(tmp_path, monkeypatch):
    acquired = []

    def ensure(*_args, **_kwargs):
        acquired.append(1)
        return tmp_path / "ggml-tiny.bin"

    monkeypatch.setattr(detection.crispasr_qwen_assets, "ensure_asset", ensure)
    excerpts = []

    def excerpt(_audio, scratch, name, start, end, **_kwargs):
        excerpts.append((name, start, end))
        return str(Path(scratch) / f"{name}.wav")

    def run(_command, **_kwargs):
        return SimpleNamespace(
            stdout=b"",
            stderr=b"whisper_full_with_state: auto-detected language: pl (p = 0.920000)\n",
        )

    from pandrator.logic.dubbing import qwen_asr

    monkeypatch.setattr(qwen_asr, "_run_tool", run)
    results = detection.detect_window_languages(
        tmp_path / "source.wav",
        [(0, 10_000), (20_000, 30_000)],
        settings={},
        excerpt_func=excerpt,
        runtime_status=RUNTIME,
    )
    assert len(acquired) == 1
    assert excerpts == [("window-0", 0, 10_000), ("window-1", 20_000, 30_000)]
    assert [(item.language, item.confidence) for item in results] == [("pl", 0.92), ("pl", 0.92)]


def test_window_detection_records_a_failed_window_and_continues(tmp_path, monkeypatch):
    monkeypatch.setattr(
        detection.crispasr_qwen_assets,
        "ensure_asset",
        lambda *_args, **_kwargs: tmp_path / "ggml-tiny.bin",
    )

    def excerpt(_audio, scratch, name, *_args, **_kwargs):
        return str(Path(scratch) / f"{name}.wav")

    def run(command, **_kwargs):
        if "window-0" in " ".join(command):
            return SimpleNamespace(stdout=b"", stderr=b"no report here\n")
        return SimpleNamespace(
            stdout=b"",
            stderr=b"whisper_full_with_state: auto-detected language: de (p = 0.800000)\n",
        )

    from pandrator.logic.dubbing import qwen_asr

    monkeypatch.setattr(qwen_asr, "_run_tool", run)
    results = detection.detect_window_languages(
        tmp_path / "source.wav",
        [(0, 10_000), (20_000, 30_000)],
        settings={},
        excerpt_func=excerpt,
        runtime_status=RUNTIME,
    )
    assert [(item.language, item.confidence) for item in results] == [(None, None), ("de", 0.8)]


def test_window_detection_stops_when_its_time_budget_runs_out(tmp_path, monkeypatch):
    # Each detection takes 25 s here: with a 60 s budget the third gets only
    # the 10 s left and the fourth window is never started, so a stalled
    # detector cannot hold a finished transcript back for long.
    monkeypatch.setattr(
        detection.crispasr_qwen_assets,
        "ensure_asset",
        lambda *_args, **_kwargs: tmp_path / "ggml-tiny.bin",
    )
    now = [0.0]
    timeouts = []

    def excerpt(_audio, scratch, name, *_args, **_kwargs):
        return str(Path(scratch) / f"{name}.wav")

    def run(_command, **kwargs):
        timeouts.append(kwargs["timeout"])
        now[0] += 25.0
        return SimpleNamespace(
            stdout=b"",
            stderr=b"whisper_full_with_state: auto-detected language: pl (p = 0.920000)\n",
        )

    from pandrator.logic.dubbing import qwen_asr

    monkeypatch.setattr(qwen_asr, "_run_tool", run)
    results = detection.detect_window_languages(
        tmp_path / "source.wav",
        [(0, 10_000), (20_000, 30_000), (40_000, 50_000), (60_000, 70_000)],
        settings={},
        excerpt_func=excerpt,
        runtime_status=RUNTIME,
        budget_seconds=60.0,
        clock=lambda: now[0],
    )
    assert timeouts == [60.0, 35.0, 10.0]
    assert [item.start_ms for item in results] == [0, 20_000, 40_000]


def test_a_stalled_excerpt_ends_the_check_within_its_budget(tmp_path, monkeypatch):
    # Each excerpt may use what is left of the budget; one that FFmpeg does
    # not finish in time ends the check, and its window and the rest are left
    # out, as when a detection uses up the budget.
    monkeypatch.setattr(
        detection.crispasr_qwen_assets,
        "ensure_asset",
        lambda *_args, **_kwargs: tmp_path / "ggml-tiny.bin",
    )
    now = [0.0]
    excerpt_timeouts = []

    def excerpt(_audio, scratch, name, *_args, **kwargs):
        excerpt_timeouts.append(kwargs["timeout"])
        if name == "window-1":
            now[0] += kwargs["timeout"]
            raise subprocess.TimeoutExpired(["ffmpeg"], kwargs["timeout"])
        return str(Path(scratch) / f"{name}.wav")

    def run(_command, **_kwargs):
        now[0] += 25.0
        return SimpleNamespace(
            stdout=b"",
            stderr=b"whisper_full_with_state: auto-detected language: pl (p = 0.920000)\n",
        )

    from pandrator.logic.dubbing import qwen_asr

    monkeypatch.setattr(qwen_asr, "_run_tool", run)
    results = detection.detect_window_languages(
        tmp_path / "source.wav",
        [(0, 10_000), (20_000, 30_000), (40_000, 50_000)],
        settings={},
        excerpt_func=excerpt,
        runtime_status=RUNTIME,
        budget_seconds=60.0,
        clock=lambda: now[0],
    )
    assert excerpt_timeouts == [60.0, 35.0]
    assert [item.start_ms for item in results] == [0]


def test_a_stalled_excerpt_is_stopped_at_its_timeout(tmp_path):
    from pandrator.logic.cancellable_process import run_cancellable

    child = [sys.executable, "-c", "import time; time.sleep(30)"]
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        run_cancellable(child, cancel_event=threading.Event(), timeout=0.3)
    assert time.monotonic() - started < 10
    # The excerpt passes its timeout to an injected runner as subprocess.run's.
    seen = {}

    def run(command, **kwargs):
        seen.update(kwargs)
        Path(command[-1]).write_bytes(b"wav")
        return SimpleNamespace(stderr=b"")

    transcription.extract_audio_excerpt(
        tmp_path / "source.wav",
        tmp_path,
        "window-0",
        0,
        10_000,
        run_func=run,
        timeout=12.5,
    )
    assert seen["timeout"] == 12.5


def test_a_child_that_finishes_at_its_deadline_is_not_timed_out(monkeypatch):
    # The deadline passes during the last wait, but the child has finished by
    # then: its result is returned, not a timeout.
    from pandrator.logic import cancellable_process

    polls = iter([None, 0, 0, 0])

    class Child:
        returncode = 0

        def poll(self):
            return next(polls)

    clock = iter([0.0, 5.0, 5.0, 5.0])
    monkeypatch.setattr(cancellable_process.subprocess, "Popen", lambda *_a, **_k: Child())
    monkeypatch.setattr(cancellable_process.time, "monotonic", lambda: next(clock))
    stopped = []
    monkeypatch.setattr(
        cancellable_process, "_stop_process", lambda process: stopped.append(process)
    )
    completed = cancellable_process.run_cancellable(
        ["child"], cancel_event=threading.Event(), timeout=1.0
    )
    assert completed.returncode == 0
    assert stopped == []


def test_a_cancellation_at_the_deadline_is_reported_as_cancelled(monkeypatch):
    from pandrator.logic import cancellable_process

    event = threading.Event()

    class Child:
        returncode = None

        def poll(self):
            return None

        def wait(self, *_args, **_kwargs):
            return None

    def waited(_seconds):
        # The cancellation arrives just after this wait gave up.
        event.set()
        return False

    monkeypatch.setattr(cancellable_process.subprocess, "Popen", lambda *_a, **_k: Child())
    monkeypatch.setattr(cancellable_process.time, "monotonic", iter([0.0, 5.0, 5.0]).__next__)
    monkeypatch.setattr(cancellable_process, "_stop_process", lambda _process: None)
    monkeypatch.setattr(event, "wait", waited)
    with pytest.raises(ProcessCancelled):
        cancellable_process.run_cancellable(["child"], cancel_event=event, timeout=1.0)


def test_preparing_the_detector_checks_the_runtime_before_any_download(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(
        detection.crispasr_qwen_assets,
        "cached_path",
        lambda *_args, **_kwargs: calls.append("cached") or None,
    )
    monkeypatch.setattr(
        detection.crispasr_qwen_assets,
        "ensure_asset",
        lambda *_args, **_kwargs: calls.append("download") or tmp_path / "ggml-tiny.bin",
    )
    old = CrispASRRuntimeStatus(True, "fake", "0.8.36", (), "ready")
    with pytest.raises(detection.LanguageDetectionError, match="0.8.40"):
        detection.prepare_detector(
            {}, runtime_status=old, on_download=lambda: calls.append("announce")
        )
    assert calls == []

    runtime, model = detection.prepare_detector(
        {},
        runtime_status=RUNTIME,
        on_download=lambda: calls.append("announce"),
    )
    assert (runtime, model) == (RUNTIME, tmp_path / "ggml-tiny.bin")
    assert calls == ["cached", "announce", "download"]


def test_a_cached_detector_is_used_without_a_download(tmp_path, monkeypatch):
    cached = tmp_path / "ggml-tiny.bin"
    monkeypatch.setattr(
        detection.crispasr_qwen_assets, "cached_path", lambda *_args, **_kwargs: cached
    )
    monkeypatch.setattr(
        detection.crispasr_qwen_assets,
        "ensure_asset",
        Mock(side_effect=AssertionError("a cached model must not be fetched")),
    )
    announced = Mock()
    assert detection.prepare_detector({}, runtime_status=RUNTIME, on_download=announced) == (
        RUNTIME,
        cached,
    )
    announced.assert_not_called()


def test_window_detection_uses_the_model_it_is_given(tmp_path, monkeypatch):
    monkeypatch.setattr(
        detection.crispasr_qwen_assets,
        "ensure_asset",
        Mock(side_effect=AssertionError("the prepared model must be used")),
    )
    models = []

    def run(command, **_kwargs):
        models.append(command[command.index("-m") + 1])
        return SimpleNamespace(
            stdout=b"",
            stderr=b"whisper_full_with_state: auto-detected language: pl (p = 0.920000)\n",
        )

    from pandrator.logic.dubbing import qwen_asr

    monkeypatch.setattr(qwen_asr, "_run_tool", run)
    results = detection.detect_window_languages(
        tmp_path / "source.wav",
        [(0, 10_000), (20_000, 30_000)],
        settings={},
        excerpt_func=lambda _audio, scratch, name, *_args, **_kwargs: str(
            Path(scratch) / f"{name}.wav"
        ),
        runtime_status=RUNTIME,
        model=tmp_path / "prepared.bin",
    )
    assert [item.language for item in results] == ["pl", "pl"]
    assert models == [str(tmp_path / "prepared.bin")] * 2


@pytest.mark.parametrize("during", [False, True])
def test_window_detection_cancellation_propagates(tmp_path, during):
    event = threading.Event()
    names = []
    if not during:
        event.set()

    def excerpt(_audio, scratch, name, *_args, **_kwargs):
        names.append(name)
        event.set()
        return str(Path(scratch) / f"{name}.wav")

    with pytest.raises(ProcessCancelled):
        detection.detect_window_languages(
            tmp_path / "source.wav",
            [(0, 10_000), (20_000, 30_000)],
            settings={},
            excerpt_func=excerpt,
            runtime_status=RUNTIME,
            cancel_event=event,
        )
    assert names == ([] if not during else ["window-0"])


def test_language_check_summary_flags_mixed_languages_and_names_them():
    results = [
        detection.WindowLanguageDetection(0, 10_000, "pl", 0.91),
        detection.WindowLanguageDetection(10_000, 20_000, "pl", 0.82),
        detection.WindowLanguageDetection(20_000, 30_000, "pl", 0.40),
        detection.WindowLanguageDetection(30_000, 40_000, "de", 0.77),
        detection.WindowLanguageDetection(40_000, 50_000, "de", 0.88),
    ]
    block = detection.summarize_language_check(results)
    assert block["languages"] == {"pl": 2, "de": 2}
    assert block["mixed"] is True
    assert block["message"] == (
        "Parts of this recording seem to be in Polish and parts in German, but it "
        "was transcribed as one language, so the German parts may be wrong. "
        "MAI-Transcribe-2.5 detects the language of each segment."
    )
    assert block["windows"][2] == {
        "start_ms": 20_000,
        "end_ms": 30_000,
        "language": "pl",
        "confidence": 0.40,
    }


def test_language_check_summary_warns_when_most_windows_differ_from_used_language():
    results = [
        detection.WindowLanguageDetection(index * 10_000, (index + 1) * 10_000, language, 0.9)
        for index, language in enumerate(["en", *["fr"] * 8])
    ]
    block = detection.summarize_language_check(results, used="en")
    assert block["used"] == "en"
    assert block["heard"] == "fr"
    assert block["share"] == pytest.approx(0.8889)
    assert block["mixed"] is False
    assert block["message"] is not None
    assert "French" in block["message"]
    assert "English" in block["message"]


def test_language_check_summary_needs_two_windows_per_language():
    results = [
        detection.WindowLanguageDetection(0, 10_000, "pl", 0.91),
        detection.WindowLanguageDetection(10_000, 20_000, "pl", 0.82),
        detection.WindowLanguageDetection(20_000, 30_000, "de", 0.77),
    ]
    block = detection.summarize_language_check(results)
    assert block["mixed"] is False
    assert block["message"] is None


def test_auto_resources_claim_native_and_gpu_unless_cpu():
    assert {"service:tts:audio_cpp", "gpu:default"} <= set(
        stt_resource_keys({"stt_engine": "auto"})
    )
    assert stt_resource_keys({"stt_engine": "auto", "stt_compute_backend": "cpu"}) == [
        "service:stt",
        "service:tts:audio_cpp",
    ]


def fake_transcript(tmp_path):
    words = tmp_path / "words.json"
    words.write_text(
        json.dumps(
            {
                "crispasr": {"language": "en"},
                "transcription": [
                    {
                        "text": "Hello",
                        "offsets": {"from": 0, "to": 1000},
                        "words": [{"text": "Hello", "offsets": {"from": 0, "to": 1000}}],
                    }
                ],
            }
        )
    )
    return crispasr.CrispASRTranscriptionResult(
        str(tmp_path / "result.srt"), str(words), "parakeet", "cpu"
    )


def test_shared_freezes_metadata_before_composition_and_uses_resolved_language(
    tmp_path, monkeypatch
):
    source = tmp_path / "source.wav"
    write_wave(source, 1)
    stub = fake_transcript(tmp_path)
    dispatch = Mock(return_value=stub)
    monkeypatch.setattr(transcription, "transcribe", dispatch)

    def compose(path, settings, **_kwargs):
        payload = json.loads(Path(path).read_text())
        assert payload["metadata"]["stt_routing"]["engine"] == "parakeet"
        assert payload["language"] == settings["stt_language"] == "pl"
        return "1\n00:00:00,000 --> 00:00:01,000\nCześć\n"

    monkeypatch.setattr(transcription, "compose_from_transcript_json", compose)
    result = transcription.transcribe_source_file_with_metadata(
        tmp_path,
        source,
        {"stt_engine": "auto"},
        source_is_normalized=True,
        runtime_statuses=READY,
        language_detector=lambda *a, **k: detection.LanguageDetectionResult("pl", 0.95),
    )
    assert result.resolved_language == "pl"
    assert result.routing["language_source"] == "detected"
    assert dispatch.call_args.kwargs["settings"]["stt_engine"] == "parakeet"


def test_recognition_failure_does_not_trigger_fallback(tmp_path, monkeypatch):
    source = tmp_path / "source.wav"
    write_wave(source, 1)
    dispatch = Mock(side_effect=subprocess.CalledProcessError(1, "fake"))
    monkeypatch.setattr(transcription, "transcribe", dispatch)
    with pytest.raises(subprocess.CalledProcessError):
        transcription.transcribe_source_file_with_metadata(
            tmp_path,
            source,
            {"stt_engine": "auto", "stt_language": "en"},
            source_is_normalized=True,
            runtime_statuses=READY,
        )
    dispatch.assert_called_once()


def test_tiny_asset_is_concretely_pinned():
    asset = detection.crispasr_qwen_assets.ASSETS[detection.DETECTOR_ASSET_KEY]
    assert (asset.repository, asset.revision, asset.filename, asset.size, asset.sha256) == (
        "ggerganov/whisper.cpp",
        "5359861c739e955e79d9a303bcbc70fb988958b1",
        "ggml-tiny.bin",
        77691713,
        "be07e048e1e599ad46341c8d2a135645097a538221678b7acdd1b1919c6e1b21",
    )


@pytest.mark.parametrize("language", ["fil", "fil-PH"])
def test_untimed_filipino_uses_qwen_even_though_whisper_uses_different_code(language):
    route = resolve_stt_route(
        {"stt_engine": "auto", "stt_language": language},
        runtime_statuses=READY,
        require_word_timestamps=False,
    )
    assert route.engine == "qwen3"
    assert route.resolved_language == "fil"
    assert route.requested_language == language


def test_explicit_unknown_language_remains_error():
    with pytest.raises(ValueError, match="Unsupported language"):
        resolve_stt_route({"stt_engine": "parakeet", "stt_language": "not-a-language"})


def test_explicit_qwen_timed_unsupported_fails_before_normalization(tmp_path, monkeypatch):
    normalize = Mock(side_effect=AssertionError("costly extraction must not start"))
    monkeypatch.setattr(transcription, "extract_audio", normalize)
    with pytest.raises(RuntimeError, match="unsupported_qwen_timestamps"):
        transcription.transcribe_source_file_with_metadata(
            tmp_path, tmp_path / "source.mp4", {"stt_engine": "qwen3", "stt_language": "ar"}
        )
    normalize.assert_not_called()


def test_shared_untimed_qwen_passes_false_and_detected_language(tmp_path, monkeypatch):
    from pandrator.logic.dubbing import qwen_asr

    source = tmp_path / "source.wav"
    write_wave(source, 1)
    dispatch = Mock(return_value=fake_transcript(tmp_path))
    monkeypatch.setattr(qwen_asr, "transcribe", dispatch)
    result = transcription.transcribe_source_file_with_metadata(
        tmp_path,
        source,
        {"stt_engine": "qwen3", "stt_language": "auto"},
        source_is_normalized=True,
        require_word_timestamps=False,
        language_detector=lambda *a, **k: detection.LanguageDetectionResult("ar", 0.99),
    )
    assert dispatch.call_args.kwargs["require_word_timestamps"] is False
    assert dispatch.call_args.kwargs["settings"]["stt_language"] == "ar"
    assert result.resolved_language == "ar"


@pytest.mark.parametrize("during", [False, True])
def test_shared_cancellation_prevents_detection_or_dispatch(tmp_path, monkeypatch, during):
    source = tmp_path / "source.wav"
    write_wave(source, 1)
    event = threading.Event()
    if not during:
        event.set()

    def detector(*_args, **_kwargs):
        event.set()
        raise ValueError("detector stopped after cancellation")

    dispatch = Mock(side_effect=AssertionError("ASR must not run"))
    monkeypatch.setattr(transcription, "transcribe", dispatch)
    with pytest.raises(ProcessCancelled):
        transcription.transcribe_source_file_with_metadata(
            tmp_path,
            source,
            {"stt_engine": "auto"},
            source_is_normalized=True,
            runtime_statuses=READY,
            cancel_event=event,
            language_detector=detector,
        )
    dispatch.assert_not_called()
