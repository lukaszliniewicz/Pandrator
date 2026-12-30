"""Bounded-memory assembly of immutable generation takes."""

from __future__ import annotations

import math
import os
import threading
import wave
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Iterator

import numpy as np

from pandrator.logic.media_input_policy import LOCAL_MEDIA_DEMUXERS, LOCAL_MEDIA_INPUT_OPTIONS
from pandrator.runtime.work_folders import WorkFolder

from .media_process import (
    MediaProcessCancelled,
    MediaProcessError,
    probe_audio_stream,
    resolve_ffmpeg_executable,
    run_media_process,
)
from .trailing_breath import apply_tail, detect_tail

OUTPUT_FORMATS = {"wav", "mp3", "m4b", "opus", "flac"}
STREAMING_BACKEND = "streaming"
PCM_SAMPLE_WIDTH_BYTES = 2
PCM_COPY_FRAMES = 64 * 1024
# A 16-bit RIFF WAV stores its data size in 32 bits; 4 GiB - 44-byte header.
WAV_RIFF_LIMIT_BYTES = 2**32 - 44


class _PcmWriter:
    """Headerless s16le PCM timeline stream, free of RIFF's 32-bit size limit."""

    def __init__(self, stream, bytes_per_frame: int) -> None:
        self._stream = stream
        self._bytes_per_frame = bytes_per_frame
        self.frames = 0

    def tell(self) -> int:
        return self.frames

    def writeframesraw(self, frames: bytes) -> None:
        self._stream.write(frames)
        self.frames += len(frames) // self._bytes_per_frame


@contextmanager
def _timeline_writer(
    path: Path, encoding: AudioEncodingSettings
) -> Iterator[_PcmWriter | wave.Wave_write]:
    """Open the timeline: a WAV book is its own result, the others are read by FFmpeg."""
    if encoding.output_format == "wav":
        with wave.open(str(path), "wb") as writer:
            writer.setnchannels(encoding.channels)
            writer.setsampwidth(encoding.sample_width_bytes)
            writer.setframerate(encoding.sample_rate_hz)
            yield writer
    else:
        with path.open("wb") as stream:
            yield _PcmWriter(stream, encoding.sample_width_bytes * encoding.channels)


def wav_hours_limit(sample_rate_hz: int, channels: int) -> float:
    """Hours of 16-bit PCM that fit in one RIFF WAV file."""
    return WAV_RIFF_LIMIT_BYTES / (sample_rate_hz * channels * PCM_SAMPLE_WIDTH_BYTES) / 3600


def check_wav_output_limit(
    output_format: str, duration_ms: float, sample_rate_hz: int, channels: int
) -> None:
    """Refuse WAV output before any block is read when RIFF cannot hold it."""
    if output_format == "wav":
        refuse_wav_output_if_too_long(duration_ms, sample_rate_hz, channels)


def refuse_wav_output_if_too_long(duration_ms: float, sample_rate_hz: int, channels: int) -> None:
    """Refuse a WAV book before any block is read, naming the formats that work."""
    estimated_bytes = (
        math.ceil(duration_ms * sample_rate_hz / 1000) * channels * PCM_SAMPLE_WIDTH_BYTES
    )
    if estimated_bytes > WAV_RIFF_LIMIT_BYTES:
        hours = wav_hours_limit(sample_rate_hz, channels)
        raise ValueError(
            f"A WAV file holds at most about {hours:.1f} hours at "
            f"{sample_rate_hz // 1000 if sample_rate_hz % 1000 == 0 else sample_rate_hz / 1000:g} kHz "
            f"and {channels} channel{'s' if channels > 1 else ''}; this book is longer. "
            "Choose M4B or FLAC instead."
        )


# Public compatibility name for callers and tests.
AudioAssemblyCancelled = MediaProcessCancelled


@dataclass(frozen=True)
class AudioSilenceInsertion:
    """Silence placed at an exact frame boundary of an unchanged raw take."""

    offset_frames: int
    sample_rate_hz: int
    duration_ms: int

    def __post_init__(self) -> None:
        for name, maximum in (
            ("offset_frames", 2**53 - 1),
            ("sample_rate_hz", 768000),
            ("duration_ms", 3600000),
        ):
            value = getattr(self, name)
            minimum = 1 if name == "sample_rate_hz" else 0
            if type(value) is not int or not minimum <= value <= maximum:
                raise ValueError(f"Invalid silence insertion {name}.")


