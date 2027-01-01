"""Audio alignment and mix helpers for Pandrator-native dubbing."""

from __future__ import annotations

import logging
import math
import os
import shutil
import subprocess
import threading
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, NamedTuple

import numpy as np

from pandrator.runtime.work_folders import WorkFolder

from ..media_input_policy import (
    LOCAL_MEDIA_INPUT_OPTIONS,
    MEDIA_PROBE_TIMEOUT_SECONDS,
    media_work_timeout_seconds,
)
from .models import AudioAlignmentBlock

logger = logging.getLogger(__name__)


class AudioSyncError(RuntimeError):
    """Raised when native dubbing audio synchronization cannot complete."""


@dataclass(frozen=True)
class AudioAlignmentAdjustment:
    """Timing decision for one generated speech block."""

    available_ms: int
    drift_ms: int
    start_delay_ms: int
    speed_factor: float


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


def min_block_gap_ms_from_settings(settings: Any, default: int = DEFAULT_MIN_BLOCK_GAP_MS) -> int:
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


def _pcm_frame_rms_fraction(frame: bytes, sample_width: int) -> float:
    """Return one PCM frame's RMS as a fraction of full scale."""
    if sample_width <= 0:
        return 0.0
    samples = len(frame) // sample_width
    if samples <= 0:
        return 0.0
    if sample_width in (1, 2, 4):
        values = np.frombuffer(frame, f"<i{sample_width}", count=samples).astype(np.float64)
    else:
        octets = np.frombuffer(frame, np.uint8, count=samples * sample_width)
        octets = octets.reshape(samples, sample_width)
        values = octets @ 256.0 ** np.arange(sample_width)
        values[octets[:, -1] >= 128] -= 256.0**sample_width
    full_scale = float(1 << (8 * sample_width - 1))
    return math.sqrt(float(values @ values) / samples) / full_scale


