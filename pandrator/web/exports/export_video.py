"""Video export preparation, rendering and invocation-owned temporary files."""

from __future__ import annotations

import logging
import math
import os
import re
import shutil
import threading
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Callable

from pandrator.logic.media_input_policy import LOCAL_MEDIA_INPUT_OPTIONS

from ..db.models import Artifact, new_id
from ..jobs.output_storage import estimated_pcm_bytes, estimated_video_bytes, reserve_output_space
from ..jobs.workflow_output_context import (
    OutputWorkflowContext,
    check_output_io,
    output_io_options,
    output_lineage_metadata,
    publish_output,
)
from ..subtitles.export_subtitles import (
    captions_exact,
    speech_track_language,
    subtitle_file_diagnostics,
    subtitle_track_details,
    subtitle_track_language_origin,
)
from .export_inputs import ExportInputs, MediaExportSelection
from .export_publication import publish_video_export
from .export_video_commands import (
    VideoEncodingOptions,
    check_video_cancelled,
    render_burned_subtitle_video,
    render_soft_subtitle_video,
    render_transcoded_video,
    render_web_video,
    run_video_command,
)
from .video_tail_fast import try_fast_video_tail

logger = logging.getLogger(__name__)

HDR_STANDARD_DEPTH_NOTE = (
    "This video uses HDR colour. The copy is in standard colour depth; tone mapping is not applied."
)


@dataclass(frozen=True, slots=True)
class PreparedVideoAudio:
    path: Path
    parent_ids: list[str]
    tail_extension_ms: int
    tail_extension_method: str | None = None
    source_info: dict | None = None
    # What the new audio track was encoded from; None when the source audio
    # is passed through, which is then neither limited nor measured.
    audio_master: Path | None = None


def _tail_defers_to_final_render(settings: dict, selection: MediaExportSelection) -> bool:
    """Return True when the final render already pays for a full video encode.

    Burned subtitles, an explicit video_transcode request, or a real resize
    (burn_video_resolution != source) all force a transcode. In those cases
    the frozen tail is cheaper as a single tpad in the final filtergraph
    (BEFORE subtitles) instead of a preparatory full encode plus a second
    final encode.
    """

    from pandrator.logic.dubbing.video_muxing import normalize_video_resolution

    if selection.subtitle_mode == "burned" and bool(selection.selected_subtitles):
        return True
    if bool(settings.get("video_transcode")):
        return True
    try:
        return (
            normalize_video_resolution(settings.get("burn_video_resolution", "source")) != "source"
        )
    except ValueError:
        return False


def _attempt_fast_video_tail(
    *,
    source: Path,
    destination: Path,
    scratch_dir: Path,
    extra_seconds: float,
    ffmpeg_executable: str,
    cancel_event: threading.Event,
    before_io: Callable[[], None] | None = None,
) -> bool:
    """Try the stream-copy tail helper; False means fall back to full tpad.

    True means a verified video-only extended MP4; False means
    unsupported/failure. InterruptedError propagates and must not fall back.
    """

    return bool(
        try_fast_video_tail(
            source,
            destination,
            scratch_dir=scratch_dir,
            extra_seconds=float(extra_seconds),
            ffmpeg_executable=ffmpeg_executable,
            cancel_event=cancel_event,
            run_command=run_video_command,
            before_io=before_io,
        )
    )