def silence_frame_offsets(
    insertions: tuple[AudioSilenceInsertion, ...], rate: int, source_frames: int
) -> tuple[tuple[int, int], ...]:
    """Scale source boundaries once; never include previously inserted frames."""
    values = tuple(
        (
            round(item.offset_frames * rate / item.sample_rate_hz),
            round(item.duration_ms * rate / 1000),
        )
        for item in insertions
    )
    if any(offset > source_frames for offset, _ in values):
        raise ValueError("Silence insertion is outside the source PCM frames.")
    return values


@dataclass(frozen=True)
class AudioAssemblyPart:
    """One immutable source in an assembly plan.

    The plan carries paths and timing instructions only. Decoded audio must
    never be retained here.
    """

    path: Path
    expected_duration_ms: int
    silence_before_ms: int = 0
    silence_after_ms: int = 0
    fade_in_ms: int = 0
    fade_out_ms: int = 0
    label: str = ""
    internal_silences: tuple[AudioSilenceInsertion, ...] = ()
    remove_breath: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "path", Path(self.path))
        values = tuple(self.internal_silences)
        if any(not isinstance(item, AudioSilenceInsertion) for item in values):
            raise ValueError("Internal silences must be AudioSilenceInsertion values.")
        if any(
            left.offset_frames * right.sample_rate_hz > right.offset_frames * left.sample_rate_hz
            for left, right in zip(values, values[1:], strict=False)
        ):
            raise ValueError("Internal silence offsets must be sorted.")
        object.__setattr__(self, "internal_silences", values)
        for field_name in (
            "expected_duration_ms",
            "silence_before_ms",
            "silence_after_ms",
            "fade_in_ms",
            "fade_out_ms",
        ):
            value = int(getattr(self, field_name) or 0)
            if value < 0:
                raise ValueError(f"{field_name} cannot be negative.")
            object.__setattr__(self, field_name, value)


@dataclass(frozen=True)
class AudioChapter:
    part_index: int
    title: str

    def __post_init__(self) -> None:
        if int(self.part_index) < 0:
            raise ValueError("Chapter part_index cannot be negative.")
        object.__setattr__(self, "part_index", int(self.part_index))
        object.__setattr__(self, "title", str(self.title or "").strip())


@dataclass(frozen=True)
class AudioEncodingSettings:
    output_format: str = "wav"
    bitrate: str = "192k"
    sample_rate_hz: int = 24000
    channels: int = 1
    sample_width_bytes: int = PCM_SAMPLE_WIDTH_BYTES

    def __post_init__(self) -> None:
        normalized = str(self.output_format or "wav").strip().lower()
        if normalized not in OUTPUT_FORMATS:
            raise ValueError(f"Unsupported audio output format: {self.output_format}")
        sample_rate = int(self.sample_rate_hz or 0)
        channels = int(self.channels or 0)
        if sample_rate < 8000 or sample_rate > 192000:
            raise ValueError("Assembly sample rate must be between 8000 and 192000 Hz.")
        if channels not in {1, 2}:
            raise ValueError("Assembly output must be mono or stereo.")
        if int(self.sample_width_bytes) != PCM_SAMPLE_WIDTH_BYTES:
            raise ValueError("Streaming assembly currently requires 16-bit PCM.")
        object.__setattr__(self, "output_format", normalized)
        object.__setattr__(self, "bitrate", str(self.bitrate or "192k"))
        object.__setattr__(self, "sample_rate_hz", sample_rate)
        object.__setattr__(self, "channels", channels)
        object.__setattr__(self, "sample_width_bytes", PCM_SAMPLE_WIDTH_BYTES)


