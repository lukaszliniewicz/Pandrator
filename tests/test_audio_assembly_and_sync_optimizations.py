"""Regression tests for Story 8.4: audio assembly fades, dubbing sync, export bundles, and WAV durations."""

from __future__ import annotations

import array
import ast
import io
import json
import math
import os
import shutil
import subprocess
import threading
import tracemalloc
import wave
import zipfile
from datetime import timedelta
from pathlib import Path
from typing import Any, cast
from unittest import mock

import numpy as np
import pytest
from pydub import AudioSegment

from pandrator.logic import audio_processor
from pandrator.logic.dubbing import audio_sync
from pandrator.logic.dubbing.models import AudioAlignmentBlock
from pandrator.web import audio_assembly
from pandrator.web import models as m
from pandrator.web.accounts.execution_actor import (
    actor_from_principal,
    actor_from_storage,
    execution_actor_scope,
)
from pandrator.web.api import create_app
from pandrator.web.application_services import ApplicationServices
from pandrator.web.audio_assembly import (
    PCM_COPY_FRAMES,
    PYDUB_BACKEND,
    STREAMING_BACKEND,
    AudioAssemblyPart,
    AudioEncodingSettings,
    AudioSilenceInsertion,
    assemble_audio_plan,
    build_audio_assembly_plan,
    compose_audio,
)
from pandrator.web.auth import BootstrapTokenStore, Principal
from pandrator.web.job_execution import JobLease, current_job_lease
from pandrator.web.media_process import MediaProcessCancelled, MediaProcessError
from pandrator.web.project_export_bundles import (
    _BUNDLE_DEFLATE_LEVEL,
    _PRECOMPRESSED_ZIP_EXTENSIONS,
    ProjectExportBundleError,
    ProjectExportBundleService,
    _allowed_zip_compress_types,
    _zip_compress_type,
)
from pandrator.web.project_operations import TranslationProjectOperationService
from pandrator.web.translation_projects import create_branches_in_session, create_project_in_session
from tests.web_test_support import prepare_web_test_data_root


