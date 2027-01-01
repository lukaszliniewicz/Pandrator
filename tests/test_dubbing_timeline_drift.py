"""Long-dub drift, speech frame anchors and bounded tempo-change probes."""

from __future__ import annotations

import random
import shutil
import subprocess
import threading
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pytest

from pandrator.logic.dubbing import audio_sync
from pandrator.logic.dubbing.models import AudioAlignmentBlock
from pandrator.web.exports.assembly_renderers import (
    RenderJob,
    _place_takes_in_speech_frames,
    render_by_subtitles,
)

ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg required")
SPEECH_RATE = 24_000


@ffmpeg
def test_two_thousand_trimmed_blocks_keep_their_start_and_diagnostics(tmp_path: Path) -> None:
    rate = 24000
    step = 3600
    count = 2000
    random.seed(1)
    blocks: list[AudioAlignmentBlock] = []
    for index in range(count):
        frames = random.randint(rate, 2 * rate)
        path = tmp_path / f"{index:06d}.wav"
        with wave.open(str(path), "wb") as audio:
            audio.setnchannels(1)
            audio.setsampwidth(2)
            audio.setframerate(rate)
            audio.writeframes(
                np.r_[np.zeros(rate // 2, "<i2"), np.full(frames, 8000, "<i2")].tobytes()
            )
        blocks.append(
            AudioAlignmentBlock(
                number=str(index + 1),
                text="x",
                start_ms=index * step,
                end_ms=index * step + 3000,
                audio_files=[path],
                subtitles=[index + 1],
            )
        )

    diagnostics: dict = {}
    speech_frames: list[tuple[int, int]] = []
    progress_calls: list[tuple[int, int]] = []
    output = audio_sync.align_audio_blocks(
        blocks,
        tmp_path,
        delay_start_ms=0,
        speed_up_percent=115,
        allow_slowdown=False,
        sentence_gap_ms=100,
        trim_silence=True,
        output_path=tmp_path / "aligned.wav",
        diagnostics=diagnostics,
        progress=lambda done, total: progress_calls.append((done, total)),
        speech_frames=speech_frames,
    )
    with wave.open(output, "rb") as audio:
        samples = np.frombuffer(audio.readframes(audio.getnframes()), "<i2")
    starts = np.flatnonzero((samples[1:] != 0) & (samples[:-1] == 0)) + 1
    if samples[0] != 0:
        starts = np.r_[0, starts]
    assert len(starts) == count
    assert len(speech_frames) == count
    assert len(progress_calls) == count
    assert progress_calls[0] == (1, count)
    assert progress_calls[-1] == (count, count)

    # Trimming keeps SILENCE_TRIM_LEAD_GUARD_MS of lead guard; the diagnostics
    # describe the written speech, and every block must stay on its cue grid.
    guard_ms = audio_sync.SILENCE_TRIM_LEAD_GUARD_MS
    offsets = starts / rate * 1000 - np.arange(count) * step - guard_ms
    # The guard keeps a slightly variable pre-roll, and the aligner tolerates
    # a small overrun without resampling; neither accumulates with block count.
    assert abs(float(np.mean(offsets[-50:])) - float(np.mean(offsets[:50]))) <= 20
    for index, detail in enumerate(diagnostics["blocks"]):
        assert abs(starts[index] / rate * 1000 - detail["speech_start_ms"] - guard_ms) <= 2
    assert (
        abs(speech_frames[-1][0] * 1000 / rate - diagnostics["blocks"][-1]["speech_start_ms"]) <= 1
    )


def test_takes_get_spoken_frames_and_old_rows_still_export() -> None:
    from pandrator.web.sounds.sound_mix_anchors import _frame_bounds

    rate = 24000
    manifest = [
        {"duration_ms": 3000, "target_start_ms": 0, "target_end_ms": 4000},
        {"duration_ms": 4000, "target_start_ms": 4000, "target_end_ms": 7000},
    ]
    block = AudioAlignmentBlock("0001-0002", "hello", 0, 7000, [], [1, 2])
    # The passage starts 2 s late and overruns its subtitle by 2 s; the second
    # take follows the first after the 100 ms sentence gap.
    _place_takes_in_speech_frames(
        manifest,
        [block],
        [[(rate * 2, rate * 5), (rate * 5 + rate // 10, rate * 9)]],
        {"0001-0002": [0, 1]},
        rate,
    )
    assert manifest[0]["start_frame"] == rate * 2
    assert manifest[1]["end_frame"] == rate * 9
    # A sound after the second take follows its real last word, not 7 s.
    assert _frame_bounds(manifest[1], metadata={}, source_is_base=True, base_rate=rate) == (
        manifest[1]["start_frame"],
        rate * 9,
    )
    # The speech may be a track of its own beside the recording: the frames say their rate.
    assert _frame_bounds(manifest[1], metadata={}, source_is_base=False, base_rate=48000)[1] == (
        48000 * 9
    )
    # An older assembly without spoken frames still resolves from its cue times.
    old_row = {"target_start_ms": 4000, "target_end_ms": 7000}
    assert _frame_bounds(old_row, metadata={}, source_is_base=True, base_rate=rate) == (
        4000 * rate // 1000,
        7000 * rate // 1000,
    )


def test_sped_up_merged_takes_keep_their_own_spoken_frames() -> None:
    rate = 24000
    manifest = [
        {"duration_ms": 4000, "target_start_ms": 0, "target_end_ms": 4000},
        {"duration_ms": 4000, "target_start_ms": 4000, "target_end_ms": 8000},
    ]
    block = AudioAlignmentBlock("0001-0002", "hello", 0, 8000, [], [1, 2])
    # Two 4 s takes at 1.25x are 3.2 s each, with 0.1 s between them.
    _place_takes_in_speech_frames(
        manifest, [block], [[(0, 76_800), (79_200, 156_000)]], {"0001-0002": [0, 1]}, rate
    )
    assert manifest[0]["start_frame"] == 0
    assert manifest[0]["end_frame"] == 76_800
    assert manifest[1]["start_frame"] == 79_200
    assert manifest[1]["end_frame"] == 156_000


def test_tempo_change_uses_configured_ffmpeg_and_a_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source.wav"
    destination = tmp_path / "faster.wav"
    with wave.open(str(source), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(24000)
        audio.writeframes(np.zeros(24000, "<i2").tobytes())
    monkeypatch.setenv("PANDRATOR_FFMPEG_EXE", "/custom/ffmpeg")
    captured = {}

    def capture(command, **kwargs):
        captured["command"] = command
        captured["kwargs"] = kwargs

    with patch("pandrator.logic.media.media_process.run_media_process", side_effect=capture):
        audio_sync._speed_up_wav_streaming(
            source,
            destination,
            1.5,
            sample_rate_hz=24000,
            channels=1,
            cancel_event=None,
        )
    assert captured["command"][0] == "/custom/ffmpeg"
    assert captured["kwargs"]["timeout_seconds"] > 600


def test_subtitle_filter_probe_has_a_timeout_and_hidden_window() -> None:
    from pandrator.logic import ffmpeg_subtitles

    ffmpeg_subtitles._FFMPEG_SUBTITLES_SUPPORT_CACHE.clear()
    captured = {}

    def capture(command, **kwargs):
        captured["command"] = command
        captured["kwargs"] = kwargs
        return subprocess.CompletedProcess(command, 0, stdout="subtitles", stderr="")

    with patch.object(subprocess, "run", side_effect=capture):
        assert ffmpeg_subtitles._ffmpeg_supports_subtitles_filter("ffmpeg")
    assert captured["kwargs"]["timeout"] == 30
    assert "creationflags" in captured["kwargs"]


def _write_take(path: Path, *runs: tuple[str, int]) -> Path:
    """A mono 16-bit WAV of runs: "s" is silence, "x" is sound, each in milliseconds."""
    pieces = [
        np.full(SPEECH_RATE * milliseconds // 1000, 0 if kind == "s" else 8000, "<i2")
        for kind, milliseconds in runs
    ]
    with wave.open(str(path), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(SPEECH_RATE)
        audio.writeframes(np.concatenate(pieces).tobytes())
    return path


def _block(
    folder: Path, takes: list[list[tuple[str, int]]], *, start_ms: int, end_ms: int
) -> AudioAlignmentBlock:
    files = [_write_take(folder / f"take-{index}.wav", *runs) for index, runs in enumerate(takes)]
    return AudioAlignmentBlock("0001", "hello", start_ms, end_ms, files, [1])


def _align_block(
    folder: Path, block: AudioAlignmentBlock, *, speed_up_percent: int = 100, trim: bool = False
) -> tuple[list[list[tuple[int, int]]], list[tuple[int, int]]]:
    take_frames: list[list[tuple[int, int]]] = []
    speech_frames: list[tuple[int, int]] = []
    audio_sync.align_audio_blocks(
        [block],
        folder,
        delay_start_ms=0,
        speed_up_percent=speed_up_percent,
        allow_slowdown=False,
        sentence_gap_ms=100,
        trim_silence=trim,
        output_path=folder / "aligned.wav",
        take_frames=take_frames,
        speech_frames=speech_frames,
    )
    return take_frames, speech_frames


# The trim keeps 40 ms before the first sound and 80 ms after the last one, so a
# 10 s lead of silence loses 9,960 ms (239,040 frames) and a 10 s tail loses
# 9,920 ms (238,080 frames). A 100 ms gap is 2,400 frames.


@ffmpeg
def test_front_trim_places_each_recording_in_the_trimmed_block(tmp_path: Path) -> None:
    block = _block(
        tmp_path,
        [[("s", 10_000), ("x", 1_000)], [("x", 1_000)]],
        start_ms=0,
        end_ms=10_000,
    )
    take_frames, speech_frames = _align_block(tmp_path, block, trim=True)
    # The first recording ends 24,960 frames after the block's start, and the
    # second begins 2,400 frames later.
    assert take_frames == [[(0, 24_960), (27_360, 51_360)]]
    assert speech_frames == [(0, 51_360)]


@ffmpeg
def test_tempo_change_divides_each_recording_place_by_the_speed(tmp_path: Path) -> None:
    # The trimmed block is 2,140 ms, so a 1,712 ms window asks for 1.25x.
    block = _block(
        tmp_path,
        [[("s", 10_000), ("x", 1_000)], [("x", 1_000)]],
        start_ms=0,
        end_ms=1_712,
    )
    take_frames, speech_frames = _align_block(tmp_path, block, speed_up_percent=125, trim=True)
    [(block_start, block_end)] = speech_frames
    (first_start, first_end), (second_start, second_end) = take_frames[0]
    # FFmpeg's atempo output is a few frames short of 1.25x (41,085 against 41,088 here),
    # so each place is measured against the block's own length: within one frame of its
    # trimmed position times that scale.
    block_frames = block_end - block_start
    assert abs(block_frames - 51_360 / 1.25) <= 5
    scale = block_frames / 51_360
    assert first_start == block_start
    assert abs((first_end - block_start) - 24_960 * scale) <= 1
    assert abs((second_start - block_start) - 27_360 * scale) <= 1
    assert second_end == block_end


@ffmpeg
def test_trailing_silence_is_cut_from_the_last_recording(tmp_path: Path) -> None:
    block = _block(
        tmp_path,
        [[("x", 1_000)], [("x", 1_000), ("s", 10_000)]],
        start_ms=0,
        end_ms=10_000,
    )
    take_frames, speech_frames = _align_block(tmp_path, block, trim=True)
    # The last recording keeps its 80 ms guard and ends where the block ends.
    assert take_frames == [[(0, 24_000), (26_400, 52_320)]]
    assert speech_frames == [(0, 52_320)]


@ffmpeg
def test_silence_at_both_edges_is_cut_from_the_first_and_last_recording(
    tmp_path: Path,
) -> None:
    block = _block(
        tmp_path,
        [[("s", 10_000), ("x", 1_000)], [("x", 1_000), ("s", 10_000)]],
        start_ms=0,
        end_ms=10_000,
    )
    take_frames, speech_frames = _align_block(tmp_path, block, trim=True)
    assert take_frames == [[(0, 24_960), (27_360, 53_280)]]
    assert speech_frames == [(0, 53_280)]


@ffmpeg
def test_single_recording_keeps_the_bounds_of_its_block(tmp_path: Path) -> None:
    block = _block(tmp_path, [[("s", 10_000), ("x", 1_000)]], start_ms=0, end_ms=10_000)
    take_frames, speech_frames = _align_block(tmp_path, block, trim=True)
    assert take_frames == [[(0, 24_960)]]
    assert speech_frames == [(0, 24_960)]


@ffmpeg
def test_three_recordings_keep_their_order_and_gaps(tmp_path: Path) -> None:
    block = _block(
        tmp_path,
        [
            [("s", 10_000), ("x", 1_000)],
            [("x", 1_000)],
            [("x", 1_000), ("s", 10_000)],
        ],
        start_ms=0,
        end_ms=10_000,
    )
    take_frames, speech_frames = _align_block(tmp_path, block, trim=True)
    assert take_frames == [[(0, 24_960), (27_360, 51_360), (53_760, 79_680)]]
    assert speech_frames == [(0, 79_680)]


@ffmpeg
def test_untrimmed_block_places_are_the_takes_own_frames(tmp_path: Path) -> None:
    # The block starts 2 s into the file, so its places carry that offset.
    block = _block(
        tmp_path,
        [[("s", 10_000), ("x", 1_000)], [("x", 1_000)]],
        start_ms=2_000,
        end_ms=12_000,
    )
    take_frames, speech_frames = _align_block(tmp_path, block)
    assert take_frames == [[(48_000, 312_000), (314_400, 338_400)]]
    assert speech_frames == [(48_000, 338_400)]


def _render_two_takes(
    folder: Path, *, speed: float, window_end_ms: int
) -> tuple[list[dict], object]:
    """Run the subtitle route over two takes that share one passage."""
    (folder / "job").mkdir()
    loaded = []
    durations_ms = [11_000, 1_000]
    runs = [[("s", 10_000), ("x", 1_000)], [("x", 1_000)]]
    for index, take_runs in enumerate(runs):
        segment = SimpleNamespace(
            id=f"segment-{index}",
            revision=1,
            ordinal=index,
            source_segment_ids_json=[f"cue-{index}"],
            alignment_group="scene",
            node_kind="speech",
            speaker=None,
            text=f"Line {index}",
            optimized_text=None,
        )
        take = SimpleNamespace(id=f"take-{index}", revision=1, kind="speech")
        artifact = SimpleNamespace(id=f"artifact-{index}")
        path = _write_take(folder / f"passage-{index}.wav", *take_runs)
        loaded.append((segment, take, artifact, path, durations_ms[index]))
    half = window_end_ms // 2
    cue_times = {"cue-0": (0, half, 1), "cue-1": (half, window_end_ms, 2)}
    job = RenderJob(
        assembly_id="places-route",
        loaded=loaded,
        resolved={},
        audio_settings={
            "synchronization_speed": speed,
            "synchronization_delay_ms": 0,
            "synchronization_sentence_gap_ms": 100,
            "synchronization_slowdown_enabled": False,
            "synchronization_trim_silence": True,
        },
        is_audiobook=False,
        directed=set(),
        output_format="wav",
        bitrate="",
        sample_rate_hz=SPEECH_RATE,
        channels=1,
        folder=folder / "job",
        destination=folder / "output.wav",
        prove=lambda: None,
        prove_once=lambda: None,
        reserve=lambda _bytes, _label: None,
        progress=lambda _fraction, _detail: None,
        cancel_event=threading.Event(),
    )
    rendered = render_by_subtitles(job, cue_times)
    return rendered.manifest, rendered.result


@ffmpeg
def test_manifest_takes_keep_their_own_places_after_trimming(tmp_path: Path) -> None:
    manifest, result = _render_two_takes(tmp_path, speed=1.0, window_end_ms=10_000)
    first, second = manifest
    assert (first["start_frame"], first["end_frame"]) == (0, 24_960)
    assert (second["start_frame"], second["end_frame"]) == (27_360, 51_360)
    assert first["sample_rate_hz"] == SPEECH_RATE
    # The block keeps its 10 s window; the speech ends at 51,360 and the rest is silence.
    assert result.total_frames == 10 * SPEECH_RATE


@ffmpeg
def test_manifest_takes_follow_a_sped_up_block(tmp_path: Path) -> None:
    manifest, result = _render_two_takes(tmp_path, speed=1.25, window_end_ms=1_712)
    first, second = manifest
    # FFmpeg's atempo output is a few frames short of 1.25x, so allow three frames.
    assert abs(first["end_frame"] - 24_960 / 1.25) <= 3
    assert abs(second["start_frame"] - 27_360 / 1.25) <= 3
    # The tight window is filled by the speech, so the last take ends within rounding of it.
    assert 0 <= result.total_frames - second["end_frame"] <= 5