@dataclass(frozen=True)
class AudioAssemblyPlan:
    parts: tuple[AudioAssemblyPart, ...]
    chapters: tuple[AudioChapter, ...]
    expected_duration_ms: int
    encoding: AudioEncodingSettings

    def __post_init__(self) -> None:
        object.__setattr__(self, "parts", tuple(self.parts))
        object.__setattr__(self, "chapters", tuple(self.chapters))
        if not self.parts:
            raise ValueError("At least one audio take is required for assembly.")
        expected = int(self.expected_duration_ms or 0)
        if expected < 0:
            raise ValueError("Expected assembly duration cannot be negative.")
        object.__setattr__(self, "expected_duration_ms", expected)
        for chapter in self.chapters:
            if chapter.part_index >= len(self.parts):
                raise ValueError("Chapter part_index is outside the assembly plan.")


@dataclass(frozen=True)
class AudioAssemblyResult:
    duration_ms: int
    part_duration_ms: tuple[int, ...]
    chapter_starts_ms: tuple[int, ...]
    backend: str
    sample_rate_hz: int = 0
    total_frames: int = 0
    part_start_frames: tuple[int, ...] = ()
    part_end_frames: tuple[int, ...] = ()
    # Absolute output frames, including ramps, indexed by part.
    breath_ranges: tuple[tuple[int, int] | None, ...] = ()


def preferred_pcm_format(
    path: str | os.PathLike[str],
    *,
    ffprobe_executable: str | None = None,
    cancel_event: threading.Event | None = None,
    before_io: Callable[[], None] | None = None,
) -> tuple[int, int]:
    """Choose a stable PCM target for one take without decoding it."""

    source = Path(path)
    if before_io is not None:
        before_io()
    try:
        with wave.open(str(source), "rb") as reader:
            if reader.getcomptype() == "NONE":
                sample_rate = int(reader.getframerate())
                channels = int(reader.getnchannels())
                if 8000 <= sample_rate <= 192000 and channels in {1, 2}:
                    return sample_rate, channels
    except (EOFError, OSError, wave.Error):
        pass
    if before_io is not None:
        before_io()
    info = probe_audio_stream(
        source,
        ffprobe_executable=ffprobe_executable,
        cancel_event=cancel_event,
    )
    return (
        min(192000, max(8000, info.sample_rate_hz)),
        1 if info.channels <= 1 else 2,
    )


def cap_pcm_format(sample_rate_hz: int, channels: int) -> tuple[int, int]:
    """Return the output PCM rate and channels, capped at 48 kHz."""
    rate = sample_rate_hz if sample_rate_hz > 0 else 24000
    count = channels if channels > 0 else 1
    return min(48000, rate), count


def highest_pcm_format(
    paths: Iterable[str | os.PathLike[str]],
    *,
    ffprobe_executable: str | None = None,
    cancel_event: threading.Event | None = None,
    before_io: Callable[[], None] | None = None,
) -> tuple[int, int]:
    """Choose the highest sample rate and channel count among all inputs.

    A cast can mix voices from engines with different PCM formats. Reading the
    header of every take keeps the best quality instead of reducing the whole
    output to the first take's rate and channel count.
    """

    rate = 0
    channels = 0
    for path in paths:
        if cancel_event is not None and cancel_event.is_set():
            raise AudioAssemblyCancelled("Audio assembly was canceled.")
        part_rate, part_channels = preferred_pcm_format(
            path,
            ffprobe_executable=ffprobe_executable,
            cancel_event=cancel_event,
            before_io=before_io,
        )
        rate = max(rate, part_rate)
        channels = max(channels, part_channels)
    # 48 kHz keeps the PCM timeline bounded without downgrading ordinary
    # 44.1/48 kHz takes; higher-rate sources are resampled during encoding.
    return cap_pcm_format(rate, channels)


def build_audio_assembly_plan(
    parts: Iterable[AudioAssemblyPart],
    *,
    output_format: str,
    bitrate: str = "192k",
    sample_rate_hz: int = 24000,
    channels: int = 1,
    chapters: Iterable[tuple[int, str]] = (),
) -> AudioAssemblyPlan:
    """Build an immutable metadata-only plan and its expected timeline."""

    ordered = tuple(parts)
    timeline_ms = 0
    for part in ordered:
        timeline_ms += part.silence_before_ms
        timeline_ms += (
            part.expected_duration_ms
            + part.silence_after_ms
            + sum(item.duration_ms for item in part.internal_silences)
        )
    chapter_values = tuple(
        AudioChapter(
            part_index=int(part_index),
            title=str(title),
        )
        for part_index, title in chapters
    )
    return AudioAssemblyPlan(
        parts=ordered,
        chapters=chapter_values,
        expected_duration_ms=timeline_ms,
        encoding=AudioEncodingSettings(
            output_format=output_format,
            bitrate=bitrate,
            sample_rate_hz=sample_rate_hz,
            channels=channels,
        ),
    )


