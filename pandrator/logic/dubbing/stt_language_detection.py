"""Bounded multilingual Whisper Tiny language detection, without transcription."""

from __future__ import annotations

import math
import os
import re
import subprocess
import tempfile
import threading
import time
import wave
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pandrator.logic.dubbing.crispasr_qwen_assets as crispasr_qwen_assets

from ..cancellable_process import ProcessCancelled
from .languages import LANGUAGE_DISPLAY_NAMES
from .stt_backends import CrispASRRuntimeStatus, probe_crispasr_runtime
from .stt_languages import WHISPER_LARGE_V3_LANGUAGE_CODES

DETECTOR_MIN_RUNTIME_VERSION = (0, 8, 40)
DETECTOR_TIMEOUT_SECONDS = 120.0
DETECTOR_MAX_SAMPLE_MS = 15_000
DETECTOR_ASSET_KEY = "whisper_tiny_language_detector"
# One window per full minute of audio, at most eight, and nothing under two
# minutes, where the opening probe is still representative.
LANGUAGE_CHECK_MAX_WINDOWS = 8
LANGUAGE_CHECK_MIN_DURATION_MS = 120_000
LANGUAGE_CHECK_MIN_SPEECH_MS = 4_000
# The check runs after recognition has succeeded, so it holds back a finished
# transcript: all its windows together get this long, a stalled detector
# included, and the windows left when it runs out are skipped.
LANGUAGE_CHECK_BUDGET_SECONDS = 60.0
_REPORT = re.compile(
    r"^whisper_full_with_state: auto-detected language: ([a-z]+) \(p = ([0-9]+(?:\.[0-9]+)?)\)\s*$",
    re.MULTILINE,
)


class LanguageDetectionError(ValueError):
    """Detector output is unavailable or unsafe to use for routing."""


@dataclass(frozen=True)
class LanguageDetectionResult:
    language: str
    confidence: float


def parse_language_detection(output: str) -> LanguageDetectionResult:
    reports = _REPORT.findall(str(output or ""))
    diagnostics = [
        line for line in str(output or "").splitlines() if "auto-detected language:" in line
    ]
    if len(reports) != 1 or len(diagnostics) != 1:
        raise LanguageDetectionError("language_detection_missing_malformed_or_duplicate_report")
    language, raw_confidence = reports[0]
    confidence = float(raw_confidence)
    if language not in WHISPER_LARGE_V3_LANGUAGE_CODES:
        raise LanguageDetectionError("language_detection_unknown_language")
    if not math.isfinite(confidence) or not 0 <= confidence <= 1:
        raise LanguageDetectionError("language_detection_invalid_confidence")
    return LanguageDetectionResult(language, confidence)


def _check_cancelled(event: threading.Event | None) -> None:
    if event is not None and event.is_set():
        raise ProcessCancelled("Language detection was canceled.")


def _require_detector_runtime(
    runtime_status: CrispASRRuntimeStatus | None,
    *,
    run_func: Callable[..., Any],
    crispasr_executable: str,
) -> CrispASRRuntimeStatus:
    """Probe once, or trust the caller's status, and require 0.8.40."""

    runtime = runtime_status or probe_crispasr_runtime(
        run_func=run_func,
        environ={**os.environ, "CRISPASR_EXECUTABLE": crispasr_executable}
        if crispasr_executable
        else None,
    )
    version = re.match(r"v?(\d+)\.(\d+)\.(\d+)", runtime.version)
    if (
        not runtime.installed
        or version is None
        or tuple(map(int, version.groups())) < DETECTOR_MIN_RUNTIME_VERSION
    ):
        raise LanguageDetectionError("language_detection_requires_crispasr_0.8.40")
    return runtime


def _decode_output(value: Any) -> str:
    return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else str(value or "")


