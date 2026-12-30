"""Cancellable FFmpeg/FFprobe process helpers for bounded media workflows."""

from __future__ import annotations

import json
import math
import mmap
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, Callable, Sequence

from pandrator.logic.ffprobe_answer import read_ffprobe_json
from pandrator.logic.job_failures import without_ffmpeg_banner
from pandrator.logic.media_input_policy import (
    LOCAL_MEDIA_INPUT_OPTIONS,
    MEDIA_PROBE_TIMEOUT_SECONDS,
    media_work_timeout_seconds,
)


class MediaProcessCancelled(RuntimeError):
    """Raised when a media subprocess is stopped by a job cancellation."""


class MediaProcessError(RuntimeError):
    """Raised when FFmpeg or FFprobe cannot complete a media operation."""


class MediaProcessTimeout(MediaProcessError):
    """Raised after a media process exceeds its finite watchdog deadline."""


@dataclass(frozen=True)
class MediaProcessResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""


@dataclass(frozen=True)
class AudioStreamInfo:
    duration_ms: int
    sample_rate_hz: int
    channels: int


@dataclass(frozen=True)
class MediaTimelineInfo:
    duration_ms: int
    frame_rate: float | None = None
    variable_frame_rate: bool = False


def _rational_fps(value: Any) -> float | None:
    try:
        numerator, denominator = str(value).split("/")
        rate = float(numerator) / float(denominator)
    except (AttributeError, TypeError, ValueError, ZeroDivisionError):
        return None
    return rate if math.isfinite(rate) and rate > 0 else None


def resolve_ffmpeg_executable(explicit: str | None = None) -> str:
    return str(
        explicit or os.environ.get("PANDRATOR_FFMPEG_EXE") or shutil.which("ffmpeg") or "ffmpeg"
    )


def resolve_ffprobe_executable(explicit: str | None = None) -> str:
    return str(
        explicit or os.environ.get("PANDRATOR_FFPROBE_EXE") or shutil.which("ffprobe") or "ffprobe"
    )