def _fade_filter(part: AudioAssemblyPart) -> str:
    filters: list[str] = []
    if part.fade_in_ms:
        duration = min(part.fade_in_ms, part.expected_duration_ms) / 1000
        if duration > 0:
            filters.append(f"afade=t=in:st=0:d={duration:.6f}")
    if part.fade_out_ms:
        duration_ms = min(part.fade_out_ms, part.expected_duration_ms)
        start_ms = max(0, part.expected_duration_ms - duration_ms)
        if duration_ms > 0:
            filters.append(f"afade=t=out:st={start_ms / 1000:.6f}:d={duration_ms / 1000:.6f}")
    return ",".join(filters)


@dataclass(frozen=True)
class _LinearFades:
    """The fades ``_fade_filter`` asks FFmpeg for, in frames of the source.

    Sample for sample what FFmpeg's ``afade`` gives for 16-bit audio: gains run
    in a straight line and round toward zero. Like the filter, the fade-out is
    placed by the part's recorded duration, and what follows it is silent.
    """

    in_frames: int
    out_start: int
    out_frames: int

    @classmethod
    def for_part(cls, part: AudioAssemblyPart, sample_rate_hz: int) -> _LinearFades:
        def frames(milliseconds: int) -> int:
            return (sample_rate_hz * milliseconds + 500) // 1000

        fade_out_ms = min(part.fade_out_ms, part.expected_duration_ms)
        return cls(
            in_frames=frames(min(part.fade_in_ms, part.expected_duration_ms)),
            out_start=frames(part.expected_duration_ms - fade_out_ms),
            out_frames=frames(fade_out_ms),
        )

    def apply(self, data: bytes, first_frame: int, channels: int) -> bytes:
        """Fade one run of 16-bit PCM that starts at ``first_frame`` of the source."""
        end_frame = first_frame + len(data) // (PCM_SAMPLE_WIDTH_BYTES * channels)
        fades_in = first_frame < self.in_frames
        fades_out = self.out_frames > 0 and end_frame > self.out_start
        if not fades_in and not fades_out:
            return data
        frame = np.arange(first_frame, end_frame)[:, None]
        samples = np.frombuffer(data, dtype="<i2", count=len(frame) * channels)
        samples = samples.reshape(-1, channels).astype(np.float64)
        if fades_in:
            samples = np.trunc(samples * np.clip(frame / self.in_frames, 0.0, 1.0))
        if fades_out:
            remaining = self.out_start + self.out_frames - frame
            samples = np.trunc(samples * np.clip(remaining / self.out_frames, 0.0, 1.0))
        return samples.astype("<i2").tobytes()


def _normalize_part(
    part: AudioAssemblyPart,
    destination: Path,
    encoding: AudioEncodingSettings,
    *,
    ffmpeg_executable: str,
    cancel_event: threading.Event | None,
    before_io: Callable[[], None] | None = None,
) -> None:
    command: list[str] = [
        ffmpeg_executable,
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        *LOCAL_MEDIA_INPUT_OPTIONS,
        "-i",
        str(part.path),
        "-map",
        "0:a:0",
        "-vn",
        "-sn",
        "-dn",
    ]
    # Keep FFmpeg fades before resampling so clean normalized takes remain
    # bit-identical. Only this fallback analyzes the already faded tail.
    fade_filter = _fade_filter(part)
    if fade_filter:
        command.extend(["-af", fade_filter])
    command.extend(
        [
            "-ar",
            str(encoding.sample_rate_hz),
            "-ac",
            str(encoding.channels),
            "-c:a",
            "pcm_s16le",
            "-f",
            "wav",
            str(destination),
        ]
    )
    if before_io is not None:
        before_io()
    run_media_process(command, cancel_event=cancel_event)


