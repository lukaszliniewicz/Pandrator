"""A long book streams headerless PCM to FFmpeg; WAV refuses before reading audio."""

from __future__ import annotations

import wave
from unittest.mock import patch

import pytest

from pandrator.logic.media import audio_assembly as a


def _wav(path, rate=48000, channels=1):
    with wave.open(str(path), "wb") as writer:
        writer.setnchannels(channels)
        writer.setsampwidth(2)
        writer.setframerate(rate)
        writer.writeframes(b"\1\0" * rate * channels)


@pytest.mark.parametrize("output_format", ["mp3", "m4b", "opus", "flac"])
def test_compressed_formats_stream_past_four_gib(tmp_path, output_format):
    source = tmp_path / "take.wav"
    _wav(source)
    plan = a.build_audio_assembly_plan(
        [a.AudioAssemblyPart(path=source, expected_duration_ms=1000)],
        output_format=output_format,
        sample_rate_hz=48000,
    )
    real = a._copy_direct_pcm_wav

    def over_four_gib(path, writer, **kwargs):
        copied, bounds = real(path, writer, **kwargs)
        # 12.4 h of 48 kHz mono already streamed; a wave writer would have
        # raised struct.error at 2**32 bytes.
        return 2**32 + copied, bounds

    with patch.object(a, "_copy_direct_pcm_wav", over_four_gib):
        result = a._assemble_streaming(
            plan,
            tmp_path / f"out.{output_format}",
            work_dir=tmp_path / "work",
            ffmpeg_executable="ffmpeg",
            cancel_event=None,
            progress=None,
        )
    assert result.total_frames > 2**32
    assert (tmp_path / f"out.{output_format}").is_file()


def test_wav_is_refused_before_the_first_block_is_read(tmp_path):
    source = tmp_path / "take.wav"
    _wav(source)
    plan = a.build_audio_assembly_plan(
        [a.AudioAssemblyPart(path=source, expected_duration_ms=20 * 3600 * 1000)],
        output_format="wav",
        sample_rate_hz=48000,
    )
    with patch.object(a, "_copy_direct_pcm_wav") as copy:
        with pytest.raises(ValueError, match="M4B or FLAC") as raised:
            a._assemble_streaming(
                plan,
                tmp_path / "out.wav",
                work_dir=tmp_path / "work",
                ffmpeg_executable="ffmpeg",
                cancel_event=None,
                progress=None,
            )
        copy.assert_not_called()
    assert "hours" in str(raised.value)


def test_output_rate_and_channels_take_the_highest_up_to_48_khz(tmp_path):
    heading = tmp_path / "heading.wav"
    prose = tmp_path / "prose.wav"
    high = tmp_path / "high.wav"
    _wav(heading, rate=24000, channels=1)
    _wav(prose, rate=48000, channels=2)
    _wav(high, rate=96000, channels=2)
    assert a.highest_pcm_format([heading, prose]) == (48000, 2)
    assert a.highest_pcm_format([heading, high]) == (48000, 2)
