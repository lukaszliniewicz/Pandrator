"""FFmpeg timeline regressions for recordings with late or gapped audio."""

from __future__ import annotations

import array
import shutil
import subprocess
import threading
import wave
from functools import cache
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from pandrator.logic.dubbing.transcription import (
    extract_audio,
    extract_audio_excerpt,
)
from pandrator.logic.dubbing.video_muxing import build_removal_only_video_command
from pandrator.web.artifacts.waveform import generate_waveform_peaks

ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg required")
ffprobe = pytest.mark.skipif(not shutil.which("ffprobe"), reason="FFprobe required")


@cache
def _encoders() -> set[str]:
    listing = subprocess.run(
        ["ffmpeg", "-hide_banner", "-encoders"], check=True, capture_output=True, text=True
    )
    return {line.split()[1] for line in listing.stdout.splitlines() if len(line.split()) > 1}


def _run(command: list[str]) -> None:
    subprocess.run(command, check=True, capture_output=True)


def _make_recording(path: Path, kind: str) -> None:
    """A 12 s recording whose 800 Hz tone starts at 5 s on the picture's clock."""

    video = ["-f", "lavfi", "-i", "color=c=black:s=160x90:d=12:r=25"]
    if kind == "plain":
        audio = [
            "-f",
            "lavfi",
            "-i",
            "sine=f=800:d=12",
            "-map",
            "0:v",
            "-map",
            "1:a",
            "-af",
            "volume=0:enable='lt(t,5)'",
        ]
    elif kind == "late":
        audio = [
            "-itsoffset",
            "3",
            "-f",
            "lavfi",
            "-i",
            "sine=f=800:d=9",
            "-map",
            "0:v",
            "-map",
            "1:a",
            "-af",
            "volume=0:enable='lt(t,5)'",
        ]
    elif kind == "gap":
        audio = [
            "-f",
            "lavfi",
            "-i",
            "sine=f=800:d=12",
            "-map",
            "0:v",
            "-map",
            "1:a",
            "-af",
            "volume=0:enable='lt(t,5)',aselect='not(between(t,1,4))'",
        ]
    else:
        raise ValueError(kind)
    extension = path.suffix.lstrip(".")
    codecs = {
        "webm": ["-c:v", "libvpx", "-c:a", "libopus"],
        "mpg": ["-c:v", "mpeg2video", "-c:a", "mp2"],
        "ogv": ["-c:v", "libtheora", "-c:a", "libvorbis"],
    }.get(extension, ["-c:v", "libx264", "-c:a", "aac"])
    if missing := {codecs[1], codecs[3]} - _encoders():
        # The FFmpeg installed on Windows reads these files and cannot make them.
        pytest.skip(f"This FFmpeg has no {' and no '.join(sorted(missing))}")
    fmt = (
        ["-f", "mpegts"]
        if extension in {"ts", "mts"}
        else ["-f", "mpeg"]
        if extension == "mpg"
        else []
    )
    _run(["ffmpeg", "-v", "error", "-y", *video, *audio, *codecs, *fmt, str(path)])


def _onset(path: str | Path, threshold: int = 800) -> float | None:
    with wave.open(str(path)) as audio:
        rate = audio.getframerate()
        samples = array.array("h", audio.readframes(audio.getnframes()))
    return next(
        (index / rate for index, sample in enumerate(samples) if abs(sample) > threshold),
        None,
    )


@ffmpeg
@ffprobe
@pytest.mark.parametrize("kind", ("plain", "late", "gap"))
@pytest.mark.parametrize("extension", ("mkv", "mp4", "webm", "ts", "mts", "mpg", "ogv"))
def test_every_recording_reader_places_the_tone_at_five_seconds(
    tmp_path: Path, kind: str, extension: str
) -> None:
    source = tmp_path / f"{kind}.{extension}"
    _make_recording(source, kind)

    extracted = extract_audio(source, tmp_path, f"{kind}_{extension}_audio")
    assert _onset(extracted) == pytest.approx(5.0, abs=0.1)

    excerpt = extract_audio_excerpt(source, tmp_path, f"{kind}_{extension}_excerpt", 0, 8000)
    assert _onset(excerpt) == pytest.approx(5.0, abs=0.1)

    peaks = generate_waveform_peaks(source, max_points=600)
    first_peak = next((index for index, value in enumerate(peaks.points) if value > 0.02), None)
    assert first_peak is not None
    assert peaks.start_ms + first_peak * (peaks.end_ms - peaks.start_ms) / len(
        peaks.points
    ) == pytest.approx(5000, abs=120)
    assert len(peaks.points) >= 580

    window = generate_waveform_peaks(source, max_points=600, start_ms=3500, end_ms=9500)
    first_window_peak = next(
        (index for index, value in enumerate(window.points) if value > 0.02), None
    )
    assert first_window_peak is not None
    assert window.start_ms + first_window_peak * (window.end_ms - window.start_ms) / len(
        window.points
    ) == pytest.approx(5000, abs=120)

    edited = tmp_path / f"{kind}_{extension}_edit.mp4"
    command = build_removal_only_video_command(
        str(source), str(edited), [(0, 12000)], has_audio=True
    )
    if "-preset" in command:
        command[command.index("-preset") + 1] = "ultrafast"
    _run(command)
    wav = tmp_path / f"{kind}_{extension}_edit.wav"
    _run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-i",
            str(edited),
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            str(wav),
        ]
    )
    assert _onset(wav) == pytest.approx(5.0, abs=0.1)


