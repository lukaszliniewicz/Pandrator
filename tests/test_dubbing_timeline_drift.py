"""Long-dub drift, speech frame anchors and bounded tempo-change probes."""

from __future__ import annotations

import random
import shutil
import subprocess
import wave
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest

from pandrator.logic.dubbing import audio_sync
from pandrator.logic.dubbing.models import AudioAlignmentBlock
from pandrator.web.exports.workflow_output_assembly import _place_takes_in_speech_frames

ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg required")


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
    # The passage starts 2 s late and overruns its subtitle by 2 s.
    _place_takes_in_speech_frames(
        manifest,
        [block],
        [(rate * 2, rate * 9)],
        {"0001-0002": [0, 1]},
        rate,
        100,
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


def test_sped_up_merged_takes_share_the_shorter_spoken_span() -> None:
    rate = 24000
    manifest = [
        {"duration_ms": 4000, "target_start_ms": 0, "target_end_ms": 4000},
        {"duration_ms": 4000, "target_start_ms": 4000, "target_end_ms": 8000},
    ]
    block = AudioAlignmentBlock("0001-0002", "hello", 0, 8000, [], [1, 2])
    # Two 4 s takes at 1.25x occupy 6.4 s, plus 0.1 s between them.
    _place_takes_in_speech_frames(
        manifest, [block], [(0, round(6.4 * rate))], {"0001-0002": [0, 1]}, rate, 100
    )
    assert manifest[0]["start_frame"] == 0
    assert manifest[0]["end_frame"] == 75600
    assert manifest[1]["start_frame"] == 78000
    assert manifest[1]["end_frame"] == round(6.4 * rate)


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