def speech_edges_ms(
    raw: bytes,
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
    if stride <= 0 or len(raw) < stride:
        return (0, 0)
    frame_count = (len(raw) + stride - 1) // stride
    threshold = 10.0 ** (float(threshold_dbfs) / 20.0)

    def silent(index: int) -> bool:
        frame = raw[index * stride : (index + 1) * stride]
        return _pcm_frame_rms_fraction(frame, sample_width) < threshold

    lead_frames = 0
    while lead_frames < frame_count and silent(lead_frames):
        lead_frames += 1
    if lead_frames >= frame_count:
        return (0, 0)
    tail_frames = 0
    while tail_frames < frame_count - lead_frames and silent(frame_count - 1 - tail_frames):
        tail_frames += 1
    # Convert whole-frame counts to milliseconds through the real sample
    # positions. ``frame_samples`` is rounded, so a frame is not exactly
    # ``frame_ms`` long at every rate: 10 ms at 22,050 Hz is 220 samples, and
    # multiplying by ``frame_ms`` would overstate the measured silence and cut
    # into speech. Flooring keeps the trim inside the silence.
    lead_ms = lead_frames * frame_samples * 1000 // sample_rate
    tail_ms = tail_frames * frame_samples * 1000 // sample_rate
    return (lead_ms, tail_ms)


def _trim_frame_bounds(
    total_frames: int, sample_rate: int, lead_cut_ms: int, tail_cut_ms: int
) -> tuple[int, int]:
    """The frames ``[start, end)`` that a trim keeps; every trim cuts on these."""
    start_frame = min(total_frames - 1, int(lead_cut_ms * sample_rate / 1000))
    end_frame = max(
        start_frame + 1,
        total_frames - int(tail_cut_ms * sample_rate / 1000),
    )
    return start_frame, end_frame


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
    start_frame, end_frame = _trim_frame_bounds(total_frames, sample_rate, lead_cut_ms, tail_cut_ms)
    trimmed = raw[start_frame * frame_width : end_frame * frame_width]
    if not trimmed:
        return raw, 0, 0
    return trimmed, lead_cut_ms, tail_cut_ms


class _BlockCut(NamedTuple):
    """A trimmed block: its file, the silence cut from each edge and the front frames cut."""

    path: Path
    lead_ms: int
    tail_ms: int
    start_frame: int


def _trim_block_cut(source: Path, destination: Path) -> _BlockCut:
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
        return _BlockCut(source, 0, 0, 0)
    total_frames = len(raw) // max(1, channels * sample_width)
    start_frame, _ = _trim_frame_bounds(total_frames, sample_rate, lead_cut_ms, tail_cut_ms)
    with wave.open(str(destination), "wb") as writer:
        writer.setnchannels(channels)
        writer.setsampwidth(sample_width)
        writer.setframerate(sample_rate)
        writer.writeframes(trimmed)
    return _BlockCut(destination, lead_cut_ms, tail_cut_ms, start_frame)


def _trim_block_wav(source: Path, destination: Path) -> tuple[Path, int, int]:
    """Write a silence-trimmed copy of one block WAV next to the original."""
    cut = _trim_block_cut(source, destination)
    return cut.path, cut.lead_ms, cut.tail_ms


def _recording_places_after_edits(
    recordings: list[tuple[int, int]],
    *,
    cut_start_frame: int,
    trimmed_frames: int,
    written_frames: int,
) -> list[tuple[int, int]]:
    """Where each recording lies in a block once its edges are trimmed and tempo changed.

    ``recordings`` are the frames of the untrimmed block. The trim removed
    ``cut_start_frame`` frames from the front and left ``trimmed_frames``, and the
    tempo change turned those into ``written_frames``. A recording the trim cut
    away whole comes out empty at the block's edge; no place leaves the block.
    """
    scale = written_frames / trimmed_frames if trimmed_frames > 0 else 0.0

    def place(frame: int) -> int:
        inside = min(max(frame - cut_start_frame, 0), trimmed_frames)
        return min(written_frames, round(inside * scale))

    return [(place(start), place(end)) for start, end in recordings]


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
            remaining_target = min(available, max(0, speech_window - drift)) - start_delay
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


def _streaming_audio_frames(path: Path) -> tuple[int, int] | None:
    try:
        with wave.open(str(path), "rb") as reader:
            return reader.getnframes(), reader.getframerate()
    except (EOFError, OSError, wave.Error):
        return None


def _processed_frames_and_ms(path: Path, sample_rate_hz: int) -> tuple[int, int]:
    """Exact written frame count and its rounded millisecond equivalent."""

    measured = _streaming_audio_frames(path)
    if measured is not None and measured[1] == sample_rate_hz:
        frames = measured[0]
    else:
        frames = int(round(_streaming_audio_duration_ms(path) * sample_rate_hz / 1000))
    return frames, int(round(frames * 1000 / sample_rate_hz))


def _streaming_audio_duration_ms(path: Path) -> int:
    from pandrator.logic.media.audio_assembly import pcm_duration_ms
    from pandrator.logic.media.media_process import probe_audio_stream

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
    ffmpeg_executable: str | None = None,
    cancel_event: threading.Event | None,
) -> None:
    from pandrator.logic.media.media_process import (
        resolve_ffmpeg_executable,
        run_media_process,
    )

    filter_chain = _atempo_filter_chain(factor)
    if not filter_chain:
        shutil.copyfile(source, destination)
        return
    run_media_process(
        [
            resolve_ffmpeg_executable(ffmpeg_executable),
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
        timeout_seconds=media_work_timeout_seconds(None),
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
    progress: Callable[[int, int], None] | None = None,
    speech_frames: list[tuple[int, int]] | None = None,
    take_frames: list[list[tuple[int, int]]] | None = None,
) -> str:
    from pandrator.logic.media.audio_assembly import (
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
    current_frame = 0
    current_time = 0
    alignment_details: list[dict[str, Any]] = []
    destination = Path(output_path) if output_path else session_path / "aligned_audio.wav"
    destination.parent.mkdir(parents=True, exist_ok=True)

    with WorkFolder("sync", session_path) as temporary:
        temporary_path = Path(temporary)
        aligned_parts: list[AudioAssemblyPart] = []
        block_places: list[list[tuple[int, int]]] = []
        for index, block in enumerate(ordered_blocks):
            if cancel_event is not None and cancel_event.is_set():
                from pandrator.logic.media.media_process import MediaProcessCancelled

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
                work_dir=temporary_path,
                ffmpeg_executable=ffmpeg_executable,
                cancel_event=cancel_event,
            )
            original_audio_duration = block_result.duration_ms
            trimmed_lead_ms = 0
            trimmed_tail_ms = 0
            cut_start_frame = 0
            if trim_silence:
                cut = _trim_block_cut(
                    block_path,
                    temporary_path / f"block-{index + 1:06d}-trimmed.wav",
                )
                block_path = cut.path
                trimmed_lead_ms, trimmed_tail_ms = cut.lead_ms, cut.tail_ms
                cut_start_frame = cut.start_frame
                if trimmed_lead_ms or trimmed_tail_ms:
                    original_audio_duration = _processed_frames_and_ms(block_path, sample_rate_hz)[
                        1
                    ]
            trimmed_frames = _processed_frames_and_ms(block_path, sample_rate_hz)[0]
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
            block_start_frame = round(block_start_ms * sample_rate_hz / 1000)
            initial_silence_frames = max(0, block_start_frame - current_frame)
            current_frame += initial_silence_frames
            current_time = int(round(current_frame * 1000 / sample_rate_hz))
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
            if original_audio_duration > adjustment.available_ms and applied_speed > 1.0001:
                for attempt in range(2):
                    candidate = temporary_path / (f"block-{index + 1:06d}-speed-{attempt + 1}.wav")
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
                    _processed_frames, processed_duration = _processed_frames_and_ms(
                        candidate, sample_rate_hz
                    )
                    if (
                        processed_duration <= adjustment.available_ms
                        or applied_speed >= maximum_speed - 0.0001
                    ):
                        break
                    applied_speed = min(
                        maximum_speed,
                        applied_speed * (processed_duration / max(1, adjustment.available_ms - 1)),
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
                _candidate_frames, candidate_duration = _processed_frames_and_ms(
                    candidate, sample_rate_hz
                )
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

            processed_frames, processed_duration = _processed_frames_and_ms(
                processed_path, sample_rate_hz
            )
            block_places.append(
                _recording_places_after_edits(
                    list(
                        zip(
                            block_result.part_start_frames,
                            block_result.part_end_frames,
                            strict=True,
                        )
                    ),
                    cut_start_frame=cut_start_frame,
                    trimmed_frames=trimmed_frames,
                    written_frames=processed_frames,
                )
            )
            delay_frames = round(adjustment.start_delay_ms * sample_rate_hz / 1000)
            silence_before_frames = initial_silence_frames + delay_frames
            silence_before_ms = int(round(silence_before_frames * 1000 / sample_rate_hz))
            # Absolute placement in frames: the file is written sample by
            # sample, while a millisecond sum rounds up for every trimmed or
            # sped-up take and would drift ahead of the captions on a long film.
            speech_start_frame = current_frame + delay_frames
            speech_end_frame = speech_start_frame + processed_frames
            speech_start_ms = int(round(speech_start_frame * 1000 / sample_rate_hz))
            speech_end_ms = int(round(speech_end_frame * 1000 / sample_rate_hz))
            slot_end_frame = round(slot_end_ms * sample_rate_hz / 1000)
            effective_gap_frames = round(effective_gap * sample_rate_hz / 1000)
            silence_after_frames = max(effective_gap_frames, slot_end_frame - speech_end_frame)
            silence_after_ms = int(round(silence_after_frames * 1000 / sample_rate_hz))
            current_frame = speech_end_frame + silence_after_frames
            current_time = int(round(current_frame * 1000 / sample_rate_hz))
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
            if progress is not None:
                progress(index + 1, len(ordered_blocks))

        final_plan = build_audio_assembly_plan(
            aligned_parts,
            output_format="wav",
            sample_rate_hz=sample_rate_hz,
            channels=channels,
        )
        result = assemble_audio_plan(
            final_plan,
            destination,
            work_dir=temporary_path,
            ffmpeg_executable=ffmpeg_executable,
            cancel_event=cancel_event,
        )
        # Read the diagnostics' speech positions from the frames actually
        # written, and pass them on so sounds anchored to a passage follow its
        # voice rather than the subtitle's times.
        if speech_frames is not None:
            speech_frames.extend(zip(result.part_start_frames, result.part_end_frames, strict=True))
        if take_frames is not None:
            # A recording's place is kept inside its block, and the block's own
            # place in the finished file is then added.
            for block_index, places in enumerate(block_places):
                block_start = result.part_start_frames[block_index]
                block_end = result.part_end_frames[block_index]
                take_frames.append(
                    [
                        (
                            min(block_end, block_start + start),
                            min(block_end, block_start + end),
                        )
                        for start, end in places
                    ]
                )
        for index, detail in enumerate(alignment_details):
            if index >= len(result.part_start_frames):
                break
            start_frame = result.part_start_frames[index]
            end_frame = result.part_end_frames[index]
            detail["speech_start_ms"] = int(round(start_frame * 1000 / result.sample_rate_hz))
            detail["speech_end_ms"] = int(round(end_frame * 1000 / result.sample_rate_hz))

    if diagnostics is not None:
        adjusted = [item for item in alignment_details if item["speed_adjusted"]]
        slowed = [
            item for item in alignment_details if float(item["effective_speed_factor"]) < 0.9999
        ]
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
                    (float(item["effective_speed_factor"]) for item in alignment_details),
                    default=1.0,
                ),
                "total_original_audio_ms": sum(
                    int(item["original_audio_ms"]) for item in alignment_details
                ),
                "total_processed_audio_ms": sum(
                    int(item["processed_audio_ms"]) for item in alignment_details
                ),
                "final_drift_ms": (
                    int(alignment_details[-1]["drift_after_ms"]) if alignment_details else 0
                ),
                "blocks": alignment_details,
            }
        )
    return str(destination)