def _prepare_video_audio(
    context: OutputWorkflowContext,
    inputs: ExportInputs,
    selection: MediaExportSelection,
    *,
    media_path: Path,
    scratch_dir: Path,
    ffmpeg_executable: str,
    video_encoder: str,
    video_audio_bitrate: str,
    progress: Callable[[float, str | None], None],
    cancel_event: threading.Event,
) -> PreparedVideoAudio:
    """Prepare speech/mixed audio and any frozen tail in the caller's workspace."""
    from pandrator.logic.dubbing.audio_sync import final_limiter_filter
    from pandrator.logic.dubbing.video_muxing import (
        build_replace_video_audio_command,
        build_video_tail_extension_command,
    )
    from pandrator.web.providers.capabilities import ffmpeg_video_encoder_ids

    from .step_progress import StepProgress

    step = StepProgress(progress, value=0.1)
    session_id = inputs.session_id
    settings = inputs.settings
    record = inputs.record
    upload_media = selection.upload_media
    if upload_media is None:
        raise ValueError("Video export requires a source video.")
    dubbing_audio = selection.dubbing_audio
    audio_mode = selection.audio_mode
    working_video = media_path
    audio_parent_ids: list[str] = [upload_media.id]
    tail_extension_ms = 0
    reference_info = None
    audio_master: Path | None = None
    if dubbing_audio and audio_mode in {"dubbed", "mixed"}:
        from .soundtrack_export import (
            ensure_soundtrack_master,
            probe_soundtrack_media,
            resolve_video_tail_extension_ms,
        )

        reference_info = probe_soundtrack_media(
            media_path,
            progress=step,
            **output_io_options(context),
        )
        _speech_record, speech_probe_path = context._resolve_input(dubbing_audio.id)
        speech_info = probe_soundtrack_media(
            speech_probe_path,
            progress=step,
            **output_io_options(context),
        )
        # Freeze math runs against the VIDEO stream duration (not the
        # container duration). resolve_video_tail_extension_ms is the
        # single shared computation: 0 when the timeline fits, the
        # frame-ceiled extension when approved, otherwise a clear
        # duration warning. Its result is passed to both the video
        # tail step and the soundtrack master below so neither
        # double-extends nor clips.
        reference_duration = reference_info.get("video_duration") or reference_info["duration"]
        tail_extension_ms = 0
        if reference_info["has_video"] and bool(settings.get("audio_match_source_duration", True)):
            tail_extension_ms = resolve_video_tail_extension_ms(
                reference_duration=reference_duration,
                generated_duration=speech_info["duration"],
                fps=reference_info.get("fps"),
                settings=settings,
            )
        # The picture sets the length: every mux below runs at least as long
        # as the source video (plus any frozen tail) and pads a shorter sound
        # track with silence, so a dub that ends before the credits or the
        # outro can no longer shorten the video. A sound track that runs past
        # the picture is never cut, so a frozen tail keeps its speech.
        picture_duration = reference_duration + tail_extension_ms / 1000
        tail_extension_method: str | None = None
        check_output_io(context)
        duration_bound_ms = (
            max(reference_duration + tail_extension_ms / 1000, speech_info["duration"]) * 1000
        )
        reserve_output_space(
            context,
            scratch_dir,
            3
            * estimated_video_bytes(
                media_path.stat().st_size,
                duration_bound_ms,
                transcode=bool(tail_extension_ms)
                or _tail_defers_to_final_render(settings, selection),
                width=reference_info.get("width"),
                height=reference_info.get("height"),
                fps=reference_info.get("fps"),
            )
            + 3 * estimated_pcm_bytes(duration_bound_ms),
            label="video preparation",
        )
        if tail_extension_ms:
            # Single shared tail duration (frame-ceiled) feeds both the video
            # freeze and the soundtrack master below. When the final render
            # already pays for a full encode, defer tpad there (single pass,
            # BEFORE subtitles) so the full mixed master survives. Otherwise
            # try the fast stream-copy tail first (body copied, source
            # resolution preserved) and only fall back to the old full tpad
            # encode when the helper reports False.
            if _tail_defers_to_final_render(settings, selection):
                tail_extension_method = "render_filter"
            else:
                tail_video = scratch_dir / f".{record.storage_key}-tail-{new_id()}.mp4"
                step(
                    0.38,
                    f"Extending the final video frame by {tail_extension_ms} ms "
                    "to cover the voiceover tail",
                )
                # InterruptedError propagates; False falls back to full encode.
                fast_ok = _attempt_fast_video_tail(
                    source=media_path,
                    destination=tail_video,
                    scratch_dir=scratch_dir,
                    extra_seconds=tail_extension_ms / 1000,
                    ffmpeg_executable=ffmpeg_executable,
                    cancel_event=cancel_event,
                    **output_io_options(context),
                )
                if fast_ok:
                    working_video = tail_video
                    tail_extension_method = "stream_copy_tail"
                else:
                    if video_encoder not in ffmpeg_video_encoder_ids(ffmpeg_executable):
                        raise RuntimeError(
                            f"The selected FFmpeg build does not provide the {video_encoder} video encoder."
                        )
                    tail_command = build_video_tail_extension_command(
                        str(media_path),
                        str(tail_video),
                        tail_extension_ms / 1000,
                        ffmpeg_executable=ffmpeg_executable,
                        video_encoder=video_encoder,
                        video_quality=settings.get("burn_video_quality", 18),
                        video_speed=str(settings.get("burn_video_speed") or "balanced"),
                        audio_codec="copy",
                        audio_bitrate=video_audio_bitrate,
                        video_resolution=settings.get("burn_video_resolution", "source"),
                    )
                    run_video_command(tail_command, cancel_event, **output_io_options(context))
                    working_video = tail_video
                    tail_extension_method = "full_transcode"
        _audio_record, audio_path = context._resolve_input(dubbing_audio.id)
        audio_video = scratch_dir / f".{record.storage_key}-audio-{new_id()}.mp4"
        from ..sounds.sound_workflow_outputs import has_output_sounds, render_output_sounds

        with_sounds = has_output_sounds(context, session_id, settings)
        # The new track carries generated speech in the target language. A
        # translation branch keeps that language on the session record, not in
        # the export settings, so the session answers when the run is silent.
        speech_language, _speech_language_origin = speech_track_language(
            record, settings, dubbing_audio
        )
        if audio_mode == "dubbed" and not with_sounds:
            command = build_replace_video_audio_command(
                str(working_video),
                str(audio_path),
                str(audio_video),
                ffmpeg_executable=ffmpeg_executable,
                audio_bitrate=video_audio_bitrate,
                duration_seconds=max(picture_duration, speech_info["duration"]),
                audio_language=speech_language,
                audio_filters=final_limiter_filter(),
            )
            audio_master = audio_path
            step(0.4, "Replacing source audio with generated speech")
        else:
            master = ensure_soundtrack_master(
                context,
                session_id=session_id,
                source=upload_media,
                speech=dubbing_audio,
                audio_mode=audio_mode,
                settings=settings,
                cancel_event=cancel_event,
                tail_extension_ms=tail_extension_ms,
                progress=lambda value, detail: step(
                    0.4 + value * 0.1 if value is not None else None, detail
                ),
            )
            master = render_output_sounds(
                context,
                master,
                session_id=session_id,
                settings=settings,
                timeline_artifact_id=dubbing_audio.id,
                progress=lambda value, detail: step(0.4 + value * 0.1, detail),
                cancel_event=cancel_event,
            )
            _master, master_path = context._resolve_input(master.id)
            audio_parent_ids.append(master.id)
            master_info = probe_soundtrack_media(
                master_path, progress=step, **output_io_options(context)
            )
            command = build_replace_video_audio_command(
                str(working_video),
                str(master_path),
                str(audio_video),
                ffmpeg_executable=ffmpeg_executable,
                audio_bitrate=video_audio_bitrate,
                # A mix can run past the picture; keep every second of it.
                duration_seconds=max(picture_duration, master_info["duration"]),
                audio_language=speech_language,
                # A mixed master is already limited; sounds come after that.
                audio_filters=final_limiter_filter() if with_sounds else "",
            )
            audio_master = master_path
            step(0.4, "Using the selected soundtrack")
        run_video_command(command, cancel_event, **output_io_options(context))
        step(0.58, "Media audio track ready")
        working_video = audio_video
        audio_parent_ids.append(dubbing_audio.id)
    else:
        tail_extension_method = None
        from ..sounds.sound_workflow_outputs import has_output_sounds, render_output_sounds

        if audio_mode == "source" and has_output_sounds(context, session_id, settings):
            from .soundtrack_export import ensure_soundtrack_master

            master = ensure_soundtrack_master(
                context,
                session_id=session_id,
                source=upload_media,
                speech=None,
                audio_mode="source",
                settings=settings,
                cancel_event=cancel_event,
                progress=lambda value, detail: step(
                    0.4 + value * 0.1 if value is not None else None, detail
                ),
            )
            mixed = render_output_sounds(
                context,
                master,
                session_id=session_id,
                settings=settings,
                timeline_artifact_id=dubbing_audio.id if dubbing_audio else None,
                progress=lambda value, detail: step(0.4 + value * 0.1, detail),
                cancel_event=cancel_event,
            )
            _mixed, mixed_path = context._resolve_input(mixed.id)
            audio_video = scratch_dir / f".{record.storage_key}-sounds-{new_id()}.mp4"
            check_output_io(context)
            reserve_output_space(
                context,
                scratch_dir,
                media_path.stat().st_size + mixed_path.stat().st_size + 65536,
                label="video soundtrack",
            )
            run_video_command(
                build_replace_video_audio_command(
                    str(working_video),
                    str(mixed_path),
                    str(audio_video),
                    ffmpeg_executable=ffmpeg_executable,
                    audio_bitrate=video_audio_bitrate,
                    audio_filters=final_limiter_filter(),
                ),
                cancel_event,
                **output_io_options(context),
            )
            audio_master = mixed_path
            working_video = audio_video
            audio_parent_ids.extend([master.id, mixed.id])
    return PreparedVideoAudio(
        working_video,
        audio_parent_ids,
        tail_extension_ms,
        tail_extension_method,
        reference_info,
        audio_master,
    )


