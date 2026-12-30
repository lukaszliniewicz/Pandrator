"""Real media-edit render regressions for frame snapping and long command graphs."""

from __future__ import annotations

import json
import random
import shutil
import subprocess
from pathlib import Path

import pytest

from pandrator.logic.dubbing.video_muxing import build_removal_only_video_command
from pandrator.logic.media.media_process import probe_media_timeline
from pandrator.logic.media_edit import (
    KeepRange,
    MediaCue,
    MediaWord,
    parse_caption_text,
    retime_cues,
    snap_keep_ranges_to_frames,
)

ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg required")
ffprobe = pytest.mark.skipif(not shutil.which("ffprobe"), reason="FFprobe required")


def _run(command: list[str]) -> None:
    subprocess.run(command, check=True, capture_output=True)


def _make_video(path: Path, fps: str, duration: int, audio_duration: int | None = None) -> None:
    audio = audio_duration if audio_duration is not None else duration
    _run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"color=c=black:s=160x90:r={fps}:d={duration}",
            "-f",
            "lavfi",
            "-i",
            f"sine=f=440:d={audio}",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-c:a",
            "aac",
            str(path),
        ]
    )


def _probe_durations(path: Path) -> dict[str, float]:
    result = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "stream=codec_type,duration",
            "-of",
            "json",
            str(path),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return {
        stream["codec_type"]: float(stream["duration"])
        for stream in json.loads(result.stdout)["streams"]
    }


def _ranges(count: int) -> list[KeepRange]:
    random.seed(3)
    ranges: list[KeepRange] = []
    cursor = 0
    for _ in range(count):
        start = cursor + random.randint(20, 80)
        end = start + random.randint(60, 120)
        cursor = end
        ranges.append(KeepRange(f"k{len(ranges):03d}", start, end, None))
    return ranges


def test_snapping_keeps_boundaries_on_one_frame_grid_without_gaps_or_overlaps() -> None:
    frame_rate = 29.97002997002997
    frame_ms = 1000.0 / frame_rate
    ranges = _ranges(60)
    snapped = snap_keep_ranges_to_frames(ranges, frame_rate)
    assert len(snapped) == len(ranges)
    for original, snapped_item in zip(ranges, snapped, strict=True):
        assert abs(snapped_item.start_ms - original.start_ms) <= frame_ms / 2 + 1
        assert abs(snapped_item.end_ms - original.end_ms) <= frame_ms / 2 + 1
        assert (
            abs(
                (snapped_item.end_ms - snapped_item.start_ms)
                - (original.end_ms - original.start_ms)
            )
            <= frame_ms + 1
        )
    for previous, current in zip(snapped, snapped[1:], strict=False):
        assert current.start_ms >= previous.end_ms
        assert abs(round(current.start_ms / frame_ms) - round(previous.end_ms / frame_ms)) == (
            round(current.start_ms / frame_ms) - round(previous.end_ms / frame_ms)
        )


