"""Audio alignment and mix helpers for Pandrator-native dubbing."""

from __future__ import annotations

import json
import logging
import math
import os
import re
import shutil
import subprocess
import tempfile
import threading
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import numpy as np

from ..media_input_policy import (
    LOCAL_MEDIA_INPUT_OPTIONS,
    MEDIA_PROBE_TIMEOUT_SECONDS,
    media_work_timeout_seconds,
)
from .models import AudioAlignmentBlock
from .srt_utils import parse_srt

logger = logging.getLogger(__name__)


class AudioSyncError(RuntimeError):
    """Raised when native dubbing audio synchronization cannot complete."""


@dataclass(frozen=True)
class AudioMixResult:
    output_video_path: str = ""
    original_audio_path: str = ""
    amplified_dubbed_audio_path: str = ""
    mixed_audio_path: str = ""


@dataclass(frozen=True)
class AudioSyncResult:
    output_video_path: str = ""
    aligned_audio_path: str = ""
    original_audio_path: str = ""
    amplified_dubbed_audio_path: str = ""
    mixed_audio_path: str = ""


@dataclass(frozen=True)
class AudioAlignmentAdjustment:
    """Timing decision for one generated speech block."""

    available_ms: int
    drift_ms: int
    start_delay_ms: int
    speed_factor: float


def _coerce_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


#: Gentle slowdown floor: speech is never stretched slower than this factor.
SLOWDOWN_FLOOR = 0.9
#: Fallback gap between sentence files inside one speech block.
DEFAULT_SENTENCE_GAP_MS = 100
#: Minimum silence between separately aligned speech blocks.
DEFAULT_MIN_BLOCK_GAP_MS = 100
#: Silence kept at the leading and trailing edge of a trimmed speech block.
#: Providers pad short takes heavily; whole runs of padding would push later
#: speech late, but a hard cut at the first sample sounds like a clipped word.
SILENCE_TRIM_LEAD_GUARD_MS = 40
SILENCE_TRIM_TAIL_GUARD_MS = 80
#: Frame size and level used to find the silent runs at a block's edges.
SILENCE_TRIM_FRAME_MS = 10
SILENCE_TRIM_THRESHOLD_DBFS = -50.0
#: Do not process an entire take to remove an inaudible timing discrepancy.
#: The relative limit also protects very short cues; carried drift counts too.
NATURAL_OVERRUN_TOLERANCE_MS = 150
NATURAL_OVERRUN_TOLERANCE_RATIO = 0.05


def slowdown_enabled_from_settings(settings: Any) -> bool:
    """Return whether gentle slowdown applies for a settings mapping.

    Slowdown is ON unless explicitly disabled: a missing key (legacy
    sessions predating the setting) or ``None`` resolves to ``True``,
    while an explicit ``False`` is preserved.
    """
    if not isinstance(settings, dict):
        return True
    if "synchronization_slowdown_enabled" not in settings:
        return True
    value = settings.get("synchronization_slowdown_enabled")
    if value is None:
        return True
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"", "none", "null"}:
            return True
        return normalized in {"1", "true", "yes", "y", "on"}
    return bool(value)


def sentence_gap_ms_from_settings(settings: Any, default: int = DEFAULT_SENTENCE_GAP_MS) -> int:
    """Return the clamped sentence gap, preserving an explicit zero.

    A missing key, ``None`` or ``""`` resolves to ``default``; unlike the
    previous ``settings.get(...) or 100`` pattern, an explicit ``0`` stays
    ``0`` instead of silently becoming ``100``.
    """
    raw: Any = default
    if isinstance(settings, dict):
        if "synchronization_sentence_gap_ms" not in settings:
            raw = default
        else:
            raw = settings.get("synchronization_sentence_gap_ms")
            if raw is None or raw == "":
                raw = default
    try:
        return max(0, min(5000, int(raw)))
    except (TypeError, ValueError):
        return max(0, min(5000, int(default)))


def min_block_gap_ms_from_settings(
    settings: Any, default: int = DEFAULT_MIN_BLOCK_GAP_MS
) -> int:
    """Return the clamped minimum gap between ordered speech blocks.

    Missing, ``None``, empty and invalid values use the default. An explicit
    zero disables the inter-block floor.
    """
    raw: Any = default
    if isinstance(settings, dict):
        if "synchronization_min_block_gap_ms" not in settings:
            raw = default
        else:
            raw = settings.get("synchronization_min_block_gap_ms")
            if raw is None or raw == "":
                raw = default
    try:
        return max(0, min(5000, int(raw)))
    except (TypeError, ValueError):
        return max(0, min(5000, int(default)))


def trim_silence_enabled_from_settings(settings: Any) -> bool:
    """Return whether block-edge silence is trimmed for a settings mapping.

    Trim is ON unless explicitly disabled, mirroring the built-in default and
    the slowdown resolver: a missing key resolves to ``True`` while an explicit
    ``False`` is preserved.
    """
    if not isinstance(settings, dict):
        return True
    value = settings.get("synchronization_trim_silence")
    if value is None:
        return True
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"", "none", "null"}:
            return True
        return normalized in {"1", "true", "yes", "y", "on"}
    return bool(value)


def _as_byte_view(data: bytes | bytearray | memoryview) -> memoryview:
    view = memoryview(data)
    if view.ndim == 1 and view.format == "B" and view.c_contiguous:
        return view
    if view.c_contiguous:
        return view.cast("B", shape=[view.nbytes])
    return memoryview(view.tobytes())


def _pcm_frame_rms_fraction(
    frame: bytes | bytearray | memoryview, sample_width: int
) -> float:
    """Return one PCM frame's RMS as a fraction of full scale."""
    if sample_width <= 0:
        return 0.0
    byte_view = _as_byte_view(frame)
    samples = len(byte_view) // sample_width
    if samples <= 0:
        return 0.0
    sample_bytes = samples * sample_width
    view = byte_view[:sample_bytes]
    if sample_width == 1:
        arr = np.frombuffer(view, dtype="<i1").astype(np.float64)
        total = float(np.dot(arr, arr))
    elif sample_width == 2:
        arr = np.frombuffer(view, dtype="<i2").astype(np.float64)
        total = float(np.dot(arr, arr))
    elif sample_width == 3:
        triplets = np.frombuffer(view, dtype=np.uint8).reshape(samples, 3)
        raw = (
            triplets[:, 0].astype(np.int32)
            | (triplets[:, 1].astype(np.int32) << 8)
            | (triplets[:, 2].astype(np.int32) << 16)
        )
        signed = (raw ^ 0x800000) - 0x800000
        arr = signed.astype(np.float64)
        total = float(np.dot(arr, arr))
    elif sample_width == 4:
        arr = np.frombuffer(view, dtype="<i4").astype(np.float64)
        total = float(np.dot(arr, arr))
    else:
        total = 0.0
        for offset in range(0, sample_bytes, sample_width):
            value = int.from_bytes(
                view[offset : offset + sample_width], "little", signed=True
            )
            total += float(value) * float(value)
    full_scale = float(1 << (8 * sample_width - 1))
    return math.sqrt(total / samples) / full_scale


def speech_edges_ms(
    raw: bytes | bytearray | memoryview,
    *,
    sample_rate: int,
    channels: int,
    sample_width: int,
    threshold_dbfs: float = SILENCE_TRIM_THRESHOLD_DBFS,
    frame_ms: int = SILENCE_TRIM_FRAME_MS,
) -> tuple[int, int]:
    """Return the leading and trailing silence of one PCM block, in ms.

    Silence is measured as the run of whole frames whose RMS stays below
    ``threshold_dbfs``, counted from each end of the buffer. Audio that is
    silent throughout returns ``(0, 0)`` so a block is never trimmed away.
    """
    if sample_rate <= 0 or channels <= 0 or sample_width <= 0 or frame_ms <= 0:
        return (0, 0)
    frame_samples = max(1, int(round(sample_rate * frame_ms / 1000)))
    stride = frame_samples * channels * sample_width
    raw_view = _as_byte_view(raw)
    if stride <= 0 or len(raw_view) < stride:
        return (0, 0)
    frame_count = (len(raw_view) + stride - 1) // stride
    threshold = 10.0 ** (float(threshold_dbfs) / 20.0)

    def silent(index: int) -> bool:
        frame = raw_view[index * stride : (index + 1) * stride]
        return _pcm_frame_rms_fraction(frame, sample_width) < threshold

    lead_frames = 0
    while lead_frames < frame_count and silent(lead_frames):
        lead_frames += 1
    if lead_frames >= frame_count:
        return (0, 0)
    tail_frames = 0
    while (
        tail_frames < frame_count - lead_frames
        and silent(frame_count - 1 - tail_frames)
    ):
        tail_frames += 1
    # Convert whole-frame counts to milliseconds through the real sample
    # positions. ``frame_samples`` is rounded, so a frame is not exactly
    # ``frame_ms`` long at every rate: 10 ms at 22,050 Hz is 220 samples, and
    # multiplying by ``frame_ms`` would overstate the measured silence and cut
    # into speech. Flooring keeps the trim inside the silence.
    lead_ms = lead_frames * frame_samples * 1000 // sample_rate
    tail_ms = tail_frames * frame_samples * 1000 // sample_rate
    return (lead_ms, tail_ms)


