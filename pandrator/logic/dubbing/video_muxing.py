"""FFmpeg command builders for dubbing video muxing."""

from __future__ import annotations

import math
import os
import re
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Protocol, cast

from ..media_input_policy import LOCAL_MEDIA_INPUT_OPTIONS
from ..timeline_audio import timeline_audio_filter, timeline_video_null_output
from .languages import (
    ffmpeg_subtitle_language_code,
    subtitle_language_title,
)


class _KeepRangeBounds(Protocol):
    @property
    def start_ms(self) -> int: ...

    @property
    def end_ms(self) -> int: ...


def escape_ffmpeg_subtitles_filter_path(path: str) -> str:
    """Write a path as the value of a filter option, to stand without quotes.

    FFmpeg reads it twice, as part of the list of filters and then as an option
    of one. Between quotes a backslash protects nothing, so an apostrophe in a
    person's user name would end the value there.
    """
    normalized_path = os.path.abspath(path).replace("\\", "/")
    option = re.sub(r"([\\':])", r"\\\1", normalized_path)
    return re.sub(r"([\\'\[\],;])", r"\\\1", option)


BURN_VIDEO_ENCODERS = {
    "libx264",
    "libx265",
    "h264_nvenc",
    "hevc_nvenc",
    "h264_amf",
    "hevc_amf",
    "h264_qsv",
    "hevc_qsv",
    "h264_vaapi",
    "hevc_vaapi",
}

VIDEO_RESOLUTION_HEIGHTS = {
    "source": None,
    "360p": 360,
    "480p": 480,
    "720p": 720,
    "1080p": 1080,
    "1440p": 1440,
    "2160p": 2160,
}


def normalize_video_resolution(value: str | int | None) -> str:
    """Normalize an output-height preset used by video transcodes."""

    normalized = str(value or "source").strip().lower()
    normalized = {
        "auto": "source",
        "native": "source",
        "original": "source",
        "original resolution": "source",
    }.get(normalized, normalized)
    if normalized.isdigit():
        normalized = f"{normalized}p"
    if normalized not in VIDEO_RESOLUTION_HEIGHTS:
        choices = ", ".join(VIDEO_RESOLUTION_HEIGHTS)
        raise ValueError(f"Video resolution must be one of: {choices}.")
    return normalized


def default_vaapi_render_device() -> str | None:
    """Return the first Linux render node suitable for FFmpeg VA-API output."""

    dri = Path("/dev/dri")
    if not dri.is_dir():
        return None
    return next((str(path) for path in sorted(dri.glob("renderD*")) if path.exists()), None)