def _finish_video_peak_levels(
    context: OutputWorkflowContext,
    rendered: Path,
    audio_master: Path,
    *,
    ffmpeg_executable: str,
    audio_bitrate: str,
    duration_seconds: float | None,
    cancel_event: threading.Event,
) -> dict[str, float]:
    """Measure the finished video's audio and redo only the audio if it peaks."""
    from pandrator.logic.dubbing.audio_sync import final_limiter_filter

    from .soundtrack_export import finish_peak_levels

    def encode_again(target: Path, gain_db: float) -> None:
        check_output_io(context)
        reserve_output_space(
            context, target.parent, rendered.stat().st_size + 65536, label="video export"
        )
        run_video_command(
            [
                ffmpeg_executable,
                "-nostdin",
                "-v",
                "error",
                "-y",
                *LOCAL_MEDIA_INPUT_OPTIONS,
                "-i",
                str(rendered),
                *LOCAL_MEDIA_INPUT_OPTIONS,
                "-i",
                str(audio_master),
                "-map",
                "0:v:0",
                "-map",
                "1:a:0",
                "-map",
                "0:s?",
                "-c:v",
                "copy",
                "-c:s",
                "copy",
                "-c:a",
                "aac",
                "-b:a",
                audio_bitrate,
                # Pad as the first encoding did: a voiceover may end before the picture.
                "-af",
                final_limiter_filter(gain_db) + (",apad" if duration_seconds else ""),
                "-map_metadata",
                "0",
                "-map_metadata:s:a:0",
                "0:s:a:0",
                "-map_chapters",
                "-1",
                # The finished file's own length, so neither speech nor picture is cut.
                *(["-t", f"{duration_seconds:.6f}"] if duration_seconds else []),
                "-movflags",
                "+faststart",
                str(target),
            ],
            cancel_event,
            **output_io_options(context),
        )

    return finish_peak_levels(
        rendered, cancel_event, encode_again=encode_again, **output_io_options(context)
    )