def _trim_pcm_bytes(
    raw: bytes,
    *,
    sample_rate: int,
    channels: int,
    sample_width: int,
) -> tuple[bytes, int, int]:
    """Trim a block's outer silence, keeping the guards.

    Returns the remaining PCM, the leading cut and the trailing cut in ms. Both
    assembly backends share this function so a block is fitted identically
    whichever one renders it.
    """
    lead_ms, tail_ms = speech_edges_ms(
        raw,
        sample_rate=sample_rate,
        channels=channels,
        sample_width=sample_width,
    )
    lead_cut_ms = max(0, lead_ms - SILENCE_TRIM_LEAD_GUARD_MS)
    tail_cut_ms = max(0, tail_ms - SILENCE_TRIM_TAIL_GUARD_MS)
    if not lead_cut_ms and not tail_cut_ms:
        return raw, 0, 0
    frame_width = max(1, channels * sample_width)
    total_frames = len(raw) // frame_width
    if total_frames <= 1:
        return raw, 0, 0
    start_frame = min(
        total_frames - 1, int(lead_cut_ms * sample_rate / 1000)
    )
    end_frame = max(
        start_frame + 1,
        total_frames - int(tail_cut_ms * sample_rate / 1000),
    )
    trimmed = raw[start_frame * frame_width : end_frame * frame_width]
    if not trimmed:
        return raw, 0, 0
    return trimmed, lead_cut_ms, tail_cut_ms


def _trim_block_wav(source: Path, destination: Path) -> tuple[Path, int, int]:
    """Write a silence-trimmed copy of one block WAV next to the original."""
    with wave.open(str(source), "rb") as reader:
        sample_rate = reader.getframerate()
        channels = reader.getnchannels()
        sample_width = reader.getsampwidth()
        raw = reader.readframes(reader.getnframes())
    trimmed, lead_cut_ms, tail_cut_ms = _trim_pcm_bytes(
        raw,
        sample_rate=sample_rate,
        channels=channels,
        sample_width=sample_width,
    )
    if not lead_cut_ms and not tail_cut_ms:
        return source, 0, 0
    with wave.open(str(destination), "wb") as writer:
        writer.setnchannels(channels)
        writer.setsampwidth(sample_width)
        writer.setframerate(sample_rate)
        writer.writeframes(trimmed)
    return destination, lead_cut_ms, tail_cut_ms


def _load_speech_blocks(speech_blocks_file: str | os.PathLike[str]) -> list[dict[str, Any]]:
    with Path(speech_blocks_file).open("r", encoding="utf-8-sig") as handle:
        payload = json.load(handle)
    if not isinstance(payload, list):
        raise ValueError("Speech blocks JSON must contain a list.")
    return [item for item in payload if isinstance(item, dict)]


def _sentence_sort_key(path: Path) -> tuple[int, str]:
    match = re.search(r"_(\d+)\.wav$", path.name, re.IGNORECASE)
    if match:
        return int(match.group(1)), path.name.lower()
    return 10**9, path.name.lower()


def match_sentence_wav_files(
    sentence_wavs_dir: str | os.PathLike[str],
    block_number: str | int,
) -> list[Path]:
    wavs_dir = Path(sentence_wavs_dir)
    if not wavs_dir.is_dir():
        return []

    normalized_number = str(block_number or "").strip()
    block_int = _coerce_int(normalized_number, -1)
    accepted_suffixes = {f"_{normalized_number}.wav"}
    if block_int >= 0:
        accepted_suffixes.update(
            {
                f"_{block_int}.wav",
                f"_{block_int:04d}.wav",
            }
        )

    matches = [
        path
        for path in wavs_dir.iterdir()
        if path.is_file()
        and path.suffix.lower() == ".wav"
        and any(path.name.lower().endswith(suffix.lower()) for suffix in accepted_suffixes)
    ]
    return sorted(matches, key=_sentence_sort_key)


def create_alignment_blocks(
    srt_file: str | os.PathLike[str],
    speech_blocks_file: str | os.PathLike[str],
    sentence_wavs_dir: str | os.PathLike[str],
) -> list[AudioAlignmentBlock]:
    with Path(srt_file).open("r", encoding="utf-8-sig") as handle:
        subtitles = parse_srt(handle.read())
    if not subtitles:
        raise ValueError(f"No subtitles found in {srt_file}.")

    subtitles_by_index = {segment.index: segment for segment in subtitles}
    speech_blocks = _load_speech_blocks(speech_blocks_file)
    alignment_blocks: list[AudioAlignmentBlock] = []
    alignment_group_by_number: dict[str, str] = {}
    invalid_blocks: list[str] = []

    for block in speech_blocks:
        subtitle_ids = [_coerce_int(value, -1) for value in list(block.get("subtitles") or [])]
        block_subtitles = sorted(
            {
                subtitle_id: subtitles_by_index[subtitle_id]
                for subtitle_id in subtitle_ids
                if subtitle_id in subtitles_by_index
            }.values(),
            key=lambda item: (item.start_ms, item.end_ms, item.index),
        )
        if not block_subtitles:
            invalid_blocks.append(f"{block.get('number') or '?'} (no matching subtitle cues)")
            continue

        block_number = str(block.get("number") or "").strip()
        wav_files = match_sentence_wav_files(sentence_wavs_dir, block_number)
        if not wav_files:
            invalid_blocks.append(f"{block_number or '?'} (no generated audio)")
            continue
        new_block = AudioAlignmentBlock(
            number=block_number,
            text=str(block.get("text") or ""),
            start_ms=block_subtitles[0].start_ms,
            end_ms=block_subtitles[-1].end_ms,
            audio_files=wav_files,
            subtitles=[segment.index for segment in block_subtitles],
        )

        alignment_blocks.append(new_block)
        alignment_group_by_number[block_number] = str(
            block.get("alignment_group") or ""
        ).strip()

    if invalid_blocks:
        raise AudioSyncError("Cannot synchronize incomplete speech blocks: " + ", ".join(invalid_blocks))
    if not alignment_blocks:
        raise ValueError("No alignment blocks could be created from the selected subtitles and speech blocks.")
    alignment_blocks.sort(key=lambda item: (item.start_ms, item.end_ms, item.number))
    merged: list[AudioAlignmentBlock] = []
    previous_group = ""
    for block in alignment_blocks:
        group = alignment_group_by_number.get(block.number, "")
        same_explicit_group = bool(merged and group and group == previous_group)
        legacy_shared_boundary = bool(
            merged
            and not group
            and not previous_group
            and merged[-1].subtitles[-1:] == block.subtitles[:1]
        )
        if same_explicit_group or legacy_shared_boundary:
            previous = merged[-1]
            merged[-1] = AudioAlignmentBlock(
                number=f"{previous.number}-{block.number}",
                text=f"{previous.text} {block.text}".strip(),
                start_ms=previous.start_ms,
                end_ms=max(previous.end_ms, block.end_ms),
                audio_files=[*previous.audio_files, *block.audio_files],
                subtitles=sorted(set([*previous.subtitles, *block.subtitles])),
            )
        else:
            merged.append(block)
        previous_group = group
    return merged