def _video_transcode_arguments(
    *,
    video_encoder: str,
    video_quality: int,
    video_speed: str,
    audio_codec: str,
    audio_bitrate: str,
    hardware_device: str | None,
    video_resolution: str | int | None,
    extra_filters: tuple[str, ...] = (),
) -> tuple[list[str], list[str]]:
    normalized_encoder = str(video_encoder or "libx264").strip().lower()
    if normalized_encoder not in BURN_VIDEO_ENCODERS:
        raise ValueError(f"Unsupported video encoder: {normalized_encoder}")
    try:
        normalized_quality = int(video_quality)
    except (TypeError, ValueError) as error:
        raise ValueError("Video quality must be an integer from 0 to 51.") from error
    if not 0 <= normalized_quality <= 51:
        raise ValueError("Video quality must be between 0 and 51.")
    normalized_speed = str(video_speed or "balanced").strip().lower()
    if normalized_speed not in {"fast", "balanced", "quality"}:
        raise ValueError("Video encoding speed must be fast, balanced, or quality.")
    normalized_audio = str(audio_codec or "copy").strip().lower()
    if normalized_audio not in {"copy", "aac"}:
        raise ValueError("Video audio handling must be copy or AAC.")
    normalized_resolution = normalize_video_resolution(video_resolution)

    before_input: list[str] = []
    filters: list[str] = []
    target_height = VIDEO_RESOLUTION_HEIGHTS[normalized_resolution]
    if target_height is not None:
        filters.append(f"scale=-2:{target_height}:flags=lanczos")
    else:
        # libx264/libx265 in yuv420p (and hardware encoders that expect 4:2:0)
        # refuse odd frame sizes, which browser recordings and phone video have.
        filters.append("scale=trunc(iw/2)*2:trunc(ih/2)*2")
    filters.extend(extra_filters)
    if normalized_encoder.endswith("_vaapi"):
        resolved_device = str(hardware_device or default_vaapi_render_device() or "").strip()
        if not resolved_device:
            raise ValueError("VA-API encoding requires an accessible /dev/dri/renderD* device.")
        before_input.extend(["-vaapi_device", resolved_device])
        filters.extend(["format=nv12", "hwupload"])

    arguments: list[str] = []
    if filters:
        arguments.extend(["-vf", ",".join(filters)])
    arguments.extend(["-c:v", normalized_encoder])
    if normalized_encoder in {"libx264", "libx265"}:
        arguments.extend(
            [
                "-preset",
                {
                    "fast": "fast",
                    "balanced": "medium",
                    "quality": "slow",
                }[normalized_speed],
                "-crf",
                str(normalized_quality),
                "-pix_fmt",
                "yuv420p",
            ]
        )
    elif normalized_encoder.endswith("_nvenc"):
        arguments.extend(
            [
                "-preset",
                {"fast": "p3", "balanced": "p4", "quality": "p6"}[normalized_speed],
                "-rc",
                "vbr",
                "-cq",
                str(normalized_quality),
                "-b:v",
                "0",
            ]
        )
        if normalized_encoder == "h264_nvenc":
            arguments.extend(["-pix_fmt", "yuv420p"])
    elif normalized_encoder.endswith("_amf"):
        arguments.extend(
            [
                "-quality",
                {
                    "fast": "speed",
                    "balanced": "balanced",
                    "quality": "quality",
                }[normalized_speed],
                "-rc",
                "cqp",
                "-qp_i",
                str(normalized_quality),
                "-qp_p",
                str(normalized_quality),
            ]
        )
        # HEVC could keep 10 bits, but older AMD cards and drivers refuse that.
        arguments.extend(["-pix_fmt", "yuv420p"])
    elif normalized_encoder.endswith("_qsv"):
        arguments.extend(
            [
                "-preset",
                {
                    "fast": "fast",
                    "balanced": "medium",
                    "quality": "slow",
                }[normalized_speed],
                "-global_quality",
                str(normalized_quality),
            ]
        )
    elif normalized_encoder.endswith("_vaapi"):
        arguments.extend(["-qp", str(normalized_quality)])

    arguments.extend(["-c:a", normalized_audio])
    if normalized_audio == "aac":
        arguments.extend(["-b:a", str(audio_bitrate or "192k")])
    return before_input, arguments


def _tail_clip_filter(tail_extension_seconds: float = 0.0) -> tuple[str, ...]:
    """Return the frozen-tail tpad filter, or nothing when no extension applies.

    Stream-copy branches must never include this filter: cloning the last
    frame requires a video reencode. Callers doing a single-pass full render
    pass the shared tail duration here; preparation-extended sources pass 0
    so the fallback never double-extends.
    """

    try:
        extra = float(tail_extension_seconds or 0.0)
    except (TypeError, ValueError):
        extra = 0.0
    if not extra > 0:
        return ()
    return (f"tpad=stop_mode=clone:stop_duration={extra:.3f}",)