def _write_silence(
    writer: _PcmWriter | wave.Wave_write,
    frame_count: int,
    bytes_per_frame: int,
    *,
    cancel_event: threading.Event | None,
) -> None:
    remaining = max(0, int(frame_count))
    zero_chunk = b"\0" * (min(PCM_COPY_FRAMES, max(1, remaining)) * bytes_per_frame)
    while remaining:
        if cancel_event is not None and cancel_event.is_set():
            raise MediaProcessCancelled("Audio assembly was canceled.")
        count = min(PCM_COPY_FRAMES, remaining)
        writer.writeframesraw(zero_chunk[: count * bytes_per_frame])
        remaining -= count


def _breath_bounds(
    encoding: AudioEncodingSettings,
    frames: int,
    insertions: tuple[tuple[int, int], ...],
    read_tail: Callable[[int], bytes],
) -> tuple[int, int] | None:
    """Inspect only the last voice, in normalized source frame coordinates."""
    start = max(insertions[-1][0] if insertions else 0, frames - 3 * encoding.sample_rate_hz)
    if start >= frames:
        return None
    bounds = detect_tail(read_tail(start), encoding.sample_rate_hz, encoding.channels)
    return None if bounds is None else (start + bounds[0], start + bounds[1])


def _output_bounds(
    bounds: tuple[int, int] | None, start: int, insertions: tuple[tuple[int, int], ...]
) -> tuple[int, int] | None:
    if bounds is None:
        return None
    shift = start + sum(duration for _, duration in insertions)
    return shift + bounds[0], shift + bounds[1]


def _copy_direct_pcm_wav(
    source: Path,
    writer: _PcmWriter | wave.Wave_write,
    *,
    encoding: AudioEncodingSettings,
    cancel_event: threading.Event | None,
    part: AudioAssemblyPart,
    fades: _LinearFades | None = None,
    before_io: Callable[[], None] | None = None,
) -> tuple[int, tuple[int, int] | None] | None:
    copied = 0
    if before_io is not None:
        before_io()
    try:
        reader_context = wave.open(str(source), "rb")
    except (EOFError, OSError, wave.Error):
        return None
    with reader_context as reader:
        if (
            reader.getcomptype() != "NONE"
            or reader.getsampwidth() != encoding.sample_width_bytes
            or reader.getframerate() != encoding.sample_rate_hz
            or reader.getnchannels() != encoding.channels
        ):
            return None
        insertions = silence_frame_offsets(
            part.internal_silences, encoding.sample_rate_hz, reader.getnframes()
        )
        bounds = None
        if part.remove_breath:

            def read_tail(start: int) -> bytes:
                reader.setpos(start)
                tail = reader.readframes(reader.getnframes() - start)
                # Judge the tail as it will be written: the FFmpeg path fades
                # before the breath check, so the direct path does too.
                if fades is not None:
                    tail = fades.apply(tail, start, encoding.channels)
                return tail

            bounds = _breath_bounds(encoding, reader.getnframes(), insertions, read_tail)
            reader.rewind()
        output_bounds = _output_bounds(bounds, writer.tell(), insertions)
        source_position = 0
        for offset, silence_frames in (*insertions, (reader.getnframes(), 0)):
            while source_position < offset:
                if cancel_event is not None and cancel_event.is_set():
                    raise MediaProcessCancelled("Audio assembly was canceled.")
                frames = reader.readframes(min(PCM_COPY_FRAMES, offset - source_position))
                if not frames:
                    raise MediaProcessError(
                        "Source PCM ended before its declared frame bounds: "
                        f"part {part.label!r} of {source.name}."
                    )
                count = len(frames) // (encoding.sample_width_bytes * encoding.channels)
                if fades is not None:
                    frames = fades.apply(frames, source_position, encoding.channels)
                if bounds is not None and source_position + count > bounds[0]:
                    frames = apply_tail(
                        frames,
                        encoding.sample_rate_hz,
                        encoding.channels,
                        bounds,
                        source_position,
                        ends_at_eof=bounds[1] == reader.getnframes(),
                    )
                writer.writeframesraw(frames)
                source_position += count
                copied += count
            _write_silence(
                writer,
                silence_frames,
                encoding.sample_width_bytes * encoding.channels,
                cancel_event=cancel_event,
            )
            copied += silence_frames
    return copied, output_bounds