def _atempo_filter_chain(factor: float) -> str:
    filters: list[str] = []
    remaining = float(factor)
    while remaining > 2.0:
        filters.append("atempo=2.0")
        remaining /= 2.0
    while remaining < 0.5:
        filters.append("atempo=0.5")
        remaining /= 0.5
    # Even a sub-percent overrun matters when it repeats over hundreds of
    # subtitle cues.  The previous 1% dead zone silently skipped those small
    # corrections and allowed drift to accumulate.
    if abs(remaining - 1.0) > 0.0001:
        filters.append(f"atempo={remaining:.6f}")
    return ",".join(filters)


def _speed_up_audio_segment(
    audio_segment: Any,
    factor: float,
    temp_dir: Path,
    *,
    ffmpeg_executable: str,
    run_func: Callable[..., Any],
) -> Any:
    filter_chain = _atempo_filter_chain(factor)
    if not filter_chain:
        return audio_segment

    from pydub import AudioSegment

    temp_input = temp_dir / "temp_speedup_input.wav"
    temp_output = temp_dir / "temp_speedup_output.wav"
    try:
        audio_segment.export(temp_input, format="wav")
        run_func(
            [
                ffmpeg_executable,
                *LOCAL_MEDIA_INPUT_OPTIONS,
                "-i",
                str(temp_input),
                "-af",
                filter_chain,
                "-y",
                str(temp_output),
            ],
            check=True,
            capture_output=True,
            timeout=media_work_timeout_seconds(len(audio_segment) / 1000),
        )
        return AudioSegment.from_wav(temp_output)
    finally:
        for path in (temp_input, temp_output):
            if path.exists():
                try:
                    path.unlink()
                except OSError:
                    pass


def alignment_adjustment(
    audio_duration_ms: int,
    window_duration_ms: int,
    drift_ms: int,
    *,
    delay_start_ms: int,
    max_speed_factor: float,
    allow_slowdown: bool = True,
    speech_window_duration_ms: int | None = None,
    min_block_gap_ms: int = 0,
) -> AudioAlignmentAdjustment:
    """Plan speed and placement against the *remaining* timing window.

    Subdub calculated catch-up speed from the current clip length alone. That
    could let accumulated drift grow when a later clip was also longer than its
    subtitle window. This calculation accounts for both conditions together.

    Gentle slowdown is ON by default, like catch-up speedup: when speech has
    room left in its own cue after carried drift and any start delay, it is
    stretched down to a 0.9x floor for naturalness. Speech is never stretched
    across the gap before the next block; the stretch target is capped at the
    block's remaining own cue span.
    """
    duration = max(0, int(audio_duration_ms))
    window = max(1, int(window_duration_ms))
    drift = max(0, int(drift_ms))
    outgoing_gap = max(0, min(5000, int(min_block_gap_ms)))
    available = max(1, window - drift - outgoing_gap)
    maximum = min(4.0, max(1.0, float(max_speed_factor)))
    # Tolerate a small *total* overrun rather than resampling for a few
    # milliseconds. Once carried delay consumes this budget, catch up against
    # the remaining slot, not a fresh per-block allowance.
    tolerance = min(
        NATURAL_OVERRUN_TOLERANCE_MS,
        int(window * NATURAL_OVERRUN_TOLERANCE_RATIO),
    )
    total_overrun = drift + duration + outgoing_gap - window
    target_duration = max(1, available - 1)
    needed = duration / target_duration if total_overrun > tolerance else 1.0
    speed_factor = min(maximum, max(1.0, needed))
    estimated_duration = int(math.ceil(duration / speed_factor)) if duration else 0
    # A gap before the next speaker is catch-up room, not permission to delay
    # this utterance beyond its own cue. Keep placement within its real span.
    placement_window = available
    if speech_window_duration_ms is not None and speech_window_duration_ms > 0:
        placement_window = min(available, int(speech_window_duration_ms))
    slack = max(0, placement_window - estimated_duration)
    start_delay = 0
    if drift == 0 and slack:
        start_delay = min(max(0, int(delay_start_ms)), int(slack * 0.7))
    if (
        allow_slowdown
        and duration > 0
        and speed_factor == 1.0
        and speech_window_duration_ms is not None
    ):
        speech_window = int(speech_window_duration_ms)
        if speech_window > 0:
            remaining_target = (
                min(available, max(0, speech_window - drift)) - start_delay
            )
            if remaining_target - duration > 1:
                speed_factor = min(
                    1.0,
                    max(SLOWDOWN_FLOOR, duration / max(1, remaining_target - 1)),
                )
    return AudioAlignmentAdjustment(
        available_ms=available,
        drift_ms=drift,
        start_delay_ms=start_delay,
        speed_factor=speed_factor,
    )


def _streaming_audio_duration_ms(path: Path) -> int:
    from pandrator.web.audio_assembly import pcm_duration_ms
    from pandrator.web.media_process import probe_audio_stream

    try:
        return pcm_duration_ms(path)
    except (EOFError, OSError, wave.Error):
        return probe_audio_stream(path).duration_ms


def _speed_up_wav_streaming(
    source: Path,
    destination: Path,
    factor: float,
    *,
    sample_rate_hz: int,
    channels: int,
    ffmpeg_executable: str,
    cancel_event: threading.Event | None,
) -> None:
    from pandrator.web.media_process import run_media_process

    filter_chain = _atempo_filter_chain(factor)
    if not filter_chain:
        shutil.copyfile(source, destination)
        return
    run_media_process(
        [
            ffmpeg_executable,
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            *LOCAL_MEDIA_INPUT_OPTIONS,
            "-i",
            str(source),
            "-map",
            "0:a:0",
            "-vn",
            "-af",
            filter_chain,
            "-ar",
            str(sample_rate_hz),
            "-ac",
            str(channels),
            "-c:a",
            "pcm_s16le",
            "-f",
            "wav",
            str(destination),
        ],
        cancel_event=cancel_event,
    )


