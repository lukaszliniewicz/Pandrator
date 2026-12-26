"""Export worker workflow."""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

from pandrator.logic.media_input_policy import (
    LOCAL_MEDIA_INPUT_OPTIONS,
    media_work_timeout_seconds,
)

from .artifact_lineage import translation_lineage
from .export_inputs import (
    resolve_export_inputs,
    select_generated_audio,
    select_media_export,
)
from .export_names import export_file_stem
from .export_subtitles import (
    captions_exact,
    subtitle_file_diagnostics,
    subtitle_issue_summary,
    subtitle_track_details,
    subtitle_track_language_origin,
)
from .export_video import render_video_export
from .generation_subtitles import (
    capture_display_subtitle_snapshot,
    derive_display_subtitle_artifact,
)
from .models import Artifact, new_id
from .output_storage import estimated_pcm_bytes, reserve_output_space
from .sound_workflow_outputs import render_output_sounds
from .soundtrack_export import finish_peak_levels
from .workflow_output_context import (
    OutputWorkflowContext,
    check_output_io,
    output_io_options,
    publish_output,
    require_output_access,
)


def _export_speech_file(
    context: OutputWorkflowContext,
    source: Path,
    destination: Path,
    cancel_event: threading.Event,
) -> dict[str, float]:
    """Write standalone speech through the final limiter and report its levels."""
    from pandrator.logic.dubbing.audio_sync import final_limiter_filter

    from .soundtrack_export import AUDIO_CODECS, run_audio_command

    suffix = destination.suffix.lower().removeprefix(".")
    codec = AUDIO_CODECS.get(suffix)
    if suffix in {"m4a", "m4b"}:
        codec = ("-c:a", "aac", "-b:a", "192k")
    check_output_io(context)
    reserve_output_space(context, destination.parent, 2 * source.stat().st_size + 65536,
                         label="generated audio export")
    if codec is None:
        # A format this cannot write again is copied as it is.
        shutil.copy2(source, destination)
        return {}

    def encode(target: Path, gain_db: float = 0.0) -> None:
        run_audio_command(
            [
                str(os.environ.get("PANDRATOR_FFMPEG_EXE") or shutil.which("ffmpeg") or "ffmpeg"),
                "-nostdin", "-v", "error", "-y",
                *LOCAL_MEDIA_INPUT_OPTIONS, "-i", str(source),
                "-map", "0:a:0", "-vn", "-sn", "-dn",
                "-af", final_limiter_filter(gain_db), *codec, str(target),
            ],
            cancel_event,
            **output_io_options(context),
        )

    encode(destination)
    return finish_peak_levels(
        destination, cancel_event,
        encode_again=None if suffix in {"wav", "flac"} else encode,
        **output_io_options(context),
    )