def render_video_export(
    context: OutputWorkflowContext,
    inputs: ExportInputs,
    selection: MediaExportSelection,
    *,
    output_dir: Path,
    export_name: str,
    progress: Callable[[float, str | None], None],
    cancel_event: threading.Event,
    job_id: str | None = None,
    lease_generation: int | None = None,
    subtitle_settings_provenance: dict | None = None,
    source_translation_lineage: dict | None = None,
) -> Artifact:
    """Render one video and clean all transient files even if preparation fails."""
    from pandrator.logic.dubbing.bilingual_ass import write_bilingual_ass
    from pandrator.logic.dubbing.srt_utils import srt_to_vtt
    from pandrator.logic.dubbing.subtitle_finalization import finalize_srt_file
    from pandrator.logic.dubbing.video_muxing import normalize_video_resolution

    from .soundtrack_export import probe_soundtrack_media
    from .step_progress import StepProgress

    step = StepProgress(progress, value=0.35)
    session_id = inputs.session_id
    settings = inputs.settings
    record = inputs.record
    upload_media = selection.upload_media
    if upload_media is None:
        raise ValueError("Video export requires a source video.")
    selected_subtitles = selection.selected_subtitles
    audio_mode = selection.audio_mode
    subtitle_mode = selection.subtitle_mode
    video_dir = output_dir / "video"

    def track_details(item: Artifact) -> tuple[str, str, str, bool]:
        return subtitle_track_details(
            item, record=record, settings=settings, track_count=len(selected_subtitles)
        )

    check_video_cancelled(cancel_event)
    step(0.35, "Preparing source media")
    _media_record, media_path = context._resolve_input(upload_media.id)
    ffmpeg_executable = str(
        os.environ.get("PANDRATOR_FFMPEG_EXE") or shutil.which("ffmpeg") or "ffmpeg"
    )
    video_audio_bitrate = str(settings.get("burn_audio_bitrate") or "192k").strip()
    video_audio_codec = str(settings.get("burn_audio_codec") or "copy").strip().lower()
    if (audio_mode in {"dubbed", "mixed"} or video_audio_codec == "aac") and not re.fullmatch(
        r"[1-9][0-9]*(?:[kKmM])?",
        video_audio_bitrate,
    ):
        raise ValueError("Video AAC bitrate must look like 192k or 2M.")
    video_encoder = str(settings.get("burn_video_encoder") or "libx264").strip().lower()
    # Own scratch files from the first preparation command through promotion.
    # Registered helpers and final exports remain outside this workspace.
    with TemporaryDirectory(
        prefix=f".{record.storage_key}-video-", dir=output_dir
    ) as temporary_root:
        scratch_dir = Path(temporary_root)
        prepared = _prepare_video_audio(
            context,
            inputs,
            selection,
            media_path=media_path,
            scratch_dir=scratch_dir,
            ffmpeg_executable=ffmpeg_executable,
            video_encoder=video_encoder,
            video_audio_bitrate=video_audio_bitrate,
            progress=step,
            cancel_event=cancel_event,
        )
        working_video = prepared.path
        audio_parent_ids = prepared.parent_ids
        tail_extension_ms = prepared.tail_extension_ms
        tail_extension_method = prepared.tail_extension_method

        user_video_transcode = bool(settings.get("video_transcode")) or (
            subtitle_mode == "burned" and bool(selected_subtitles)
        )
        # video_transcoded describes the ORIGINAL video being reencoded, not a
        # synthesized fast tail (body copied). Fast stream-copy tails keep
        # source resolution and leave the selected (unused) encoder out of the
        # metadata. A full preparation transcode reencodes in preparation; a
        # deferred render-filter tail reencodes once in the final pass.
        video_transcode = user_video_transcode or tail_extension_method in {
            "full_transcode",
            "render_filter",
        }
        output_video_resolution = (
            normalize_video_resolution(settings.get("burn_video_resolution", "source"))
            if video_transcode
            else "source"
        )
        # Deferred tails ride the final filtergraph once; already-extended
        # sources (fast or full preparation) must not extend a second time.
        final_tail_seconds = (
            tail_extension_ms / 1000 if tail_extension_method == "render_filter" else 0.0
        )
        # Replacement and mixed soundtracks were encoded to AAC in the
        # preparation step above. Copy them during the video render so
        # the user's chosen bitrate is not lost to a second encode.
        render_audio_codec = video_audio_codec if audio_mode == "source" else "copy"
        encoding = VideoEncodingOptions(
            ffmpeg_executable=ffmpeg_executable,
            encoder=video_encoder,
            quality=settings.get("burn_video_quality", 18),
            speed=str(settings.get("burn_video_speed") or "balanced"),
            resolution=output_video_resolution,
            audio_codec=render_audio_codec,
            audio_bitrate=video_audio_bitrate,
        )
        variant = (
            f"_{subtitle_mode}"
            if subtitle_mode in {"soft", "burned"} and selected_subtitles
            else ""
        )
        video_dir.mkdir(parents=True, exist_ok=True)
        requested_destination = video_dir / f"{export_name}{variant}.mp4"
        render_destination = scratch_dir / f".{record.storage_key}-render-{new_id()}.mp4"
        check_output_io(context)
        # Copy paths need only file-size metadata. Reencoding reuses an input
        # probe already taken during preparation, or probes once when needed.
        storage_info = prepared.source_info or (
            probe_soundtrack_media(media_path, **output_io_options(context))
            if video_transcode
            else {}
        )
        storage_width = storage_info.get("width") or 1920
        storage_height = storage_info.get("height") or 1080
        if output_video_resolution != "source":
            target_height = int(output_video_resolution.removesuffix("p"))
            storage_width = math.ceil(storage_width * target_height / storage_height / 2) * 2
            storage_height = target_height
        hdr_standard_depth = bool(video_transcode and storage_info.get("hdr"))
        if hdr_standard_depth:
            logger.warning("%s", HDR_STANDARD_DEPTH_NOTE)
        video_estimate = estimated_video_bytes(
            working_video.stat().st_size,
            (float(storage_info.get("duration") or 0) * 1000) + tail_extension_ms,
            transcode=video_transcode,
            width=storage_width,
            height=storage_height,
            fps=storage_info.get("fps"),
        )
        reserve_output_space(
            context,
            scratch_dir,
            video_estimate + 4 * sum(int(item.size_bytes or 0) for item in selected_subtitles),
            label="video export",
        )
        video_track_artifacts: list[Artifact] = []
        # Playback/render helpers (player VTT sidecars, bilingual ASS
        # overlays) are registered but kept out of the deliverable
        # export folders; only the mp4 and explicit subtitle/text
        # exports land under exports/.
        intermediates_subtitle_dir = output_dir.parent / "intermediates" / "subtitles"
        finalized_subtitle_paths: dict[str, Path] = {}
        finalized_subtitle_diagnostics: dict[str, dict] = {}
        for item in selected_subtitles:
            track_name = track_details(item)[0]
            _subtitle_record, subtitle_path = context._resolve_input(item.id)
            scratch = scratch_dir / f".{record.storage_key}-{track_name}-final-{new_id()}.srt"
            check_output_io(context)
            clamp_report: dict[str, int] = {}
            finalize_srt_file(
                subtitle_path,
                scratch,
                {**settings, "subtitle_language": track_details(item)[1]},
                report=clamp_report,
                keep_captions=captions_exact(item),
            )
            finalized_subtitle_paths[item.id] = scratch
            check_output_io(context)
            finalized_subtitle_diagnostics[item.id] = subtitle_file_diagnostics(
                subtitle_path,
                scratch,
                settings,
                subtitle_settings_provenance,
                language=track_details(item)[1],
                language_origin=subtitle_track_language_origin(
                    item, record=record, settings=settings
                ),
                clamp_report=clamp_report,
            )
        if subtitle_mode == "soft" and selected_subtitles:
            tracks = []
            for index, item in enumerate(selected_subtitles, start=1):
                subtitle_path = finalized_subtitle_paths[item.id]
                track_name, language, title, is_default = track_details(item)
                tracks.append(
                    {
                        "path": str(subtitle_path),
                        "language": language,
                        "title": title,
                        "default": is_default,
                    }
                )
                intermediates_subtitle_dir.mkdir(parents=True, exist_ok=True)
                vtt_path = context.artifacts.next_available_path(
                    intermediates_subtitle_dir / f"{record.storage_key}_{track_name}_player.vtt"
                )
                check_output_io(context)
                vtt_path.write_text(
                    srt_to_vtt(subtitle_path.read_text(encoding="utf-8-sig")),
                    encoding="utf-8",
                )
                video_track_artifacts.append(
                    publish_output(
                        context,
                        vtt_path,
                        kind="vtt",
                        role=f"video_subtitle_track_{track_name}",
                        session_id=session_id,
                        parent_ids=[item.id],
                        settings=settings,
                        metadata={
                            "language": language,
                            "title": title,
                            "default": is_default,
                            "subtitle_diagnostics": finalized_subtitle_diagnostics[item.id],
                        },
                    )
                )
                step(
                    0.58 + 0.06 * (index / len(selected_subtitles)),
                    f"Prepared selectable subtitle track {index} of {len(selected_subtitles)}",
                )
            video_transcode = (
                render_soft_subtitle_video(
                    working_video,
                    tracks,
                    render_destination,
                    encoding,
                    transcode_video=(
                        user_video_transcode or tail_extension_method == "render_filter"
                    ),
                    tail_extension_seconds=final_tail_seconds,
                    progress=progress,
                    cancel_event=cancel_event,
                    **output_io_options(context),
                )
                or video_transcode
            )
        elif subtitle_mode == "burned" and selected_subtitles:
            subtitle_paths = [finalized_subtitle_paths[item.id] for item in selected_subtitles]
            burn_path = subtitle_paths[-1]
            if len(subtitle_paths) == 2:
                from pandrator.logic.dubbing.subtitle_finalization import (
                    SubtitleFinalizationConfig,
                )

                intermediates_subtitle_dir.mkdir(parents=True, exist_ok=True)
                burn_path = Path(
                    write_bilingual_ass(
                        str(subtitle_paths[0]),
                        str(subtitle_paths[1]),
                        str(
                            context.artifacts.next_available_path(
                                intermediates_subtitle_dir / "bilingual_subtitles.ass"
                            )
                        ),
                        frame_width=storage_width,
                        frame_height=storage_height,
                        max_lines=SubtitleFinalizationConfig.from_settings(settings).max_lines,
                    )
                )
                overlay = publish_output(
                    context,
                    burn_path,
                    kind="ass",
                    role="bilingual_subtitle_overlay",
                    session_id=session_id,
                    parent_ids=[item.id for item in selected_subtitles],
                    settings=settings,
                )
                _overlay_record, burn_path = context._resolve_input(overlay.id)
            render_burned_subtitle_video(
                working_video,
                burn_path,
                render_destination,
                encoding,
                language=str(settings.get("target_language") or "und"),
                tail_extension_seconds=final_tail_seconds,
                progress=progress,
                cancel_event=cancel_event,
                **output_io_options(context),
            )
        elif user_video_transcode or tail_extension_method == "render_filter":
            render_transcoded_video(
                working_video,
                render_destination,
                encoding,
                tail_extension_seconds=final_tail_seconds,
                progress=progress,
                cancel_event=cancel_event,
                **output_io_options(context),
            )
        else:
            video_transcode = (
                render_web_video(
                    working_video,
                    render_destination,
                    encoding,
                    tail_extension_ms=tail_extension_ms,
                    progress=progress,
                    cancel_event=cancel_event,
                    **output_io_options(context),
                )
                or video_transcode
            )
        check_video_cancelled(cancel_event)
        if video_transcode and not hdr_standard_depth:
            # The copy was not possible after all, so the picture was made anew.
            storage_info = storage_info or probe_soundtrack_media(
                media_path, **output_io_options(context)
            )
            hdr_standard_depth = bool(storage_info.get("hdr"))
        rendered_media = probe_soundtrack_media(render_destination, **output_io_options(context))
        check_video_cancelled(cancel_event)
        if rendered_media.get("has_video") is False:
            raise ValueError("Rendered video export has no video stream.")
        chapter_count = rendered_media.get("chapter_count")
        if chapter_count is not None and chapter_count > 0:
            raise ValueError("Rendered video export unexpectedly contains chapters.")

        def measured_duration_ms(key: str) -> float | None:
            raw = rendered_media.get(key)
            if raw is None:
                return None
            try:
                value = float(raw) * 1000
            except (TypeError, ValueError, OverflowError):
                return None
            return value if math.isfinite(value) and value >= 0 else None

        media_durations_ms = {
            "container": measured_duration_ms("container_duration"),
            "video": measured_duration_ms("video_duration"),
            "audio": measured_duration_ms("audio_duration"),
        }
        levels: dict[str, float] = {}
        if prepared.audio_master is not None:
            step(0.88, "Checking audio peaks")
            levels = _finish_video_peak_levels(
                context,
                render_destination,
                prepared.audio_master,
                ffmpeg_executable=ffmpeg_executable,
                audio_bitrate=video_audio_bitrate,
                duration_seconds=rendered_media.get("container_duration"),
                cancel_event=cancel_event,
            )
            check_video_cancelled(cancel_event)
        if tail_extension_ms > 0:
            step(
                0.9,
                f"Rendered media output ready (last frame frozen +{tail_extension_ms} ms)",
            )
        else:
            step(0.9, "Rendered media output ready")
        sidecar_ids = {
            selected.id: sidecar.id
            for selected, sidecar in zip(selected_subtitles, video_track_artifacts, strict=False)
        }
        subtitle_track_metadata = [
            {
                "artifact_id": sidecar_ids.get(item.id, item.id),
                "language": track_details(item)[1],
                "title": track_details(item)[2],
                "default": track_details(item)[3],
                "subtitle_diagnostics": finalized_subtitle_diagnostics[item.id],
            }
            for item in selected_subtitles
        ]
        # Name the dubbed track's language the same way the subtitle tracks do,
        # so a player never shows the generated speech as "unknown".
        audio_language, audio_language_origin = (
            speech_track_language(record, settings, selection.dubbing_audio)
            if audio_mode in {"dubbed", "mixed"} and selection.dubbing_audio is not None
            else ("", "none")
        )
        video_parent_ids = (
            audio_parent_ids
            + [item.id for item in selected_subtitles]
            + [item.id for item in video_track_artifacts]
        )
        explicit_lineage = (
            {
                "source_translation_artifact_id": str(source_translation_lineage["artifact_id"]),
                "source_translation_revision": (
                    source_translation_lineage.get("revision")
                    if isinstance(source_translation_lineage.get("revision"), int)
                    and not isinstance(source_translation_lineage.get("revision"), bool)
                    else None
                ),
            }
            if isinstance(source_translation_lineage, dict)
            and source_translation_lineage.get("artifact_id")
            # A dub's lineage is its speech's, or none, as in the soundtrack:
            # the recording is only the timeline or the bed, and the audio
            # parents reach it through the soundtrack master's edges.
            else output_lineage_metadata(
                context,
                [selection.dubbing_audio.id]
                if audio_mode in {"dubbed", "mixed"} and selection.dubbing_audio is not None
                else audio_parent_ids,
            )
        )
        return publish_video_export(
            context,
            render_destination,
            requested_destination,
            cancel_event=cancel_event,
            job_id=job_id,
            lease_generation=lease_generation,
            session_id=session_id,
            parent_ids=video_parent_ids,
            settings=settings,
            metadata={
                **explicit_lineage,
                "media_durations_ms": media_durations_ms,
                "media_stream_types": rendered_media.get("stream_types"),
                "chapter_count": chapter_count,
                "chapter_policy": "omit",
                "output_settings": inputs.output_settings_snapshot,
                **levels,
                "audio_mode": audio_mode,
                "audio_language": audio_language or None,
                "audio_language_origin": audio_language_origin,
                "subtitle_mode": subtitle_mode,
                "video_resolution": output_video_resolution,
                "video_transcoded": video_transcode,
                "hdr_colour_note": (HDR_STANDARD_DEPTH_NOTE if hdr_standard_depth else None),
                "video_encoder": video_encoder if video_transcode else None,
                "tail_extension_ms": tail_extension_ms,
                "tail_extension_method": tail_extension_method or "none",
                "audio_bitrate": (
                    video_audio_bitrate
                    if audio_mode in {"dubbed", "mixed"} or render_audio_codec == "aac"
                    else None
                ),
                "subtitle_tracks": subtitle_track_metadata,
                "mix": {
                    "source_gain_db": settings.get("mix_source_gain_db", 0.0),
                    "voice_gain_db": settings.get("mix_voice_gain_db", 0.0),
                    "voice_lufs": settings.get("mix_voice_lufs", -16.0),
                    "ducking": settings.get("mix_ducking", "strong"),
                    "attack_ms": settings.get("mix_attack_ms", 25),
                    "release_ms": settings.get("mix_release_ms", 350),
                }
                if audio_mode == "mixed"
                else None,
            },
        )
