"""Reusable, timeline-preserving soundtrack masters for audio and video export."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import shutil
import subprocess
import threading
from contextlib import nullcontext
from pathlib import Path
from typing import Any, Callable

from sqlalchemy import select

from pandrator.logic.dubbing.audio_sync import (
    build_mix_filter_complex,
    final_limiter_filter,
)
from pandrator.logic.ffprobe_answer import read_ffprobe_json
from pandrator.logic.media_input_policy import LOCAL_MEDIA_INPUT_OPTIONS
from pandrator.logic.timeline_audio import (
    needs_picture_in_use,
    timeline_audio_filter,
    timeline_video_null_output,
)

from ..artifacts.working_files import remove_earlier_soundtracks
from ..db.models import Artifact, new_id
from ..jobs.workflow_output_context import (
    check_output_io,
    output_io_options,
    output_lineage_metadata,
    publish_output,
    require_output_access,
)
from .video_tail_fast import rotation_degrees

logger = logging.getLogger(__name__)

SAMPLE_RATE = 48_000
# A finished file above this true peak is encoded once more, this much
# further down than the excess.
TRUE_PEAK_CEILING_DBTP = -0.5
TRUE_PEAK_MARGIN_DB = 0.3
MIX_KEYS = (
    "mix_source_gain_db",
    "mix_voice_gain_db",
    "mix_voice_lufs",
    "mix_ducking",
    "mix_attack_ms",
    "mix_release_ms",
)


class VideoTailExtensionRequired(ValueError):
    """Signal that video export needs explicit approval to extend its tail."""


def _executable(name: str) -> str:
    executable = os.environ.get(f"PANDRATOR_{name.upper()}_EXE") or shutil.which(name)
    if not executable:
        raise ValueError(f"{name} is required for soundtrack export.")
    return executable


def probe_soundtrack_media(
    path: Path,
    *,
    before_io: Callable[[], None] | None = None,
    progress: Callable[[float | None, str | None], None] | None = None,
    detail: str = "Measuring the loudness",
) -> dict[str, Any]:
    if before_io is not None:
        before_io()
    if progress is not None:
        progress(None, detail)
    result = subprocess.run(
        [
            _executable("ffprobe"),
            "-v",
            "error",
            "-show_streams",
            "-show_format",
            "-show_chapters",
            "-of",
            "json",
            *LOCAL_MEDIA_INPUT_OPTIONS,
            str(path),
        ],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    data = read_ffprobe_json(result.stdout)
    streams = data.get("streams") or []
    # An attached cover image is a video-codec stream in ffprobe's output,
    # but it is not a playable video track: soundtrack and dub-video work
    # must not treat cover art as video.
    video = next(
        (
            item
            for item in streams
            if item.get("codec_type") == "video"
            and not (item.get("disposition") or {}).get("attached_pic")
        ),
        None,
    )
    audio = next((item for item in streams if item.get("codec_type") == "audio"), None)
    preferred = video or audio or {}
    try:
        duration = float(
            preferred.get("duration") or (data.get("format") or {}).get("duration") or 0
        )
    except (TypeError, ValueError):
        duration = 0
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError(
            "The recording duration could not be determined. Verify the media before exporting."
        )
    fps: float | None = None
    if video is not None:
        for key in ("avg_frame_rate", "r_frame_rate"):
            raw = str(video.get(key) or "")
            if "/" in raw:
                numerator, _, denominator = raw.partition("/")
                try:
                    value = float(numerator) / float(denominator)
                except (TypeError, ValueError, ZeroDivisionError):
                    continue
                if math.isfinite(value) and value > 0:
                    fps = value
                    break

    def _stream_duration(item: dict[str, Any] | None) -> float | None:
        if not item:
            return None
        try:
            value = float(item.get("duration") or 0)
        except (TypeError, ValueError):
            return None
        if math.isfinite(value) and value > 0:
            return value
        return None

    try:
        container_duration = float((data.get("format") or {}).get("duration") or 0)
    except (TypeError, ValueError):
        container_duration = 0
    if not math.isfinite(container_duration) or container_duration <= 0:
        container_duration = None
    from .video_tail_fast import _has_hdr_signals

    width = video.get("width") if video else None
    height = video.get("height") if video else None
    if video is not None and round(abs(rotation_degrees(video))) % 180 == 90:
        # A phone stores an upright video lying on its side. FFmpeg turns it
        # before a filter or a viewer sees it.
        width, height = height, width
    return {
        "duration": duration,
        "has_audio": audio is not None,
        "has_video": video is not None,
        "hdr": bool(video is not None and _has_hdr_signals(video)),
        "fps": fps,
        "width": width,
        "height": height,
        "stream_types": [item.get("codec_type") for item in streams],
        "chapter_count": len(data.get("chapters") or []),
        "video_duration": _stream_duration(video),
        "audio_duration": _stream_duration(audio),
        "container_duration": container_duration,
    }


OVERRUN_TOLERANCE_SECONDS = 0.05
AUDIO_CODECS = {
    "wav": ("-c:a", "pcm_s24le"),
    "flac": ("-c:a", "flac"),
    "mp3": ("-c:a", "libmp3lame", "-b:a", "320k"),
    "opus": ("-c:a", "libopus", "-b:a", "160k"),
}


def ceil_tail_extension_seconds(overrun_seconds: float, fps: float | None) -> float:
    """Ceil a positive overrun to whole video frames so the tail covers audio.

    Canonical frame math lives in video_muxing.video_tail_extension_seconds;
    this wrapper keeps audio-master durations consistent with the frozen video
    tail (frame rounding plus one extra frame, no fractional-second trust).
    """

    from pandrator.logic.dubbing.video_muxing import video_tail_extension_seconds

    return video_tail_extension_seconds(overrun_seconds, fps)


def resolve_video_tail_extension_ms(
    *,
    reference_duration: float,
    generated_duration: float,
    fps: float | None,
    settings: dict[str, Any] | None,
) -> int:
    """Return the frozen-tail extension in ms, or ask before extending video."""

    policy = (settings or {}).get("video_tail_extension_policy", "ask")
    if not isinstance(policy, str) or policy not in {"ask", "extend"}:
        raise ValueError("video_tail_extension_policy must be ask or extend.")
    overrun = generated_duration - reference_duration
    if overrun <= OVERRUN_TOLERANCE_SECONDS:
        return 0
    extension_seconds = ceil_tail_extension_seconds(overrun, fps)
    extension_ms = round(extension_seconds * 1000)
    if policy == "ask":
        raise VideoTailExtensionRequired(
            f"Generated speech is {overrun:.2f} seconds longer than the video. "
            "Freeze the last frame to keep all speech: set "
            "video_tail_extension_policy=extend to hold the last frame for "
            f"{extension_ms / 1000:.2f} seconds; usually only that tail is encoded."
        )
    return extension_ms


def run_audio_command(
    command: list[str],
    cancel_event: threading.Event,
    *,
    before_io: Callable[[], None] | None = None,
) -> str:
    """Run one cancellable FFmpeg audio command and return what it logged."""
    if cancel_event.is_set():
        raise InterruptedError("Soundtrack export cancelled.")
    if before_io is not None:
        before_io()
    with subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    ) as process:
        while True:
            try:
                _stdout, stderr = process.communicate(timeout=0.25)
                break
            except subprocess.TimeoutExpired as error:
                if cancel_event.is_set():
                    process.terminate()
                    try:
                        process.communicate(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.communicate()
                    raise InterruptedError("Soundtrack export cancelled.") from error
        if process.returncode:
            raise ValueError(f"Soundtrack rendering failed: {stderr[-1800:]}")
    return stderr


def measure_audio_levels(
    path: Path,
    cancel_event: threading.Event,
    *,
    before_io: Callable[[], None] | None = None,
) -> dict[str, float]:
    """True peak and integrated loudness of the first audio stream.

    Returns nothing when FFmpeg cannot say, which includes silence: an export
    must not fail because it could not be measured.
    """
    if before_io is not None:
        before_io()
    try:
        log = run_audio_command(
            [
                _executable("ffmpeg"),
                "-nostdin",
                "-hide_banner",
                "-nostats",
                *LOCAL_MEDIA_INPUT_OPTIONS,
                "-i",
                str(path),
                "-map",
                "0:a:0",
                "-vn",
                "-sn",
                "-dn",
                # framelog=verbose keeps the per-frame lines out of the log.
                "-af",
                "ebur128=peak=true:framelog=verbose",
                "-f",
                "null",
                "-",
            ],
            cancel_event,
        )
        summary = log[log.rindex("Summary:") :]
        loudness = re.search(r"I:\s*(-?[\d.]+) LUFS", summary)
        peak = re.search(r"Peak:\s*(-?[\d.]+) dBFS", summary)
        if loudness is None or peak is None:
            raise ValueError("FFmpeg reported no true peak or loudness.")
        return {
            "true_peak_db": float(peak.group(1)),
            "integrated_lufs": float(loudness.group(1)),
        }
    except InterruptedError:
        raise
    except (OSError, TypeError, ValueError):
        logger.warning("Could not measure the audio level of %s", path.name, exc_info=True)
        return {}


def finish_peak_levels(
    path: Path,
    cancel_event: threading.Event,
    *,
    encode_again: Callable[[Path, float], None] | None = None,
    before_io: Callable[[], None] | None = None,
) -> dict[str, float]:
    """Measure a finished file and, if it peaks too high, encode it once more.

    ``encode_again(target, gain_db)`` writes the file again from the same
    master with its level lowered; lossless files are given none.
    """
    levels = measure_audio_levels(path, cancel_event, before_io=before_io)
    if encode_again is None or not levels:
        return levels
    excess = levels["true_peak_db"] - TRUE_PEAK_CEILING_DBTP
    if excess <= 0:
        return levels
    quieter = path.with_name(f"{path.stem}.quieter{path.suffix}")
    try:
        encode_again(quieter, -(excess + TRUE_PEAK_MARGIN_DB))
        quieter.replace(path)
    finally:
        quieter.unlink(missing_ok=True)
    return measure_audio_levels(path, cancel_event, before_io=before_io)


def ensure_soundtrack_master(
    handler,
    *,
    session_id: str,
    source: Artifact | None,
    speech: Artifact | None,
    audio_mode: str,
    settings: dict[str, Any],
    cancel_event: threading.Event,
    tail_extension_ms: int = 0,
    progress: Callable[[float, str | None], None] | None = None,
) -> Artifact:
    """Use the same canonical WAV master for a soundtrack file or a video mux.

    The reference timeline is never trimmed to detected speech. Short tracks are
    padded. A generated track exceeding the reference raises a useful error
    instead of silently clipping spoken words. Video callers pass the single
    shared frozen-tail extension (computed once with
    resolve_video_tail_extension_ms from the VIDEO stream duration) so the
    master covers the full generated speech; audio-only callers leave the
    default strict behavior.
    """
    if audio_mode not in {"mixed", "source", "dubbed"}:
        raise ValueError("Choose mixed, original or voiceover-only audio.")
    if audio_mode == "source":
        speech = None
    from .step_progress import StepProgress, heartbeat_progress

    step = StepProgress(progress) if progress is not None else None
    source_path = handler._resolve_input(source.id)[1] if source is not None else None
    speech_path = handler._resolve_input(speech.id)[1] if speech is not None else None
    if audio_mode in {"mixed", "source"} and source_path is None:
        raise ValueError("This soundtrack needs an associated original recording.")
    if audio_mode in {"mixed", "dubbed"} and speech_path is None:
        raise ValueError("Assemble the selected generated speech before exporting its soundtrack.")
    reference = (
        probe_soundtrack_media(source_path, progress=step, **output_io_options(handler))
        if source_path is not None
        else None
    )
    generated = (
        probe_soundtrack_media(speech_path, progress=step, **output_io_options(handler))
        if speech_path is not None
        else None
    )
    generated_duration = generated["duration"] if generated is not None else 0
    if audio_mode in {"mixed", "source"}:
        if reference is None:
            raise ValueError("This soundtrack needs an associated original recording.")
        if not reference["has_audio"]:
            raise ValueError(
                "The original recording has no audio stream. Choose voiceover-only audio."
            )
    match_reference = (
        bool(settings.get("audio_match_source_duration", True)) and reference is not None
    )
    tail_extension_ms = int(tail_extension_ms or 0)
    if tail_extension_ms < 0:
        raise ValueError("tail_extension_ms must not be negative.")
    reference_duration = (
        reference.get("video_duration") or reference["duration"] if reference is not None else 0
    )
    if (
        match_reference
        and audio_mode in {"mixed", "dubbed"}
        and reference is not None
        and generated is not None
    ):
        overrun = generated_duration - reference_duration
        if overrun > OVERRUN_TOLERANCE_SECONDS and not tail_extension_ms:
            raise ValueError(
                f"Generated speech exceeds the recording by {overrun:.2f} seconds. "
                "Review synchronization or turn off 'Match recording timeline'; speech will not be silently cut."
            )
        if tail_extension_ms and reference_duration + tail_extension_ms / 1000 < (
            generated_duration - OVERRUN_TOLERANCE_SECONDS
        ):
            raise ValueError(
                f"Generated speech exceeds the recording by {overrun:.2f} seconds, "
                "which the shared frozen-tail extension does not cover; "
                "speech will not be silently cut."
            )
    # A matched master never truncates speech: sub-tolerance positive overruns
    # are covered at full generated length (no freeze, no reencode); only true
    # shortfalls pad out to the reference timeline.
    duration = (
        reference_duration + tail_extension_ms / 1000
        if match_reference and tail_extension_ms
        else (
            max(reference_duration, generated_duration)
            if match_reference
            else max(
                reference_duration if reference else 0,
                generated_duration,
            )
        )
    )
    if (
        match_reference
        and not tail_extension_ms
        and audio_mode in {"mixed", "dubbed"}
        and generated_duration > duration + OVERRUN_TOLERANCE_SECONDS
    ):
        raise ValueError(
            f"Generated speech exceeds the recording by {generated_duration - duration:.2f} seconds. "
            "Review synchronization or turn off 'Match recording timeline'; speech will not be silently cut."
        )
    samples = round(duration * SAMPLE_RATE)
    definition = {
        # 4: a mix runs to the end of the longer track.
        "version": 4,
        "source_id": source.id if source else None,
        "source_hash": source.content_hash if source else None,
        "speech_id": speech.id if speech else None,
        "speech_hash": speech.content_hash if speech else None,
        "audio_mode": audio_mode,
        "samples": samples,
        "sample_rate": SAMPLE_RATE,
        "match_reference": match_reference,
        "tail_extension_ms": tail_extension_ms,
        "mix": ({key: settings.get(key) for key in MIX_KEYS} if audio_mode == "mixed" else {}),
    }
    if audio_mode == "source" or (
        audio_mode == "mixed" and source_path is not None and needs_picture_in_use(source_path)
    ):
        # A master made before the timeline fix can have its original sound
        # seconds early; only these two modes read the recording itself.
        definition["timeline"] = 2
    key = hashlib.sha256(json.dumps(definition, sort_keys=True).encode()).hexdigest()
    with handler.database.session() as session:
        require_output_access(handler, session)
        cached = session.scalar(
            select(Artifact)
            .where(
                Artifact.session_id == session_id,
                Artifact.role == "soundtrack_master",
                Artifact.state == "current",
                Artifact.metadata_json["soundtrack_key"].as_string() == key,
            )
            .order_by(Artifact.created_at.desc())
            .limit(1)
        )
        if cached is not None and handler.paths.managed_path(cached.relative_path).is_file():
            session.expunge(cached)
            return cached
    from ..jobs.output_storage import estimated_pcm_bytes, reserve_output_space

    destination = handler._operation_dir(session_id, "soundtracks") / f"soundtrack-{new_id()}.wav"
    check_output_io(handler)
    reserve_output_space(
        handler,
        destination.parent,
        estimated_pcm_bytes(samples * 1000 / SAMPLE_RATE),
        label="soundtrack",
        preserve_existing=True,
    )
    temporary = destination.with_name(f".{destination.stem}.partial.wav")
    command = [_executable("ffmpeg"), "-nostdin", "-v", "error", "-y"]
    if audio_mode == "mixed":
        command += [
            *LOCAL_MEDIA_INPUT_OPTIONS,
            "-i",
            str(source_path),
            *LOCAL_MEDIA_INPUT_OPTIONS,
            "-i",
            str(speech_path),
        ]
        graph = build_mix_filter_complex(
            source_gain_db=settings.get("mix_source_gain_db", 0.0),
            voice_gain_db=settings.get("mix_voice_gain_db", 0.0),
            voice_lufs=settings.get("mix_voice_lufs", -16.0),
            ducking=str(settings.get("mix_ducking") or "strong"),
            attack_ms=settings.get("mix_attack_ms", 25),
            release_ms=settings.get("mix_release_ms", 350),
            # A mix that ends with the source recording drops translated
            # speech past its end, and Matroska and WebM do not even report
            # where that is. Mix the longer input always and let the atrim
            # below cap the master at the length calculated above.
            duration="longest",
        )
        graph += f";[mixed]aresample={SAMPLE_RATE},apad,atrim=end_sample={samples}[soundtrack]"
    else:
        command += [
            *LOCAL_MEDIA_INPUT_OPTIONS,
            "-i",
            str(source_path if audio_mode == "source" else speech_path),
        ]
        graph = f"[0:a:0]aresample={SAMPLE_RATE},apad,atrim=end_sample={samples}[soundtrack]"
        if audio_mode == "source":
            graph = (
                f"[0:a:0]{timeline_audio_filter(f'aresample={SAMPLE_RATE},apad,atrim=end_sample={samples}')}"
                "[soundtrack]"
            )
    command += [
        "-filter_complex",
        graph,
        "-map",
        "[soundtrack]",
        "-vn",
        "-sn",
        "-dn",
        "-ar",
        str(SAMPLE_RATE),
        "-ac",
        "2",
        "-c:a",
        "pcm_s24le",
        str(temporary),
        *(
            timeline_video_null_output(source_path)
            if source_path is not None and audio_mode != "dubbed"
            else []
        ),
    ]
    try:
        if step is not None:
            step(0.2, "Mixing the soundtrack")
            with heartbeat_progress(step, "Mixing the soundtrack", ceiling=0.98):
                run_audio_command(command, cancel_event, **output_io_options(handler))
        else:
            run_audio_command(command, cancel_event, **output_io_options(handler))
        if cancel_event.is_set():
            raise InterruptedError("Soundtrack export cancelled.")
        temporary.replace(destination)
        master = publish_output(
            handler,
            destination,
            kind="audio",
            role="soundtrack_master",
            session_id=session_id,
            parent_ids=[item.id for item in (source, speech) if item is not None],
            settings=definition,
            metadata={
                "soundtrack_key": key,
                "soundtrack": definition,
                "duration_ms": samples * 1000 / SAMPLE_RATE,
                "tail_extension_ms": tail_extension_ms,
                "language": (
                    (speech.metadata_json or {}).get("speech_language")
                    if speech is not None
                    else None
                )
                or settings.get("target_language")
                or settings.get("language"),
                # The speech carries the translation; the recording gives only
                # the timeline or the original bed, so a soundtrack with speech
                # takes the speech's lineage or none, never the recording's.
                **output_lineage_metadata(
                    handler,
                    [speech.id]
                    if speech is not None
                    else [source.id]
                    if source is not None
                    else [],
                ),
            },
        )
        remove_earlier_soundtracks(handler.database, handler.paths, master)
        return master
    finally:
        temporary.unlink(missing_ok=True)


def export_soundtrack_file(
    handler,
    *,
    session_id: str,
    master: Artifact,
    destination: Path,
    settings: dict[str, Any],
    cancel_event: threading.Event,
    progress: Callable[[float, str | None], None] | None = None,
) -> Artifact:
    from .step_progress import StepProgress, heartbeat_progress

    step = StepProgress(progress, value=0.9) if progress is not None else None
    source_path = handler._resolve_input(master.id)[1]
    format_name = str(settings.get("format") or "wav").lower()
    codecs = {name: list(AUDIO_CODECS[name]) for name in ("wav", "flac", "mp3", "opus")}
    if format_name in {"mp3", "opus"}:
        bitrate = str(
            settings.get("bitrate") or ("320k" if format_name == "mp3" else "160k")
        ).lower()
        if not re.fullmatch(r"[1-9][0-9]{0,2}k", bitrate) or not 8 <= int(bitrate[:-1]) <= 512:
            raise ValueError("Audio bitrate must be between 8k and 512k.")
        codecs[format_name][-1] = bitrate
    if format_name not in codecs:
        raise ValueError("Audio-only export supports WAV, FLAC, MP3 or Opus.")
    destination = destination.with_suffix("." + format_name)
    temporary = destination.with_name(f".{destination.stem}-{new_id()}.partial.{format_name}")
    metadata = dict(master.metadata_json or {})
    from ..jobs.output_storage import reserve_output_space

    # The speech says itself what it is spoken in. A master made by an older version
    # took it from the settings, and is still used when nothing else has changed.
    made_of = metadata.get("soundtrack") or {}
    speech_id = made_of.get("speech_id") if made_of.get("audio_mode") != "source" else None
    with handler.database.session() as session:
        speech = session.get(Artifact, speech_id) if speech_id else None
        spoken = (speech.metadata_json or {}).get("speech_language") if speech else None
    audio_language = str(spoken or metadata.get("language") or "")
    audio_language_origin = (
        "generated_text" if spoken else "soundtrack_master" if audio_language else "none"
    )
    if not audio_language and (metadata.get("soundtrack") or {}).get("audio_mode") in {
        "dubbed",
        "mixed",
    }:
        # A translation branch keeps the speech language on the session record,
        # so the master's settings-derived tag is often empty there.
        from ..subtitles.export_subtitles import speech_track_language

        audio_language, audio_language_origin = speech_track_language(
            handler._session_record(session_id), settings
        )

    soundtrack_mode = str((metadata.get("soundtrack") or {}).get("audio_mode") or "dubbed")
    with_sounds = master.role == "sound_mix.audio"
    # A mixed master is already limited by its graph, and a source master
    # without sounds is the original recording, which stays as it is.
    needs_limit = with_sounds or soundtrack_mode == "dubbed"
    finished = with_sounds or soundtrack_mode != "source"
    language = audio_language or metadata.get("language")

    def encode(target: Path, *, limit: bool, gain_db: float = 0.0) -> None:
        command = [
            _executable("ffmpeg"),
            "-nostdin",
            "-v",
            "error",
            "-y",
            *LOCAL_MEDIA_INPUT_OPTIONS,
            "-i",
            str(source_path),
            "-map",
            "0:a:0",
            "-vn",
            "-sn",
            "-dn",
            *(["-af", final_limiter_filter(gain_db)] if limit else []),
            *codecs[format_name],
        ]
        if language:
            command += ["-metadata:s:a:0", f"language={language}"]
        command += [str(target)]
        if step is not None:
            with heartbeat_progress(step, "Encoding the audio", ceiling=0.96):
                run_audio_command(command, cancel_event, **output_io_options(handler))
        else:
            run_audio_command(command, cancel_event, **output_io_options(handler))

    check_output_io(handler)
    # Encoded audio may be slightly larger than PCM for very short inputs;
    # a second complete input-size allowance covers supported output formats.
    reserve_output_space(
        handler,
        destination.parent,
        2 * source_path.stat().st_size + 65536,
        label="audio export",
        preserve_existing=True,
    )
    try:
        if format_name == "wav" and not needs_limit:
            if cancel_event.is_set():
                raise InterruptedError("Soundtrack export cancelled.")
            check_output_io(handler)
            shutil.copyfile(source_path, temporary)
        else:
            encode(temporary, limit=needs_limit)
        with (
            heartbeat_progress(step, "Measuring the loudness", ceiling=0.98)
            if step is not None
            else nullcontext()
        ):
            levels = (
                finish_peak_levels(
                    temporary,
                    cancel_event,
                    encode_again=(
                        (lambda target, gain_db: encode(target, limit=True, gain_db=gain_db))
                        if format_name in {"mp3", "opus"}
                        else None
                    ),
                    **output_io_options(handler),
                )
                if finished
                else {}
            )
        if cancel_event.is_set():
            raise InterruptedError("Soundtrack export cancelled.")
        temporary.replace(destination)
        mode = metadata.get("soundtrack", {}).get("audio_mode", "dubbed")
        return publish_output(
            handler,
            destination,
            kind="export",
            role=f"export_{mode}_audio",
            session_id=session_id,
            parent_ids=[master.id],
            settings=settings,
            metadata={
                **metadata,
                "audio_only": True,
                **levels,
                "soundtrack_master_id": master.id,
                "audio_language": audio_language or None,
                "audio_language_origin": audio_language_origin,
                **output_lineage_metadata(handler, [master.id]),
            },
        )
    finally:
        temporary.unlink(missing_ok=True)