def _write_pcm_wav(
    path: Path,
    pcm_bytes: bytes,
    *,
    sample_rate: int = 24000,
    channels: int = 1,
    sample_width: int = 2,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as writer:
        writer.setnchannels(channels)
        writer.setsampwidth(sample_width)
        writer.setframerate(sample_rate)
        writer.writeframes(pcm_bytes)
    return path


def _sine_pcm_16(
    *,
    frames: int,
    sample_rate: int = 24000,
    channels: int = 1,
    frequency_hz: float = 440.0,
    amplitude: int = 20000,
) -> bytes:
    t = np.arange(frames, dtype=np.float64) / float(sample_rate)
    mono = np.round(np.sin(2.0 * math.pi * frequency_hz * t) * amplitude).astype("<i2")
    if channels == 1:
        return mono.tobytes()
    right = np.round(np.cos(2.0 * math.pi * (frequency_hz * 1.25) * t) * amplitude).astype("<i2")
    return np.stack([mono, right], axis=1).tobytes()


def _reference_rms_fraction(frame: bytes, sample_width: int) -> float:
    if sample_width <= 0:
        return 0.0
    samples = len(frame) // sample_width
    if samples <= 0:
        return 0.0
    total = 0.0
    for offset in range(0, samples * sample_width, sample_width):
        value = int.from_bytes(frame[offset : offset + sample_width], "little", signed=True)
        total += float(value) * float(value)
    full_scale = float(1 << (8 * sample_width - 1))
    return math.sqrt(total / samples) / full_scale


# ---------------------------------------------------------------------------
# R11: Matching PCM WAV streaming assembly with in-process linear fades
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg parity check requires ffmpeg")
@pytest.mark.parametrize(
    ("channels", "sample_rate", "nframes", "fade_in_ms", "fade_out_ms"),
    [
        (1, 24000, 2400, 25, 30),  # normal mono
        (2, 24000, 2400, 20, 35),  # normal stereo
        (1, 24000, 1200, 35, 35),  # overlapping mono (fade_in + fade_out > duration)
        (2, 24000, 1200, 40, 40),  # overlapping stereo
        (1, 24000, 1200, 50, 0),  # fade-in only equal to duration
        (1, 24000, 1200, 0, 50),  # fade-out only equal to duration
        (1, 24000, 1200, 120, 120),  # fade > duration (clamped)
        (1, 22050, 2205, 10, 10),  # half-integer frame count: 220.5 -> 221 (rem 500)
        (2, 44100, 4410, 25, 25),  # half-integer frame count: 1102.5 -> 1103 (rem 500)
        (1, 44100, 4410, 11, 11),  # fractional remainder < 500: 485.1 (rem 100)
        (1, 22050, 2205, 11, 11),  # fractional remainder > 500: 242.55 (rem 550)
        (2, 44100, 4410, 19, 19),  # fractional remainder > 500: 837.9 (rem 900)
        (1, 22050, 2205, 100, 100),  # full-duration fade (fade_out_frames == total_source_frames)
    ],
)
def test_streaming_in_process_fade_matches_ffmpeg_afade_bit_for_bit_with_zero_spawns(
    tmp_path: Path,
    channels: int,
    sample_rate: int,
    nframes: int,
    fade_in_ms: int,
    fade_out_ms: int,
) -> None:
    rng = np.random.default_rng(1234 + channels + fade_in_ms + fade_out_ms)
    samples = rng.integers(-32768, 32768, size=(nframes, channels), dtype="<i2")
    source = _write_pcm_wav(
        tmp_path / "source.wav",
        samples.tobytes(),
        sample_rate=sample_rate,
        channels=channels,
    )
    expected_ms = int(round(nframes * 1000 / sample_rate))
    part = AudioAssemblyPart(
        source,
        expected_duration_ms=expected_ms,
        fade_in_ms=fade_in_ms,
        fade_out_ms=fade_out_ms,
    )
    plan = build_audio_assembly_plan(
        [part],
        output_format="wav",
        sample_rate_hz=sample_rate,
        channels=channels,
    )
    in_process_dest = tmp_path / "in-process.wav"
    with (
        mock.patch.object(audio_assembly, "_normalize_part") as normalize_mock,
        mock.patch.object(audio_assembly, "run_media_process") as media_proc_mock,
    ):
        result = assemble_audio_plan(
            plan,
            in_process_dest,
            backend=STREAMING_BACKEND,
            work_dir=tmp_path / "work",
        )
    normalize_mock.assert_not_called()
    media_proc_mock.assert_not_called()
    assert result.total_frames == nframes

    # Run FFmpeg afade directly via _normalize_part for bit-exact reference comparison.
    ffmpeg_dest = tmp_path / "ffmpeg-ref.wav"
    audio_assembly._normalize_part(
        part,
        ffmpeg_dest,
        plan.encoding,
        ffmpeg_executable=shutil.which("ffmpeg") or "ffmpeg",
        cancel_event=None,
    )

    with wave.open(str(in_process_dest), "rb") as got_reader:
        got_pcm = got_reader.readframes(got_reader.getnframes())
    with wave.open(str(ffmpeg_dest), "rb") as ref_reader:
        ref_pcm = ref_reader.readframes(ref_reader.getnframes())

    assert got_pcm == ref_pcm


def test_streaming_fades_zero_frame_wav_multi_chunk_internal_silences_and_bounded_memory(
    tmp_path: Path,
) -> None:
    sample_rate = 24000
    empty_wav = _write_pcm_wav(tmp_path / "empty.wav", b"", sample_rate=sample_rate, channels=1)

    # Multi-chunk (> PCM_COPY_FRAMES = 65536) WAV with internal silences.
    long_frames = PCM_COPY_FRAMES * 2 + 4096
    long_pcm = _sine_pcm_16(frames=long_frames, sample_rate=sample_rate, channels=1)
    long_wav = _write_pcm_wav(tmp_path / "long.wav", long_pcm, sample_rate=sample_rate, channels=1)

    silence_offset = PCM_COPY_FRAMES + 500
    internal = (AudioSilenceInsertion(offset_frames=silence_offset, sample_rate_hz=sample_rate, duration_ms=100),)
    expected_silence_frames = round(100 * sample_rate / 1000)
    plan = build_audio_assembly_plan(
        [
            AudioAssemblyPart(empty_wav, 0, fade_in_ms=20, fade_out_ms=20),
            AudioAssemblyPart(
                long_wav,
                int(round(long_frames * 1000 / sample_rate)),
                silence_before_ms=50,
                fade_in_ms=30,
                fade_out_ms=40,
                internal_silences=internal,
            ),
        ],
        output_format="wav",
        sample_rate_hz=sample_rate,
        channels=1,
        chapters=[(0, "Empty"), (1, "Long")],
    )
    destination = tmp_path / "assembled.wav"

    with (
        mock.patch.object(audio_assembly, "_normalize_part") as normalize_mock,
        mock.patch.object(audio_assembly, "run_media_process") as media_proc_mock,
    ):
        tracemalloc.start()
        try:
            result = assemble_audio_plan(
                plan,
                destination,
                backend=STREAMING_BACKEND,
                work_dir=tmp_path / "work",
            )
            _current, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

    normalize_mock.assert_not_called()
    media_proc_mock.assert_not_called()
    assert peak < 8 * 1024 * 1024

    before_frames = int(round(sample_rate * 50 / 1000))
    assert result.part_start_frames == (0, before_frames)
    assert result.part_end_frames == (0, before_frames + long_frames + expected_silence_frames)
    assert result.total_frames == before_frames + long_frames + expected_silence_frames
    assert result.chapter_starts_ms == (0, 50)

    with wave.open(str(destination), "rb") as reader:
        out_samples = np.frombuffer(reader.readframes(reader.getnframes()), dtype="<i2")
    src_samples = np.frombuffer(long_pcm, dtype="<i2")

    # Leading silence before part 1 is silent.
    assert np.all(out_samples[:before_frames] == 0)
    # First sample of faded take is muted (gain = 0 / fade_in_frames).
    assert out_samples[before_frames] == 0
    # Interior samples before internal silence are untouched bit-for-bit.
    fade_in_frames = int(round(sample_rate * 30 / 1000))
    assert np.array_equal(
        out_samples[before_frames + fade_in_frames : before_frames + silence_offset],
        src_samples[fade_in_frames:silence_offset],
    )
    # Internal silence sits at exact source offset boundary.
    sil_start = before_frames + silence_offset
    sil_end = sil_start + expected_silence_frames
    assert np.all(out_samples[sil_start:sil_end] == 0)
    # Interior samples after internal silence (before fade-out) are untouched bit-for-bit.
    fade_out_frames = int(round(sample_rate * 40 / 1000))
    fade_out_src_start = long_frames - fade_out_frames
    assert np.array_equal(
        out_samples[sil_end : sil_end + (fade_out_src_start - silence_offset)],
        src_samples[silence_offset:fade_out_src_start],
    )
    # Tail samples are attenuated by fade-out.
    tail_out = out_samples[sil_end + (fade_out_src_start - silence_offset) :]
    assert len(tail_out) == fade_out_frames
    assert int(np.max(np.abs(tail_out[-10:]))) < int(np.max(np.abs(src_samples[-10:])))


@pytest.mark.parametrize("channels", [1, 2])
def test_streaming_fade_chunk_boundary_continuation_internal_silences_and_mid_copy_cancel(
    tmp_path: Path,
    channels: int,
) -> None:
    sample_rate = 24000
    nframes = 2400  # 100 ms
    rng = np.random.default_rng(9000 + channels)
    samples = rng.integers(-32768, 32768, size=(nframes, channels), dtype="<i2")
    source = _write_pcm_wav(
        tmp_path / f"chunked-{channels}.wav",
        samples.tobytes(),
        sample_rate=sample_rate,
        channels=channels,
    )

    # 1. Split both fade-in (720 frames) and fade-out (720 frames) across PCM_COPY_FRAMES=256.
    part = AudioAssemblyPart(source, expected_duration_ms=100, fade_in_ms=30, fade_out_ms=30)
    plan = build_audio_assembly_plan(
        [part], output_format="wav", sample_rate_hz=sample_rate, channels=channels
    )
    single_chunk_dest = tmp_path / f"single-{channels}.wav"
    multi_chunk_dest = tmp_path / f"multi-{channels}.wav"
    assemble_audio_plan(plan, single_chunk_dest, backend=STREAMING_BACKEND)
    with mock.patch.object(audio_assembly, "PCM_COPY_FRAMES", 256):
        assemble_audio_plan(plan, multi_chunk_dest, backend=STREAMING_BACKEND)

    with wave.open(str(single_chunk_dest), "rb") as r1, wave.open(str(multi_chunk_dest), "rb") as r2:
        single_pcm = r1.readframes(r1.getnframes())
        multi_pcm = r2.readframes(r2.getnframes())
    assert multi_pcm == single_pcm

    if shutil.which("ffmpeg"):
        ff_ref = tmp_path / f"ff-chunk-{channels}.wav"
        audio_assembly._normalize_part(
            part,
            ff_ref,
            plan.encoding,
            ffmpeg_executable=shutil.which("ffmpeg") or "ffmpeg",
            cancel_event=None,
        )
        with wave.open(str(ff_ref), "rb") as r_ff:
            assert multi_pcm == r_ff.readframes(r_ff.getnframes())

    # 2. Internal silences placed INSIDE both fade-in (offset 300 < 720) and fade-out (offset 2000 > 1680).
    internal = (
        AudioSilenceInsertion(offset_frames=300, sample_rate_hz=sample_rate, duration_ms=10),
        AudioSilenceInsertion(offset_frames=2000, sample_rate_hz=sample_rate, duration_ms=10),
    )
    sil_frames = round(10 * sample_rate / 1000)
    part_with_sil = AudioAssemblyPart(
        source,
        expected_duration_ms=100,
        fade_in_ms=30,
        fade_out_ms=30,
        internal_silences=internal,
    )
    sil_plan = build_audio_assembly_plan(
        [part_with_sil], output_format="wav", sample_rate_hz=sample_rate, channels=channels
    )
    sil_dest = tmp_path / f"sil-in-fade-{channels}.wav"
    with mock.patch.object(audio_assembly, "PCM_COPY_FRAMES", 256):
        assemble_audio_plan(sil_plan, sil_dest, backend=STREAMING_BACKEND)

    bpf = 2 * channels
    expected_with_sil = (
        single_pcm[: 300 * bpf]
        + (b"\0" * (sil_frames * bpf))
        + single_pcm[300 * bpf : 2000 * bpf]
        + (b"\0" * (sil_frames * bpf))
        + single_pcm[2000 * bpf :]
    )
    with wave.open(str(sil_dest), "rb") as r_sil:
        assert r_sil.readframes(r_sil.getnframes()) == expected_with_sil

    # 3. Mid-copy cancellation fires inside _copy_direct_pcm_wav after the first chunk.
    cancel_event = threading.Event()
    chunks_read = 0
    real_wave_open = wave.open

    class _CancellingReader:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def __enter__(self) -> _CancellingReader:
            self._inner.__enter__()
            return self

        def __exit__(self, *args: Any) -> None:
            self._inner.__exit__(*args)

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

        def readframes(self, count: int) -> bytes:
            nonlocal chunks_read
            data = self._inner.readframes(count)
            chunks_read += 1
            if chunks_read == 1:
                cancel_event.set()
            return data

    def wrapped_open(file: Any, mode: str = "rb", *args: Any, **kwargs: Any) -> Any:
        handle = real_wave_open(file, mode, *args, **kwargs)
        if mode == "rb" and Path(str(file)) == source:
            return _CancellingReader(handle)
        return handle

    cancel_dest = tmp_path / f"mid-cancel-{channels}.wav"
    with (
        mock.patch.object(audio_assembly, "PCM_COPY_FRAMES", 256),
        mock.patch.object(audio_assembly.wave, "open", side_effect=wrapped_open),
        pytest.raises(MediaProcessCancelled),
    ):
        assemble_audio_plan(plan, cancel_dest, backend=STREAMING_BACKEND, cancel_event=cancel_event)
    assert chunks_read == 1
    assert not cancel_dest.exists()

    # 4. Direct _apply_linear_pcm_fade guards reject non-positive channels and misaligned bytes.
    with pytest.raises(ValueError, match="channel"):
        audio_assembly._apply_linear_pcm_fade(
            b"\x00\x00",
            chunk_start_frame=0,
            total_source_frames=1,
            channels=0,
            fade_in_frames=1,
            fade_out_frames=0,
        )
    with pytest.raises(ValueError, match="misaligned"):
        audio_assembly._apply_linear_pcm_fade(
            b"\x00\x01\x02",
            chunk_start_frame=0,
            total_source_frames=1,
            channels=channels,
            fade_in_frames=1,
            fade_out_frames=0,
        )


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="Encoded MP3 output requires ffmpeg")
def test_streaming_faded_encoded_mp3_spawns_zero_normalize_and_one_final_encode(
    tmp_path: Path,
) -> None:
    sample_rate = 24000
    sources = [
        _write_pcm_wav(
            tmp_path / f"seg-{idx}.wav",
            _sine_pcm_16(frames=2400, sample_rate=sample_rate, frequency_hz=330.0 + idx * 40),
            sample_rate=sample_rate,
        )
        for idx in range(4)
    ]
    plan = build_audio_assembly_plan(
        [AudioAssemblyPart(src, 100, fade_in_ms=20, fade_out_ms=20) for src in sources],
        output_format="mp3",
        bitrate="128k",
        sample_rate_hz=sample_rate,
        channels=1,
    )
    dest = tmp_path / "faded.mp3"
    real_run = audio_assembly.run_media_process
    with (
        mock.patch.object(audio_assembly, "_normalize_part") as normalize_mock,
        mock.patch.object(audio_assembly, "run_media_process", wraps=real_run) as run_mock,
    ):
        result = assemble_audio_plan(plan, dest, backend=STREAMING_BACKEND)

    normalize_mock.assert_not_called()
    assert run_mock.call_count == 1
    assert dest.is_file()
    assert result.duration_ms == 400