def _align_audio_blocks_streaming(
    alignment_blocks: list[AudioAlignmentBlock],
    session_dir: str | os.PathLike[str],
    *,
    delay_start_ms: int,
    speed_up_percent: int,
    sentence_gap_ms: int,
    ffmpeg_executable: str,
    output_path: str | os.PathLike[str] | None,
    diagnostics: dict[str, Any] | None,
    cancel_event: threading.Event | None,
    allow_slowdown: bool = True,
    min_block_gap_ms: int = DEFAULT_MIN_BLOCK_GAP_MS,
    trim_silence: bool = False,
) -> str:
    from pandrator.web.audio_assembly import (
        AudioAssemblyPart,
        assemble_audio_plan,
        build_audio_assembly_plan,
        preferred_pcm_format,
    )

    session_path = Path(session_dir)
    session_path.mkdir(parents=True, exist_ok=True)
    if not alignment_blocks:
        raise AudioSyncError("No generated speech blocks were supplied for synchronization.")
    ordered_blocks = sorted(
        alignment_blocks,
        key=lambda item: (item.start_ms, item.end_ms, item.number),
    )
    for block in ordered_blocks:
        for source in block.audio_files:
            if not source.exists():
                raise AudioSyncError(
                    f"Speech block {block.number} is missing generated audio: {source.name}"
                )
    sample_rate_hz, channels = preferred_pcm_format(
        ordered_blocks[0].audio_files[0],
        cancel_event=cancel_event,
    )
    maximum_speed = min(4.0, max(1.0, float(speed_up_percent) / 100.0))
    sentence_gap = max(0, min(5000, int(sentence_gap_ms)))
    block_gap = max(0, min(5000, int(min_block_gap_ms)))
    current_time = 0
    alignment_details: list[dict[str, Any]] = []
    destination = Path(output_path) if output_path else session_path / "aligned_audio.wav"
    destination.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix=".sync-stream-", dir=session_path) as temporary:
        temporary_path = Path(temporary)
        aligned_parts: list[AudioAssemblyPart] = []
        for index, block in enumerate(ordered_blocks):
            if cancel_event is not None and cancel_event.is_set():
                from pandrator.web.media_process import MediaProcessCancelled

                raise MediaProcessCancelled("Audio synchronization was canceled.")
            block_parts = [
                AudioAssemblyPart(
                    path=source,
                    expected_duration_ms=_streaming_audio_duration_ms(source),
                    silence_after_ms=sentence_gap if item_index < len(block.audio_files) - 1 else 0,
                )
                for item_index, source in enumerate(block.audio_files)
            ]
            block_path = temporary_path / f"block-{index + 1:06d}.wav"
            block_plan = build_audio_assembly_plan(
                block_parts,
                output_format="wav",
                sample_rate_hz=sample_rate_hz,
                channels=channels,
            )
            block_result = assemble_audio_plan(
                block_plan,
                block_path,
                backend="streaming",
                work_dir=temporary_path,
                ffmpeg_executable=ffmpeg_executable,
                cancel_event=cancel_event,
            )
            original_audio_duration = block_result.duration_ms
            trimmed_lead_ms = 0
            trimmed_tail_ms = 0
            if trim_silence:
                block_path, trimmed_lead_ms, trimmed_tail_ms = _trim_block_wav(
                    block_path,
                    temporary_path / f"block-{index + 1:06d}-trimmed.wav",
                )
                if trimmed_lead_ms or trimmed_tail_ms:
                    original_audio_duration = _streaming_audio_duration_ms(block_path)
            if original_audio_duration <= 0:
                raise AudioSyncError(
                    f"Speech block {block.number} contains no audible generated audio."
                )

            block_start_ms = max(0, int(block.start_ms))
            if index < len(ordered_blocks) - 1:
                slot_end_ms = max(
                    block_start_ms + 1,
                    int(ordered_blocks[index + 1].start_ms),
                )
            else:
                slot_end_ms = max(block_start_ms + 1, int(block.end_ms))
            window_duration = slot_end_ms - block_start_ms
            effective_gap = block_gap if index < len(ordered_blocks) - 1 else 0
            speech_window_duration = max(1, int(block.end_ms) - int(block.start_ms))
            initial_silence_ms = max(0, block_start_ms - current_time)
            current_time += initial_silence_ms
            drift_at_start = max(0, current_time - block_start_ms)
            adjustment = alignment_adjustment(
                original_audio_duration,
                window_duration,
                drift_at_start,
                delay_start_ms=delay_start_ms,
                max_speed_factor=maximum_speed,
                allow_slowdown=allow_slowdown,
                speech_window_duration_ms=speech_window_duration,
                min_block_gap_ms=effective_gap,
            )
            processed_path = block_path
            processed_duration = original_audio_duration
            applied_speed = adjustment.speed_factor
            if (
                original_audio_duration > adjustment.available_ms
                and applied_speed > 1.0001
            ):
                for attempt in range(2):
                    candidate = temporary_path / (
                        f"block-{index + 1:06d}-speed-{attempt + 1}.wav"
                    )
                    _speed_up_wav_streaming(
                        block_path,
                        candidate,
                        applied_speed,
                        sample_rate_hz=sample_rate_hz,
                        channels=channels,
                        ffmpeg_executable=ffmpeg_executable,
                        cancel_event=cancel_event,
                    )
                    processed_path = candidate
                    processed_duration = _streaming_audio_duration_ms(candidate)
                    if (
                        processed_duration <= adjustment.available_ms
                        or applied_speed >= maximum_speed - 0.0001
                    ):
                        break
                    applied_speed = min(
                        maximum_speed,
                        applied_speed
                        * (
                            processed_duration
                            / max(1, adjustment.available_ms - 1)
                        ),
                    )
            if allow_slowdown and applied_speed < 0.9999:
                candidate = temporary_path / f"block-{index + 1:06d}-slow.wav"
                _speed_up_wav_streaming(
                    block_path,
                    candidate,
                    applied_speed,
                    sample_rate_hz=sample_rate_hz,
                    channels=channels,
                    ffmpeg_executable=ffmpeg_executable,
                    cancel_event=cancel_event,
                )
                candidate_duration = _streaming_audio_duration_ms(candidate)
                speech_limit = min(
                    adjustment.available_ms,
                    max(0, speech_window_duration - adjustment.drift_ms),
                )
                if candidate_duration + adjustment.start_delay_ms <= speech_limit:
                    processed_path = candidate
                    processed_duration = candidate_duration
                else:
                    applied_speed = 1.0
                    processed_duration = original_audio_duration

            silence_before_ms = initial_silence_ms + adjustment.start_delay_ms
            # Absolute placement of this block's processed speech in the
            # output timeline, after start delay and accumulated drift.
            speech_start_ms = current_time + adjustment.start_delay_ms
            current_time += adjustment.start_delay_ms + processed_duration
            speech_end_ms = current_time
            silence_after_ms = max(effective_gap, slot_end_ms - current_time)
            current_time += silence_after_ms
            drift_after_ms = max(0, current_time - slot_end_ms)
            effective_speed = original_audio_duration / max(1, processed_duration)
            aligned_parts.append(
                AudioAssemblyPart(
                    path=processed_path,
                    expected_duration_ms=processed_duration,
                    silence_before_ms=silence_before_ms,
                    silence_after_ms=silence_after_ms,
                )
            )
            alignment_details.append(
                {
                    "block": block.number,
                    "window_ms": window_duration,
                    "available_ms": adjustment.available_ms,
                    "original_audio_ms": original_audio_duration,
                    "processed_audio_ms": processed_duration,
                    "requested_speed_factor": round(applied_speed, 6),
                    "effective_speed_factor": round(effective_speed, 6),
                    "speed_adjusted": effective_speed > 1.0001
                    or (allow_slowdown and effective_speed < 0.9999),
                    "start_delay_ms": adjustment.start_delay_ms,
                    "drift_before_ms": drift_at_start,
                    "drift_after_ms": drift_after_ms,
                    "speech_start_ms": speech_start_ms,
                    "speech_end_ms": speech_end_ms,
                    "min_block_gap_ms": effective_gap,
                    "silence_after_ms": silence_after_ms,
                    "trimmed_lead_ms": trimmed_lead_ms,
                    "trimmed_tail_ms": trimmed_tail_ms,
                }
            )
            logger.info(
                "Aligned block %s: window=%dms audio=%dms speed=%.3fx delay=%dms drift=%dms -> %dms",
                block.number,
                window_duration,
                original_audio_duration,
                applied_speed,
                adjustment.start_delay_ms,
                drift_at_start,
                drift_after_ms,
            )

        final_plan = build_audio_assembly_plan(
            aligned_parts,
            output_format="wav",
            sample_rate_hz=sample_rate_hz,
            channels=channels,
        )
        assemble_audio_plan(
            final_plan,
            destination,
            backend="streaming",
            work_dir=temporary_path,
            ffmpeg_executable=ffmpeg_executable,
            cancel_event=cancel_event,
        )

    if diagnostics is not None:
        adjusted = [item for item in alignment_details if item["speed_adjusted"]]
        slowed = [item for item in alignment_details if float(item["effective_speed_factor"]) < 0.9999]
        diagnostics.clear()
        diagnostics.update(
            {
                "mode": "subtitle_timed",
                "configured_max_speed_factor": maximum_speed,
                "configured_min_speed_factor": SLOWDOWN_FLOOR if allow_slowdown else 1.0,
                "configured_max_start_delay_ms": max(0, int(delay_start_ms)),
                "configured_sentence_gap_ms": sentence_gap,
                "configured_min_block_gap_ms": block_gap,
                "block_count": len(alignment_details),
                "speed_adjusted_block_count": len(adjusted),
                "slowed_block_count": len(slowed),
                "silence_trimmed_ms": sum(
                    int(item["trimmed_lead_ms"]) + int(item["trimmed_tail_ms"])
                    for item in alignment_details
                ),
                "silence_trimmed_block_count": sum(
                    1
                    for item in alignment_details
                    if int(item["trimmed_lead_ms"]) or int(item["trimmed_tail_ms"])
                ),
                "max_effective_speed_factor": max(
                    (
                        float(item["effective_speed_factor"])
                        for item in alignment_details
                    ),
                    default=1.0,
                ),
                "min_effective_speed_factor": min(
                    (
                        float(item["effective_speed_factor"])
                        for item in alignment_details
                    ),
                    default=1.0,
                ),
                "total_original_audio_ms": sum(
                    int(item["original_audio_ms"]) for item in alignment_details
                ),
                "total_processed_audio_ms": sum(
                    int(item["processed_audio_ms"]) for item in alignment_details
                ),
                "final_drift_ms": (
                    int(alignment_details[-1]["drift_after_ms"])
                    if alignment_details
                    else 0
                ),
                "blocks": alignment_details,
            }
        )
    return str(destination)