def _dominant_hz(path: str | Path) -> float:
    with wave.open(str(path)) as audio:
        rate = audio.getframerate()
        samples = array.array("h", audio.readframes(rate // 2))
    crossings = sum(1 for a, b in zip(samples, samples[1:], strict=False) if a <= 0 < b)
    return crossings * 2


@ffmpeg
@ffprobe
def test_two_audio_tracks_are_read_from_the_first_everywhere(tmp_path: Path) -> None:
    """A stereo 300 Hz first track and a 5.1 1000 Hz second track, with no default mark."""

    source = tmp_path / "two_tracks.mkv"
    _run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=black:s=160x90:d=4:r=25",
            "-f",
            "lavfi",
            "-i",
            "sine=f=300:d=4",
            "-f",
            "lavfi",
            "-i",
            "sine=f=1000:d=4",
            "-filter_complex",
            "[1:a]aformat=channel_layouts=stereo[s];[2:a]aformat=channel_layouts=5.1[f]",
            "-map",
            "0:v",
            "-map",
            "[s]",
            "-map",
            "[f]",
            "-c:v",
            "libx264",
            "-c:a",
            "aac",
            str(source),
        ]
    )
    extracted = extract_audio(source, tmp_path, "two_tracks")
    assert _dominant_hz(extracted) == pytest.approx(300, abs=20)
    excerpt = extract_audio_excerpt(source, tmp_path, "two_tracks_excerpt", 500, 2500)
    assert _dominant_hz(excerpt) == pytest.approx(300, abs=20)
    edited = tmp_path / "two_tracks_edit.mp4"
    command = build_removal_only_video_command(
        str(source), str(edited), [(0, 4000)], has_audio=True
    )
    if "-preset" in command:
        command[command.index("-preset") + 1] = "ultrafast"
    _run(command)
    wav = tmp_path / "two_tracks_edit.wav"
    _run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-i",
            str(edited),
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            str(wav),
        ]
    )
    assert _dominant_hz(wav) == pytest.approx(300, abs=20)


@ffmpeg
def test_quick_transcription_normalizes_on_the_picture_timeline(tmp_path: Path) -> None:
    source = tmp_path / "quick.ts"
    _make_recording(source, "late")
    captured = []

    def fake_normalize(command, **_kwargs):
        captured.append(list(command))
        normalized = Path(command[command.index("pcm_s16le") + 1])
        with wave.open(str(normalized), "wb") as audio:
            audio.setnchannels(1)
            audio.setsampwidth(2)
            audio.setframerate(16000)
            audio.writeframes(b"\0\0" * 16000)
        return SimpleNamespace(stderr=None)

    from pandrator.logic.cancellable_process import ProcessCancelled
    from pandrator.web.transcription.quick_transcription import QuickTranscriptionService

    def stop_transcription(*_args, **_kwargs):
        raise ProcessCancelled("stop after normalization")

    execution = SimpleNamespace(
        header=SimpleNamespace(
            transcription_id="qt-1", source_suffix=".ts", format="txt", lease=(None, None, 1)
        ),
        settings={},
        check_source=lambda: None,
        before_io=lambda: None,
        runtime_settings=lambda _settings: {},
        cloud_request=None,
        raise_if_failed=lambda: None,
    )

    service = QuickTranscriptionService.__new__(QuickTranscriptionService)
    service.database = None
    service.paths = None
    service.root = tmp_path / "quick"
    (service.root / "qt-1").mkdir(parents=True)
    with (
        patch(
            "pandrator.web.transcription.quick_transcription.prepare_private_transcription_execution",
            return_value=execution,
        ),
        patch(
            "pandrator.web.transcription.quick_transcription.run_cancellable",
            side_effect=fake_normalize,
        ),
        patch(
            "pandrator.web.transcription.quick_transcription.transcribe_source_file_with_metadata",
            side_effect=stop_transcription,
        ),
        pytest.raises(ProcessCancelled),
    ):
        service.run({"transcription_id": "qt-1"}, lambda *_: None, threading.Event())

    command = captured[0]
    assert command[command.index("-map") + 1] == "0:a:0"
    assert "aresample=async=1:first_pts=0" in command
    assert command[-7:] == ["-map", "0:v:0?", "-c", "copy", "-f", "null", "-"]