def align_audio_blocks(
    alignment_blocks: list[AudioAlignmentBlock],
    session_dir: str | os.PathLike[str],
    *,
    delay_start_ms: int = 2000,
    speed_up_percent: int = 115,
    sentence_gap_ms: int = 100,
    min_block_gap_ms: int = DEFAULT_MIN_BLOCK_GAP_MS,
    ffmpeg_executable: str = "ffmpeg",
    output_path: str | os.PathLike[str] | None = None,
    diagnostics: dict[str, Any] | None = None,
    cancel_event: threading.Event | None = None,
    allow_slowdown: bool = True,
    trim_silence: bool = False,
    progress: Callable[[int, int], None] | None = None,
    speech_frames: list[tuple[int, int]] | None = None,
    take_frames: list[list[tuple[int, int]]] | None = None,
) -> str:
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
        progress=progress,
        speech_frames=speech_frames,
        take_frames=take_frames,
    )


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
# -2 dBFS. Lossy encoding can add peaks, so the limiter leaves room for it.
FINAL_LIMIT_AMPLITUDE = 0.794328


def final_limiter_filter(output_gain_db: float = 0.0) -> str:
    """The last filter of every finished soundtrack that has speech or sounds.

    It works at 192 kHz so that peaks between samples are limited too, and
    returns to 48 kHz. ``level=disabled`` stops alimiter from raising its
    output back towards full scale. ``output_gain_db`` lowers the result when
    an encoded file still peaked too high.
    """
    chain = (
        "aresample=192000,"
        f"alimiter=limit={FINAL_LIMIT_AMPLITUDE}:attack=5:release=100:level=disabled:latency=1,"
        "aresample=48000"
    )
    if output_gain_db < 0:
        chain += f",volume={output_gain_db:.2f}dB"
    return chain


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
    output_gain_db: float = 0.0,
    duration: str = "first",
) -> str:
    """Build a clipping-safe voiceover mix with optional source ducking.

    ``duration`` is passed to FFmpeg's amix: ``first`` ends the mix with the
    first input, the source recording, and would drop speech that goes on
    after it; ``longest`` runs to the longer input, and a caller that knows
    the length it wants caps the result itself.
    """
    if duration not in {"first", "longest"}:
        raise ValueError("Mix duration must be first or longest.")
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
        voice_routing = f"[voice_base]volume={voice_gain:.2f}dB[voice_mix]"
        mix = (
            "[source][voice_mix]amix=inputs=2:duration="
            f"{duration}:dropout_transition=0:normalize=0,"
            f"{final_limiter_filter(output_gain_db)}[mixed]"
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
            "[ducked][voice_mix]amix=inputs=2:duration="
            f"{duration}:dropout_transition=0:normalize=0,"
            f"{final_limiter_filter(output_gain_db)}[mixed]"
        )
    return f"{source};{voice};{voice_routing};{mix}"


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
        encoding="utf-8",
        errors="replace",
        timeout=MEDIA_PROBE_TIMEOUT_SECONDS,
    )
    return bool(str(getattr(result, "stdout", "") or "").strip())