def _join_pydub_parts(
    parts: list[Any],
    *,
    default_frame_rate: int = 11025,
    default_channels: int = 1,
    default_sample_width: int = 2,
) -> Any:
    """Join pydub AudioSegment pieces in O(N) time with one PCM allocation."""
    from pydub import AudioSegment

    if not parts:
        return AudioSegment(
            data=b"",
            sample_width=default_sample_width,
            frame_rate=default_frame_rate,
            channels=default_channels,
        )
    target_channels = max(max(int(seg.channels) for seg in parts), default_channels)
    target_rate = max(max(int(seg.frame_rate) for seg in parts), default_frame_rate)
    target_width = max(max(int(seg.sample_width) for seg in parts), default_sample_width)
    chunks: list[bytes] = []
    for seg in parts:
        normalized = seg
        if normalized.sample_width != target_width:
            normalized = normalized.set_sample_width(target_width)
        if normalized.frame_rate != target_rate:
            normalized = normalized.set_frame_rate(target_rate)
        if normalized.channels != target_channels:
            normalized = normalized.set_channels(target_channels)
        raw = normalized.raw_data
        if raw:
            chunks.append(raw)
    return AudioSegment(
        data=b"".join(chunks),
        sample_width=target_width,
        frame_rate=target_rate,
        channels=target_channels,
    )


def align_audio_blocks(
    alignment_blocks: list[AudioAlignmentBlock],
    session_dir: str | os.PathLike[str],
    *,
    delay_start_ms: int = 2000,
    speed_up_percent: int = 115,
    sentence_gap_ms: int = 100,
    min_block_gap_ms: int = DEFAULT_MIN_BLOCK_GAP_MS,
    ffmpeg_executable: str = "ffmpeg",
    run_func: Callable[..., Any] = subprocess.run,
    output_path: str | os.PathLike[str] | None = None,
    diagnostics: dict[str, Any] | None = None,
    backend: str | None = None,
    cancel_event: threading.Event | None = None,
    allow_slowdown: bool = True,
    trim_silence: bool = False,
) -> str:
    from pandrator.web.audio_assembly import PYDUB_BACKEND, resolve_assembly_backend

    if (
        resolve_assembly_backend(backend) != PYDUB_BACKEND
        and run_func is subprocess.run
    ):
        return _align_audio_blocks_streaming(
            alignment_blocks,
            session_dir,
            delay_start_ms=delay_start_ms,
            speed_up_percent=speed_up_percent,
            sentence_gap_ms=sentence_gap_ms,
            min_block_gap_ms=min_block_gap_ms,
            ffmpeg_executable=ffmpeg_executable,
            output_path=output_path,
            diagnostics=diagnostics,
            cancel_event=cancel_event,
            allow_slowdown=allow_slowdown,
            trim_silence=trim_silence,
        )
    from pydub import AudioSegment

    session_path = Path(session_dir)
    session_path.mkdir(parents=True, exist_ok=True)
    if not alignment_blocks:
        raise AudioSyncError("No generated speech blocks were supplied for synchronization.")
    ordered_blocks = sorted(alignment_blocks, key=lambda item: (item.start_ms, item.end_ms, item.number))
    final_parts: list[Any] = []
    current_time = 0
    maximum_speed = min(4.0, max(1.0, float(speed_up_percent) / 100.0))
    sentence_gap = max(0, min(5000, int(sentence_gap_ms)))
    block_gap = max(0, min(5000, int(min_block_gap_ms)))
    alignment_details: list[dict[str, Any]] = []

    for index, block in enumerate(ordered_blocks):
        block_start_ms = max(0, int(block.start_ms))
        if index < len(ordered_blocks) - 1:
            slot_end_ms = max(block_start_ms + 1, int(ordered_blocks[index + 1].start_ms))
        else:
            slot_end_ms = max(block_start_ms + 1, int(block.end_ms))
        window_duration = slot_end_ms - block_start_ms
        effective_gap = block_gap if index < len(ordered_blocks) - 1 else 0
        speech_window_duration = max(1, int(block.end_ms) - int(block.start_ms))

        if current_time < block_start_ms:
            final_parts.append(AudioSegment.silent(duration=block_start_ms - current_time))
            current_time = block_start_ms
        drift_at_start = max(0, current_time - block_start_ms)
        block_parts: list[Any] = []
        block_has_audio = False
        block_ms_acc = 0.0
        for wav_path in block.audio_files:
            if not wav_path.exists():
                raise AudioSyncError(f"Speech block {block.number} is missing generated audio: {wav_path.name}")
            if block_has_audio and sentence_gap > 0:
                block_parts.append(AudioSegment.silent(duration=sentence_gap))
                block_ms_acc += sentence_gap
            segment = AudioSegment.from_wav(wav_path)
            block_parts.append(segment)
            frame_bytes = max(1, int(segment.frame_rate) * int(segment.frame_width))
            block_ms_acc += len(segment.raw_data or b"") * 1000.0 / frame_bytes
            if round(block_ms_acc) > 0:
                block_has_audio = True
        block_audio = _join_pydub_parts(block_parts)
        trimmed_lead_ms = 0
        trimmed_tail_ms = 0
        if trim_silence:
            trimmed_raw, trimmed_lead_ms, trimmed_tail_ms = _trim_pcm_bytes(
                block_audio.raw_data or b"",
                sample_rate=block_audio.frame_rate,
                channels=block_audio.channels,
                sample_width=block_audio.sample_width,
            )
            if trimmed_lead_ms or trimmed_tail_ms:
                block_audio = AudioSegment(
                    data=trimmed_raw,
                    sample_width=block_audio.sample_width,
                    frame_rate=block_audio.frame_rate,
                    channels=block_audio.channels,
                )
        original_audio_duration = len(block_audio)
        if original_audio_duration <= 0:
            raise AudioSyncError(f"Speech block {block.number} contains no audible generated audio.")
        adjustment = alignment_adjustment(
            original_audio_duration,
            window_duration,
            drift_at_start,
            delay_start_ms=delay_start_ms,
            max_speed_factor=maximum_speed,
            allow_slowdown=allow_slowdown,
            speech_window_duration_ms=speech_window_duration,
            min_block_gap_ms=effective_gap,
        )
        processed_audio = block_audio
        applied_speed = adjustment.speed_factor
        if original_audio_duration > adjustment.available_ms and applied_speed > 1.0001:
            with tempfile.TemporaryDirectory(prefix=".sync-", dir=session_path) as temporary:
                temporary_path = Path(temporary)
                for _attempt in range(2):
                    processed_audio = _speed_up_audio_segment(
                        block_audio,
                        applied_speed,
                        temporary_path,
                        ffmpeg_executable=ffmpeg_executable,
                        run_func=run_func,
                    )
                    if len(processed_audio) <= adjustment.available_ms or applied_speed >= maximum_speed - 0.0001:
                        break
                    # FFmpeg works in audio frames, so a theoretically exact
                    # ratio can still leave a few milliseconds of overrun.
                    # Recalculate once from the measured output duration.
                    applied_speed = min(
                        maximum_speed,
                        applied_speed * (len(processed_audio) / max(1, adjustment.available_ms - 1)),
                    )
        if allow_slowdown and applied_speed < 0.9999:
            with tempfile.TemporaryDirectory(prefix=".sync-slow-", dir=session_path) as temporary:
                temporary_path = Path(temporary)
                processed_candidate = _speed_up_audio_segment(
                    block_audio,
                    applied_speed,
                    temporary_path,
                    ffmpeg_executable=ffmpeg_executable,
                    run_func=run_func,
                )
            speech_limit = min(
                adjustment.available_ms,
                max(0, speech_window_duration - adjustment.drift_ms),
            )
            if len(processed_candidate) + adjustment.start_delay_ms <= speech_limit:
                processed_audio = processed_candidate
            else:
                applied_speed = 1.0
                processed_audio = block_audio
        if adjustment.start_delay_ms > 0:
            final_parts.append(AudioSegment.silent(duration=adjustment.start_delay_ms))
            current_time += adjustment.start_delay_ms
        # Absolute placement of this block's processed speech in the output
        # timeline, after start delay and accumulated drift.
        speech_start_ms = current_time
        final_parts.append(processed_audio)
        current_time += len(processed_audio)
        speech_end_ms = current_time
        silence_after_ms = max(effective_gap, slot_end_ms - current_time)
        if silence_after_ms:
            final_parts.append(AudioSegment.silent(duration=silence_after_ms))
            current_time += silence_after_ms
        drift_after_ms = max(0, current_time - slot_end_ms)
        effective_speed = original_audio_duration / max(1, len(processed_audio))
        alignment_details.append(
            {
                "block": block.number,
                "window_ms": window_duration,
                "available_ms": adjustment.available_ms,
                "original_audio_ms": original_audio_duration,
                "processed_audio_ms": len(processed_audio),
                "requested_speed_factor": round(applied_speed, 6),
                "effective_speed_factor": round(effective_speed, 6),
                "speed_adjusted": effective_speed > 1.0001
                or (allow_slowdown and effective_speed < 0.9999),
                "start_delay_ms": adjustment.start_delay_ms,
                "drift_before_ms": drift_at_start,
                "drift_after_ms": drift_after_ms,
                "speech_start_ms": speech_start_ms,
                "speech_end_ms": speech_end_ms,
                "min_block_gap_ms": effective_gap,
                "silence_after_ms": silence_after_ms,
                "trimmed_lead_ms": trimmed_lead_ms,
                "trimmed_tail_ms": trimmed_tail_ms,
            }
        )
        logger.info(
            "Aligned block %s: window=%dms audio=%dms speed=%.3fx delay=%dms drift=%dms -> %dms",
            block.number,
            window_duration,
            original_audio_duration,
            applied_speed,
            adjustment.start_delay_ms,
            drift_at_start,
            drift_after_ms,
        )

    final_audio = _join_pydub_parts(final_parts)
    destination = Path(output_path) if output_path else session_path / "aligned_audio.wav"
    destination.parent.mkdir(parents=True, exist_ok=True)
    final_audio.export(destination, format="wav")
    if diagnostics is not None:
        adjusted = [item for item in alignment_details if item["speed_adjusted"]]
        slowed = [item for item in alignment_details if float(item["effective_speed_factor"]) < 0.9999]
        diagnostics.clear()
        diagnostics.update(
            {
                "mode": "subtitle_timed",
                "configured_max_speed_factor": maximum_speed,
                "configured_min_speed_factor": SLOWDOWN_FLOOR if allow_slowdown else 1.0,
                "configured_max_start_delay_ms": max(0, int(delay_start_ms)),
                "configured_sentence_gap_ms": sentence_gap,
                "configured_min_block_gap_ms": block_gap,
                "block_count": len(alignment_details),
                "speed_adjusted_block_count": len(adjusted),
                "slowed_block_count": len(slowed),
                "silence_trimmed_ms": sum(
                    int(item["trimmed_lead_ms"]) + int(item["trimmed_tail_ms"])
                    for item in alignment_details
                ),
                "silence_trimmed_block_count": sum(
                    1
                    for item in alignment_details
                    if int(item["trimmed_lead_ms"]) or int(item["trimmed_tail_ms"])
                ),
                "max_effective_speed_factor": max(
                    (float(item["effective_speed_factor"]) for item in alignment_details),
                    default=1.0,
                ),
                "min_effective_speed_factor": min(
                    (
                        float(item["effective_speed_factor"])
                        for item in alignment_details
                    ),
                    default=1.0,
                ),
                "total_original_audio_ms": sum(int(item["original_audio_ms"]) for item in alignment_details),
                "total_processed_audio_ms": sum(int(item["processed_audio_ms"]) for item in alignment_details),
                "final_drift_ms": int(alignment_details[-1]["drift_after_ms"]) if alignment_details else 0,
                "blocks": alignment_details,
            }
        )
    return str(destination)