def _run_detection(
    excerpt: str,
    *,
    model: str | Path,
    executable: str,
    run_func: Callable[..., Any],
    cancel_event: threading.Event | None,
    timeout: float = DETECTOR_TIMEOUT_SECONDS,
) -> LanguageDetectionResult:
    """Run the pinned detection command and parse its single report."""

    # The caller supplies its shared child runner to avoid an import cycle.
    from .qwen_asr import _run_tool

    command = [
        executable,
        "-m",
        str(model),
        "-f",
        excerpt,
        "--detect-language",
        "--no-gpu",
    ]
    try:
        result = _run_tool(
            command,
            run_func=run_func,
            cancel_event=cancel_event,
            timeout=timeout,
            backend="cpu",
        )
    except ProcessCancelled:
        raise
    except Exception as error:
        raise LanguageDetectionError(f"language_detection_failed:{type(error).__name__}") from error
    _check_cancelled(cancel_event)
    return parse_language_detection(
        "\n".join((_decode_output(result.stdout), _decode_output(result.stderr)))
    )


def detect_source_language(
    normalized_audio: str | Path,
    *,
    settings: dict[str, Any],
    excerpt_func: Callable[..., str],
    cancel_event: threading.Event | None = None,
    ffmpeg_executable: str = "ffmpeg",
    crispasr_executable: str = "",
    run_func: Callable[..., Any] = subprocess.run,
    runtime_status: CrispASRRuntimeStatus | None = None,
) -> LanguageDetectionResult:
    """Use only the first <=15 seconds, clean scratch even after cancellation.

    Pinned upstream v0.8.40 examples/cli/cli.cpp owns the legacy flags:
    --detect-language exits after detection and --no-gpu disables GPU.
    https://github.com/CrispStrobe/CrispASR/blob/v0.8.40/examples/cli/cli.cpp
    """
    _check_cancelled(cancel_event)
    runtime = _require_detector_runtime(
        runtime_status,
        run_func=run_func,
        crispasr_executable=crispasr_executable,
    )
    try:
        with wave.open(str(normalized_audio), "rb") as source:
            sample_ms = min(
                DETECTOR_MAX_SAMPLE_MS, int(source.getnframes() * 1000 / source.getframerate())
            )
    except (OSError, wave.Error, ZeroDivisionError) as error:
        raise LanguageDetectionError("language_detection_invalid_normalized_audio") from error
    if sample_ms < 1:
        raise LanguageDetectionError("language_detection_empty_audio")
    with tempfile.TemporaryDirectory(prefix="pandrator-language-detection-") as scratch:
        _check_cancelled(cancel_event)
        excerpt = excerpt_func(
            normalized_audio,
            scratch,
            "sample",
            0,
            sample_ms,
            ffmpeg_executable=ffmpeg_executable,
            run_func=run_func,
            cancel_event=cancel_event,
        )
        _check_cancelled(cancel_event)
        model = crispasr_qwen_assets.ensure_asset(
            DETECTOR_ASSET_KEY,
            settings,
            cancel_event=cancel_event,
        )
        _check_cancelled(cancel_event)
        return _run_detection(
            excerpt,
            model=model,
            executable=crispasr_executable or runtime.executable,
            run_func=run_func,
            cancel_event=cancel_event,
        )


@dataclass(frozen=True)
class WindowLanguageDetection:
    """One checked window: its bounds and the detected language, if any."""

    start_ms: int
    end_ms: int
    language: str | None = None
    confidence: float | None = None


def _distance_to_span(span: tuple[int, int], point: float) -> float:
    start, end = span
    if start <= point <= end:
        return 0.0
    return min(abs(point - start), abs(point - end))


def _speech_ms(spans: Sequence[tuple[int, int]], start: int, end: int) -> int:
    """Merged speech of ``spans`` inside ``[start, end]``."""

    total = 0
    cursor = start
    for span_start, span_end in sorted(spans):
        overlap_start = max(span_start, start)
        overlap_end = min(span_end, end)
        if overlap_end <= overlap_start:
            continue
        if overlap_start >= cursor:
            total += overlap_end - overlap_start
            cursor = overlap_end
        elif overlap_end > cursor:
            total += overlap_end - cursor
            cursor = overlap_end
    return total