def export(
    context: OutputWorkflowContext,
    payload: dict[str, Any],
    progress: Callable[[float, str | None], None],
    cancel_event: threading.Event,
) -> dict[str, Any]:
    """Create immutable, managed exports from the explicitly selected inputs."""
    from pandrator.logic.dubbing.audio_sync import (
        build_mix_audio_command,
        media_has_audio_stream,
    )
    from pandrator.logic.dubbing.srt_utils import (
        concatenate_subtitle_text,
        srt_to_vtt,
    )
    from pandrator.logic.dubbing.subtitle_finalization import finalize_srt_file

    if "display_subtitle_snapshot" not in payload:
        # Compatibility for direct/legacy worker calls. Queued exports always
        # carry the snapshot, including an explicit None.
        with context.database.session() as session:
            require_output_access(context, session)
            payload = {
                **payload,
                "display_subtitle_snapshot": capture_display_subtitle_snapshot(
                    session,
                    str(payload.get("session_id") or ""),
                    dict(payload.get("settings") or {}),
                ),
            }
    inputs = resolve_export_inputs(context, payload)
    session_id = inputs.session_id
    settings = inputs.settings
    record = inputs.record
    output_settings_snapshot = inputs.output_settings_snapshot
    output_dir = context._session_dir(session_id) / "exports"
    caption_inputs = {
        item.id: item for role, item in inputs.by_role.items()
        if role in {"correction", "media_edit_subtitles", "transcription", "translation"}
    }
    caption_inputs.update({item.id: item for item in inputs.attached_sources
                           if Path(item.relative_path).suffix.lower() in {".srt", ".vtt"}})
    if caption_inputs:
        check_output_io(context)
        caption_bytes = sum(int(item.size_bytes) if item.size_bytes is not None else
                            context._resolve_input(item.id)[1].stat().st_size
                            for item in caption_inputs.values())
        reserve_output_space(context, output_dir, 4 * caption_bytes + 65536, label="captions")
    output_dir.mkdir(parents=True, exist_ok=True)
    # New exports are grouped by kind so the Output tab stays readable.
    # Legacy files keep their recorded flat paths; only destinations
    # allocated below use these subfolders.
    audio_dir = output_dir / "audio"
    subtitle_dir = output_dir / "subtitles"
    export_name = export_file_stem(record.name, record.storage_key)
    progress(0.1, "Preparing export")
    produced: list[Artifact] = []
    subtitle_diagnostic_results: list[dict[str, Any]] = []
    subtitle_provenance = payload.get("subtitle_settings_provenance")

    def track_diagnostics(
        item: Artifact,
        source: Path,
        final: Path,
        language: str,
        clamp_report: dict[str, int] | None = None,
    ) -> dict[str, Any]:
        check_output_io(context)
        return subtitle_file_diagnostics(
            source, final, settings,
            subtitle_provenance if isinstance(subtitle_provenance, dict) else None,
            language=language,
            language_origin=subtitle_track_language_origin(item, record=record, settings=settings),
            clamp_report=clamp_report,
        )

    def record_diagnostics(item: Artifact, diagnostics: dict[str, Any]) -> None:
        subtitle_diagnostic_results.append({
            "artifact_id": item.id,
            "language": diagnostics["profile"]["language"],
            "subtitle_diagnostics": diagnostics,
        })

    if record.workflow_kind == "audiobook":
        audio = select_generated_audio(
            inputs,
            legacy_role="audiobook_audio",
        )
        if audio is None:
            raise ValueError("Audiobook export requires generated audio.")
        original_audio_id = audio.id
        audio = render_output_sounds(
            context, audio, session_id=session_id, settings=settings,
            progress=lambda fraction, detail: progress(0.12 + 0.1 * fraction, detail),
            cancel_event=cancel_event,
        )
        if settings.get("export_mode") in {"video_book", "subtitles"}:
            from .workflow_book_export import export_book

            return export_book(context, inputs, audio, payload, progress, cancel_event)
        if audio.id != original_audio_id or audio.role == "sound_mix.audio":
            from .sound_book_audio_export import export_mixed_book_audio

            mixed_export = export_mixed_book_audio(
                context, audio, session_id=session_id, export_name=export_name,
                settings=settings, payload=payload, progress=progress,
                cancel_event=cancel_event,
            )
            produced.append(mixed_export)
            progress(1.0, "Audiobook export ready")
            return {"artifact_ids": [mixed_export.id], "paths": [mixed_export.relative_path], "subtitle_diagnostics": []}
        _audio_record, audio_path = context._resolve_input(audio.id)
        audio_dir.mkdir(parents=True, exist_ok=True)
        destination = context.artifacts.next_available_path(
            audio_dir / f"{export_name}{audio_path.suffix.lower()}"
        )
        progress(0.25, "Copying assembled audiobook")
        check_output_io(context)
        reserve_output_space(context, destination.parent, audio_path.stat().st_size + 65536,
                             label="audiobook export")
        shutil.copy2(audio_path, destination)
        progress(0.9, "Registering audiobook export")
        produced.append(
            publish_output(context,
                destination,
                kind="export",
                role="export",
                session_id=session_id,
                parent_ids=[audio.id],
                settings=settings,
            )
        )
    else:
        media_selection = select_media_export(inputs)
        upload_media = media_selection.upload_media
        upload_audio = media_selection.upload_audio
        selected_subtitles = media_selection.selected_subtitles
        dubbing_audio = media_selection.dubbing_audio
        export_mode = media_selection.export_mode
        subtitle_format = media_selection.subtitle_format
        audio_mode = media_selection.audio_mode
        if (
            export_mode in {"media", "audio"}
            and upload_media
            and audio_mode in {"source", "mixed"}
        ):
            _source_record, source_media_path = context._resolve_input(upload_media.id)
            ffprobe_executable = str(
                os.environ.get("PANDRATOR_FFPROBE_EXE")
                or shutil.which("ffprobe")
                or ""
            )
            if not ffprobe_executable:
                raise RuntimeError(
                    "FFprobe is required to verify the requested source soundtrack."
                )
            check_output_io(context)
            try:
                source_has_audio = media_has_audio_stream(
                    source_media_path,
                    ffprobe_executable=ffprobe_executable,
                )
            except subprocess.SubprocessError as error:
                raise ValueError(
                    "The source video soundtrack could not be inspected. "
                    "Verify the source file and submit the export again."
                ) from error
            if not source_has_audio:
                action = "preserve" if audio_mode == "source" else "mix"
                raise ValueError(
                    f"The source video has no audio stream to {action}. "
                    "Choose Voiceover only and submit the export again."
                )
        if export_mode == "audio":
            selected_subtitles = []
        selected_subtitles = derive_display_subtitle_artifact(
            context,
            selected_subtitles,
            payload["display_subtitle_snapshot"],
            session_id=session_id,
        )
        media_selection = replace(
            media_selection, selected_subtitles=selected_subtitles
        )
        # Subtitle finalization runs inside each branch below so every
        # scratch file lives in a bounded try/finally: conversions and
        # mux inputs can never strand hidden duplicates when they fail.
        # Branches producing an SRT export finalize directly into the
        # export destination and only register it: no second
        # byte-identical copy is ever created. Exports keep the source
        # artifact as their direct parent so provenance survives
        # without an intermediate row.
        if not selected_subtitles:
            progress(0.12, "Subtitle selection complete")
        for index in range(1, len(selected_subtitles) + 1):
            progress(
                0.12 + 0.18 * (index / len(selected_subtitles)),
                f"Prepared subtitle track {index} of {len(selected_subtitles)}",
            )

        def _finalize_track_scratch(track_name: str) -> Path:
            scratch = (
                output_dir
                / f".{record.storage_key}-{track_name}-final-{new_id()}.srt"
            )
            return scratch


        def track_details(item: Artifact) -> tuple[str, str, str, bool]:
            return subtitle_track_details(
                item, record=record, settings=settings, track_count=len(selected_subtitles)
            )

        def lineage_metadata(item: Artifact) -> dict[str, Any]:
            """The translation this track was made from, for import checks."""
            explicit = payload.get("source_translation_lineage")
            if isinstance(explicit, dict) and explicit.get("artifact_id"):
                revision = explicit.get("revision")
                return {
                    "source_translation_artifact_id": str(explicit["artifact_id"]),
                    "source_translation_revision": (
                        revision
                        if isinstance(revision, int)
                        and not isinstance(revision, bool)
                        else None
                    ),
                }
            with context.database.session() as session:
                lineage = translation_lineage(session, item.id)
            if lineage is None:
                return {}
            return {
                "source_translation_artifact_id": lineage[0],
                "source_translation_revision": lineage[1],
            }

        if export_mode in {"subtitles", "text"}:
            if not selected_subtitles:
                raise ValueError(
                    "No subtitle artifact is available for this export."
                )
            subtitle_dir.mkdir(parents=True, exist_ok=True)
            for index, item in enumerate(selected_subtitles, start=1):
                progress(
                    0.35 + 0.5 * ((index - 1) / len(selected_subtitles)),
                    f"Writing export track {index} of {len(selected_subtitles)}",
                )
                track_name, language, title, _default = track_details(item)
                source_role = (item.metadata_json or {}).get(
                    "source_role"
                ) or item.role
                _subtitle_record, subtitle_path = context._resolve_input(item.id)
                if export_mode == "text" or subtitle_format == "vtt":
                    # Converted outputs finalize into a scratch file whose
                    # try/finally below guarantees removal even when the
                    # conversion, write, or registration fails.
                    scratch = _finalize_track_scratch(track_name)
                    try:
                        check_output_io(context)
                        clamp_report: dict[str, int] = {}
                        finalize_srt_file(
                            subtitle_path,
                            scratch,
                            {**settings, "subtitle_language": track_details(item)[1]},
                            report=clamp_report,
                            keep_captions=captions_exact(item),
                        )
                        diagnostics = track_diagnostics(
                            item, subtitle_path, scratch, language, clamp_report
                        )
                        if export_mode == "text":
                            destination = context.artifacts.next_available_path(
                                subtitle_dir / f"{export_name}_{track_name}.txt"
                            )
                            check_output_io(context)
                            destination.write_text(
                                concatenate_subtitle_text(
                                    scratch.read_text(encoding="utf-8-sig")
                                ),
                                encoding="utf-8",
                            )
                            kind = "text"
                            role = f"export_text_{track_name}"
                        else:
                            destination = context.artifacts.next_available_path(
                                subtitle_dir / f"{export_name}_{track_name}.vtt"
                            )
                            check_output_io(context)
                            destination.write_text(
                                srt_to_vtt(
                                    scratch.read_text(encoding="utf-8-sig")
                                ),
                                encoding="utf-8",
                            )
                            kind = subtitle_format
                            role = f"export_subtitle_{track_name}"
                        exported = publish_output(context,
                                destination,
                                kind=kind,
                                role=role,
                                session_id=session_id,
                                parent_ids=[item.id],
                                settings=settings,
                                metadata={
                                    "language": language,
                                    "title": title,
                                    "source_role": source_role,
                                    "subtitle_diagnostics": diagnostics,
                                    **lineage_metadata(item),
                                },
                            )
                        produced.append(exported)
                        record_diagnostics(exported, diagnostics)
                    finally:
                        scratch.unlink(missing_ok=True)
                else:
                    # SRT exports finalize directly into the export
                    # destination: one physical file, registered once.
                    destination = context.artifacts.next_available_path(
                        subtitle_dir / f"{export_name}_{track_name}.srt"
                    )
                    check_output_io(context)
                    clamp_report = {}
                    finalize_srt_file(
                        subtitle_path,
                        destination,
                        {**settings, "subtitle_language": language},
                        report=clamp_report,
                        keep_captions=captions_exact(item),
                    )
                    diagnostics = track_diagnostics(
                        item, subtitle_path, destination, language, clamp_report
                    )
                    kind = subtitle_format
                    role = f"export_subtitle_{track_name}"
                    exported = publish_output(context,
                            destination,
                            kind=kind,
                            role=role,
                            session_id=session_id,
                            parent_ids=[item.id],
                            settings=settings,
                            metadata={
                                "language": language,
                                "title": title,
                                "source_role": source_role,
                                "subtitle_diagnostics": diagnostics,
                                **lineage_metadata(item),
                            },
                        )
                    produced.append(exported)
                    record_diagnostics(exported, diagnostics)
                progress(
                    0.35 + 0.55 * (index / len(selected_subtitles)),
                    f"Exported track {index} of {len(selected_subtitles)}",
                )
        elif export_mode == "audio":
            from .soundtrack_export import (
                ensure_soundtrack_master,
                export_soundtrack_file,
            )

            progress(0.35, "Preparing the selected soundtrack without rendering video")
            master = ensure_soundtrack_master(
                context, session_id=session_id, source=upload_media or upload_audio,
                speech=dubbing_audio, audio_mode=audio_mode, settings=settings,
                cancel_event=cancel_event,
            )
            master = render_output_sounds(
                context, master, session_id=session_id, settings=settings,
                timeline_artifact_id=dubbing_audio.id if dubbing_audio else None,
                progress=lambda fraction, detail: progress(0.35 + 0.25 * fraction, detail),
                cancel_event=cancel_event,
            )
            format_name = str(settings.get("format") or "wav").lower()
            audio_dir.mkdir(parents=True, exist_ok=True)
            destination = context.artifacts.next_available_path(audio_dir / f"{export_name}_{audio_mode}.{format_name}")
            produced.append(export_soundtrack_file(
                context, session_id=session_id, master=master, destination=destination,
                settings=settings, cancel_event=cancel_event,
            ))
            progress(0.92, "Audio-only soundtrack ready")
        elif upload_media:
            produced.append(render_video_export(
                context, inputs, media_selection, output_dir=output_dir,
                export_name=export_name, progress=progress, cancel_event=cancel_event,
                job_id=payload.get("_job_id"), lease_generation=payload.get("_lease_generation"),
                subtitle_settings_provenance=subtitle_provenance,
                source_translation_lineage=payload.get("source_translation_lineage"),
            ))
        else:
            # Preserve the historical behavior for SRT/audio-only sessions:
            # a media export falls back to managed standalone artifacts.
            # Each track is finalized directly into its export destination:
            # one physical file, registered once.
            subtitle_dir.mkdir(parents=True, exist_ok=True)
            for index, item in enumerate(selected_subtitles, start=1):
                progress(
                    0.35 + 0.3 * ((index - 1) / max(1, len(selected_subtitles))),
                    f"Writing standalone subtitle {index} of {len(selected_subtitles)}",
                )
                track_name, language, title, _default = track_details(item)
                _subtitle_record, subtitle_path = context._resolve_input(item.id)
                destination = context.artifacts.next_available_path(
                    subtitle_dir / f"{export_name}_{track_name}.srt"
                )
                check_output_io(context)
                clamp_report = {}
                finalize_srt_file(
                    subtitle_path,
                    destination,
                    {**settings, "subtitle_language": language},
                    report=clamp_report,
                    keep_captions=captions_exact(item),
                )
                diagnostics = track_diagnostics(
                    item, subtitle_path, destination, language, clamp_report
                )
                exported = publish_output(context,
                        destination,
                        kind="srt",
                        role=f"export_subtitle_{track_name}",
                        session_id=session_id,
                        parent_ids=[item.id],
                        settings=settings,
                        metadata={
                            "language": language,
                            "title": title,
                            "source_role": (item.metadata_json or {}).get(
                                "source_role"
                            )
                            or item.role,
                            "subtitle_diagnostics": diagnostics,
                            **lineage_metadata(item),
                        },
                    )
                produced.append(exported)
                record_diagnostics(exported, diagnostics)
                progress(
                    0.35 + 0.3 * (index / len(selected_subtitles)),
                    f"Exported standalone subtitle {index} of {len(selected_subtitles)}",
                )
            if upload_audio and audio_mode == "source":
                progress(0.7, "Copying source audio")
                _source_record, source_audio_path = context._resolve_input(
                    upload_audio.id
                )
                audio_dir.mkdir(parents=True, exist_ok=True)
                destination = context.artifacts.next_available_path(
                    audio_dir / f"{export_name}{source_audio_path.suffix.lower()}"
                )
                check_output_io(context)
                reserve_output_space(context, destination.parent, source_audio_path.stat().st_size + 65536,
                                     label="source audio export")
                shutil.copy2(source_audio_path, destination)
                produced.append(
                    publish_output(context,
                        destination,
                        kind="export",
                        role="export_source_audio",
                        session_id=session_id,
                        parent_ids=[upload_audio.id],
                        settings=settings,
                    )
                )
            elif dubbing_audio and audio_mode != "source":
                _artifact, item_path = context._resolve_input(dubbing_audio.id)
                if upload_audio and audio_mode == "mixed":
                    _source_record, source_audio_path = context._resolve_input(
                        upload_audio.id
                    )
                    output_format = str(settings.get("format") or "wav").lower()
                    if output_format not in {"wav", "mp3", "opus", "flac"}:
                        output_format = "wav"
                    audio_dir.mkdir(parents=True, exist_ok=True)
                    destination = context.artifacts.next_available_path(
                        audio_dir / f"{export_name}_mixed.{output_format}"
                    )
                    ffmpeg_executable = str(
                        os.environ.get("PANDRATOR_FFMPEG_EXE")
                        or shutil.which("ffmpeg")
                        or "ffmpeg"
                    )
                    def mix(target: Path, gain_db: float = 0.0) -> None:
                        command = build_mix_audio_command(
                            str(source_audio_path),
                            str(item_path),
                            str(target),
                            source_gain_db=settings.get("mix_source_gain_db", 0.0),
                            voice_gain_db=settings.get("mix_voice_gain_db", 0.0),
                            voice_lufs=settings.get("mix_voice_lufs", -16.0),
                            ducking=str(settings.get("mix_ducking") or "strong"),
                            attack_ms=settings.get("mix_attack_ms", 25),
                            release_ms=settings.get("mix_release_ms", 350),
                            output_gain_db=gain_db,
                            ffmpeg_executable=ffmpeg_executable,
                        )
                        check_output_io(context)
                        subprocess.run(
                            command,
                            check=True,
                            capture_output=True,
                            text=True,
                            timeout=mix_timeout,
                        )

                    progress(0.7, "Mixing standalone audio")
                    check_output_io(context)
                    from .soundtrack_export import probe_soundtrack_media

                    reference_probe = probe_soundtrack_media(
                        source_audio_path, **output_io_options(context)
                    )
                    speech_probe = probe_soundtrack_media(item_path, **output_io_options(context))
                    longest = max(reference_probe["duration"], speech_probe["duration"])
                    mix_timeout = media_work_timeout_seconds(longest)
                    reserve_output_space(context, destination.parent, 2 * estimated_pcm_bytes(
                        longest * 1000,
                    ), label="standalone audio mix")
                    mix(destination)
                    levels = finish_peak_levels(
                        destination, cancel_event,
                        encode_again=mix if output_format in {"mp3", "opus"} else None,
                        **output_io_options(context),
                    )
                    parents = [upload_audio.id, dubbing_audio.id]
                    role = "export_mixed_audio"
                else:
                    progress(0.7, "Writing generated speech audio")
                    audio_dir.mkdir(parents=True, exist_ok=True)
                    destination = context.artifacts.next_available_path(
                        audio_dir / f"{export_name}{item_path.suffix.lower()}"
                    )
                    levels = _export_speech_file(
                        context, item_path, destination, cancel_event
                    )
                    parents = [dubbing_audio.id]
                    role = f"export_{dubbing_audio.role}"
                produced.append(
                    publish_output(context,
                        destination,
                        kind="export",
                        role=role,
                        session_id=session_id,
                        parent_ids=parents,
                        settings=settings,
                        metadata={**lineage_metadata(dubbing_audio), **levels},
                    )
                )
                progress(0.92, "Standalone audio export ready")
            if not produced:
                raise ValueError(
                    "No subtitle or audio artifact is available to export."
                )
    with context.database.session() as session:
        require_output_access(context, session)
        for produced_artifact in produced:
            managed = session.get(Artifact, produced_artifact.id)
            if managed is None:
                continue
            managed.metadata_json = {
                **dict(managed.metadata_json or {}),
                "output_settings": output_settings_snapshot,
            }
    progress(
        0.98,
        f"Registered {len(produced)} export artifact{'s' if len(produced) != 1 else ''}",
    )
    progress(1.0, "Export ready")
    compact_results = subtitle_diagnostic_results + [
        {
            "artifact_id": item.id,
            "subtitle_tracks": (item.metadata_json or {}).get("subtitle_tracks", []),
        }
        for item in produced
        if (item.metadata_json or {}).get("subtitle_tracks")
    ]
    result: dict[str, Any] = {
        "artifact_ids": [item.id for item in produced],
        "paths": [item.relative_path for item in produced],
        "subtitle_diagnostics": compact_results,
    }
    # The nested diagnostics sit at the work projection's depth limit, so the
    # affected cues are repeated once as flat rows.
    subtitle_issues = subtitle_issue_summary(compact_results)
    if subtitle_issues is not None:
        result["subtitle_issues"] = subtitle_issues
    return result