@ffmpeg
@ffprobe
@pytest.mark.parametrize("fps", ("25", "30000/1001"))
@pytest.mark.parametrize("count", (60, 300))
def test_render_of_many_ranges_keeps_captions_and_media_in_step(
    tmp_path: Path, fps: str, count: int
) -> None:
    tag = fps.replace("/", "_")
    source = tmp_path / f"source_{tag}.mp4"
    _make_video(source, fps, 120)
    frame_rate = probe_media_timeline(source).frame_rate
    assert frame_rate is not None
    frame_ms = 1000.0 / frame_rate
    ranges = snap_keep_ranges_to_frames(_ranges(count), frame_rate)
    expected_ms = sum(item.end_ms - item.start_ms for item in ranges)
    cue = MediaCue("cue", ranges[-1].start_ms, ranges[-1].end_ms, "Hello world")
    retimed = retime_cues([cue], ranges)
    assert abs(retimed[0].end_ms - expected_ms) <= 1

    output = tmp_path / f"edited_{tag}_{count}.mp4"
    graph = tmp_path / f"edited_{tag}_{count}.ffgraph"
    command = build_removal_only_video_command(
        str(source),
        str(output),
        tuple((item.start_ms, item.end_ms) for item in ranges),
        has_audio=True,
        video_speed="fast",
        include_progress=True,
        filter_script_path=graph,
        frame_rate=frame_rate,
    )
    command[command.index("-preset") + 1] = "ultrafast"
    assert len(" ".join(command)) < 8000
    assert "-/filter_complex" in command
    assert graph.is_file()
    _run(command)

    durations = _probe_durations(output)
    assert abs(durations["video"] - expected_ms / 1000) <= frame_ms / 1000 + 0.002
    assert abs(durations["audio"] - expected_ms / 1000) <= frame_ms / 1000 + 0.002
    assert abs(durations["video"] - retimed[0].end_ms / 1000) <= frame_ms / 1000 + 0.002


@ffmpeg
@ffprobe
def test_media_edit_duration_comes_from_picture_when_audio_is_shorter(tmp_path: Path) -> None:
    source = tmp_path / "short_sound.mp4"
    _make_video(source, "25", 5, audio_duration=3)
    info = probe_media_timeline(source)
    assert info.duration_ms == 5000
    assert info.frame_rate == pytest.approx(25.0)
    output = tmp_path / "short_sound_edited.mp4"
    command = build_removal_only_video_command(
        str(source),
        str(output),
        [(0, info.duration_ms)],
        has_audio=True,
        frame_rate=info.frame_rate,
    )
    command[command.index("-preset") + 1] = "ultrafast"
    _run(command)
    durations = _probe_durations(output)
    assert durations["video"] == pytest.approx(5.0, abs=0.05)
    assert durations["audio"] == pytest.approx(3.0, abs=0.05)


@ffmpeg
@ffprobe
def test_variable_frame_rate_render_keeps_captions_in_step(tmp_path: Path) -> None:
    """Zoom, phone and screen recordings with pictures up to 2 s apart."""

    source = tmp_path / "vfr.mp4"
    _run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc=d=120:s=160x120:r=25",
            "-f",
            "lavfi",
            "-i",
            "sine=d=120",
            "-vf",
            "select='gte(t,60)+not(mod(n,43))'",
            "-fps_mode",
            "vfr",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-c:a",
            "aac",
            str(source),
        ]
    )
    info = probe_media_timeline(source)
    assert info.variable_frame_rate is True
    assert info.frame_rate is not None
    frame_ms = 1000.0 / info.frame_rate
    ranges = snap_keep_ranges_to_frames(
        [
            KeepRange(f"k{index}", index * 3000 + 137, index * 3000 + 137 + 2100, None)
            for index in range(39)
        ],
        info.frame_rate,
    )
    expected_ms = sum(item.end_ms - item.start_ms for item in ranges)
    retimed = retime_cues(
        [MediaCue("cue", ranges[-1].start_ms, ranges[-1].end_ms, "Hello")], ranges
    )
    assert abs(retimed[0].end_ms - expected_ms) <= 1
    output = tmp_path / "vfr_edited.mp4"
    graph = tmp_path / "vfr.ffgraph"
    command = build_removal_only_video_command(
        str(source),
        str(output),
        tuple((item.start_ms, item.end_ms) for item in ranges),
        has_audio=True,
        video_speed="fast",
        filter_script_path=graph,
        frame_rate=info.frame_rate,
        variable_frame_rate=info.variable_frame_rate,
    )
    command[command.index("-preset") + 1] = "ultrafast"
    assert f"fps={info.frame_rate:.6f},trim" in graph.read_text(encoding="utf-8")
    _run(command)
    durations = _probe_durations(output)
    assert abs(durations["video"] - expected_ms / 1000) <= frame_ms / 1000 + 0.002
    assert abs(durations["audio"] - expected_ms / 1000) <= frame_ms / 1000 + 0.002
    assert abs(durations["video"] - retimed[0].end_ms / 1000) <= frame_ms / 1000 + 0.002