def build_video_transcode_command(
    video_path: str,
    output_path: str,
    *,
    ffmpeg_executable: str = "ffmpeg",
    video_encoder: str = "libx264",
    video_quality: int = 18,
    video_speed: str = "balanced",
    audio_codec: str = "copy",
    audio_bitrate: str = "192k",
    hardware_device: str | None = None,
    video_resolution: str | int | None = "source",
    tail_extension_seconds: float = 0.0,
    drop_chapters: bool = False,
) -> list[str]:
    """Build a video transcode without requiring a subtitle overlay."""

    before_input, arguments = _video_transcode_arguments(
        video_encoder=video_encoder,
        video_quality=video_quality,
        video_speed=video_speed,
        audio_codec=audio_codec,
        audio_bitrate=audio_bitrate,
        hardware_device=hardware_device,
        video_resolution=video_resolution,
        extra_filters=_tail_clip_filter(tail_extension_seconds),
    )
    return [
        ffmpeg_executable,
        "-y",
        *before_input,
        *LOCAL_MEDIA_INPUT_OPTIONS,
        "-i",
        video_path,
        "-map",
        "0:v:0",
        "-map",
        "0:a?",
        "-map_metadata",
        "0",
        *arguments,
        *(["-map_chapters", "-1"] if drop_chapters else []),
        "-movflags",
        "+faststart",
        output_path,
    ]


def build_web_optimized_remux_command(
    video_path: str,
    output_path: str,
    *,
    ffmpeg_executable: str = "ffmpeg",
    audio_codec: str = "copy",
    audio_bitrate: str = "192k",
    drop_chapters: bool = False,
) -> list[str]:
    """Build a web-friendly MP4 remux without re-encoding the video stream.

    FFmpeg rewrites the MP4 container and moves the moov atom to the front via
    +faststart. Video stays bit-for-bit stream copied; audio is also copied
    unless the caller explicitly asks for AAC.
    """

    normalized_audio_codec = str(audio_codec or "copy").strip().lower()
    if normalized_audio_codec not in {"copy", "aac"}:
        raise ValueError("Web remux audio codec must be copy or aac.")
    command = [
        ffmpeg_executable,
        "-y",
        *LOCAL_MEDIA_INPUT_OPTIONS,
        "-i",
        video_path,
        "-map",
        "0:v:0",
        "-map",
        "0:a?",
        "-map_metadata",
        "0",
        "-c:v",
        "copy",
        "-c:a",
        normalized_audio_codec,
    ]
    if normalized_audio_codec == "aac":
        command.extend(["-b:a", str(audio_bitrate or "192k")])
    if drop_chapters:
        command.extend(["-map_chapters", "-1"])
    command.extend(["-movflags", "+faststart", output_path])
    return command


def _format_filter_time(milliseconds: int) -> str:
    """Format an integer millisecond boundary for an FFmpeg filter."""

    return f"{int(milliseconds) / 1000:.3f}"


def _format_frame_time(milliseconds: int, frame_rate: float) -> str:
    """Format a frame-index boundary from a snapped millisecond value."""

    frame_ms = 1000.0 / frame_rate
    frame_index = round(milliseconds / frame_ms)
    return f"{frame_index * frame_ms / 1000:.6f}"


# Long enough that no click is heard where two pieces meet, too short to be heard
# as a pause. The pieces do not overlap, so picture and sound stay in step.
JOIN_FADE_SECONDS = 0.01


def _join_fades(
    ranges: Sequence[tuple[int, int]], index: int, format_time: Callable[[int], str]
) -> str:
    """Fades for the ends of a piece at which something was removed."""

    start_ms, end_ms = ranges[index]
    seconds = float(format_time(end_ms)) - float(format_time(start_ms))
    fade = min(JOIN_FADE_SECONDS, seconds / 4)
    filters = ""
    if index > 0 and ranges[index - 1][1] != start_ms:
        filters += f",afade=t=in:d={fade:.6f}:curve=qsin"
    if index + 1 < len(ranges) and ranges[index + 1][0] != end_ms:
        filters += f",afade=t=out:st={seconds - fade:.6f}:d={fade:.6f}:curve=qsin"
    return filters


