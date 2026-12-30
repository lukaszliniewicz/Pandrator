"""No finished dub peaks above full scale, and its levels are recorded.

Real mixes of loud square waves, which clip without the final limiter, go
through every export path. The finished file is measured here with FFmpeg,
apart from the values the export stores.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from pandrator.web.accounts.execution_actor import execution_actor_scope
from pandrator.web.artifacts.artifacts import ArtifactService
from pandrator.web.db.database import Database
from pandrator.web.exports import soundtrack_export, workflow_export
from pandrator.web.sessions.sessions import SessionService
from pandrator.web.sounds import sound_workflow_outputs
from pandrator.web.workflow.workflow_handlers import WorkflowHandlers
from tests.web_test_support import prepare_web_test_data_root

pytestmark = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")),
    reason="FFmpeg qualification requires ffmpeg and ffprobe",
)


def _ffmpeg(*arguments: str) -> None:
    subprocess.run(["ffmpeg", "-y", "-v", "error", *arguments], check=True, capture_output=True)


def _square(path: Path, frequency: int, seconds: float = 4) -> None:
    _ffmpeg(
        "-f",
        "lavfi",
        "-i",
        f"aevalsrc=0.99*sgn(sin(2*PI*{frequency}*t)):s=48000:d={seconds}",
        "-ac",
        "2",
        str(path),
    )


def _picture_and_sound_seconds(path: Path) -> tuple[float | None, float | None]:
    info = soundtrack_export.probe_soundtrack_media(path)
    return info.get("video_duration"), info.get("audio_duration")


def _mean_volume(path: Path, start: float, end: float) -> float:
    log = subprocess.run(
        [
            "ffmpeg",
            "-nostats",
            "-v",
            "info",
            "-ss",
            f"{start:.3f}",
            "-to",
            f"{end:.3f}",
            "-i",
            str(path),
            "-map",
            "0:a:0",
            "-vn",
            "-af",
            "volumedetect",
            "-f",
            "null",
            "-",
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stderr
    match = re.search(r"mean_volume:\s*(-?[\d.]+) dB", log)
    assert match is not None
    return float(match.group(1))


def _audio_bit_rate(path: Path) -> int:
    out = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "a:0",
            "-show_entries",
            "stream=bit_rate",
            "-of",
            "csv=p=0",
            str(path),
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return int(out.strip().split(",")[0])


def _true_peak(path: Path) -> float:
    log = subprocess.run(
        [
            "ffmpeg",
            "-nostats",
            "-i",
            str(path),
            "-map",
            "0:a:0",
            "-vn",
            "-af",
            "ebur128=peak=true:framelog=verbose",
            "-f",
            "null",
            "-",
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stderr
    match = re.search(r"Peak:\s*(-?[\d.]+) dBFS", log[log.rindex("Summary:") :])
    assert match is not None
    return float(match.group(1))


@pytest.fixture
def case(tmp_path):
    with execution_actor_scope(None):
        paths = prepare_web_test_data_root(tmp_path)
        database = Database(paths.database)
        sessions = SessionService(database)
        artifacts = ArtifactService(database, paths)
        handlers = WorkflowHandlers(database, paths)
        try:
            yield SimpleNamespace(
                paths=paths,
                sessions=sessions,
                artifacts=artifacts,
                handlers=handlers,
            )
        finally:
            database.dispose()


def _project(
    case,
    *,
    video: bool,
    speech_format: str = "wav",
    video_seconds: float = 4,
    sound_seconds: float | None = None,
    source_seconds: float = 4,
    speech_seconds: float = 4,
    container: str = "mp4",
):
    record = case.sessions.create(
        "Loud", workflow_kind="voiceover", source_language="en", target_language="nl"
    )
    directory = case.paths.sessions / record.storage_key
    directory.mkdir()
    source_path = directory / (f"source.{container}" if video else "source.wav")
    if video:
        wav = directory / "bed.wav"
        _square(wav, 220, sound_seconds if sound_seconds is not None else video_seconds)
        _ffmpeg(
            "-f",
            "lavfi",
            "-i",
            f"color=c=black:s=160x90:d={video_seconds}",
            "-i",
            str(wav),
            *(["-shortest"] if sound_seconds is None else []),
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(source_path),
        )
    else:
        _square(source_path, 220, source_seconds)
    case.artifacts.register(
        source_path,
        kind="source",
        role="upload",
        session_id=record.id,
        metadata={"original_filename": source_path.name},
    )
    speech_path = directory / f"dub.{speech_format}"
    _square(speech_path, 330, speech_seconds)
    case.artifacts.register(speech_path, kind="audio", role="assembled_audio", session_id=record.id)
    return record, directory


def _add_sounds(case, monkeypatch, record, directory) -> None:
    """Stand in for a sound plan: a full-scale effect on top of the master."""

    def render(_context, audio, **_kwargs):
        _master, master_path = case.handlers.files.resolve_input(audio.id)
        mixed = directory / "with-sounds.wav"
        _ffmpeg(
            "-i",
            str(master_path),
            "-f",
            "lavfi",
            "-i",
            "aevalsrc=0.99*sgn(sin(2*PI*550*t)):s=48000:d=4",
            "-filter_complex",
            "[0:a][1:a]amix=duration=first:normalize=0",
            "-ac",
            "2",
            "-c:a",
            "pcm_s16le",
            str(mixed),
        )
        return case.artifacts.register(
            mixed, kind="audio", role="sound_mix.audio", session_id=record.id
        )

    monkeypatch.setattr(sound_workflow_outputs, "has_output_sounds", lambda *_args: True)
    monkeypatch.setattr(sound_workflow_outputs, "render_output_sounds", render)
    monkeypatch.setattr(workflow_export, "render_output_sounds", render)


def _export(case, record, **settings):
    result = case.handlers.export(
        {
            "session_id": record.id,
            "settings": {
                "mix_voice_gain_db": 12,
                "mix_voice_lufs": -8,
                "mix_ducking": "off",
                "subtitle_mode": "none",
                **settings,
            },
        },
        lambda *_args: None,
        threading.Event(),
    )
    return case.artifacts.resolve(result["artifact_ids"][-1])


def _assert_within_full_scale(exported, path) -> None:
    assert _true_peak(path) <= 0.0
    assert exported.metadata_json["true_peak_db"] <= 0.0
    assert -70 < exported.metadata_json["integrated_lufs"] < 0


@pytest.mark.parametrize("audio_mode", ["dubbed", "mixed"])
def test_video_dub_stays_below_full_scale(case, audio_mode):
    record, _directory = _project(case, video=True)

    _assert_within_full_scale(*_export(case, record, export_mode="media", audio_mode=audio_mode))


@pytest.mark.parametrize("audio_mode", ["dubbed", "mixed", "source"])
def test_video_with_sounds_stays_below_full_scale(case, monkeypatch, audio_mode):
    record, directory = _project(case, video=True)
    _add_sounds(case, monkeypatch, record, directory)

    _assert_within_full_scale(*_export(case, record, export_mode="media", audio_mode=audio_mode))


def test_source_video_without_sounds_is_left_alone(case):
    record, _directory = _project(case, video=True)

    exported, _path = _export(case, record, export_mode="media", audio_mode="source")

    assert "true_peak_db" not in exported.metadata_json


def test_voiceover_export_keeps_the_whole_picture_and_pads_the_sound(case):
    # A dub that ends long before the credits must not shorten the video.
    record, _directory = _project(case, video=True, video_seconds=60, speech_seconds=20)

    exported, path = _export(case, record, export_mode="media", audio_mode="dubbed")

    video_seconds, audio_seconds = _picture_and_sound_seconds(path)
    assert video_seconds == pytest.approx(60, abs=0.2)
    assert audio_seconds == pytest.approx(60, abs=0.2)
    assert exported.metadata_json["media_durations_ms"]["video"] == pytest.approx(60000, abs=200)


def test_mixed_export_keeps_speech_after_the_recording_sound_ends(case):
    # Matroska reports no stream durations: a sound that stops at 5 s of a
    # 10 s picture must not silence the translated speech from 5 to 8 s.
    record, _directory = _project(
        case,
        video=True,
        video_seconds=10,
        sound_seconds=5,
        speech_seconds=8,
        container="mkv",
    )

    _exported, path = _export(case, record, export_mode="media", audio_mode="mixed")

    assert _mean_volume(path, 5.5, 7.5) > -50
    assert _mean_volume(path, 1.0, 2.0) > -50


@pytest.mark.parametrize("format_name", ["wav", "mp3"])
def test_audio_only_mixed_export_keeps_the_speech_bitrate_and_sounds(
    case, monkeypatch, format_name
):
    # 3 s of recording, 8 s of speech: the export follows the longer track,
    # in the chosen bitrate, with the project's sounds mixed in.
    record, _directory = _project(case, video=False, source_seconds=3, speech_seconds=8)
    sound_mixes: list[str] = []

    def render(_context, audio, **_kwargs):
        sound_mixes.append(audio.id)
        return audio

    monkeypatch.setattr(workflow_export, "render_output_sounds", render)

    exported, path = _export(
        case,
        record,
        export_mode="media",
        audio_mode="mixed",
        format=format_name,
        bitrate="192k",
    )

    assert path.suffix == f".{format_name}"
    assert exported.role == "export_mixed_audio"
    assert soundtrack_export.probe_soundtrack_media(path)["duration"] == pytest.approx(8, abs=0.3)
    if format_name == "mp3":
        assert _audio_bit_rate(path) == 192000
    assert sound_mixes


@pytest.mark.parametrize("audio_mode", ["dubbed", "mixed"])
@pytest.mark.parametrize("format_name", ["mp3", "opus", "wav"])
def test_audio_only_export_stays_below_full_scale(case, audio_mode, format_name):
    record, _directory = _project(case, video=False)

    exported, path = _export(
        case, record, export_mode="audio", audio_mode=audio_mode, format=format_name
    )

    assert path.suffix == f".{format_name}"
    _assert_within_full_scale(exported, path)


@pytest.mark.parametrize("audio_mode", ["dubbed", "mixed"])
@pytest.mark.parametrize("format_name", ["mp3", "wav"])
def test_standalone_audio_export_stays_below_full_scale(case, audio_mode, format_name):
    # The standalone speech export keeps the speech's own format.
    record, _directory = _project(case, video=False, speech_format=format_name)

    exported, path = _export(
        case, record, export_mode="media", audio_mode=audio_mode, format=format_name
    )

    assert exported.role == (
        "export_mixed_audio" if audio_mode == "mixed" else "export_assembled_audio"
    )
    _assert_within_full_scale(exported, path)


def test_a_failed_measurement_still_publishes_the_export(case, monkeypatch, caplog):
    record, _directory = _project(case, video=True)
    real = soundtrack_export.run_audio_command

    def no_measuring(command, *args, **kwargs):
        if any("ebur128" in part for part in command):
            raise ValueError("no ebur128")
        return real(command, *args, **kwargs)

    monkeypatch.setattr(soundtrack_export, "run_audio_command", no_measuring)

    exported, path = _export(case, record, export_mode="media", audio_mode="dubbed")

    assert path.is_file()
    assert "true_peak_db" not in exported.metadata_json
    assert "integrated_lufs" not in exported.metadata_json
    assert "Could not measure the audio level" in caplog.text


@pytest.mark.parametrize(
    ("peaks", "encodes", "gain"),
    [
        ([-1.0], 0, None),
        ([-0.5], 0, None),
        ([0.9, -1.0], 1, -1.7),
        # Never a third encode, even when the second is still too high.
        ([0.9, 0.4], 1, -1.7),
    ],
)
def test_a_high_peak_is_encoded_once_more(tmp_path, monkeypatch, peaks, encodes, gain):
    readings = iter(peaks)
    monkeypatch.setattr(
        soundtrack_export,
        "measure_audio_levels",
        lambda *_args, **_kwargs: {"true_peak_db": next(readings), "integrated_lufs": -16.0},
    )
    finished = tmp_path / "out.m4a"
    finished.write_bytes(b"first")
    gains = []

    def encode_again(target, gain_db):
        gains.append(gain_db)
        target.write_bytes(b"second")

    levels = soundtrack_export.finish_peak_levels(
        finished, threading.Event(), encode_again=encode_again
    )

    assert len(gains) == encodes
    if gain is not None:
        assert gains[0] == pytest.approx(gain)
    assert finished.read_bytes() == (b"second" if encodes else b"first")
    assert levels["true_peak_db"] == peaks[-1]
    assert list(tmp_path.iterdir()) == [finished]


@pytest.mark.parametrize("speech_seconds", [4, 2])
def test_video_repeat_encodes_only_the_audio(tmp_path, monkeypatch, speech_seconds):
    """The second encode copies the picture and keeps the track's language."""
    from pandrator.web.exports import export_video

    master = tmp_path / "master.wav"
    _square(master, 330, speech_seconds)
    rendered = tmp_path / "rendered.mp4"
    _ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "color=c=black:s=160x90:d=4",
        "-i",
        str(master),
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-af",
        "apad",
        "-t",
        "4",
        "-metadata:s:a:0",
        "language=nld",
        str(rendered),
    )

    def video_packets(path):
        return subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-i",
                str(path),
                "-map",
                "0:v:0",
                "-c",
                "copy",
                "-f",
                "md5",
                "-",
            ],
            check=True,
            capture_output=True,
            text=True,
        ).stdout

    before = video_packets(rendered)
    assert _true_peak(rendered) > -0.5
    monkeypatch.setattr(export_video, "reserve_output_space", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(export_video, "check_output_io", lambda _context: None)
    monkeypatch.setattr(export_video, "output_io_options", lambda _context: {})

    levels = export_video._finish_video_peak_levels(
        SimpleNamespace(),
        rendered,
        master,
        ffmpeg_executable="ffmpeg",
        audio_bitrate="192k",
        duration_seconds=4.0,
        cancel_event=threading.Event(),
    )

    assert levels["true_peak_db"] <= -0.5
    assert video_packets(rendered) == before
    streams = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "a:0",
            "-show_entries",
            "stream_tags=language",
            "-of",
            "csv=p=0",
            str(rendered),
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert streams.strip() == "nld"
    # A voiceover that ends before the picture keeps its silence to the end.
    assert _picture_and_sound_seconds(rendered) == (
        pytest.approx(4, abs=0.1),
        pytest.approx(4, abs=0.1),
    )