def _copy_normalized_wav(
    source: Path,
    writer: _PcmWriter | wave.Wave_write,
    *,
    encoding: AudioEncodingSettings,
    cancel_event: threading.Event | None,
    part: AudioAssemblyPart,
    before_io: Callable[[], None] | None = None,
) -> tuple[int, tuple[int, int] | None]:
    copied = _copy_direct_pcm_wav(
        source,
        writer,
        encoding=encoding,
        cancel_event=cancel_event,
        part=part,
        before_io=before_io,
    )
    if copied is None:
        raise MediaProcessError(f"Normalized PCM parameters do not match for {source.name}.")
    return copied


def _encoding_command(
    ffmpeg_executable: str,
    timeline: Path,
    destination: Path,
    encoding: AudioEncodingSettings,
) -> list[str]:
    command = [
        ffmpeg_executable,
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        *LOCAL_MEDIA_INPUT_OPTIONS,
        *(
            [
                "-format_whitelist",
                f"{LOCAL_MEDIA_DEMUXERS},s16le",
                "-f",
                "s16le",
                "-ar",
                str(encoding.sample_rate_hz),
                "-ac",
                str(encoding.channels),
            ]
            if timeline.suffix == ".pcm"
            else []
        ),
        "-i",
        str(timeline),
        "-map",
        "0:a:0",
        "-vn",
    ]
    if encoding.output_format == "mp3":
        command.extend(["-c:a", "libmp3lame", "-b:a", encoding.bitrate])
    elif encoding.output_format == "m4b":
        command.extend(
            ["-c:a", "aac", "-b:a", encoding.bitrate, "-movflags", "+faststart", "-f", "mp4"]
        )
    elif encoding.output_format == "opus":
        command.extend(["-c:a", "libopus", "-b:a", encoding.bitrate])
    elif encoding.output_format == "flac":
        command.extend(["-c:a", "flac"])
    else:
        command.extend(["-c:a", "pcm_s16le", "-f", "wav"])
    command.append(str(destination))
    return command