def build_removal_only_video_command(
    video_path: str,
    output_path: str,
    keep_ranges: Sequence[tuple[int, int] | _KeepRangeBounds],
    *,
    has_audio: bool,
    ffmpeg_executable: str = "ffmpeg",
    video_encoder: str = "libx264",
    video_quality: int = 18,
    video_speed: str = "balanced",
    audio_bitrate: str = "192k",
    hardware_device: str | None = None,
    video_resolution: str | int | None = "source",
    include_progress: bool = False,
    filter_script_path: str | os.PathLike[str] | None = None,
    frame_rate: float | None = None,
    variable_frame_rate: bool = False,
) -> list[str]:
    """Build a removal-only trim/concat command for a source video.

    The source is split into exact millisecond keep ranges.  Every segment has
    its timestamps reset before concat so the resulting media timeline is
    contiguous, and the sound fades for a hundredth of a second on both sides of
    each join.  Audio is intentionally encoded as AAC: stream-copy audio
    cannot be used through a filter/concat graph. ``include_progress`` sends
    FFmpeg's progress records to stdout for an opted-in streaming reader.
    """

    normalized_ranges = []
    for item in keep_ranges:
        if hasattr(item, "start_ms") and hasattr(item, "end_ms"):
            range_item = cast(_KeepRangeBounds, item)
            start_ms, end_ms = range_item.start_ms, range_item.end_ms
        else:
            tuple_item = cast(tuple[int, int], item)
            if len(tuple_item) != 2:
                raise ValueError("Each keep range must contain start and end milliseconds")
            start_ms, end_ms = tuple_item
        if not isinstance(start_ms, int) or isinstance(start_ms, bool):
            raise TypeError("keep range start must be an integer")
        if not isinstance(end_ms, int) or isinstance(end_ms, bool):
            raise TypeError("keep range end must be an integer")
        if start_ms < 0 or end_ms <= start_ms:
            raise ValueError("keep ranges must have positive millisecond durations")
        normalized_ranges.append((start_ms, end_ms))
    if not normalized_ranges:
        raise ValueError("At least one keep range is required")

    before_input, transcode_arguments = _video_transcode_arguments(
        video_encoder=video_encoder,
        video_quality=video_quality,
        video_speed=video_speed,
        audio_codec="aac",
        audio_bitrate=audio_bitrate,
        hardware_device=hardware_device,
        video_resolution=video_resolution,
    )
    output_video_filter = None
    if "-vf" in transcode_arguments:
        filter_index = transcode_arguments.index("-vf")
        output_video_filter = transcode_arguments[filter_index + 1]
        del transcode_arguments[filter_index : filter_index + 2]

    has_grid = frame_rate is not None and math.isfinite(frame_rate) and frame_rate > 0
    format_time = (
        (lambda value: _format_frame_time(value, frame_rate))
        if has_grid and frame_rate is not None
        else _format_filter_time
    )
    # A variable frame rate has pictures of different lengths, so trim alone
    # cannot land on one grid. Normalising the picture to the chosen grid first
    # makes every concat part as long as its snapped range.
    video_prefix = f"[0:v]fps={frame_rate:.6f}," if has_grid and variable_frame_rate else "[0:v]"
    filter_parts: list[str] = []
    concat_inputs: list[str] = []
    for index, (start_ms, end_ms) in enumerate(normalized_ranges):
        video_label = f"v{index}"
        filter_parts.append(
            f"{video_prefix}trim=start={format_time(start_ms)}:"
            f"end={format_time(end_ms)},setpts=PTS-STARTPTS[{video_label}]"
        )
        concat_inputs.append(f"[{video_label}]")
        if has_audio:
            audio_label = f"a{index}"
            audio_trim = (
                f"atrim=start={format_time(start_ms)}:"
                f"end={format_time(end_ms)},asetpts=PTS-STARTPTS"
                f"{_join_fades(normalized_ranges, index, format_time)}"
            )
            filter_parts.append(f"[0:a:0]{timeline_audio_filter(audio_trim)}[{audio_label}]")
            concat_inputs.append(f"[{audio_label}]")
    output_video_label = "vout"
    concat_video_label = "vconcat" if output_video_filter else output_video_label
    output_audio_label = "aout" if has_audio else None
    concat_inputs_text = "".join(concat_inputs)
    concat_outputs = f"[{concat_video_label}]"
    if output_audio_label:
        concat_outputs += f"[{output_audio_label}]"
    filter_parts.append(
        f"{concat_inputs_text}concat=n={len(normalized_ranges)}:v=1:"
        f"a={1 if has_audio else 0}{concat_outputs}"
    )
    if output_video_filter:
        filter_parts.append(f"[{concat_video_label}]{output_video_filter}[{output_video_label}]")
    filter_arguments = ["-filter_complex", ";".join(filter_parts)]
    if filter_script_path is not None:
        Path(filter_script_path).write_text(";".join(filter_parts), encoding="utf-8")
        # Long edit graphs exceed Windows' command-line limit; FFmpeg 8 reads
        # the graph from a file with -/filter_complex.
        filter_arguments = ["-/filter_complex", os.fspath(filter_script_path)]
    command = [
        ffmpeg_executable,
        "-y",
        *(["-progress", "pipe:1", "-nostats"] if include_progress else []),
        *before_input,
        *LOCAL_MEDIA_INPUT_OPTIONS,
        "-i",
        video_path,
        *filter_arguments,
        "-map",
        f"[{output_video_label}]",
    ]
    if output_audio_label:
        command.extend(["-map", f"[{output_audio_label}]"])
    command.extend(
        [
            "-map_metadata",
            "0",
            *transcode_arguments,
            "-movflags",
            "+faststart",
            output_path,
            *timeline_video_null_output(video_path),
        ]
    )
    return command


