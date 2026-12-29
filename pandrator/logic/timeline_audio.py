"""FFmpeg arguments for reading a person's recording on the picture's timeline.

Screen recordings, stream captures and many MKV or MPEG-TS files start their
audio after the picture or drop packets mid-stream. Plain FFmpeg decoding
removes that delay and closes those gaps, which puts captions, waveforms,
sound beds and cuts seconds early against the picture.

``aresample=async=1:first_pts=0`` pads the audio back onto the timeline and
must run before any other audio filter so that every later filter sees the
padded stream. MPEG-TS, MPEG-PS and Ogg allow discontinuous timestamps, so
FFmpeg takes ``first_pts`` from the first stream in use; the picture has to
stay in use through a null output alongside the audio output. Otherwise
``first_pts=0`` comes from the audio's own first packet and the late start
survives. Files of Pandrator's own, such as takes and rendered tracks, start
at zero and need none of this.
"""

from __future__ import annotations

import os
from pathlib import Path

TIMELINE_AUDIO_FILTER = "aresample=async=1:first_pts=0"
_PICTURE_REQUIRED_SUFFIXES = frozenset(
    {".ts", ".mts", ".m2ts", ".m2t", ".mpegts", ".mpg", ".mpeg", ".vob", ".ogv", ".ogg"}
)


def needs_picture_in_use(source: str | os.PathLike[str]) -> bool:
    """Whether the container needs its picture in use for first_pts."""

    return Path(source).suffix.lower() in _PICTURE_REQUIRED_SUFFIXES


def timeline_audio_filter(existing: str | None = None) -> str:
    """Put the timeline-aligning resample before ``existing`` audio filters."""

    return f"{TIMELINE_AUDIO_FILTER},{existing}" if existing else TIMELINE_AUDIO_FILTER


def timeline_video_null_output(
    source: str | os.PathLike[str], *, limit_seconds: float | None = None
) -> list[str]:
    """Additional output that keeps the picture in use for discontinuous formats.

    Append these arguments after the destination of the command's main output,
    so they only affect the null output. ``0:v:0?`` is optional so an audio-only
    file in one of these containers has no picture to map and still succeeds.
    ``limit_seconds`` ends it with the main output, whose own limit does not
    hold for it: a short excerpt would read the rest of the recording.
    """

    if not needs_picture_in_use(source):
        return []
    limit = [] if limit_seconds is None else ["-t", f"{limit_seconds:.3f}"]
    return [*limit, "-map", "0:v:0?", "-c", "copy", "-f", "null", "-"]