def _assemble_streaming(
    plan: AudioAssemblyPlan,
    destination: Path,
    *,
    work_dir: Path,
    ffmpeg_executable: str,
    cancel_event: threading.Event | None,
    progress: Callable[[float, str], None] | None,
    before_io: Callable[[], None] | None = None,
) -> AudioAssemblyResult:
    if before_io is not None:
        before_io()
    destination.parent.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)
    encoding = plan.encoding
    bytes_per_frame = encoding.sample_width_bytes * encoding.channels
    # Refuse from the plan's expected durations before the first block is read.
    check_wav_output_limit(
        encoding.output_format,
        sum(
            part.expected_duration_ms + part.silence_before_ms + part.silence_after_ms
            for part in plan.parts
        ),
        encoding.sample_rate_hz,
        encoding.channels,
    )
    chapters_by_part: dict[int, list[int]] = {}
    for chapter_index, chapter in enumerate(plan.chapters):
        chapters_by_part.setdefault(chapter.part_index, []).append(chapter_index)
    chapter_starts = [0] * len(plan.chapters)
    part_durations: list[int] = []
    part_start_frames: list[int] = []
    part_end_frames: list[int] = []
    breath_ranges: list[tuple[int, int] | None] = []
    total_frames = 0

    if before_io is not None:
        before_io()
    with WorkFolder("encoding", work_dir) as temporary:
        temporary_path = Path(temporary)
        encoded = temporary_path / f"encoded.{encoding.output_format}"
        timeline = encoded if encoding.output_format == "wav" else temporary_path / "timeline.pcm"
        if before_io is not None:
            before_io()
        with _timeline_writer(timeline, encoding) as writer:
            for index, part in enumerate(plan.parts):
                if cancel_event is not None and cancel_event.is_set():
                    raise MediaProcessCancelled("Audio assembly was canceled.")
                if not part.path.is_file():
                    raise FileNotFoundError(f"Audio source is missing: {part.path.name}")
                before_frames = int(round(encoding.sample_rate_hz * part.silence_before_ms / 1000))
                _write_silence(
                    writer,
                    before_frames,
                    bytes_per_frame,
                    cancel_event=cancel_event,
                )
                total_frames += before_frames
                part_start_frames.append(total_frames)
                actual_start_ms = int(round(total_frames * 1000 / encoding.sample_rate_hz))
                for chapter_index in chapters_by_part.get(index, ()):
                    chapter_starts[chapter_index] = actual_start_ms

                copied = _copy_direct_pcm_wav(
                    part.path,
                    writer,
                    encoding=encoding,
                    cancel_event=cancel_event,
                    part=part,
                    fades=_LinearFades.for_part(part, encoding.sample_rate_hz),
                    before_io=before_io,
                )
                if copied is None:
                    normalized = temporary_path / f"part-{index + 1:06d}.wav"
                    _normalize_part(
                        part,
                        normalized,
                        encoding,
                        ffmpeg_executable=ffmpeg_executable,
                        cancel_event=cancel_event,
                        before_io=before_io,
                    )
                    copied = _copy_normalized_wav(
                        normalized,
                        writer,
                        encoding=encoding,
                        cancel_event=cancel_event,
                        part=part,
                        before_io=before_io,
                    )
                    normalized.unlink(missing_ok=True)
                copied_frames, bounds = copied
                breath_ranges.append(bounds)
                part_durations.append(int(round(copied_frames * 1000 / encoding.sample_rate_hz)))
                total_frames += copied_frames
                part_end_frames.append(total_frames)

                after_frames = int(round(encoding.sample_rate_hz * part.silence_after_ms / 1000))
                _write_silence(
                    writer,
                    after_frames,
                    bytes_per_frame,
                    cancel_event=cancel_event,
                )
                total_frames += after_frames
                if progress is not None:
                    progress(
                        0.75 * ((index + 1) / len(plan.parts)),
                        f"Streamed audio segment {index + 1} of {len(plan.parts)}",
                    )

        if cancel_event is not None and cancel_event.is_set():
            raise MediaProcessCancelled("Audio assembly was canceled.")
        if timeline is not encoded:
            if progress is not None:
                progress(0.8, f"Encoding {encoding.output_format.upper()} output")
            if before_io is not None:
                before_io()
            run_media_process(
                _encoding_command(ffmpeg_executable, timeline, encoded, encoding),
                cancel_event=cancel_event,
            )
        if progress is not None:
            progress(0.95, "Finalizing assembled audio")
        if cancel_event is not None and cancel_event.is_set():
            raise MediaProcessCancelled("Audio assembly was canceled.")
        if before_io is not None:
            before_io()
        os.replace(encoded, destination)

    return AudioAssemblyResult(
        duration_ms=int(round(total_frames * 1000 / encoding.sample_rate_hz)),
        part_duration_ms=tuple(part_durations),
        chapter_starts_ms=tuple(chapter_starts),
        backend=STREAMING_BACKEND,
        sample_rate_hz=encoding.sample_rate_hz,
        total_frames=total_frames,
        part_start_frames=tuple(part_start_frames),
        part_end_frames=tuple(part_end_frames),
        breath_ranges=tuple(breath_ranges),
    )


def assemble_audio_plan(
    plan: AudioAssemblyPlan,
    destination: str | os.PathLike[str],
    *,
    work_dir: str | os.PathLike[str] | None = None,
    ffmpeg_executable: str | None = None,
    cancel_event: threading.Event | None = None,
    progress: Callable[[float, str], None] | None = None,
    before_io: Callable[[], None] | None = None,
) -> AudioAssemblyResult:
    """Render a metadata-only plan with bounded memory and atomic replacement."""

    if before_io is not None:
        before_io()
    output = Path(destination)
    output.parent.mkdir(parents=True, exist_ok=True)
    return _assemble_streaming(
        plan,
        output,
        work_dir=Path(work_dir) if work_dir is not None else output.parent,
        ffmpeg_executable=resolve_ffmpeg_executable(ffmpeg_executable),
        cancel_event=cancel_event,
        progress=progress,
        before_io=before_io,
    )


def pcm_duration_ms(path: str | os.PathLike[str]) -> int:
    """Return a PCM WAV duration from its header without decoding samples."""

    with wave.open(str(path), "rb") as reader:
        return int(math.ceil(reader.getnframes() * 1000 / max(1, reader.getframerate())))