def build_add_subtitles_command(
    synced_video_path: str,
    equalized_srt_path: str,
    temp_output_path: str,
    ffmpeg_executable: str = "ffmpeg",
    video_encoder: str = "libx264",
    video_quality: int = 18,
    video_speed: str = "balanced",
    audio_codec: str = "copy",
    audio_bitrate: str = "192k",
    hardware_device: str | None = None,
    video_resolution: str | int | None = "source",
    tail_extension_seconds: float = 0.0,
    *,
    drop_chapters: bool = False,
) -> list[str]:
    """Build the FFmpeg command for burned-in subtitle output."""
    escaped_subtitle_path = escape_ffmpeg_subtitles_filter_path(equalized_srt_path)
    # tpad runs BEFORE libass so captions during the extended tail render
    # from the subtitle timeline instead of cloning an already-burned frame.
    tail_filters = _tail_clip_filter(tail_extension_seconds)
    before_input, arguments = _video_transcode_arguments(
        video_encoder=video_encoder,
        video_quality=video_quality,
        video_speed=video_speed,
        audio_codec=audio_codec,
        audio_bitrate=audio_bitrate,
        hardware_device=hardware_device,
        video_resolution=video_resolution,
        # Scale is inserted first by the shared builder so libass renders
        # text at the requested output size.
        extra_filters=(
            *tail_filters,
            f"subtitles=filename={escaped_subtitle_path}",
        ),
    )
    return [
        ffmpeg_executable,
        "-y",
        *before_input,
        *LOCAL_MEDIA_INPUT_OPTIONS,
        "-i",
        synced_video_path,
        *(["-map", "0:v:0", "-map", "0:a?", "-map_chapters", "-1"] if drop_chapters else []),
        *arguments,
        "-movflags",
        "+faststart",
        temp_output_path,
    ]


