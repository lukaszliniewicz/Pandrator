"""Video render modes, cooperative cancellation and stream-copy fallback policy."""

from __future__ import annotations

import subprocess
import threading
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable

from pandrator.logic.cancellable_process import ProcessCancelled, run_cancellable

from .step_progress import StepProgress, heartbeat_progress

Progress = Callable[[float, str | None], None]


@dataclass(frozen=True, slots=True)
class VideoEncodingOptions:
    ffmpeg_executable: str
    encoder: str
    quality: Any
    speed: str
    resolution: str
    audio_codec: str
    audio_bitrate: str


def check_video_cancelled(cancel_event: threading.Event) -> None:
    if cancel_event.is_set():
        raise InterruptedError("Video export canceled.")


def _check_video_command_start(
    cancel_event: threading.Event,
    before_io: Callable[[], None] | None,
) -> None:
    check_video_cancelled(cancel_event)
    if before_io is not None:
        before_io()
        check_video_cancelled(cancel_event)


def _run_video_command_after_start(command: list[str], cancel_event: threading.Event) -> None:
    try:
        run_cancellable(
            command,
            cancel_event=cancel_event,
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except ProcessCancelled as error:
        raise InterruptedError("Video export canceled.") from error
    except subprocess.CalledProcessError:
        # A canceled command must not start an expensive fallback render.
        check_video_cancelled(cancel_event)
        raise
    check_video_cancelled(cancel_event)


def run_video_command(
    command: list[str],
    cancel_event: threading.Event,
    *,
    before_io: Callable[[], None] | None = None,
) -> None:
    """Stop owned processes on cancellation and retain FFmpeg failure details."""
    _check_video_command_start(cancel_event, before_io)
    _run_video_command_after_start(command, cancel_event)


def _failure_reason(error: subprocess.CalledProcessError, default: str) -> str:
    lines = str(error.stderr or error.stdout or "").strip().splitlines()
    return lines[-1] if lines else default


def _encoder_available(options: VideoEncodingOptions) -> bool:
    from ..providers.capabilities import ffmpeg_video_encoder_ids

    return options.encoder in ffmpeg_video_encoder_ids(options.ffmpeg_executable)


def _require_encoder(options: VideoEncodingOptions) -> None:
    if not _encoder_available(options):
        raise RuntimeError(
            f"The selected FFmpeg build does not provide the {options.encoder} video encoder."
        )


def _encoding_kwargs(options: VideoEncodingOptions, *, fallback: bool = False) -> dict[str, Any]:
    return {
        "ffmpeg_executable": options.ffmpeg_executable,
        "video_encoder": options.encoder,
        "video_quality": options.quality,
        "video_speed": options.speed,
        "video_resolution": "source" if fallback else options.resolution,
        "audio_codec": "aac" if fallback else options.audio_codec,
        "audio_bitrate": options.audio_bitrate,
    }


def _run_labeled_command(
    command: list[str],
    label: str,
    cancel_event: threading.Event,
    *,
    before_io: Callable[[], None] | None = None,
    step: StepProgress | None = None,
    detail: str | None = None,
) -> None:
    # Keep the authority callback outside this command-failure handler so a
    # callback error cannot be translated into a rendering/codec failure.
    _check_video_command_start(cancel_event, before_io)
    try:
        if step is not None:
            with heartbeat_progress(step, detail or label, ceiling=0.88):
                _run_video_command_after_start(command, cancel_event)
        else:
            _run_video_command_after_start(command, cancel_event)
    except subprocess.CalledProcessError as error:
        reason = _failure_reason(error, "FFmpeg returned a non-zero exit status.")
        raise RuntimeError(f"{label} failed: {reason}") from error


def _run_with_fallback(
    command: list[str],
    fallback_command: Callable[[], list[str]],
    options: VideoEncodingOptions,
    *,
    remux_error_label: str,
    fallback_error_label: str,
    progress_detail: str,
    progress: Progress,
    cancel_event: threading.Event,
    before_io: Callable[[], None] | None = None,
    step: StepProgress | None = None,
) -> bool:
    """Try stream copy once; return whether the compatibility transcode ran."""
    # The callback remains outside the remux-failure handler. Even a callback
    # that raises CalledProcessError must propagate unchanged without fallback.
    _check_video_command_start(cancel_event, before_io)
    try:
        if step is not None:
            with heartbeat_progress(step, "Mixing video streams", ceiling=0.67):
                _run_video_command_after_start(command, cancel_event)
        else:
            _run_video_command_after_start(command, cancel_event)
    except subprocess.CalledProcessError as remux_error:
        if not _encoder_available(options):
            reason = _failure_reason(
                remux_error, "FFmpeg could not stream-copy the source into MP4."
            )
            raise RuntimeError(
                f"{remux_error_label} and the selected "
                f"{options.encoder} fallback encoder is unavailable: {reason}"
            ) from remux_error
        if step is not None:
            step(0.68, progress_detail)
        else:
            progress(0.68, progress_detail)
        check_video_cancelled(cancel_event)
        _run_labeled_command(
            fallback_command(),
            f"{fallback_error_label} with {options.encoder}",
            cancel_event,
            before_io=before_io,
            step=step,
            detail="Encoding the video",
        )
        return True
    return False


def render_soft_subtitle_video(
    source: Path,
    tracks: list[dict[str, Any]],
    destination: Path,
    options: VideoEncodingOptions,
    *,
    transcode_video: bool,
    tail_extension_seconds: float = 0.0,
    progress: Progress,
    cancel_event: threading.Event,
    before_io: Callable[[], None] | None = None,
) -> bool:
    from pandrator.logic.dubbing.video_muxing import build_multi_soft_subtitle_command

    if transcode_video:
        _require_encoder(options)
    command = build_multi_soft_subtitle_command(
        str(source),
        tracks,
        str(destination),
        transcode_video=transcode_video,
        tail_extension_seconds=tail_extension_seconds if transcode_video else 0.0,
        drop_chapters=True,
        **_encoding_kwargs(options),
    )
    step = StepProgress(progress, value=0.65)
    step(
        0.65,
        "Encoding the video with selectable subtitles"
        if transcode_video
        else "Mixing selectable subtitles into the video",
    )
    if transcode_video:
        with heartbeat_progress(step, "Encoding the video", ceiling=0.88):
            run_video_command(command, cancel_event, before_io=before_io)
        return True
    return _run_with_fallback(
        command,
        lambda: build_multi_soft_subtitle_command(
            str(source),
            tracks,
            str(destination),
            transcode_video=True,
            # The source is already extended when preparation ran (fast or
            # full transcode); the fallback compatibility transcode must not
            # extend a second time.
            tail_extension_seconds=0.0,
            drop_chapters=True,
            **_encoding_kwargs(options, fallback=True),
        ),
        options,
        remux_error_label="Selectable-subtitle MP4 remuxing failed",
        fallback_error_label="Selectable-subtitle fallback",
        progress_detail="Stream-copy subtitle mux was unavailable; encoding a web-compatible MP4",
        progress=progress,
        cancel_event=cancel_event,
        before_io=before_io,
        step=step,
    )


def render_burned_subtitle_video(
    source: Path,
    subtitle: Path,
    destination: Path,
    options: VideoEncodingOptions,
    *,
    language: str,
    tail_extension_seconds: float = 0.0,
    progress: Progress,
    cancel_event: threading.Event,
    before_io: Callable[[], None] | None = None,
) -> None:
    from pandrator.logic.dubbing.video_muxing import build_add_subtitles_command
    from pandrator.logic.ffmpeg_subtitles import resolve_ffmpeg_for_burned_subtitles

    burn_ffmpeg = resolve_ffmpeg_for_burned_subtitles()
    if not burn_ffmpeg:
        raise RuntimeError(
            "Burned subtitles require an FFmpeg build with the subtitles/libass filter. Install or select Pandrator's bundled FFmpeg, or use soft subtitles."
        )
    burn_options = replace(options, ffmpeg_executable=burn_ffmpeg)
    _require_encoder(burn_options)
    command = build_add_subtitles_command(
        str(source),
        str(subtitle),
        str(destination),
        tail_extension_seconds=tail_extension_seconds,
        drop_chapters=True,
        **_encoding_kwargs(burn_options),
    )
    step = StepProgress(progress, value=0.65)
    step(0.65, "Encoding the video with burned subtitles")
    _run_labeled_command(
        command,
        f"Burned-subtitle transcoding with {options.encoder}",
        cancel_event,
        before_io=before_io,
        step=step,
        detail="Encoding the video",
    )


def render_transcoded_video(
    source: Path,
    destination: Path,
    options: VideoEncodingOptions,
    *,
    tail_extension_seconds: float = 0.0,
    progress: Progress,
    cancel_event: threading.Event,
    before_io: Callable[[], None] | None = None,
) -> None:
    from pandrator.logic.dubbing.video_muxing import build_video_transcode_command

    _require_encoder(options)
    command = build_video_transcode_command(
        str(source),
        str(destination),
        tail_extension_seconds=tail_extension_seconds,
        drop_chapters=True,
        **_encoding_kwargs(options),
    )
    step = StepProgress(progress, value=0.65)
    step(0.65, "Encoding the video")
    _run_labeled_command(
        command,
        f"Video transcoding with {options.encoder}",
        cancel_event,
        before_io=before_io,
        step=step,
        detail="Encoding the video",
    )


def render_web_video(
    source: Path,
    destination: Path,
    options: VideoEncodingOptions,
    *,
    tail_extension_ms: int,
    progress: Progress,
    cancel_event: threading.Event,
    before_io: Callable[[], None] | None = None,
) -> bool:
    from pandrator.logic.dubbing.video_muxing import (
        build_video_transcode_command,
        build_web_optimized_remux_command,
    )

    step = StepProgress(progress, value=0.65)
    step(
        0.65,
        f"Encoding the video with a frozen tail (+{tail_extension_ms} ms)"
        if tail_extension_ms > 0
        else "Preparing the web-optimized video",
    )
    command = build_web_optimized_remux_command(
        str(source),
        str(destination),
        ffmpeg_executable=options.ffmpeg_executable,
        audio_codec=options.audio_codec,
        audio_bitrate=options.audio_bitrate,
        drop_chapters=True,
    )
    return _run_with_fallback(
        command,
        lambda: build_video_transcode_command(
            str(source),
            str(destination),
            drop_chapters=True,
            **_encoding_kwargs(options, fallback=True),
        ),
        options,
        remux_error_label="Web-optimized MP4 remuxing failed",
        fallback_error_label="Web-compatible video fallback",
        progress_detail="Stream-copy remux was unavailable; encoding a web-compatible MP4",
        progress=progress,
        cancel_event=cancel_event,
        before_io=before_io,
        step=step,
    )