def test_streaming_fade_error_paths_missing_truncated_misaligned_cancel_and_before_io(
    tmp_path: Path,
) -> None:
    encoding = AudioEncodingSettings(output_format="wav", sample_rate_hz=24000, channels=1)

    # 1. Missing file raises FileNotFoundError.
    missing_plan = build_audio_assembly_plan(
        [AudioAssemblyPart(tmp_path / "does-not-exist.wav", 100, fade_in_ms=10)],
        output_format="wav",
        sample_rate_hz=24000,
        channels=1,
    )
    with pytest.raises(FileNotFoundError):
        assemble_audio_plan(missing_plan, tmp_path / "out-missing.wav", backend=STREAMING_BACKEND)

    # 2. Truncated WAV raises MediaProcessError.
    truncated = _write_pcm_wav(
        tmp_path / "truncated.wav",
        _sine_pcm_16(frames=2400, sample_rate=24000),
        sample_rate=24000,
    )
    raw_wav = truncated.read_bytes()
    truncated.write_bytes(raw_wav[:-400])
    out_buf = io.BytesIO()
    with wave.open(out_buf, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(24000)
        with pytest.raises(MediaProcessError, match="declared frame bounds"):
            audio_assembly._copy_direct_pcm_wav(
                truncated,
                writer,
                encoding=encoding,
                cancel_event=None,
                fade_in_ms=10,
                fade_out_ms=10,
            )

    # 3. Misaligned PCM chunk raises MediaProcessError naming corrupt alignment.
    valid = _write_pcm_wav(
        tmp_path / "valid.wav",
        _sine_pcm_16(frames=480, sample_rate=24000),
        sample_rate=24000,
    )

    class _MisalignedReader:
        def __enter__(self) -> _MisalignedReader:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def getcomptype(self) -> str:
            return "NONE"

        def getsampwidth(self) -> int:
            return 2

        def getframerate(self) -> int:
            return 24000

        def getnchannels(self) -> int:
            return 1

        def getnframes(self) -> int:
            return 100

        def readframes(self, _n: int) -> bytes:
            return b"\x01\x02\x03"  # odd byte count for 2-byte frames

    out_buf2 = io.BytesIO()
    with wave.open(out_buf2, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(24000)
        with (
            mock.patch.object(audio_assembly.wave, "open", return_value=_MisalignedReader()),
            pytest.raises(MediaProcessError, match="alignment"),
        ):
            audio_assembly._copy_direct_pcm_wav(
                valid,
                writer,
                encoding=encoding,
                cancel_event=None,
                fade_in_ms=10,
            )

    # 4. Cancellation removes partial destination.
    cancel_event = threading.Event()
    cancel_event.set()
    cancel_dest = tmp_path / "canceled.wav"
    cancel_plan = build_audio_assembly_plan(
        [AudioAssemblyPart(valid, 20, fade_in_ms=5, fade_out_ms=5)],
        output_format="wav",
        sample_rate_hz=24000,
        channels=1,
    )
    with pytest.raises(MediaProcessCancelled):
        assemble_audio_plan(cancel_plan, cancel_dest, cancel_event=cancel_event)
    assert not cancel_dest.exists()

    # 5. before_io denial stops before opening source WAV.
    denial = PermissionError("denied before source")
    opened_sources: list[Path] = []
    real_wave_open = wave.open

    def tracked_open(file: Any, *args: Any, **kwargs: Any) -> Any:
        if Path(str(file)) == valid:
            opened_sources.append(Path(str(file)))
        return real_wave_open(file, *args, **kwargs)

    out_buf3 = io.BytesIO()
    with wave.open(out_buf3, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(24000)
        with (
            mock.patch.object(audio_assembly.wave, "open", side_effect=tracked_open),
            pytest.raises(PermissionError) as caught,
        ):
            audio_assembly._copy_direct_pcm_wav(
                valid,
                writer,
                encoding=encoding,
                cancel_event=None,
                fade_in_ms=10,
                before_io=lambda: (_ for _ in ()).throw(denial),
            )
    assert caught.value is denial
    assert opened_sources == []


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="Fallback normalization requires ffmpeg")
def test_streaming_non_matching_sources_fall_back_to_normalize_without_double_fade(
    tmp_path: Path,
) -> None:
    # Mismatched sample rate (16 kHz -> 24 kHz), mismatched channels (stereo -> mono),
    # 24-bit WAV, and MP3 input with non-zero fades.
    sr16_wav = _write_pcm_wav(
        tmp_path / "sr16.wav",
        _sine_pcm_16(frames=1600, sample_rate=16000, channels=1),
        sample_rate=16000,
        channels=1,
    )
    stereo_wav = _write_pcm_wav(
        tmp_path / "stereo.wav",
        _sine_pcm_16(frames=2400, sample_rate=24000, channels=2),
        sample_rate=24000,
        channels=2,
    )
    pcm24_vals = (
        np.round(np.sin(2.0 * math.pi * 440.0 * np.arange(2400) / 24000.0) * 4_000_000)
        .astype("<i4")
        .view(np.uint8)
        .reshape(-1, 4)[:, :3]
        .tobytes()
    )
    wav24 = _write_pcm_wav(
        tmp_path / "pcm24.wav",
        pcm24_vals,
        sample_rate=24000,
        channels=1,
        sample_width=3,
    )
    mp3_path = tmp_path / "source.mp3"
    AudioSegment.from_wav(str(sr16_wav)).export(mp3_path, format="mp3", bitrate="128k").close()

    encoding = AudioEncodingSettings(output_format="wav", sample_rate_hz=24000, channels=1)
    for src in (sr16_wav, stereo_wav, wav24, mp3_path):
        buf = io.BytesIO()
        with wave.open(buf, "wb") as writer:
            writer.setnchannels(1)
            writer.setsampwidth(2)
            writer.setframerate(24000)
            copied = audio_assembly._copy_direct_pcm_wav(
                src,
                writer,
                encoding=encoding,
                cancel_event=None,
                fade_in_ms=25,
                fade_out_ms=25,
            )
        assert copied is None

    # Verify fallback calls _normalize_part and copies without double-fading.
    part = AudioAssemblyPart(sr16_wav, 100, fade_in_ms=25, fade_out_ms=25)
    plan = build_audio_assembly_plan([part], output_format="wav", sample_rate_hz=24000, channels=1)
    assembled_dest = tmp_path / "fallback.wav"
    direct_ref = tmp_path / "direct-normalize-ref.wav"

    normalize_calls = 0
    real_normalize = audio_assembly._normalize_part

    def tracked_normalize(*args: Any, **kwargs: Any) -> Any:
        nonlocal normalize_calls
        normalize_calls += 1
        return real_normalize(*args, **kwargs)

    with mock.patch.object(audio_assembly, "_normalize_part", side_effect=tracked_normalize):
        assemble_audio_plan(plan, assembled_dest, backend=STREAMING_BACKEND)

    assert normalize_calls == 1
    audio_assembly._normalize_part(
        part,
        direct_ref,
        plan.encoding,
        ffmpeg_executable=shutil.which("ffmpeg") or "ffmpeg",
        cancel_event=None,
    )
    with wave.open(str(assembled_dest), "rb") as got_r, wave.open(str(direct_ref), "rb") as ref_r:
        assert got_r.readframes(got_r.getnframes()) == ref_r.readframes(ref_r.getnframes())

    # before_io denial prevents FFmpeg spawn during _normalize_part.
    denial = PermissionError("normalize denied")
    with (
        mock.patch.object(audio_assembly, "run_media_process") as run_proc,
        pytest.raises(PermissionError) as caught,
    ):
        audio_assembly._normalize_part(
            part,
            tmp_path / "never.wav",
            plan.encoding,
            ffmpeg_executable=shutil.which("ffmpeg") or "ffmpeg",
            cancel_event=None,
            before_io=lambda: (_ for _ in ()).throw(denial),
        )
    assert caught.value is denial
    run_proc.assert_not_called()

    # Normalization FFmpeg failure raises MediaProcessError.
    with (
        mock.patch.object(
            audio_assembly,
            "run_media_process",
            side_effect=MediaProcessError("ffmpeg failed"),
        ),
        pytest.raises(MediaProcessError, match="ffmpeg failed"),
    ):
        assemble_audio_plan(plan, tmp_path / "failed.wav", backend=STREAMING_BACKEND)


# ---------------------------------------------------------------------------
# R12: Vectorized _pcm_frame_rms_fraction and speech_edges_ms
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("sample_width", [1, 2, 3, 4, 5])
def test_vectorized_pcm_frame_rms_matches_reference_across_widths_and_edge_cases(
    sample_width: int,
) -> None:
    rng = np.random.default_rng(700 + sample_width)
    # Include extremes (-full_scale, +full_scale-1, 0, -1, +1) and trailing unaligned bytes.
    limit = 1 << (8 * sample_width - 1)
    extremes = [-limit, -limit + 1, -1, 0, 1, limit - 1]
    raw_samples = b"".join(
        int(v).to_bytes(sample_width, "little", signed=True) for v in extremes
    )
    random_bytes = rng.integers(0, 256, size=317 * sample_width + (sample_width - 1), dtype=np.uint8).tobytes()

    for payload in (b"", b"\x00" * (sample_width * 20), raw_samples, random_bytes):
        expected = _reference_rms_fraction(payload, sample_width)
        assert abs(audio_sync._pcm_frame_rms_fraction(payload, sample_width) - expected) <= 1e-12
        assert abs(audio_sync._pcm_frame_rms_fraction(bytearray(payload), sample_width) - expected) <= 1e-12
        assert abs(audio_sync._pcm_frame_rms_fraction(memoryview(payload), sample_width) - expected) <= 1e-12


def test_pcm_rms_and_speech_edges_handle_typed_and_non_contiguous_memoryviews() -> None:
    sample_rate = 24000
    lead_samples = int(round(sample_rate * 200 / 1000))
    tone_samples = int(round(sample_rate * 200 / 1000))
    tail_samples = int(round(sample_rate * 250 / 1000))

    tone_pcm = _sine_pcm_16(frames=tone_samples, sample_rate=sample_rate, channels=1)
    raw = (b"\x00\x00" * lead_samples) + tone_pcm + (b"\x00\x00" * tail_samples)

    expected_rms = _reference_rms_fraction(tone_pcm, 2)
    expected_edges = audio_sync.speech_edges_ms(
        raw, sample_rate=sample_rate, channels=1, sample_width=2
    )

    # Contiguous typed 16-bit array.array("h") memoryview.
    arr_tone = array.array("h")
    arr_tone.frombytes(tone_pcm)
    arr_raw = array.array("h")
    arr_raw.frombytes(raw)
    assert abs(audio_sync._pcm_frame_rms_fraction(memoryview(arr_tone), 2) - expected_rms) <= 1e-12
    assert (
        audio_sync.speech_edges_ms(
            memoryview(arr_raw), sample_rate=sample_rate, channels=1, sample_width=2
        )
        == expected_edges
    )

    # Contiguous NumPy int16 memoryview.
    np_tone = np.frombuffer(tone_pcm, dtype="<i2")
    np_raw = np.frombuffer(raw, dtype="<i2")
    assert abs(audio_sync._pcm_frame_rms_fraction(memoryview(np_tone), 2) - expected_rms) <= 1e-12
    assert (
        audio_sync.speech_edges_ms(
            memoryview(np_raw), sample_rate=sample_rate, channels=1, sample_width=2
        )
        == expected_edges
    )

    # Sliced non-contiguous views (strided 1D array.array and 2D NumPy column slice).
    interleaved_tone = array.array("h", [0] * (len(arr_tone) * 2))
    interleaved_tone[0::2] = arr_tone
    non_contig_arr_view = memoryview(interleaved_tone)[0::2]
    assert not non_contig_arr_view.c_contiguous
    assert abs(audio_sync._pcm_frame_rms_fraction(non_contig_arr_view, 2) - expected_rms) <= 1e-12

    stereo_raw = np.stack([np_raw, np.zeros_like(np_raw)], axis=1)
    non_contig_np_view = memoryview(stereo_raw[:, 0])
    assert not non_contig_np_view.c_contiguous
    assert (
        audio_sync.speech_edges_ms(
            non_contig_np_view, sample_rate=sample_rate, channels=1, sample_width=2
        )
        == expected_edges
    )

    # Non-contiguous 1D unsigned-byte memoryview (e.g., strided slice of bytes).
    doubled_bytes = bytearray(len(tone_pcm) * 2)
    doubled_bytes[0::2] = tone_pcm
    strided_byte_view = memoryview(doubled_bytes)[0::2]
    assert strided_byte_view.ndim == 1
    assert strided_byte_view.format == "B"
    assert not strided_byte_view.c_contiguous
    assert abs(audio_sync._pcm_frame_rms_fraction(strided_byte_view, 2) - expected_rms) <= 1e-12

    # 2D C-contiguous typed (int16) and unsigned-byte (uint8) memoryviews.
    stereo_contig_i2 = np.ascontiguousarray(np.stack([np_raw, np_raw], axis=1))
    assert memoryview(stereo_contig_i2).ndim == 2
    assert memoryview(stereo_contig_i2).c_contiguous
    assert (
        audio_sync.speech_edges_ms(
            memoryview(stereo_contig_i2), sample_rate=sample_rate, channels=2, sample_width=2
        )
        == expected_edges
    )
    u8_2d = np.ascontiguousarray(np.frombuffer(tone_pcm, dtype=np.uint8).reshape(-1, 2))
    assert memoryview(u8_2d).ndim == 2
    assert memoryview(u8_2d).format == "B"
    assert abs(audio_sync._pcm_frame_rms_fraction(memoryview(u8_2d), 2) - expected_rms) <= 1e-12


def test_pcm_rms_and_speech_edges_invalid_inputs_return_zero_cleanly() -> None:
    assert audio_sync._pcm_frame_rms_fraction(b"\x01\x02\x03\x04", 0) == 0.0
    assert audio_sync._pcm_frame_rms_fraction(b"\x01\x02\x03\x04", -2) == 0.0
    assert audio_sync._pcm_frame_rms_fraction(b"\x01", 2) == 0.0
    assert audio_sync.speech_edges_ms(b"", sample_rate=24000, channels=1, sample_width=2) == (0, 0)
    assert audio_sync.speech_edges_ms(b"\x00" * 1000, sample_rate=0, channels=1, sample_width=2) == (0, 0)
    assert audio_sync.speech_edges_ms(b"\x00" * 1000, sample_rate=24000, channels=0, sample_width=2) == (0, 0)
    assert audio_sync.speech_edges_ms(b"\x00" * 1000, sample_rate=24000, channels=1, sample_width=0) == (0, 0)
    assert audio_sync.speech_edges_ms(b"\x00" * 1000, sample_rate=24000, channels=1, sample_width=2, frame_ms=0) == (0, 0)


@pytest.mark.parametrize(
    ("sample_rate", "channels", "sample_width"),
    [
        (24000, 1, 1),
        (24000, 1, 2),
        (22050, 1, 2),
        (24000, 2, 2),
        (24000, 1, 3),
        (24000, 1, 4),
    ],
)
def test_speech_edges_and_trim_pcm_across_sample_widths_rates_and_channels(
    tmp_path: Path,
    sample_rate: int,
    channels: int,
    sample_width: int,
) -> None:
    lead_frames = int(round(sample_rate * 250 / 1000))
    tone_frames = int(round(sample_rate * 300 / 1000))
    tail_frames = int(round(sample_rate * 350 / 1000))

    scale = (1 << (8 * sample_width - 1)) // 2
    t = np.arange(tone_frames, dtype=np.float64) / float(sample_rate)
    tone_ints = np.round(np.sin(2.0 * math.pi * 440.0 * t) * scale).astype(np.int64)
    tone_bytes = b"".join(
        int(v).to_bytes(sample_width, "little", signed=True) * channels for v in tone_ints
    )
    frame_width = channels * sample_width
    raw = (b"\x00" * (lead_frames * frame_width)) + tone_bytes + (b"\x00" * (tail_frames * frame_width))

    lead_ms, tail_ms = audio_sync.speech_edges_ms(
        raw, sample_rate=sample_rate, channels=channels, sample_width=sample_width
    )
    assert abs(lead_ms - 250) <= audio_sync.SILENCE_TRIM_FRAME_MS
    assert abs(tail_ms - 350) <= audio_sync.SILENCE_TRIM_FRAME_MS

    trimmed, lead_cut, tail_cut = audio_sync._trim_pcm_bytes(
        raw, sample_rate=sample_rate, channels=channels, sample_width=sample_width
    )
    assert lead_cut == lead_ms - audio_sync.SILENCE_TRIM_LEAD_GUARD_MS
    assert tail_cut == tail_ms - audio_sync.SILENCE_TRIM_TAIL_GUARD_MS
    assert len(trimmed) < len(raw)

    # Verify _trim_block_wav matches _trim_pcm_bytes for wave-supported widths.
    src_wav = _write_pcm_wav(
        tmp_path / f"block-{sample_rate}-{channels}-{sample_width}.wav",
        raw,
        sample_rate=sample_rate,
        channels=channels,
        sample_width=sample_width,
    )
    dst_wav = tmp_path / f"trimmed-{sample_rate}-{channels}-{sample_width}.wav"
    out_path, wav_lead_cut, wav_tail_cut = audio_sync._trim_block_wav(src_wav, dst_wav)
    assert out_path == dst_wav
    assert (wav_lead_cut, wav_tail_cut) == (lead_cut, tail_cut)
    with wave.open(str(dst_wav), "rb") as reader:
        assert reader.readframes(reader.getnframes()) == trimmed


# ---------------------------------------------------------------------------
# R12: O(N) concatenation in compose_audio, _assemble_pydub, align_audio_blocks
# ---------------------------------------------------------------------------


def test_compose_audio_concatenates_in_o_n_without_audiosegment_add_and_handles_mixed_formats() -> None:
    seg_mono_24k = AudioSegment(
        data=_sine_pcm_16(frames=1200, sample_rate=24000, channels=1, frequency_hz=330.0),
        sample_width=2,
        frame_rate=24000,
        channels=1,
    )
    seg_mono_16k = AudioSegment(
        data=_sine_pcm_16(frames=800, sample_rate=16000, channels=1, frequency_hz=330.0),
        sample_width=2,
        frame_rate=16000,
        channels=1,
    )
    seg_stereo_24k = AudioSegment(
        data=_sine_pcm_16(frames=1200, sample_rate=24000, channels=2, frequency_hz=550.0),
        sample_width=2,
        frame_rate=24000,
        channels=2,
    )

    # 1. Mixed channels at uniform rate: exact bit-for-bit PCM parity with AudioSegment.__add__.
    parts_same_rate = [
        (seg_mono_24k if idx % 2 == 0 else seg_stereo_24k, 15 if idx % 3 == 0 else 0)
        for idx in range(120)
    ]
    ref_same = AudioSegment.empty()
    for idx, (seg, silence_ms) in enumerate(parts_same_rate):
        ref_same += seg.fade_in(5).fade_out(5)
        if idx < len(parts_same_rate) - 1 and silence_ms > 0:
            ref_same += AudioSegment.silent(duration=silence_ms, frame_rate=seg.frame_rate)

    with mock.patch.object(
        AudioSegment,
        "__add__",
        side_effect=AssertionError("AudioSegment.__add__ must not be called"),
    ):
        got_same = compose_audio(
            parts_same_rate,
            settings={"fade_enabled": True, "fade_in_ms": 5, "fade_out_ms": 5},
        )

    assert got_same.frame_rate == ref_same.frame_rate == 24000
    assert got_same.channels == ref_same.channels == 2
    assert got_same.sample_width == ref_same.sample_width == 2
    assert len(got_same) == len(ref_same)
    assert int(got_same.frame_count()) == int(ref_same.frame_count())
    assert got_same.raw_data == ref_same.raw_data

    # 2. Mixed sample rates + channels: exact bit-for-bit when max rate is first,
    #    and exact promotion + ms parity when lower rate comes first.
    parts_mixed_rate = [
        (seg_stereo_24k if idx % 2 == 0 else seg_mono_16k, 15 if idx % 3 == 0 else 0)
        for idx in range(40)
    ]
    ref_mixed = AudioSegment.empty()
    for idx, (seg, silence_ms) in enumerate(parts_mixed_rate):
        ref_mixed += seg.fade_in(5).fade_out(5)
        if idx < len(parts_mixed_rate) - 1 and silence_ms > 0:
            ref_mixed += AudioSegment.silent(duration=silence_ms, frame_rate=seg.frame_rate)

    with mock.patch.object(
        AudioSegment,
        "__add__",
        side_effect=AssertionError("AudioSegment.__add__ must not be called"),
    ):
        got_mixed = compose_audio(
            parts_mixed_rate,
            settings={"fade_enabled": True, "fade_in_ms": 5, "fade_out_ms": 5},
        )

    assert got_mixed.frame_rate == ref_mixed.frame_rate == 24000
    assert got_mixed.channels == ref_mixed.channels == 2
    assert got_mixed.sample_width == ref_mixed.sample_width == 2
    assert len(got_mixed) == len(ref_mixed)
    assert got_mixed.raw_data == ref_mixed.raw_data

    # 3. Lower-rate-first and narrower-sample-width-first promotion.
    seg_8bit_16k = seg_mono_16k.set_sample_width(1)
    parts_lower_first = [
        (seg_8bit_16k, 10),
        (seg_mono_16k, 15),
        (seg_stereo_24k, 0),
    ]
    ref_lower = AudioSegment.empty()
    for idx, (seg, silence_ms) in enumerate(parts_lower_first):
        ref_lower += seg
        if idx < len(parts_lower_first) - 1 and silence_ms > 0:
            ref_lower += AudioSegment.silent(duration=silence_ms, frame_rate=seg.frame_rate)

    with mock.patch.object(
        AudioSegment,
        "__add__",
        side_effect=AssertionError("AudioSegment.__add__ must not be called"),
    ):
        got_lower = compose_audio(parts_lower_first, settings={"fade_enabled": False})

    assert got_lower.frame_rate == 24000
    assert got_lower.channels == 2
    assert got_lower.sample_width == 2
    assert abs(len(got_lower) - len(ref_lower)) <= 1

    with pytest.raises(ValueError, match="At least one audio take"):
        compose_audio([])


def test_assemble_pydub_concatenates_in_o_n_with_fades_silences_and_guards(tmp_path: Path) -> None:
    sample_rate = 24000
    src = _write_pcm_wav(
        tmp_path / "take.wav",
        _sine_pcm_16(frames=1200, sample_rate=sample_rate, channels=1),
        sample_rate=sample_rate,
    )
    internal = (AudioSilenceInsertion(offset_frames=600, sample_rate_hz=sample_rate, duration_ms=20),)
    plan = build_audio_assembly_plan(
        [
            AudioAssemblyPart(
                src,
                50,
                silence_before_ms=10 if idx == 0 else 0,
                silence_after_ms=15 if idx % 4 == 0 else 0,
                fade_in_ms=5,
                fade_out_ms=5,
                internal_silences=internal if idx == 1 else (),
            )
            for idx in range(110)
        ],
        output_format="wav",
        sample_rate_hz=sample_rate,
        channels=1,
        chapters=[(0, "Ch 1"), (50, "Ch 2")],
    )
    dest = tmp_path / "pydub-out.wav"

    with mock.patch.object(
        AudioSegment,
        "__add__",
        side_effect=AssertionError("AudioSegment.__add__ must not be called"),
    ):
        result = assemble_audio_plan(plan, dest, backend=PYDUB_BACKEND)

    assert result.backend == PYDUB_BACKEND
    assert len(result.part_start_frames) == 110
    assert len(result.part_end_frames) == 110
    assert result.part_start_frames[0] == int(sample_rate * 0.01)
    assert result.chapter_starts_ms[0] == 10
    assert result.chapter_starts_ms[1] > 2000
    with wave.open(str(dest), "rb") as reader:
        assert reader.getnframes() == result.total_frames

    # Cancel and before_io abort before export/replace.
    canceled = threading.Event()
    canceled.set()
    cancel_dest = tmp_path / "pydub-canceled.wav"
    with pytest.raises(MediaProcessCancelled):
        assemble_audio_plan(plan, cancel_dest, backend=PYDUB_BACKEND, cancel_event=canceled)
    assert not cancel_dest.exists()

    before_dest = tmp_path / "pydub-denied.wav"
    with pytest.raises(PermissionError):
        assemble_audio_plan(
            plan,
            before_dest,
            backend=PYDUB_BACKEND,
            before_io=lambda: (_ for _ in ()).throw(PermissionError("denied")),
        )
    assert not before_dest.exists()


def test_align_audio_blocks_pydub_concatenates_in_o_n_and_validates_errors(tmp_path: Path) -> None:
    wav_24k = _write_pcm_wav(
        tmp_path / "b24.wav",
        _sine_pcm_16(frames=1440, sample_rate=24000, channels=1, frequency_hz=420.0),
        sample_rate=24000,
    )
    wav_16k = _write_pcm_wav(
        tmp_path / "b16.wav",
        _sine_pcm_16(frames=960, sample_rate=16000, channels=1, frequency_hz=520.0),
        sample_rate=16000,
    )
    blocks = [
        AudioAlignmentBlock(
            number=idx + 1,
            start_ms=idx * 200,
            end_ms=idx * 200 + 180,
            text=f"Block {idx + 1}",
            audio_files=(wav_24k, wav_16k) if idx % 10 == 0 else (wav_24k,),
        )
        for idx in range(105)
    ]
    diagnostics: dict[str, Any] = {}
    out_path = tmp_path / "aligned.wav"
    with mock.patch.object(
        AudioSegment,
        "__add__",
        side_effect=AssertionError("AudioSegment.__add__ must not be called"),
    ):
        returned = audio_sync.align_audio_blocks(
            blocks,
            tmp_path / "sync-session",
            sentence_gap_ms=25,
            min_block_gap_ms=10,
            output_path=out_path,
            diagnostics=diagnostics,
            backend=PYDUB_BACKEND,
            allow_slowdown=False,
            trim_silence=False,
        )

    assert Path(returned) == out_path
    assert out_path.is_file()
    assert diagnostics["block_count"] == 105
    assert diagnostics["final_drift_ms"] == 0
    with wave.open(str(out_path), "rb") as reader:
        assert reader.getframerate() == 24000
        assert reader.getnframes() > 0

    with pytest.raises(audio_sync.AudioSyncError, match="No generated speech blocks"):
        audio_sync.align_audio_blocks([], tmp_path / "empty-sync", backend=PYDUB_BACKEND)

    missing_block = AudioAlignmentBlock(
        number=1,
        start_ms=0,
        end_ms=500,
        text="Missing",
        audio_files=(tmp_path / "missing.wav",),
    )
    with pytest.raises(audio_sync.AudioSyncError, match="missing generated audio"):
        audio_sync.align_audio_blocks([missing_block], tmp_path / "missing-sync", backend=PYDUB_BACKEND)


def test_align_audio_blocks_pydub_stereo_mixed_width_lower_rate_first_trim_and_sub_ms(
    tmp_path: Path,
) -> None:
    # Lower-rate mono 8-bit first, then higher-rate stereo 16-bit, with non-zero initial start_ms.
    wav_16k_u8 = _write_pcm_wav(
        tmp_path / "m16_8.wav",
        AudioSegment(
            data=_sine_pcm_16(frames=1600, sample_rate=16000, channels=1),
            sample_width=2,
            frame_rate=16000,
            channels=1,
        )
        .set_sample_width(1)
        .raw_data,
        sample_rate=16000,
        channels=1,
        sample_width=1,
    )
    wav_24k_stereo = _write_pcm_wav(
        tmp_path / "s24_16.wav",
        _sine_pcm_16(frames=2400, sample_rate=24000, channels=2),
        sample_rate=24000,
        channels=2,
        sample_width=2,
    )
    # Padded take for trim_silence=True end-to-end through align_audio_blocks.
    padded_pcm = (
        (b"\x00\x00" * (24000 * 250 // 1000))
        + _sine_pcm_16(frames=24000 * 200 // 1000, sample_rate=24000, channels=1)
        + (b"\x00\x00" * (24000 * 300 // 1000))
    )
    wav_padded = _write_pcm_wav(tmp_path / "padded.wav", padded_pcm, sample_rate=24000, channels=1)

    blocks = [
        AudioAlignmentBlock(
            number=1,
            start_ms=200,
            end_ms=700,
            text="Mixed lower-first",
            audio_files=(wav_16k_u8, wav_24k_stereo),
        ),
        AudioAlignmentBlock(
            number=2,
            start_ms=900,
            end_ms=1500,
            text="Padded take",
            audio_files=(wav_padded,),
        ),
    ]
    diagnostics: dict[str, Any] = {}
    out_path = tmp_path / "aligned-mixed.wav"
    with mock.patch.object(
        AudioSegment,
        "__add__",
        side_effect=AssertionError("AudioSegment.__add__ must not be called"),
    ):
        audio_sync.align_audio_blocks(
            blocks,
            tmp_path / "mixed-sync",
            sentence_gap_ms=40,
            min_block_gap_ms=20,
            output_path=out_path,
            diagnostics=diagnostics,
            backend=PYDUB_BACKEND,
            allow_slowdown=False,
            trim_silence=True,
        )

    with wave.open(str(out_path), "rb") as reader:
        assert reader.getnchannels() == 2
        assert reader.getsampwidth() == 2
        assert reader.getframerate() == 24000
        raw_out = reader.readframes(reader.getnframes())
    # Leading 200 ms silence region is silent (RMS == 0) in stereo.
    lead_samples = np.frombuffer(raw_out[: 24000 * 180 // 1000 * 4], dtype="<i2")
    assert int(np.max(np.abs(lead_samples))) == 0
    assert abs(round(len(raw_out) / (4 * 24000) * 1000) - 1500) <= 5
    # Block 2 was silence-trimmed end-to-end.
    assert diagnostics["blocks"][1]["trimmed_lead_ms"] > 0
    assert diagnostics["blocks"][1]["trimmed_tail_ms"] > 0

    # Cumulative sub-millisecond WAVs (<0.5 ms each, summing to >=1 ms) trigger sentence_gap.
    sub_ms_wav = _write_pcm_wav(
        tmp_path / "subms.wav",
        _sine_pcm_16(frames=10, sample_rate=24000, channels=1),  # 0.417 ms -> len == 0
        sample_rate=24000,
        channels=1,
    )
    sub_diag: dict[str, Any] = {}
    audio_sync.align_audio_blocks(
        [
            AudioAlignmentBlock(
                number=1,
                start_ms=0,
                end_ms=200,
                text="Sub-ms",
                audio_files=(sub_ms_wav, sub_ms_wav, sub_ms_wav),
            )
        ],
        tmp_path / "subms-sync",
        sentence_gap_ms=30,
        output_path=tmp_path / "subms-out.wav",
        diagnostics=sub_diag,
        backend=PYDUB_BACKEND,
        allow_slowdown=False,
        trim_silence=False,
    )
    # First two sum to 0.833 ms (round -> 1 ms), so sentence_gap=30 ms inserts before the 3rd file.
    assert sub_diag["blocks"][0]["original_audio_ms"] >= 30


# ---------------------------------------------------------------------------
# R13: Export bundle per-entry ZIP compression & backward-compatible verification
# ---------------------------------------------------------------------------


def test_zip_compression_helpers_classify_precompressed_and_compressible_extensions() -> None:
    for ext in sorted(_PRECOMPRESSED_ZIP_EXTENSIONS):
        assert _zip_compress_type(f"sample{ext}") == zipfile.ZIP_STORED
        assert _zip_compress_type(f"sample{ext.upper()}") == zipfile.ZIP_STORED
        assert _allowed_zip_compress_types(f"sample{ext}") == frozenset(
            {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}
        )
        info = ProjectExportBundleService._zip_info(f"sample{ext}")
        assert info.compress_type == zipfile.ZIP_STORED
        assert info._compresslevel is None
        assert info.date_time == (1980, 1, 1, 0, 0, 0)
        assert (info.external_attr >> 16) == 0o100644

    for filename in ("manifest.json", "book.srt", "book.vtt", "notes.txt", "raw.wav"):
        assert _zip_compress_type(filename) == zipfile.ZIP_DEFLATED
        assert _allowed_zip_compress_types(filename) == frozenset({zipfile.ZIP_DEFLATED})
        info = ProjectExportBundleService._zip_info(filename)
        assert info.compress_type == zipfile.ZIP_DEFLATED
        assert info._compresslevel == _BUNDLE_DEFLATE_LEVEL

    assert _BUNDLE_DEFLATE_LEVEL == 6

    # Verify ZipFile.open(info, "w", force_zip64=True) actually passes level 6 / None to _get_compressor.
    recorded: list[tuple[int, int | None]] = []
    real_get_compressor = zipfile._get_compressor  # type: ignore[attr-defined]

    def tracked_get_compressor(compress_type: int, compresslevel: int | None = None) -> Any:
        recorded.append((compress_type, compresslevel))
        return real_get_compressor(compress_type, compresslevel)

    buf = io.BytesIO()
    with (
        mock.patch.object(zipfile, "_get_compressor", side_effect=tracked_get_compressor),
        zipfile.ZipFile(
            buf,
            "w",
            compression=zipfile.ZIP_DEFLATED,
            compresslevel=_BUNDLE_DEFLATE_LEVEL,
            allowZip64=True,
        ) as archive,
    ):
        for name, data in (
            ("manifest.json", b'{"ok":true}\n'),
            ("audio.mp3", b"ID3payload"),
            ("captions.srt", b"1\n00:00:00,000 --> 00:00:01,000\nHi\n"),
        ):
            info = ProjectExportBundleService._zip_info(name)
            info.file_size = len(data)
            with archive.open(info, "w", force_zip64=True) as handle:
                handle.write(data)

    assert recorded == [
        (zipfile.ZIP_DEFLATED, 6),
        (zipfile.ZIP_STORED, None),
        (zipfile.ZIP_DEFLATED, 6),
    ]


def test_export_bundle_stores_precompressed_media_and_verifies_new_legacy_and_invalid_zips(
    tmp_path: Path,
) -> None:
    prepare_web_test_data_root(tmp_path)
    bootstrap = BootstrapTokenStore()
    app = create_app(
        data_root=tmp_path,
        testing=True,
        bootstrap_tokens=bootstrap,
        public_origin="https://pandrator.example",
    )
    services = cast(ApplicationServices, app.extensions["pandrator"]["services"])
    try:
        target = services.identity.snapshot(
            observed_origin="https://pandrator.example/"
        ).model_dump(mode="json")
        source = services.sessions.create(
            "English source",
            workflow_kind="subtitles",
            source_language="en",
            included_stages=["correct", "translate", "export"],
        )
        source_dir = services.paths.sessions / source.storage_key
        source_dir.mkdir(parents=True, exist_ok=True)
        checkpoint_path = source_dir / "correction.srt"
        checkpoint_path.write_text("1\n00:00:00,000 --> 00:00:01,000\nHello.\n", encoding="utf-8")
        checkpoint = services.artifacts.register(
            checkpoint_path,
            kind="srt",
            role="correction",
            session_id=source.id,
            metadata={"language": "en"},
        )
        with services.database.immediate_session() as db:
            project = create_project_in_session(
                db,
                source.id,
                checkpoint.id,
                "Bundle Compression Test",
                source.revision,
                paths=services.paths,
            )["project"]
        with services.database.immediate_session() as db:
            project = create_branches_in_session(
                db,
                project["id"],
                project["revision"],
                [{"target_language": "ja"}],
                session_forks=services.session_forks,
                paths=services.paths,
                created_directories=[],
            )["project"]

        client = app.test_client()
        client.post("/api/v1/auth/bootstrap", json={"token": bootstrap.issue()})
        with client.session_transaction() as browser_state:
            resolved = services.auth.browser_sessions.resolve(browser_state["auth_session"])
        assert resolved is not None
        principal = Principal(
            resolved.subject,
            resolved.kind,
            resolved.scopes,
            None,
            "loopback",
            target["instance_id"],
            user_id=resolved.user_id,
            auth_revision=resolved.auth_revision,
            browser_session_id=resolved.session_id,
            client_id=resolved.client_id,
        )

        operations = TranslationProjectOperationService(services)
        bundles = ProjectExportBundleService(services)
        branch = project["branches"][0]

        with execution_actor_scope(actor_from_principal(principal)):
            with services.database.session() as db:
                sess = db.get(m.SessionRecord, branch["session_id"])
                assert sess is not None
            bdir = services.paths.sessions / sess.storage_key
            tpath = bdir / "translation.srt"
            tpath.write_text("1\n00:00:00,000 --> 00:00:01,000\nTranslated.\n", encoding="utf-8")
            translation = services.artifacts.register(
                tpath,
                kind="srt",
                role="translation",
                session_id=branch["session_id"],
                parent_ids=[branch["source_checkpoint_artifact_id"]],
                metadata={
                    "language": branch["target_language"],
                    "source_artifact_id": branch["source_checkpoint_artifact_id"],
                },
            )
            preview = operations.preview(
                project["id"],
                [branch["id"]],
                expected_project_revision=project["revision"],
                action="export",
                export_kind="subtitles",
                principal=principal,
                target_identity=target,
                idempotency_key="comp-preview",
            )
            confirmations = sorted(
                {
                    item
                    for child in preview["children"]
                    for item in child.get("preview", {}).get("required_confirmations", [])
                }
            )
            started = operations.execute(
                preview["id"],
                preview["preview_digest"],
                confirmations,
                principal=principal,
                target_identity=target,
                idempotency_key="comp-exec",
            )
            child = started["children"][0]
            with services.database.session() as db:
                export_job = db.get(m.Job, child["job_id"])
                assert export_job is not None
                settings = export_job.payload_json["settings"]

            # Register compressible (.srt, .wav) and pre-compressed (.mp3, .opus, .mp4, .flac, .png, .jpg) files.
            artifact_ids: list[str] = []
            specs = [
                ("export.srt", "srt", "export_subtitle_translation", b"1\n00:00:00,000 --> 00:00:01,000\nSub.\n" * 50),
                ("raw.wav", "wav", "export_audio_wav", b"RIFF" + b"\x00" * 1024),
                ("audio.mp3", "mp3", "export_audio_mp3", b"ID3" + os.urandom(4096)),
                ("audio.opus", "opus", "export_audio_opus", b"OggS" + os.urandom(2048)),
                ("video.mp4", "mp4", "export_video_mp4", b"\x00\x00\x00\x18ftyp" + os.urandom(2048)),
                ("audio.flac", "flac", "export_audio_flac", b"fLaC" + os.urandom(2048)),
                ("cover.png", "png", "export_cover_png", b"\x89PNG" + os.urandom(2048)),
                ("thumb.jpg", "jpg", "export_thumb_jpg", b"\xff\xd8\xff" + os.urandom(2048)),
            ]
            for filename, kind, role, payload_bytes in specs:
                fpath = bdir / filename
                fpath.write_bytes(payload_bytes)
                art = services.artifacts.register(
                    fpath,
                    kind=kind,
                    role=role,
                    session_id=branch["session_id"],
                    parent_ids=[translation.id],
                    settings=settings,
                    metadata={
                        "language": branch["target_language"],
                        "source_artifact_id": translation.id,
                    },
                )
                artifact_ids.append(art.id)

            with services.database.immediate_session() as db:
                job = db.get(m.Job, child["job_id"])
                assert job is not None
                job.status = "running"
                job.lease_owner = "test-worker"
                job.lease_generation = 1
                job.lease_expires_at = m.utcnow() + timedelta(minutes=5)
            services.jobs.complete(
                child["job_id"],
                "test-worker",
                {"artifact_ids": artifact_ids},
                lease_generation=1,
            )

            manifest_resp = bundles.manifest(started["id"], principal, target)
            req_body, status = bundles.request_bundle(
                started["id"],
                manifest_resp["manifest_digest"],
                principal=principal,
                target_identity=target,
                idempotency_key="comp-bundle",
            )
            assert status == 202
            with services.database.immediate_session() as db:
                bjob = db.get(m.Job, req_body["job_id"])
                assert bjob is not None
                bjob.status = "running"
                bjob.lease_owner = "test-worker"
                bjob.lease_generation = 1
                bjob.lease_expires_at = m.utcnow() + timedelta(minutes=5)
                worker_payload = dict(bjob.payload_json)
                worker_payload["_job_id"] = bjob.id
                worker_payload["_lease_generation"] = 1
                saved = db.get(m.JobActorRecord, bjob.id)
                assert saved is not None
                actor = actor_from_storage(saved.user_id, saved.auth_revision, saved.context_json)
                lease: JobLease = {
                    "job_id": bjob.id,
                    "owner_id": bjob.lease_owner,
                    "lease_generation": 1,
                }

        token = current_job_lease.set(lease)
        try:
            with execution_actor_scope(actor):
                bundle_result = bundles.generate(worker_payload, None, None)
        finally:
            current_job_lease.reset(token)

        with services.database.session() as db:
            zip_art = db.get(m.Artifact, bundle_result["artifact_id"])
            assert zip_art is not None
            zip_path = services.paths.root / zip_art.relative_path

        published_dir = zip_path.parent
        manifest_bytes = (published_dir / "manifest.json").read_bytes()
        frozen_files = sorted(
            [item for ch in worker_payload["languages"] for item in ch["files"]],
            key=lambda item: (item["language"], item["filename"], item["artifact_id"]),
        )

        # 1. Inspect new bundle compression types and metadata.
        with zipfile.ZipFile(zip_path, "r") as archive:
            assert archive.testzip() is None
            for info in archive.infolist():
                assert info.date_time == (1980, 1, 1, 0, 0, 0)
                assert (info.external_attr >> 16) == 0o100644
                suffix = Path(info.filename).suffix.lower()
                if suffix in _PRECOMPRESSED_ZIP_EXTENSIONS:
                    assert info.compress_type == zipfile.ZIP_STORED, info.filename
                else:
                    assert info.compress_type == zipfile.ZIP_DEFLATED, info.filename

        # 2. _verify_published_directory accepts the newly generated bundle.
        bundles._verify_published_directory(
            published_dir, manifest_bytes, frozen_files, cancel_event=None
        )

        # Helper to rebuild published/bundle.zip with custom per-member compress_type.
        def _rewrite_bundle(compress_override: dict[str, int]) -> None:
            member_bytes: list[tuple[str, bytes]] = []
            with zipfile.ZipFile(zip_path, "r") as reader:
                for info in reader.infolist():
                    member_bytes.append((info.filename, reader.read(info)))
            with zipfile.ZipFile(zip_path, "w", allowZip64=True) as writer:
                for name, data in member_bytes:
                    info = bundles._zip_info(name)
                    if name in compress_override:
                        info.compress_type = compress_override[name]
                    writer.writestr(info, data, compress_type=info.compress_type)

        # 3. Legacy pre-upgrade bundle where media used ZIP_DEFLATED is still accepted,
        #    including when bundles.generate() recovers a pre-existing published directory
        #    whose artifacts were not yet registered in the database.
        mp3_name = next(item["filename"] for item in frozen_files if item["filename"].endswith(".mp3"))
        srt_name = next(item["filename"] for item in frozen_files if item["filename"].endswith(".srt"))
        wav_name = next(item["filename"] for item in frozen_files if item["filename"].endswith(".wav"))
        _rewrite_bundle({mp3_name: zipfile.ZIP_DEFLATED})
        bundles._verify_published_directory(
            published_dir, manifest_bytes, frozen_files, cancel_event=None
        )
        with services.database.immediate_session() as db:
            for art_id in (bundle_result["artifact_id"], bundle_result["manifest_artifact_id"]):
                art_row = db.get(m.Artifact, art_id)
                if art_row is not None:
                    db.delete(art_row)
            bjob_row = db.get(m.Job, req_body["job_id"])
            assert bjob_row is not None
            bjob_row.result_json = None
        token_recover = current_job_lease.set(lease)
        try:
            with execution_actor_scope(actor):
                recovered = bundles.generate(worker_payload, None, None)
        finally:
            current_job_lease.reset(token_recover)
        assert recovered["input_digest"] == bundle_result["input_digest"]
        with zipfile.ZipFile(zip_path, "r") as recovered_archive:
            assert recovered_archive.getinfo(mp3_name).compress_type == zipfile.ZIP_DEFLATED

        # 4. ZIP_STORED on manifest.json is rejected.
        _rewrite_bundle({"manifest.json": zipfile.ZIP_STORED})
        with pytest.raises(ProjectExportBundleError) as caught_manifest:
            bundles._verify_published_directory(
                published_dir, manifest_bytes, frozen_files, cancel_event=None
            )
        assert caught_manifest.value.code == "bundle_publication_invalid"

        # 5. ZIP_STORED on .srt and .wav (uncompressed) is rejected.
        for compressible_name in (srt_name, wav_name):
            _rewrite_bundle({compressible_name: zipfile.ZIP_STORED})
            with pytest.raises(ProjectExportBundleError) as caught_comp:
                bundles._verify_published_directory(
                    published_dir, manifest_bytes, frozen_files, cancel_event=None
                )
            assert caught_comp.value.code == "bundle_publication_invalid"

        # 6. Unexpected compression type (ZIP_BZIP2) on media is rejected.
        _rewrite_bundle({mp3_name: zipfile.ZIP_BZIP2})
        with pytest.raises(ProjectExportBundleError) as caught_bzip2:
            bundles._verify_published_directory(
                published_dir, manifest_bytes, frozen_files, cancel_event=None
            )
        assert caught_bzip2.value.code == "bundle_publication_invalid"
    finally:
        services.database.dispose()


# ---------------------------------------------------------------------------
# R13: Legacy audio_processor.save_output header-only WAV durations
# ---------------------------------------------------------------------------


def test_audio_processor_has_no_upward_web_imports() -> None:
    source = Path(audio_processor.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("pandrator.web")
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            assert not module.startswith("pandrator.web")


def test_save_output_reads_wav_header_durations_without_decoding_and_falls_back(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_name = "legacy_test"
    session_dir = tmp_path / "Outputs" / session_name
    wavs_dir = session_dir / "Sentence_wavs"
    wavs_dir.mkdir(parents=True, exist_ok=True)

    # Mix rates (24000, 22050, 44100) to verify rounding matches len(AudioSegment).
    specs = [
        (1, 24000, 6000, "yes", "Chapter 1"),  # 250 ms
        (2, 22050, 7350, "no", "Sentence 2"),  # 333.333 -> 333 ms
        (3, 44100, 22050, "yes", "Chapter 2"),  # 500 ms
        (4, 24000, 4800, "no", "Skipped by filter"),
    ]
    sentences = []
    expected_durations: dict[int, int] = {}
    for num, sr, nframes, is_ch, text in specs:
        wav_path = _write_pcm_wav(
            wavs_dir / f"{session_name}_sentence_{num}.wav",
            _sine_pcm_16(frames=nframes, sample_rate=sr),
            sample_rate=sr,
        )
        expected_durations[num] = len(AudioSegment.from_wav(str(wav_path)))
        sentences.append(
            {
                "sentence_number": num,
                "chapter": is_ch,
                "original_sentence": text,
            }
        )
    (session_dir / f"{session_name}_sentences.json").write_text(
        json.dumps(sentences), encoding="utf-8"
    )

    captured: dict[str, Any] = {}

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured["timeout"] = kwargs.get("timeout")
        captured["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    def fake_chapters(
        _file_path: str,
        chapters: list[tuple[float, str]],
        *,
        total_duration_sec: float | None = None,
        **_kwargs: Any,
    ) -> bool:
        captured["chapters"] = list(chapters)
        captured["total_duration_sec"] = total_duration_sec
        return True

    monkeypatch.chdir(tmp_path)
    with (
        mock.patch.object(
            audio_processor,
            "load_local_audio_segment",
            side_effect=AssertionError("Should not decode standard WAVs"),
        ),
        mock.patch.object(audio_processor.subprocess, "run", side_effect=fake_run),
        mock.patch.object(audio_processor, "_save_metadata_and_cover", return_value=True),
        mock.patch.object(audio_processor, "_add_chapters_to_m4b", side_effect=fake_chapters),
    ):
        ok = audio_processor.save_output(
            session_name=session_name,
            output_path=str(tmp_path / "book.m4b"),
            output_format="m4b",
            bitrate="128k",
            metadata={"title": "Test"},
            cover_image_path=None,
            sentence_numbers=["1", "2", "3"],
        )

    assert ok is True
    expected_total_ms = expected_durations[1] + expected_durations[2] + expected_durations[3]
    assert captured["total_duration_sec"] == pytest.approx(expected_total_ms / 1000)
    assert captured["chapters"] == [
        (0.0, "Chapter 1"),
        ((expected_durations[1] + expected_durations[2]) / 1000, "Chapter 2"),
    ]
    assert captured["timeout"] == audio_processor.media_work_timeout_seconds(expected_total_ms / 1000)

    # Fallback 1: corrupt header falls back to load_local_audio_segment through save_output().
    bad_wav = wavs_dir / f"{session_name}_sentence_1.wav"
    bad_wav.write_bytes(b"not a valid riff wav header")
    fallback_seg = AudioSegment.silent(duration=420, frame_rate=24000)
    fallback_captured: dict[str, Any] = {}

    def fake_run_fallback(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        fallback_captured["timeout"] = kwargs.get("timeout")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    def fake_chapters_fallback(
        _file_path: str,
        chapters: list[tuple[float, str]],
        *,
        total_duration_sec: float | None = None,
        **_kwargs: Any,
    ) -> bool:
        fallback_captured["chapters"] = list(chapters)
        fallback_captured["total_duration_sec"] = total_duration_sec
        return True

    with (
        mock.patch.object(
            audio_processor, "load_local_audio_segment", return_value=fallback_seg
        ) as fallback_mock,
        mock.patch.object(audio_processor.subprocess, "run", side_effect=fake_run_fallback),
        mock.patch.object(audio_processor, "_save_metadata_and_cover", return_value=True),
        mock.patch.object(
            audio_processor, "_add_chapters_to_m4b", side_effect=fake_chapters_fallback
        ),
    ):
        assert (
            audio_processor.save_output(
                session_name=session_name,
                output_path=str(tmp_path / "fallback-book.m4b"),
                output_format="m4b",
                bitrate="128k",
                metadata={},
                cover_image_path=None,
                sentence_numbers=["1", "2", "3"],
            )
            is True
        )
    fallback_mock.assert_called_once()
    assert Path(fallback_mock.call_args.args[0]).resolve() == bad_wav.resolve()
    assert fallback_captured["total_duration_sec"] == pytest.approx(
        (420 + expected_durations[2] + expected_durations[3]) / 1000
    )

    # Fallback 2: truncated WAV whose RIFF header declares more frame bytes than file size.
    trunc_wav = _write_pcm_wav(
        wavs_dir / f"{session_name}_sentence_4.wav",
        _sine_pcm_16(frames=4800, sample_rate=24000),
        sample_rate=24000,
    )
    trunc_wav.write_bytes(trunc_wav.read_bytes()[:-1000])
    with mock.patch.object(
        audio_processor, "load_local_audio_segment", return_value=fallback_seg
    ) as trunc_fallback_mock:
        assert audio_processor._wav_duration_ms(str(trunc_wav)) == 420
    trunc_fallback_mock.assert_called_once_with(str(trunc_wav))

    # Error handling: FFmpeg CalledProcessError returns False and cleans up temp concat list.
    concat_paths: list[Path] = []

    def failing_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        idx = cmd.index("-i")
        concat_paths.append(Path(cmd[idx + 1]))
        raise subprocess.CalledProcessError(1, cmd, stderr="boom")

    with (
        mock.patch.object(audio_processor, "load_local_audio_segment", return_value=fallback_seg),
        mock.patch.object(audio_processor.subprocess, "run", side_effect=failing_run),
    ):
        assert (
            audio_processor.save_output(
                session_name=session_name,
                output_path=str(tmp_path / "failed.m4b"),
                output_format="m4b",
                bitrate="128k",
                metadata={},
                cover_image_path=None,
                sentence_numbers=["2"],
            )
            is False
        )
    assert len(concat_paths) == 1
    assert not concat_paths[0].exists()

    # Error handling: no matching WAV files returns False.
    assert (
        audio_processor.save_output(
            session_name=session_name,
            output_path=str(tmp_path / "none.wav"),
            output_format="wav",
            bitrate="128k",
            metadata={},
            cover_image_path=None,
            sentence_numbers=["999"],
        )
        is False
    )

    # Error handling: missing sentences JSON returns False.
    assert (
        audio_processor.save_output(
            session_name="missing_session",
            output_path=str(tmp_path / "missing.wav"),
            output_format="wav",
            bitrate="128k",
            metadata={},
            cover_image_path=None,
        )
        is False
    )