def audio_language_metadata(language: str, stream: int = 0) -> list[str]:
    """FFmpeg options naming an audio stream's language.

    With no language the stream is left as it is. A language that is not
    recognised drops any tags inherited from the audio input, so the track is
    not mislabelled, and FFmpeg marks it undetermined.
    """
    if not str(language or "").strip():
        return []
    code = ffmpeg_subtitle_language_code(language, default="")
    title = subtitle_language_title(language, default="")
    if not code or not title:
        return [f"-map_metadata:s:a:{stream}", "-1"]
    return [
        f"-metadata:s:a:{stream}",
        f"language={code}",
        f"-metadata:s:a:{stream}",
        f"title={title}",
        f"-metadata:s:a:{stream}",
        f"handler_name={title}",
    ]


def build_replace_video_audio_command(
    video_path: str,
    audio_path: str,
    temp_output_path: str,
    *,
    ffmpeg_executable: str = "ffmpeg",
    audio_codec: str = "aac",
    audio_bitrate: str = "192k",
    duration_seconds: float | None = None,
    audio_language: str = "",
    audio_filters: str = "",
) -> list[str]:
    """Build the FFmpeg command for replacing a video's audio stream.

    The picture keeps its length. When the caller knows it, ``duration_seconds``
    pads the new sound with silence and caps the output at that length, so a
    voiceover shorter than the video no longer cuts the video short. Callers
    pass the longer of the picture and the sound, so nothing spoken is lost.
    ``audio_language`` tags the new audio stream so players can name it.
    """
    command = [
        ffmpeg_executable,
        "-y",
        *LOCAL_MEDIA_INPUT_OPTIONS,
        "-i",
        video_path,
        *LOCAL_MEDIA_INPUT_OPTIONS,
        "-i",
        audio_path,
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
        "-c:v",
        "copy",
        "-c:a",
        str(audio_codec or "aac"),
    ]
    if str(audio_codec or "aac").strip().lower() == "aac":
        command.extend(["-b:a", str(audio_bitrate or "192k")])
    filters = [item for item in (audio_filters, "apad" if duration_seconds else "") if item]
    if filters:
        command.extend(["-af", ",".join(filters)])
    command.extend(audio_language_metadata(audio_language))
    command.extend(["-movflags", "+faststart"])
    if duration_seconds is not None:
        command.extend(["-t", f"{float(duration_seconds):.6f}"])
    command.append(temp_output_path)
    return command


def video_tail_extension_seconds(overrun_seconds: float, fps: float | None) -> float:
    """Return the frozen-tail duration covering a small terminal overrun.

    The tail clones the last video frame; every existing timeline position is
    preserved. Frame rounding plus one extra frame guarantees coverage without
    trusting fractional-second muxing precision.
    """

    if not overrun_seconds > 0:
        raise ValueError("Tail extension requires a positive overrun.")
    rate = float(fps) if fps is not None else 0.0
    if math.isfinite(rate) and rate > 0:
        return (math.ceil(overrun_seconds * rate) + 1) / rate
    return overrun_seconds + 0.12


def build_video_tail_extension_command(
    video_path: str,
    output_path: str,
    extra_seconds: float,
    *,
    ffmpeg_executable: str = "ffmpeg",
    video_encoder: str = "libx264",
    video_quality: int = 18,
    video_speed: str = "balanced",
    audio_codec: str = "copy",
    audio_bitrate: str = "192k",
    hardware_device: str | None = None,
    video_resolution: str | int | None = "source",
) -> list[str]:
    """Freeze the last video frame to cover a small terminal speech overrun.

    Only the tail is synthesized via ``tpad=stop_mode=clone``; every existing
    timeline position is preserved. Filtering requires a video reencode, so
    callers must mark the render as transcoded and never claim stream copy.
    """

    if not extra_seconds > 0:
        raise ValueError("Tail extension requires a positive duration.")
    before_input, arguments = _video_transcode_arguments(
        video_encoder=video_encoder,
        video_quality=video_quality,
        video_speed=video_speed,
        audio_codec=audio_codec,
        audio_bitrate=audio_bitrate,
        hardware_device=hardware_device,
        video_resolution=video_resolution,
        extra_filters=(f"tpad=stop_mode=clone:stop_duration={float(extra_seconds):.3f}",),
    )
    return [
        ffmpeg_executable,
        "-y",
        *before_input,
        *LOCAL_MEDIA_INPUT_OPTIONS,
        "-i",
        video_path,
        "-map",
        "0:v:0",
        "-map",
        "0:a?",
        "-map_metadata",
        "0",
        *arguments,
        "-movflags",
        "+faststart",
        output_path,
    ]