def parse_ffmpeg_max_volume(stderr_text: str) -> float:
    match = re.search(r"max_volume:\s*(-?\d+(?:\.\d+)?)\s*dB", str(stderr_text or ""))
    if not match:
        raise ValueError("FFmpeg volume analysis did not contain max_volume.")
    return float(match.group(1))


@dataclass(frozen=True, slots=True)
class DuckingProfile:
    """FFmpeg side-chain settings for a user-facing ducking preset."""

    ratio: float
    threshold: float = 0.031623  # -30 dBFS amplitude


DUCKING_PROFILES = {
    "off": DuckingProfile(ratio=1.0),
    "gentle": DuckingProfile(ratio=2.5, threshold=0.063096),  # -24 dBFS
    "balanced": DuckingProfile(ratio=6.0, threshold=0.039811),  # -28 dBFS
    "strong": DuckingProfile(ratio=12.0, threshold=0.025119),  # -32 dBFS
    # FFmpeg caps sidechaincompress at a 20:1 ratio. Lowering the detector
    # threshold produces a materially stronger voice-priority preset instead
    # of adding another label whose audible result matches ``strong``.
    "very_strong": DuckingProfile(ratio=20.0, threshold=0.012589),  # -38 dBFS
}
DUCKING_REFERENCE_LUFS = -16.0


def _bounded_float(value: Any, default: float, minimum: float, maximum: float) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(parsed):
        return default
    return min(maximum, max(minimum, parsed))


def build_mix_filter_complex(
    *,
    source_gain_db: float = 0.0,
    voice_gain_db: float = 0.0,
    voice_lufs: float = -16.0,
    ducking: str = "strong",
    attack_ms: int = 25,
    release_ms: int = 350,
    normalize_voice: bool = True,
    pad_source: bool = False,
) -> str:
    """Build a clipping-safe voiceover mix with optional source ducking."""
    source_gain = _bounded_float(source_gain_db, 0.0, -60.0, 12.0)
    voice_gain = _bounded_float(voice_gain_db, 0.0, -30.0, 12.0)
    target_lufs = _bounded_float(voice_lufs, -16.0, -30.0, -8.0)
    attack = int(_bounded_float(attack_ms, 25.0, 1.0, 2000.0))
    release = int(_bounded_float(release_ms, 350.0, 10.0, 5000.0))
    preset = str(ducking or "strong").strip().lower()
    profile = DUCKING_PROFILES.get(preset, DUCKING_PROFILES["strong"])
    ratio = profile.ratio
    source_filters = ["aresample=48000:async=1000:first_pts=0", f"volume={source_gain:.2f}dB"]
    if pad_source:
        source_filters.append("apad")
    source = f"[0:a]{','.join(source_filters)}[source]"
    voice_filters = []
    if normalize_voice:
        voice_filters.append(f"loudnorm=I={target_lufs:.1f}:LRA=11:TP=-1.5")
    voice_filters.extend(
        [
            "aresample=48000:async=1000:first_pts=0",
            "apad",
        ]
    )
    voice = f"[1:a]{','.join(voice_filters)}[voice_base]"
    if ratio <= 1.0:
        voice_routing = (
            f"[voice_base]volume={voice_gain:.2f}dB[voice_mix]"
        )
        mix = (
            "[source][voice_mix]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,"
            "alimiter=limit=0.891251:attack=5:release=100:latency=1[mixed]"
        )
    else:
        # Ducking is keyed pre-fader at a stable -16 LUFS reference. The
        # voice-level and loudness controls therefore change what the listener
        # hears without silently changing the selected ducking preset.
        detector_gain = DUCKING_REFERENCE_LUFS - target_lufs
        voice_routing = (
            "[voice_base]asplit=2[voice_sidechain_input][voice_mix_input];"
            f"[voice_sidechain_input]volume={detector_gain:.2f}dB[voice_sidechain];"
            f"[voice_mix_input]volume={voice_gain:.2f}dB[voice_mix]"
        )
        mix = (
            f"[source][voice_sidechain]sidechaincompress=threshold={profile.threshold:.6f}:ratio={ratio:.1f}:"
            f"attack={attack}:release={release}:makeup=1:knee=2.82843:link=maximum:detection=rms:mix=1[ducked];"
            "[ducked][voice_mix]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,"
            "alimiter=limit=0.891251:attack=5:release=100:latency=1[mixed]"
        )
    return f"{source};{voice};{voice_routing};{mix}"


