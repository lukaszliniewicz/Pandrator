"""Resolution-bounded waveform peak generation."""

from __future__ import annotations

import json
import math
import os
import re
import threading
from dataclasses import dataclass
from pathlib import Path

from pandrator.logic.ffprobe_answer import read_ffprobe_json
from pandrator.logic.media.media_process import (
    MediaProcessCancelled,
    probe_audio_stream,
    resolve_ffmpeg_executable,
    resolve_ffprobe_executable,
    run_media_process,
)
from pandrator.logic.media_input_policy import (
    LOCAL_MEDIA_INPUT_OPTIONS,
    MEDIA_PROBE_TIMEOUT_SECONDS,
    media_work_timeout_seconds,
)
from pandrator.logic.timeline_audio import (
    timeline_audio_filter,
    timeline_video_null_output,
)

WAVEFORM_MAX_SAMPLE_RATE = 8000
PEAK_LEVEL_RE = re.compile(r"lavfi\.astats\.Overall\.Peak_level=(-?(?:inf|\d+(?:\.\d+)?))")
_VIDEO_SUFFIXES = frozenset(
    {
        ".mp4",
        ".mkv",
        ".webm",
        ".mov",
        ".avi",
        ".m4v",
        ".mts",
        ".m2ts",
        ".m2t",
        ".mpegts",
        ".ts",
        ".mpg",
        ".mpeg",
        ".vob",
        ".ogv",
        ".ogg",
    }
)


def _probe_picture_duration_ms(
    source: str | os.PathLike[str],
    *,
    ffprobe_executable: str | None,
    cancel_event: threading.Event | None,
) -> int | None:
    """Use the picture's length when the source has a usable video stream."""

    result = run_media_process(
        [
            resolve_ffprobe_executable(ffprobe_executable),
            *LOCAL_MEDIA_INPUT_OPTIONS,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=duration:stream_disposition=attached_pic:format=duration",
            "-of",
            "json",
            os.fspath(source),
        ],
        cancel_event=cancel_event,
        capture_stdout=True,
        timeout_seconds=MEDIA_PROBE_TIMEOUT_SECONDS,
    )
    try:
        payload = read_ffprobe_json(result.stdout)
        streams = payload.get("streams") or []
        if not streams or (streams[0].get("disposition") or {}).get("attached_pic"):
            return None
        candidates = [
            streams[0].get("duration"),
            (payload.get("format") or {}).get("duration"),
        ]
        for candidate in candidates:
            try:
                seconds = float(candidate)
            except (TypeError, ValueError):
                continue
            if math.isfinite(seconds) and seconds > 0:
                return int(round(seconds * 1000))
    except (AttributeError, TypeError, ValueError, json.JSONDecodeError):
        return None
    return None


@dataclass(frozen=True)
class WaveformPeaks:
    duration_ms: int
    start_ms: int
    end_ms: int
    channels: int
    points: tuple[float, ...]
    analysis_sample_rate_hz: int


def _parse_peak_levels(metadata: str, max_points: int) -> tuple[float, ...]:
    peaks: list[float] = []
    for match in PEAK_LEVEL_RE.finditer(metadata):
        value = match.group(1).lower()
        if value in {"-inf", "inf"}:
            peak = 0.0
        else:
            peak = min(1.0, max(0.0, 10 ** (float(value) / 20)))
        peaks.append(round(peak, 5))
        if len(peaks) >= max_points:
            break
    return tuple(peaks or [0.0])


def generate_waveform_peaks(
    source: str | os.PathLike[str],
    *,
    max_points: int = 1600,
    ffmpeg_executable: str | None = None,
    ffprobe_executable: str | None = None,
    cancel_event: threading.Event | None = None,
    start_ms: int = 0,
    end_ms: int | None = None,
) -> WaveformPeaks:
    """Compute bounded peak bins without decoding an entire long recording."""

    points = max(128, min(5000, int(max_points or 1600)))
    info = probe_audio_stream(
        source,
        ffprobe_executable=ffprobe_executable,
        cancel_event=cancel_event,
    )
    timeline_ms = (
        (
            _probe_picture_duration_ms(
                source,
                ffprobe_executable=ffprobe_executable,
                cancel_event=cancel_event,
            )
            or info.duration_ms
        )
        if Path(source).suffix.lower() in _VIDEO_SUFFIXES
        else info.duration_ms
    )
    window_start_ms = max(0, min(timeline_ms, int(start_ms or 0)))
    window_end_ms = (
        timeline_ms if end_ms is None else max(window_start_ms, min(timeline_ms, int(end_ms)))
    )
    if window_end_ms <= window_start_ms:
        raise ValueError("Waveform end_ms must be greater than start_ms.")
    window_duration_ms = window_end_ms - window_start_ms
    analysis_rate = min(WAVEFORM_MAX_SAMPLE_RATE, info.sample_rate_hz)
    analysis_samples = max(
        1,
        math.ceil(window_duration_ms * analysis_rate / 1000),
    )
    samples_per_bin = max(1, math.ceil(analysis_samples / points))
    filter_graph = timeline_audio_filter(
        f"apad,atrim=duration={window_duration_ms / 1000:.3f},"
        f"aresample={analysis_rate},"
        f"asetnsamples=n={samples_per_bin}:p=1,"
        "astats=metadata=1:reset=1:"
        "measure_overall=Peak_level:measure_perchannel=none,"
        "ametadata=print:key=lavfi.astats.Overall.Peak_level:"
        "file='pipe\\:1'"
    )
    seek_arguments = []
    if window_start_ms or window_end_ms < timeline_ms:
        seek_arguments = [
            "-ss",
            f"{window_start_ms / 1000:.3f}",
            "-t",
            f"{window_duration_ms / 1000:.3f}",
        ]
    result = run_media_process(
        [
            resolve_ffmpeg_executable(ffmpeg_executable),
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            *seek_arguments,
            *LOCAL_MEDIA_INPUT_OPTIONS,
            "-i",
            os.fspath(source),
            "-map",
            "0:a:0",
            "-vn",
            "-af",
            filter_graph,
            "-f",
            "null",
            "-",
            *timeline_video_null_output(source),
        ],
        cancel_event=cancel_event,
        capture_stdout=True,
        timeout_seconds=media_work_timeout_seconds(
            window_duration_ms / 1000, allowance_seconds=MEDIA_PROBE_TIMEOUT_SECONDS
        ),
    )
    if cancel_event is not None and cancel_event.is_set():
        raise MediaProcessCancelled("Waveform generation was canceled.")
    peaks = _parse_peak_levels(result.stdout, points)
    return WaveformPeaks(
        duration_ms=timeline_ms,
        start_ms=window_start_ms,
        end_ms=window_end_ms,
        channels=info.channels,
        points=peaks,
        analysis_sample_rate_hz=analysis_rate,
    )