def test_unknown_frame_grid_keeps_millisecond_behaviour(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pandrator.logic.media import media_process

    payload = (
        '{"streams": [{"duration": "5.0", "avg_frame_rate": "0/0",'
        ' "r_frame_rate": "0/0", "disposition": {}}],'
        ' "format": {"duration": "5.0"}}'
    )
    monkeypatch.setattr(
        media_process,
        "run_media_process",
        lambda *_args, **_kwargs: media_process.MediaProcessResult(0, payload),
    )
    monkeypatch.setattr(
        media_process,
        "probe_audio_stream",
        lambda *_args, **_kwargs: media_process.AudioStreamInfo(5000, 16000, 1),
    )
    info = media_process.probe_media_timeline("unknown.mp4")
    assert info.duration_ms == 5000
    assert info.frame_rate is None
    assert info.variable_frame_rate is False
    command = build_removal_only_video_command(
        "unknown.mp4",
        "edited.mp4",
        [(0, 5000)],
        has_audio=True,
        frame_rate=info.frame_rate,
        variable_frame_rate=info.variable_frame_rate,
    )
    rendered = " ".join(command)
    assert "trim=start=0.000:end=5.000" in rendered
    assert "atrim=start=0.000:end=5.000" in rendered
    assert "fps=" not in rendered


def test_captions_of_300_cuts_at_2997_end_with_the_picture() -> None:
    frame_rate = 30000 / 1001
    ranges = [KeepRange(f"k{i}", i * 1001, i * 1001 + 400, None) for i in range(300)]
    cue = MediaCue("last", ranges[-1].start_ms, ranges[-1].end_ms, "The end")
    (last,) = retime_cues([cue], ranges, frame_rate=frame_rate)
    frames = 300 * 12
    assert abs(last.end_ms - frames * 1000 / frame_rate) <= 1


def test_a_caption_without_word_times_survives_the_move_to_whole_frames() -> None:
    ranges = [KeepRange("a", 110, 990, None), KeepRange("b", 2_000, 3_000, None)]
    cues = [
        MediaCue("kept", 110, 990, "Kept"),
        MediaCue("cut", 990, 2_000, "Cut out"),
        MediaCue("next", 2_000, 3_000, "Next"),
    ]
    retimed = retime_cues(cues, ranges, frame_rate=25)
    assert [(cue.text, cue.start_ms, cue.end_ms) for cue in retimed] == [
        ("Kept", 0, 870),
        ("Next", 880, 1_880),
    ]


def test_what_the_whole_frames_cut_off_stays_inside_its_part() -> None:
    ranges = [KeepRange("a", 1_000, 2_010, None)]
    words = (MediaWord("Good", 1_000, 1_900), MediaWord("night", 2_001, 2_010))
    (cue,) = retime_cues(
        [MediaCue("all", 1_000, 2_010, "Good night", words=words, timing_source="words")],
        ranges,
        frame_rate=25,
    )
    assert (cue.start_ms, cue.end_ms, cue.text) == (0, 1_000, "Good night")
    assert [(word.start_ms, word.end_ms) for word in cue.words] == [(0, 900), (999, 1_000)]
    (tail,) = retime_cues([MediaCue("tail", 2_001, 2_010, "Tail")], ranges, frame_rate=25)
    assert (tail.start_ms, tail.end_ms) == (999, 1_000)


def test_style_marks_with_a_class_or_capitals_are_not_words() -> None:
    (cue,) = parse_caption_text(
        "WEBVTT\n\n00:00.000 --> 00:01.000\n<i.foreign>Hello</i> <B>you</B> &lt;b&gt;\n"
    )
    assert cue.text == "Hello you <b>"