MIX_FILTER_COMPLEX = build_mix_filter_complex()


def build_extract_original_audio_command(
    video_path: str | os.PathLike[str],
    output_audio_path: str | os.PathLike[str],
    *,
    ffmpeg_executable: str = "ffmpeg",
) -> list[str]:
    return [
        ffmpeg_executable,
        "-y",
        *LOCAL_MEDIA_INPUT_OPTIONS,
        "-i",
        str(video_path),
        "-vn",
        "-acodec",
        "pcm_s16le",
        "-ar",
        "44100",
        "-ac",
        "2",
        str(output_audio_path),
    ]


def build_volume_analysis_command(
    audio_path: str | os.PathLike[str],
    *,
    ffmpeg_executable: str = "ffmpeg",
) -> list[str]:
    return [
        ffmpeg_executable,
        "-y",
        *LOCAL_MEDIA_INPUT_OPTIONS,
        "-i",
        str(audio_path),
        "-af",
        "volumedetect",
        "-vn",
        "-sn",
        "-dn",
        "-f",
        "null",
        os.devnull,
    ]


def build_amplify_audio_command(
    audio_path: str | os.PathLike[str],
    output_audio_path: str | os.PathLike[str],
    amplification_db: float,
    *,
    ffmpeg_executable: str = "ffmpeg",
) -> list[str]:
    return [
        ffmpeg_executable,
        "-y",
        *LOCAL_MEDIA_INPUT_OPTIONS,
        "-i",
        str(audio_path),
        "-af",
        f"volume={amplification_db}dB",
        str(output_audio_path),
    ]


def build_normalize_dubbed_audio_command(
    audio_path: str | os.PathLike[str],
    output_audio_path: str | os.PathLike[str],
    *,
    voice_lufs: float = -16.0,
    voice_gain_db: float = 0.0,
    ffmpeg_executable: str = "ffmpeg",
) -> list[str]:
    target_lufs = _bounded_float(voice_lufs, -16.0, -30.0, -8.0)
    voice_gain = _bounded_float(voice_gain_db, 0.0, -30.0, 12.0)
    return [
        ffmpeg_executable,
        "-y",
        *LOCAL_MEDIA_INPUT_OPTIONS,
        "-i",
        str(audio_path),
        "-af",
        f"loudnorm=I={target_lufs:.1f}:LRA=11:TP=-1.5,volume={voice_gain:.2f}dB,aresample=48000",
        "-ar",
        "48000",
        "-ac",
        "2",
        str(output_audio_path),
    ]


def build_mix_audio_command(
    original_audio_path: str | os.PathLike[str],
    amplified_dubbed_audio_path: str | os.PathLike[str],
    mixed_audio_path: str | os.PathLike[str],
    *,
    source_gain_db: float = 0.0,
    voice_gain_db: float = 0.0,
    voice_lufs: float = -16.0,
    ducking: str = "strong",
    attack_ms: int = 25,
    release_ms: int = 350,
    normalize_voice: bool = True,
    ffmpeg_executable: str = "ffmpeg",
) -> list[str]:
    mix_filter = build_mix_filter_complex(
        source_gain_db=source_gain_db,
        voice_gain_db=voice_gain_db,
        voice_lufs=voice_lufs,
        ducking=ducking,
        attack_ms=attack_ms,
        release_ms=release_ms,
        normalize_voice=normalize_voice,
    )
    return [
        ffmpeg_executable,
        "-y",
        *LOCAL_MEDIA_INPUT_OPTIONS,
        "-i",
        str(original_audio_path),
        *LOCAL_MEDIA_INPUT_OPTIONS,
        "-i",
        str(amplified_dubbed_audio_path),
        "-filter_complex",
        mix_filter,
        "-map",
        "[mixed]",
        "-ar",
        "48000",
        "-ac",
        "2",
        str(mixed_audio_path),
    ]


def build_mix_preview_command(
    source_media_path: str | os.PathLike[str],
    dubbed_audio_path: str | os.PathLike[str],
    output_audio_path: str | os.PathLike[str],
    *,
    start_seconds: float = 0.0,
    duration_seconds: float = 12.0,
    source_gain_db: float = 0.0,
    voice_gain_db: float = 0.0,
    voice_lufs: float = -16.0,
    ducking: str = "strong",
    attack_ms: int = 25,
    release_ms: int = 350,
    ffmpeg_executable: str = "ffmpeg",
) -> list[str]:
    """Build a bounded audio-only preview using the production mix graph."""

    start = _bounded_float(start_seconds, 0.0, 0.0, 604800.0)
    duration = _bounded_float(duration_seconds, 12.0, 0.25, 30.0)
    mix_filter = build_mix_filter_complex(
        source_gain_db=source_gain_db,
        voice_gain_db=voice_gain_db,
        voice_lufs=voice_lufs,
        ducking=ducking,
        attack_ms=attack_ms,
        release_ms=release_ms,
    )
    return [
        ffmpeg_executable,
        "-y",
        "-ss",
        f"{start:.3f}",
        *LOCAL_MEDIA_INPUT_OPTIONS,
        "-i",
        str(source_media_path),
        "-ss",
        f"{start:.3f}",
        *LOCAL_MEDIA_INPUT_OPTIONS,
        "-i",
        str(dubbed_audio_path),
        "-filter_complex",
        mix_filter,
        "-map",
        "[mixed]",
        "-t",
        f"{duration:.3f}",
        "-vn",
        "-sn",
        "-dn",
        "-ar",
        "48000",
        "-ac",
        "2",
        "-c:a",
        "pcm_s16le",
        str(output_audio_path),
    ]


def build_mix_video_audio_command(
    video_path: str | os.PathLike[str],
    dubbed_audio_path: str | os.PathLike[str],
    output_video_path: str | os.PathLike[str],
    *,
    source_gain_db: float = 0.0,
    voice_gain_db: float = 0.0,
    voice_lufs: float = -16.0,
    ducking: str = "strong",
    attack_ms: int = 25,
    release_ms: int = 350,
    audio_bitrate: str = "192k",
    ffmpeg_executable: str = "ffmpeg",
) -> list[str]:
    mix_filter = build_mix_filter_complex(
        source_gain_db=source_gain_db,
        voice_gain_db=voice_gain_db,
        voice_lufs=voice_lufs,
        ducking=ducking,
        attack_ms=attack_ms,
        release_ms=release_ms,
        pad_source=True,
    )
    return [
        ffmpeg_executable,
        "-y",
        *LOCAL_MEDIA_INPUT_OPTIONS,
        "-i",
        str(video_path),
        *LOCAL_MEDIA_INPUT_OPTIONS,
        "-i",
        str(dubbed_audio_path),
        "-filter_complex",
        mix_filter,
        "-map",
        "0:v:0",
        "-map",
        "[mixed]",
        "-map_metadata",
        "0",
        "-c:v",
        "copy",
        "-c:a",
        "aac",
        "-b:a",
        str(audio_bitrate or "192k"),
        "-movflags",
        "+faststart",
        "-shortest",
        str(output_video_path),
    ]


def build_mux_mixed_audio_command(
    video_path: str | os.PathLike[str],
    mixed_audio_path: str | os.PathLike[str],
    output_video_path: str | os.PathLike[str],
    *,
    ffmpeg_executable: str = "ffmpeg",
) -> list[str]:
    return [
        ffmpeg_executable,
        "-y",
        *LOCAL_MEDIA_INPUT_OPTIONS,
        "-i",
        str(video_path),
        *LOCAL_MEDIA_INPUT_OPTIONS,
        "-i",
        str(mixed_audio_path),
        "-c:v",
        "copy",
        "-c:a",
        "aac",
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
        "-map_metadata",
        "0",
        "-movflags",
        "+faststart",
        "-shortest",
        str(output_video_path),
    ]