def build_multi_soft_subtitle_command(
    video_path: str,
    subtitle_tracks: list[dict[str, str]],
    output_path: str,
    *,
    ffmpeg_executable: str = "ffmpeg",
    transcode_video: bool = False,
    video_encoder: str = "libx264",
    video_quality: int = 18,
    video_speed: str = "balanced",
    audio_codec: str = "copy",
    audio_bitrate: str = "192k",
    hardware_device: str | None = None,
    video_resolution: str | int | None = "source",
    tail_extension_seconds: float = 0.0,
    drop_chapters: bool = False,
) -> list[str]:
    """Build an MP4 remux command with one or more language-labelled subtitle tracks."""
    before_input: list[str] = []
    transcode_arguments: list[str] = []
    if transcode_video:
        before_input, transcode_arguments = _video_transcode_arguments(
            video_encoder=video_encoder,
            video_quality=video_quality,
            video_speed=video_speed,
            audio_codec=audio_codec,
            audio_bitrate=audio_bitrate,
            hardware_device=hardware_device,
            video_resolution=video_resolution,
            # Stream-copy remux branches below never see tpad: freezing the
            # last frame requires a reencode, so preparation-extended sources
            # and plain remuxes always pass 0 here.
            extra_filters=_tail_clip_filter(tail_extension_seconds),
        )
    command = [
        ffmpeg_executable,
        "-y",
        *before_input,
        *LOCAL_MEDIA_INPUT_OPTIONS,
        "-i",
        video_path,
    ]
    for track in subtitle_tracks:
        command.extend([*LOCAL_MEDIA_INPUT_OPTIONS, "-i", str(track.get("path") or "")])
    command.extend(["-map", "0:v:0", "-map", "0:a?"])
    for index in range(len(subtitle_tracks)):
        command.extend(["-map", f"{index + 1}:0"])
    if transcode_video:
        command.extend(transcode_arguments)
    else:
        normalized_audio_codec = str(audio_codec or "copy").strip().lower()
        if normalized_audio_codec not in {"copy", "aac"}:
            raise ValueError("Soft-subtitle remux audio codec must be copy or aac.")
        command.extend(["-c:v", "copy", "-c:a", normalized_audio_codec])
        if normalized_audio_codec == "aac":
            command.extend(["-b:a", str(audio_bitrate or "192k")])
    command.extend(["-c:s", "mov_text"])
    for index, track in enumerate(subtitle_tracks):
        track_language = str(track.get("language") or "und")
        language = ffmpeg_subtitle_language_code(track_language)
        title = str(track.get("title") or subtitle_language_title(track_language))
        disposition = "default" if bool(track.get("default")) else "0"
        command.extend(
            [
                f"-metadata:s:s:{index}",
                f"language={language}",
                *(
                    [
                        f"-metadata:s:s:{index}",
                        f"title={title}",
                        f"-metadata:s:s:{index}",
                        f"handler_name={title}",
                    ]
                    if title
                    else []
                ),
                f"-disposition:s:{index}",
                disposition,
            ]
        )
    if drop_chapters:
        command.extend(["-map_chapters", "-1"])
    command.extend(["-movflags", "+faststart", output_path])
    return command