def _stop_process(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        process.kill()
        try:
            process.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            return


class _ProgressLog:
    """Read a bounded window of child-written progress without seeking its handle."""

    _CHUNK_BYTES = 64 * 1024

    def __init__(self, output: BinaryIO):
        self.output = output
        self.offset = 0
        self.pending = b""
        self.record: dict[str, str] = {}

    def read_records(self, *, final: bool = False) -> list[dict[str, str]]:
        records: list[dict[str, str]] = []
        end = os.fstat(self.output.fileno()).st_size
        if not final:
            end = min(end, self.offset + 4 * self._CHUNK_BYTES)
        while self.offset < end:
            aligned = self.offset - self.offset % mmap.ALLOCATIONGRANULARITY
            count = min(self._CHUNK_BYTES, end - self.offset)
            with mmap.mmap(
                self.output.fileno(),
                self.offset - aligned + count,
                access=mmap.ACCESS_READ,
                offset=aligned,
            ) as window:
                data = window[self.offset - aligned : self.offset - aligned + count]
            self.offset += count
            lines = (self.pending + data).split(b"\n")
            self.pending = lines.pop()
            for raw_line in lines:
                self._consume_line(raw_line, records)
        if final and self.pending:
            self._consume_line(self.pending, records)
            self.pending = b""
        return records

    def _consume_line(self, raw_line: bytes, records: list[dict[str, str]]) -> None:
        line = raw_line.decode("utf-8", errors="replace").rstrip("\r")
        key, separator, value = line.partition("=")
        key = key.strip()
        if not separator or not key:
            return
        self.record[key] = value.strip()
        if key == "progress":
            records.append(self.record)
            self.record = {}


def run_media_process(
    command: Sequence[str | os.PathLike[str]],
    *,
    cancel_event: threading.Event | None = None,
    capture_stdout: bool = False,
    progress_callback: Callable[[dict[str, str]], None] | None = None,
    timeout_seconds: float | None = None,
) -> MediaProcessResult:
    """Run a hidden media process while polling for cooperative cancellation.

    Stdout and stderr use temporary files by default so a verbose process
    cannot deadlock the worker. With ``progress_callback``, bounded reads of the
    stdout log pass complete FFmpeg progress records to the worker loop. Neither reading nor
    completion waits for an inherited pipe to close.
    """

    if timeout_seconds is not None:
        try:
            timeout_seconds = float(timeout_seconds)
        except (TypeError, ValueError, OverflowError) as error:
            raise ValueError("Media process timeout must be finite and positive.") from error
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("Media process timeout must be finite and positive.")
    if cancel_event is not None and cancel_event.is_set():
        raise MediaProcessCancelled("Media processing was canceled.")
    normalized = [os.fspath(value) for value in command]
    creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    with tempfile.TemporaryFile() as stdout_file, tempfile.TemporaryFile() as stderr_file:
        progress_log = _ProgressLog(stdout_file) if progress_callback is not None else None
        try:
            process = subprocess.Popen(
                normalized,
                stdin=subprocess.DEVNULL,
                stdout=stdout_file
                if capture_stdout or progress_callback is not None
                else subprocess.DEVNULL,
                stderr=stderr_file,
                creationflags=creationflags,
            )
        except OSError as error:
            raise MediaProcessError(
                f"Could not start {Path(normalized[0]).name or normalized[0]}: {error}"
            ) from error

        def deliver_progress(*, final: bool = False) -> None:
            if progress_callback is None or progress_log is None:
                return
            try:
                records = progress_log.read_records(final=final)
            except Exception as error:
                raise MediaProcessError("Could not read media-process progress output.") from error
            for record in records:
                progress_callback(record)

        deadline = time.monotonic() + timeout_seconds if timeout_seconds is not None else None
        try:
            while process.poll() is None:
                deliver_progress()
                if deadline is not None and time.monotonic() >= deadline:
                    raise MediaProcessTimeout(
                        f"Media processing exceeded its {timeout_seconds:g}-second timeout."
                    )
                if cancel_event is not None and cancel_event.wait(0.1):
                    _stop_process(process)
                    raise MediaProcessCancelled("Media processing was canceled.")
                try:
                    process.wait(timeout=0.1)
                except subprocess.TimeoutExpired:
                    continue
            deliver_progress(final=True)
        except BaseException:
            _stop_process(process)
            raise

        stdout = ""
        if capture_stdout:
            stdout_file.flush()
            stdout_file.seek(0)
            stdout = stdout_file.read().decode("utf-8", errors="replace")
        stderr_file.seek(0)
        stderr = stderr_file.read().decode("utf-8", errors="replace")
        result = MediaProcessResult(process.returncode or 0, stdout, stderr)
        if result.returncode:
            detail = (
                without_ffmpeg_banner(stderr)[-4000:] or "No diagnostic output was produced."
            )
            raise MediaProcessError(
                f"{Path(normalized[0]).name or normalized[0]} exited with code "
                f"{result.returncode}: {detail}"
            )
        return result


def _positive_float(value: Any) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return parsed if math.isfinite(parsed) and parsed > 0 else 0.0


def probe_audio_stream(
    path: str | os.PathLike[str],
    *,
    ffprobe_executable: str | None = None,
    cancel_event: threading.Event | None = None,
) -> AudioStreamInfo:
    """Read compact audio metadata without decoding the media in Python."""

    source = Path(path)
    result = run_media_process(
        [
            resolve_ffprobe_executable(ffprobe_executable),
            *LOCAL_MEDIA_INPUT_OPTIONS,
            "-v",
            "error",
            "-select_streams",
            "a:0",
            "-show_entries",
            "stream=duration,sample_rate,channels:format=duration",
            "-of",
            "json",
            str(source),
        ],
        cancel_event=cancel_event,
        capture_stdout=True,
        timeout_seconds=MEDIA_PROBE_TIMEOUT_SECONDS,
    )
    try:
        payload = read_ffprobe_json(result.stdout)
        streams = payload.get("streams") if isinstance(payload, dict) else None
        stream = streams[0] if isinstance(streams, list) and streams else {}
        format_payload = payload.get("format") if isinstance(payload, dict) else {}
        duration_seconds = _positive_float(stream.get("duration"))
        if not duration_seconds and isinstance(format_payload, dict):
            duration_seconds = _positive_float(format_payload.get("duration"))
        sample_rate = int(_positive_float(stream.get("sample_rate")))
        channels = int(_positive_float(stream.get("channels")))
        duration_ms = max(1, int(round(duration_seconds * 1000)))
    except (
        AttributeError,
        IndexError,
        TypeError,
        ValueError,
        OverflowError,
        json.JSONDecodeError,
    ) as error:
        raise MediaProcessError(
            f"FFprobe returned invalid audio metadata for {source.name}."
        ) from error
    if duration_seconds <= 0 or sample_rate <= 0 or channels <= 0:
        raise MediaProcessError(f"No usable audio stream metadata was found for {source.name}.")
    return AudioStreamInfo(
        duration_ms=duration_ms,
        sample_rate_hz=sample_rate,
        channels=channels,
    )


def probe_media_timeline(
    path: str | os.PathLike[str],
    *,
    ffprobe_executable: str | None = None,
    cancel_event: threading.Event | None = None,
) -> MediaTimelineInfo:
    """Measure a recording's picture length and frame grid.

    The picture gives the timeline and the frame grid; the audio stream is only
    a fallback when there is no usable video stream or no duration on it. A
    variable frame rate has no single grid that matches every picture, so its
    grid comes from ``r_frame_rate`` (capped to 30 when outside 10 to 120) and
    the trim filter first normalises the picture to that rate.
    """

    source = Path(path)
    result = run_media_process(
        [
            resolve_ffprobe_executable(ffprobe_executable),
            *LOCAL_MEDIA_INPUT_OPTIONS,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=duration,avg_frame_rate,r_frame_rate:"
            "stream_disposition=attached_pic:format=duration",
            "-of",
            "json",
            str(source),
        ],
        cancel_event=cancel_event,
        capture_stdout=True,
        timeout_seconds=MEDIA_PROBE_TIMEOUT_SECONDS,
    )
    try:
        payload = read_ffprobe_json(result.stdout)
        streams = payload.get("streams") if isinstance(payload, dict) else None
        stream = streams[0] if isinstance(streams, list) and streams else {}
        format_payload = payload.get("format") if isinstance(payload, dict) else {}
        has_video = bool(stream) and not (stream.get("disposition") or {}).get("attached_pic")
        duration_seconds = (
            _positive_float(stream.get("duration")) if has_video else 0.0
        )
        if not duration_seconds and isinstance(format_payload, dict):
            duration_seconds = _positive_float(format_payload.get("duration"))
        average_rate = _rational_fps(stream.get("avg_frame_rate")) if has_video else None
        real_rate = _rational_fps(stream.get("r_frame_rate")) if has_video else None
        frame_rate = average_rate or real_rate
        variable = bool(
            average_rate is not None
            and real_rate is not None
            and abs(average_rate - real_rate) > 0.005 * max(average_rate, real_rate)
        )
        if variable and real_rate is not None:
            frame_rate = real_rate if 10 <= real_rate <= 120 else 30.0
    except (AttributeError, IndexError, TypeError, ValueError, json.JSONDecodeError) as error:
        raise MediaProcessError(
            f"FFprobe returned invalid video metadata for {source.name}."
        ) from error
    if duration_seconds <= 0 or frame_rate is None:
        audio = probe_audio_stream(
            source,
            ffprobe_executable=ffprobe_executable,
            cancel_event=cancel_event,
        )
        return MediaTimelineInfo(audio.duration_ms, frame_rate, False)
    return MediaTimelineInfo(
        max(1, int(round(duration_seconds * 1000))), frame_rate, variable
    )


def find_first_audible_seconds(
    path: str | os.PathLike[str],
    *,
    ffmpeg_executable: str | None = None,
    cancel_event: threading.Event | None = None,
    scan_seconds: float = 600.0,
    noise_db: float = -42.0,
    minimum_silence_seconds: float = 0.25,
    pre_roll_seconds: float = 1.0,
) -> float:
    """Find the end of initial silence without decoding audio into Python."""

    source = Path(path)
    bounded_scan = min(3600.0, max(1.0, float(scan_seconds)))
    bounded_noise = min(-10.0, max(-96.0, float(noise_db)))
    bounded_silence = min(
        5.0,
        max(0.05, float(minimum_silence_seconds)),
    )
    result = run_media_process(
        [
            resolve_ffmpeg_executable(ffmpeg_executable),
            "-hide_banner",
            *LOCAL_MEDIA_INPUT_OPTIONS,
            "-i",
            str(source),
            "-t",
            f"{bounded_scan:.3f}",
            "-vn",
            "-sn",
            "-dn",
            "-af",
            f"silencedetect=noise={bounded_noise:.1f}dB:d={bounded_silence:.3f}",
            "-f",
            "null",
            os.devnull,
        ],
        cancel_event=cancel_event,
        timeout_seconds=media_work_timeout_seconds(bounded_scan),
    )
    starts = re.findall(r"silence_start:\s*([0-9]+(?:\.[0-9]+)?)", result.stderr)
    if not starts or float(starts[0]) > 0.05:
        return 0.0
    endings = re.findall(r"silence_end:\s*([0-9]+(?:\.[0-9]+)?)", result.stderr)
    if not endings:
        return 0.0
    return max(0.0, float(endings[0]) - max(0.0, float(pre_roll_seconds)))