def media_has_audio_stream(
    media_path: str | os.PathLike[str],
    *,
    ffprobe_executable: str = "ffprobe",
    run_func: Callable[..., Any] = subprocess.run,
) -> bool:
    """Return whether the selected media exposes a usable first audio stream."""
    result = run_func(
        [
            ffprobe_executable,
            "-v",
            "error",
            "-select_streams",
            "a:0",
            "-show_entries",
            "stream=index",
            "-of",
            "csv=p=0",
            *LOCAL_MEDIA_INPUT_OPTIONS,
            str(media_path),
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=MEDIA_PROBE_TIMEOUT_SECONDS,
    )
    return bool(str(getattr(result, "stdout", "") or "").strip())


def _run_ffmpeg(command: list[str], *, run_func: Callable[..., Any]) -> Any:
    logger.info("Running FFmpeg command: %s", " ".join(command))
    return run_func(command, check=True, capture_output=True, text=True)


def mix_audio_tracks_with_result(
    video_path: str | os.PathLike[str],
    synced_audio_path: str | os.PathLike[str],
    session_dir: str | os.PathLike[str],
    *,
    source_gain_db: float = 0.0,
    voice_gain_db: float = 0.0,
    voice_lufs: float = -16.0,
    ducking: str = "strong",
    attack_ms: int = 25,
    release_ms: int = 350,
    ffmpeg_executable: str = "ffmpeg",
    run_func: Callable[..., Any] = subprocess.run,
) -> AudioMixResult:
    session_path = Path(session_dir)
    original_audio_path = session_path / "original_audio.wav"
    amplified_dubbed_audio_path = session_path / "amplified_dubbed_audio.wav"
    mixed_audio_path = session_path / "mixed_audio.wav"
    output_path = session_path / "final_output.mp4"

    _run_ffmpeg(
        build_extract_original_audio_command(
            video_path,
            original_audio_path,
            ffmpeg_executable=ffmpeg_executable,
        ),
        run_func=run_func,
    )
    _run_ffmpeg(
        build_normalize_dubbed_audio_command(
            synced_audio_path,
            amplified_dubbed_audio_path,
            voice_lufs=voice_lufs,
            voice_gain_db=0.0,
            ffmpeg_executable=ffmpeg_executable,
        ),
        run_func=run_func,
    )
    _run_ffmpeg(
        build_mix_audio_command(
            original_audio_path,
            amplified_dubbed_audio_path,
            mixed_audio_path,
            source_gain_db=source_gain_db,
            voice_gain_db=voice_gain_db,
            voice_lufs=voice_lufs,
            ducking=ducking,
            attack_ms=attack_ms,
            release_ms=release_ms,
            normalize_voice=False,
            ffmpeg_executable=ffmpeg_executable,
        ),
        run_func=run_func,
    )
    _run_ffmpeg(
        build_mux_mixed_audio_command(
            video_path,
            mixed_audio_path,
            output_path,
            ffmpeg_executable=ffmpeg_executable,
        ),
        run_func=run_func,
    )
    return AudioMixResult(
        output_video_path=str(output_path),
        original_audio_path=str(original_audio_path),
        amplified_dubbed_audio_path=str(amplified_dubbed_audio_path),
        mixed_audio_path=str(mixed_audio_path),
    )


def mix_audio_tracks(
    video_path: str | os.PathLike[str],
    synced_audio_path: str | os.PathLike[str],
    session_dir: str | os.PathLike[str],
    *,
    source_gain_db: float = 0.0,
    voice_gain_db: float = 0.0,
    voice_lufs: float = -16.0,
    ducking: str = "strong",
    attack_ms: int = 25,
    release_ms: int = 350,
    ffmpeg_executable: str = "ffmpeg",
    run_func: Callable[..., Any] = subprocess.run,
) -> str:
    return mix_audio_tracks_with_result(
        video_path,
        synced_audio_path,
        session_dir,
        source_gain_db=source_gain_db,
        voice_gain_db=voice_gain_db,
        voice_lufs=voice_lufs,
        ducking=ducking,
        attack_ms=attack_ms,
        release_ms=release_ms,
        ffmpeg_executable=ffmpeg_executable,
        run_func=run_func,
    ).output_video_path


def synchronize_audio_video_with_result(
    session_dir: str | os.PathLike[str],
    video_file: str | os.PathLike[str],
    srt_file: str | os.PathLike[str],
    speech_blocks_file: str | os.PathLike[str],
    *,
    sentence_wavs_dir: str | os.PathLike[str] = "",
    delay_start_ms: int = 2000,
    speed_up_percent: int = 115,
    sentence_gap_ms: int = 100,
    min_block_gap_ms: int = DEFAULT_MIN_BLOCK_GAP_MS,
    source_gain_db: float = 0.0,
    voice_gain_db: float = 0.0,
    voice_lufs: float = -16.0,
    ducking: str = "strong",
    attack_ms: int = 25,
    release_ms: int = 350,
    ffmpeg_executable: str = "ffmpeg",
    align_func: Callable[..., str] = align_audio_blocks,
    mix_func: Callable[..., str | AudioMixResult] = mix_audio_tracks_with_result,
) -> AudioSyncResult:
    sentence_wavs_path = Path(sentence_wavs_dir) if sentence_wavs_dir else Path(session_dir) / "Sentence_wavs"
    alignment_blocks = create_alignment_blocks(
        srt_file=srt_file,
        speech_blocks_file=speech_blocks_file,
        sentence_wavs_dir=sentence_wavs_path,
    )
    aligned_audio_path = align_func(
        alignment_blocks,
        session_dir,
        delay_start_ms=delay_start_ms,
        speed_up_percent=speed_up_percent,
        sentence_gap_ms=sentence_gap_ms,
        min_block_gap_ms=min_block_gap_ms,
        ffmpeg_executable=ffmpeg_executable,
    )
    mix_result = mix_func(
        video_file,
        aligned_audio_path,
        session_dir,
        source_gain_db=source_gain_db,
        voice_gain_db=voice_gain_db,
        voice_lufs=voice_lufs,
        ducking=ducking,
        attack_ms=attack_ms,
        release_ms=release_ms,
        ffmpeg_executable=ffmpeg_executable,
    )
    if isinstance(mix_result, AudioMixResult):
        return AudioSyncResult(
            output_video_path=mix_result.output_video_path,
            aligned_audio_path=str(aligned_audio_path),
            original_audio_path=mix_result.original_audio_path,
            amplified_dubbed_audio_path=mix_result.amplified_dubbed_audio_path,
            mixed_audio_path=mix_result.mixed_audio_path,
        )
    return AudioSyncResult(
        output_video_path=str(mix_result),
        aligned_audio_path=str(aligned_audio_path),
    )


def synchronize_audio_video(
    session_dir: str | os.PathLike[str],
    video_file: str | os.PathLike[str],
    srt_file: str | os.PathLike[str],
    speech_blocks_file: str | os.PathLike[str],
    *,
    sentence_wavs_dir: str | os.PathLike[str] = "",
    delay_start_ms: int = 2000,
    speed_up_percent: int = 115,
    sentence_gap_ms: int = 100,
    min_block_gap_ms: int = DEFAULT_MIN_BLOCK_GAP_MS,
    source_gain_db: float = 0.0,
    voice_gain_db: float = 0.0,
    voice_lufs: float = -16.0,
    ducking: str = "strong",
    attack_ms: int = 25,
    release_ms: int = 350,
    ffmpeg_executable: str = "ffmpeg",
    align_func: Callable[..., str] = align_audio_blocks,
    mix_func: Callable[..., str | AudioMixResult] = mix_audio_tracks_with_result,
) -> str:
    return synchronize_audio_video_with_result(
        session_dir,
        video_file,
        srt_file,
        speech_blocks_file,
        sentence_wavs_dir=sentence_wavs_dir,
        delay_start_ms=delay_start_ms,
        speed_up_percent=speed_up_percent,
        sentence_gap_ms=sentence_gap_ms,
        min_block_gap_ms=min_block_gap_ms,
        source_gain_db=source_gain_db,
        voice_gain_db=voice_gain_db,
        voice_lufs=voice_lufs,
        ducking=ducking,
        attack_ms=attack_ms,
        release_ms=release_ms,
        ffmpeg_executable=ffmpeg_executable,
        align_func=align_func,
        mix_func=mix_func,
    ).output_video_path