def select_language_check_windows(
    segments: Sequence[tuple[int, int]], duration_ms: int
) -> list[tuple[int, int]]:
    """Choose at most one <=15 s speech window per full minute of audio.

    The target points are evenly spaced at ``duration * (i + 0.5) / N``. Each
    window starts at the transcript segment nearest its point and extends over
    the following segments up to the detector's 15 s sample. Nothing is chosen
    under two minutes, and a window with under four seconds of speech is
    skipped.
    """

    duration = max(0, int(duration_ms))
    if duration < LANGUAGE_CHECK_MIN_DURATION_MS:
        return []
    count = min(LANGUAGE_CHECK_MAX_WINDOWS, duration // 60_000)
    spans = sorted(
        (max(0, int(start)), int(end)) for start, end in segments if int(end) > max(0, int(start))
    )
    if count < 1 or not spans:
        return []
    windows: list[tuple[int, int]] = []
    for index in range(count):
        target = duration * (index + 0.5) / count
        nearest = min(
            range(len(spans)),
            key=lambda position: _distance_to_span(spans[position], target),
        )
        start = spans[nearest][0]
        limit = start + DETECTOR_MAX_SAMPLE_MS
        end = min(spans[nearest][1], limit)
        for span_start, span_end in spans[nearest + 1 :]:
            if span_start >= limit:
                break
            end = max(end, min(span_end, limit))
        if _speech_ms(spans, start, end) < LANGUAGE_CHECK_MIN_SPEECH_MS:
            continue
        # Sparse speech can bring two target points to the same stretch; a
        # stretch sampled twice could make one short passage look like a mix.
        if any(start < chosen_end and end > chosen_start for chosen_start, chosen_end in windows):
            continue
        windows.append((start, end))
    return windows


def prepare_detector(
    settings: dict[str, Any],
    *,
    run_func: Callable[..., Any] = subprocess.run,
    crispasr_executable: str = "",
    cancel_event: threading.Event | None = None,
    runtime_status: CrispASRRuntimeStatus | None = None,
    on_download: Callable[[], None] | None = None,
) -> tuple[CrispASRRuntimeStatus, Path]:
    """Check the runtime, then fetch the detector model if it is missing.

    The runtime comes first so that an installation that cannot run the
    detector never downloads its model; ``on_download`` is called only when
    the model has to be fetched.
    """

    runtime = _require_detector_runtime(
        runtime_status,
        run_func=run_func,
        crispasr_executable=crispasr_executable,
    )
    _check_cancelled(cancel_event)
    model = crispasr_qwen_assets.cached_path(DETECTOR_ASSET_KEY, settings, cancel_event)
    if model is None:
        if on_download is not None:
            on_download()
        model = crispasr_qwen_assets.ensure_asset(
            DETECTOR_ASSET_KEY,
            settings,
            cancel_event=cancel_event,
        )
    _check_cancelled(cancel_event)
    return runtime, model


def detect_window_languages(
    normalized_audio: str | Path,
    windows: Sequence[tuple[int, int]],
    *,
    settings: dict[str, Any],
    excerpt_func: Callable[..., str],
    cancel_event: threading.Event | None = None,
    ffmpeg_executable: str = "ffmpeg",
    crispasr_executable: str = "",
    run_func: Callable[..., Any] = subprocess.run,
    runtime_status: CrispASRRuntimeStatus | None = None,
    budget_seconds: float = LANGUAGE_CHECK_BUDGET_SECONDS,
    clock: Callable[[], float] = time.monotonic,
    model: Path | None = None,
) -> list[WindowLanguageDetection]:
    """Detect each window's language, verifying the model asset once.

    The runtime version and the 77 MB model are checked once for the whole
    call; a caller that has already fetched the model passes it as ``model``
    so nothing is downloaded here. A window whose excerpt or detection fails
    is kept without a language and does not stop the others; cancellation
    propagates. All the windows share ``budget_seconds``: each excerpt and
    each detection may use what is left (a detection never more than its own
    timeout), and the windows not reached when it runs out, or whose excerpt
    it stops, are left out of the result.
    """

    _check_cancelled(cancel_event)
    if not windows:
        return []
    started = clock()

    def remaining() -> float:
        return budget_seconds - (clock() - started)

    runtime = _require_detector_runtime(
        runtime_status,
        run_func=run_func,
        crispasr_executable=crispasr_executable,
    )
    results: list[WindowLanguageDetection] = []
    with tempfile.TemporaryDirectory(prefix="pandrator-language-check-") as scratch:
        detector_model: Path | None = model
        for index, (raw_start, raw_end) in enumerate(windows):
            start, end = int(raw_start), int(raw_end)
            _check_cancelled(cancel_event)
            left = remaining()
            if left <= 0:
                break
            try:
                excerpt = excerpt_func(
                    normalized_audio,
                    scratch,
                    f"window-{index}",
                    start,
                    end,
                    ffmpeg_executable=ffmpeg_executable,
                    run_func=run_func,
                    cancel_event=cancel_event,
                    timeout=left,
                )
            except ProcessCancelled:
                raise
            except subprocess.TimeoutExpired:
                break
            except Exception:
                results.append(WindowLanguageDetection(start, end))
                continue
            _check_cancelled(cancel_event)
            if detector_model is None:
                detector_model = crispasr_qwen_assets.ensure_asset(
                    DETECTOR_ASSET_KEY,
                    settings,
                    cancel_event=cancel_event,
                )
                _check_cancelled(cancel_event)
            left = remaining()
            if left <= 0:
                break
            try:
                detected = _run_detection(
                    excerpt,
                    model=detector_model,
                    executable=crispasr_executable or runtime.executable,
                    run_func=run_func,
                    cancel_event=cancel_event,
                    timeout=min(DETECTOR_TIMEOUT_SECONDS, left),
                )
            except ProcessCancelled:
                raise
            except LanguageDetectionError:
                results.append(WindowLanguageDetection(start, end))
            else:
                results.append(
                    WindowLanguageDetection(start, end, detected.language, detected.confidence)
                )
    return results


def _language_label(code: str) -> str:
    normalized = str(code or "").strip().lower()
    return LANGUAGE_DISPLAY_NAMES.get(normalized, normalized.upper())


#: Close enough for the detector to take one for the other, so that a warning
#: about the wrong language would mislead.
_CONFUSED_LANGUAGES = (
    frozenset({"no", "nb", "nn", "da"}),
    frozenset({"tl", "fil"}),
    frozenset({"hr", "sr", "bs"}),
    frozenset({"id", "ms"}),
    frozenset({"cs", "sk"}),
    frozenset({"gl", "pt"}),
)


def _recognised_as_one(first: str, second: str) -> bool:
    pair = {first.split("-", 1)[0], second.split("-", 1)[0]}
    return len(pair) == 1 or any(pair <= group for group in _CONFUSED_LANGUAGES)


def summarize_language_check(
    results: Sequence[WindowLanguageDetection],
    *,
    used: str | None = None,
) -> dict[str, Any]:
    """Build the transcript ``language_check`` block from window results."""

    from .stt_languages import normalize_stt_language
    from .stt_routing import LANGUAGE_DETECTION_CONFIDENCE_THRESHOLD

    windows = [
        {
            "start_ms": item.start_ms,
            "end_ms": item.end_ms,
            "language": item.language,
            "confidence": item.confidence,
        }
        for item in results
    ]
    counts: dict[str, int] = {}
    first_seen: dict[str, int] = {}
    for index, item in enumerate(results):
        if (
            not item.language
            or item.confidence is None
            or item.confidence < LANGUAGE_DETECTION_CONFIDENCE_THRESHOLD
        ):
            continue
        counts[item.language] = counts.get(item.language, 0) + 1
        first_seen.setdefault(item.language, index)
    ranked = sorted(counts, key=lambda code: (-counts[code], first_seen[code], code))
    mixed = len(ranked) >= 2 and counts[ranked[1]] >= 2
    used_code = normalize_stt_language(used) if used else ""
    if used_code in {"", "auto"}:
        used_code = ""
    heard = ranked[0] if ranked else ""
    total = sum(counts.values())
    share = round(counts[heard] / total, 4) if heard and total else 0.0
    message = None
    if mixed:
        first, second = ranked[0], ranked[1]
        message = (
            f"Parts of this recording seem to be in {_language_label(first)} "
            f"and parts in {_language_label(second)}, but it was transcribed as "
            f"one language, so the {_language_label(second)} parts may be wrong. "
            "MAI-Transcribe-2.5 detects the language of each segment."
        )
    elif used_code and heard and not _recognised_as_one(heard, used_code) and share > 0.5:
        message = (
            f"Most of this recording seems to be in {_language_label(heard)}, "
            f"but it was transcribed as {_language_label(used_code)}. "
            f"Choose {_language_label(heard)} as the source language and "
            "transcribe again."
        )
    return {
        "used": used_code,
        "heard": heard,
        "share": share,
        "windows": windows,
        "languages": counts,
        "mixed": mixed,
        "message": message,
    }
