"""The sound of a finished file: passages placed by the subtitles, or one after the other."""

from __future__ import annotations

import logging
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pandrator.logic.dubbing.models import AudioAlignmentBlock

from ..db.models import Artifact, AudioTake, GenerationSegment
from ..jobs.output_storage import estimated_assembly_bytes
from ..plans.speech_boundaries import assembly_pause

if TYPE_CHECKING:
    from pandrator.logic.media.audio_assembly import (
        AudioAssemblyPart,
        AudioAssemblyResult,
        AudioSilenceInsertion,
    )

# Preserve the historical logger name for existing log filters and dashboards.
logger = logging.getLogger("pandrator.web.workflow.workflow_handlers")

# A passage, its recording, the file of it and how long it lasts.
LoadedTake = tuple[GenerationSegment, AudioTake, Artifact, Path, int]


@dataclass(frozen=True, slots=True)
class RenderJob:
    """What both ways of rendering work from."""

    assembly_id: str
    loaded: list[LoadedTake]
    resolved: dict[str, Any]
    audio_settings: dict[str, Any]
    is_audiobook: bool
    # Passages with vocal events that their author wrote: their ends are left alone.
    directed: set[str]
    output_format: str
    bitrate: str
    sample_rate_hz: int
    channels: int
    folder: Path
    destination: Path
    prove: Callable[[], None]
    prove_once: Callable[[], None]
    reserve: Callable[[int, str], None]
    progress: Callable[[float, str | None], None]
    cancel_event: threading.Event


@dataclass(slots=True)
class Rendered:
    """The file that was written, and where everything is in it."""

    result: AudioAssemblyResult
    manifest: list[dict[str, Any]]
    synchronization: dict[str, Any]
    chapters: list[tuple[float, str]] = field(default_factory=list)
    timeline: dict[str, Any] = field(default_factory=dict)
    breaths: dict[str, Any] = field(default_factory=dict)


def _nothing_moved(count: int) -> dict[str, Any]:
    return {
        "mode": "sequential",
        "block_count": count,
        "speed_adjusted_block_count": 0,
        "silence_trimmed_ms": 0,
        "silence_trimmed_block_count": 0,
    }


def _assembly_fades(audio_settings: dict[str, Any]) -> tuple[int, int]:
    if not audio_settings.get("fade_enabled", audio_settings.get("enable_fade", False)):
        return 0, 0
    return (
        max(
            0, int(audio_settings.get("fade_in_ms", audio_settings.get("fade_in_duration", 0)) or 0)
        ),
        max(
            0,
            int(audio_settings.get("fade_out_ms", audio_settings.get("fade_out_duration", 0)) or 0),
        ),
    )


def _allows_breath_removal(*texts: str | None) -> bool:
    """Keep deliberate effects, interruptions and expressive endings intact."""
    for value in texts:
        if not isinstance(value, str):
            continue
        end = len(value)
        while end and (value[end - 1].isspace() or value[end - 1] in "\"'’”»」』“«‘"):
            end -= 1
        if value[:end].endswith(
            ("...", "…", "-", "–", "—", "!", "?", "！", "？", "؟", "]", ")", "）", ">")
        ):
            return False
    return True


def _book_tail_settings(
    audiobook: bool,
    segment: GenerationSegment,
    metadata: dict[str, Any],
    audio_settings: dict[str, Any],
    remove_breaths: bool,
) -> tuple[tuple[AudioSilenceInsertion, ...], bool]:
    from pandrator.logic.media.audio_assembly import AudioSilenceInsertion

    from ..cast.assembly_silences import render_part_silences

    if not audiobook:
        return (), False
    pauses = render_part_silences(metadata, audio_settings)
    inspect_tail = remove_breaths and _allows_breath_removal(
        segment.text,
        segment.optimized_text,
        metadata.get("source_text"),
        metadata.get("synthesized_text"),
    )
    render_parts = metadata.get("render_parts")
    if inspect_tail and isinstance(render_parts, list) and len(render_parts) > 1:
        # Only assembly-v1 supplies validated frame coordinates. Preserve
        # the last boundary even when its requested pause is zero.
        last = render_parts[-1]
        if not isinstance(last, dict) or last.get("silence_policy") != "assembly-v1":
            inspect_tail = False
        elif not pauses or pauses[-1].offset_frames != last["start_frame"]:
            pauses += (AudioSilenceInsertion(last["start_frame"], last["sample_rate_hz"], 0),)
    return pauses, inspect_tail


def _breath_summary(assembly_result: AudioAssemblyResult, eligible_count: int) -> dict[str, Any]:
    ranges = [pair for pair in assembly_result.breath_ranges if pair is not None]
    affected_frames = sum(end - start for start, end in ranges)
    return {
        "eligible_count": eligible_count,
        "removed_count": len(ranges),
        "duration_ms": round(affected_frames * 1000 / assembly_result.sample_rate_hz),
        "sample_rate_hz": assembly_result.sample_rate_hz,
        "ranges": [{"start_frame": start, "end_frame": end} for start, end in ranges[:10]],
    }


def _breath_diagnostics(
    enabled: bool,
    result: AudioAssemblyResult,
    parts: list[AudioAssemblyPart],
    manifest: list[dict[str, Any]],
) -> dict[str, Any]:
    if not enabled:
        return {}
    for row, bounds in zip(manifest, result.breath_ranges, strict=True):
        if bounds is not None:
            row["trailing_breath_removal"] = {"start_frame": bounds[0], "end_frame": bounds[1]}
    return {
        "trailing_breath_removal": _breath_summary(
            result, sum(part.remove_breath for part in parts)
        )
    }


def _place_takes_in_speech_frames(
    manifest: list[dict[str, Any]],
    alignment_blocks: list[AudioAlignmentBlock],
    speech_frames: list[tuple[int, int]],
    manifest_indices_by_block: dict[str, list[int]],
    sample_rate_hz: int,
    sentence_gap_ms: int,
) -> None:
    """Write the aligned speech's frame bounds into the takes list.

    Sounds before or after a passage use these frames instead of the subtitle
    times, so an assembly with a start delay or an overrunning passage keeps
    its sounds beside the words that were actually spoken. Merged takes are
    scaled to fill the spoken span: trimming and tempo adjustment change their
    lengths, while their original durations only give their relative shares.
    """

    gap_frames = round(sentence_gap_ms * sample_rate_hz / 1000)
    ordered = sorted(
        alignment_blocks,
        key=lambda item: (item.start_ms, item.end_ms, item.number),
    )
    for block, (block_start, block_end) in zip(ordered, speech_frames, strict=False):
        indices = manifest_indices_by_block.get(block.number) or []
        if not indices:
            continue
        weights = [max(0.0, float(manifest[index].get("duration_ms") or 0)) for index in indices]
        total_weight = sum(weights)
        if total_weight <= 0:
            weights = [1.0] * len(indices)
            total_weight = float(len(indices))
        available = max(0, block_end - block_start - gap_frames * (len(indices) - 1))
        shares = [round(available * weight / total_weight) for weight in weights]
        shares[-1] += available - sum(shares)
        cursor = block_start
        for position, (index, share) in enumerate(zip(indices, shares, strict=True)):
            if position:
                cursor += gap_frames
            end = block_end if position == len(indices) - 1 else cursor + share
            manifest[index]["sample_rate_hz"] = sample_rate_hz
            manifest[index]["start_frame"] = cursor
            manifest[index]["end_frame"] = max(cursor, end)
            cursor = max(cursor, end)


def render_by_subtitles(job: RenderJob, cue_times: dict[str, tuple[int, int, int]]) -> Rendered:
    """Speech at the times of its subtitles, faster where it would run over."""

    from pandrator.logic.dubbing.audio_sync import (
        align_audio_blocks,
        min_block_gap_ms_from_settings,
        sentence_gap_ms_from_settings,
        slowdown_enabled_from_settings,
        trim_silence_enabled_from_settings,
    )
    from pandrator.logic.dubbing.timing_drift import (
        PlacedSpeechBlock,
        block_lag_metrics,
        late_cue_metrics,
    )
    from pandrator.logic.media.audio_assembly import (
        AudioAssemblyPart,
        assemble_audio_plan,
        build_audio_assembly_plan,
    )
    from pandrator.logic.media.media_process import probe_audio_stream

    loaded, audio_settings = job.loaded, job.audio_settings
    sample_rate_hz, channels = job.sample_rate_hz, job.channels
    progress, cancel_event, prove_once = job.progress, job.cancel_event, job.prove_once
    fade_in_ms, fade_out_ms = _assembly_fades(audio_settings)
    assembly_id, prove = job.assembly_id, job.prove
    output_format, bitrate, destination = job.output_format, job.bitrate, job.destination
    alignment_diagnostics = _nothing_moved(len(loaded))
    manifest: list[dict[str, Any]] = []
    alignment_blocks: list[AudioAlignmentBlock] = []
    # Each final alignment block keeps its display cue windows here (and
    # only here) so placement can be compared with the subtitles after
    # alignment. A window is keyed by its source cue identity, so a cue
    # that two merged segments both reference is counted once instead of
    # twice. The windows are never stored in metadata.
    cues_by_block: dict[str, dict[int, tuple[int, int]]] = {}
    manifest_indices_by_block: dict[str, list[int]] = {}
    previous_alignment_group: str | None = None
    with tempfile.TemporaryDirectory(
        prefix=f".assembly-{assembly_id}-",
        dir=job.folder,
    ) as temporary:
        temporary_path = Path(temporary)
        for index, (
            segment,
            take,
            artifact,
            source_path,
            duration_ms,
        ) in enumerate(loaded):
            timings = sorted(
                {
                    cue_times[str(reference)]
                    for reference in segment.source_segment_ids_json
                    if str(reference) in cue_times
                },
                key=lambda value: (value[0], value[1], value[2]),
            )
            if not timings:
                raise ValueError(
                    f"Subtitle generation segment {segment.ordinal + 1} has no source timing references. Regenerate its speech-block plan."
                )
            cue_windows = {value[2]: (value[0], value[1]) for value in timings}
            input_path = temporary_path / f"segment-{index + 1:06d}.wav"
            segment_plan = build_audio_assembly_plan(
                [
                    AudioAssemblyPart(
                        path=source_path,
                        expected_duration_ms=duration_ms,
                        fade_in_ms=fade_in_ms,
                        fade_out_ms=fade_out_ms,
                    )
                ],
                output_format="wav",
                sample_rate_hz=sample_rate_hz,
                channels=channels,
            )
            segment_result = assemble_audio_plan(
                segment_plan,
                input_path,
                work_dir=temporary_path,
                cancel_event=cancel_event,
                before_io=prove_once,
            )
            block = AudioAlignmentBlock(
                number=str(index + 1).zfill(4),
                text=segment.text,
                start_ms=timings[0][0],
                end_ms=timings[-1][1],
                audio_files=[input_path],
                subtitles=[value[2] for value in timings],
            )
            alignment_group = str(segment.alignment_group or "").strip() or None
            same_explicit_group = bool(
                alignment_blocks and alignment_group and alignment_group == previous_alignment_group
            )
            legacy_shared_boundary = bool(
                alignment_blocks
                and not alignment_group
                and not previous_alignment_group
                and alignment_blocks[-1].subtitles[-1:] == block.subtitles[:1]
            )
            if same_explicit_group or legacy_shared_boundary:
                previous = alignment_blocks[-1]
                alignment_blocks[-1] = AudioAlignmentBlock(
                    number=f"{previous.number}-{block.number}",
                    text=f"{previous.text} {block.text}".strip(),
                    start_ms=previous.start_ms,
                    end_ms=max(previous.end_ms, block.end_ms),
                    audio_files=[*previous.audio_files, *block.audio_files],
                    subtitles=sorted({*previous.subtitles, *block.subtitles}),
                )
                cues_by_block[alignment_blocks[-1].number] = {
                    **cues_by_block.pop(previous.number, {}),
                    **cue_windows,
                }
                manifest_indices_by_block[alignment_blocks[-1].number] = [
                    *manifest_indices_by_block.pop(previous.number, []),
                    len(manifest),
                ]
            else:
                alignment_blocks.append(block)
                cues_by_block[block.number] = dict(cue_windows)
                manifest_indices_by_block[block.number] = [len(manifest)]
            previous_alignment_group = alignment_group
            manifest.append(
                {
                    "segment_id": segment.id,
                    "segment_revision": segment.revision,
                    "node_kind": segment.node_kind,
                    "speaker": segment.speaker,
                    "alignment_group": alignment_group,
                    "take_id": take.id,
                    "take_revision": take.revision,
                    "artifact_id": artifact.id,
                    "kind": take.kind,
                    "duration_ms": segment_result.part_duration_ms[0],
                    "silence_after_ms": 0,
                    "target_start_ms": timings[0][0],
                    "target_end_ms": timings[-1][1],
                    "source_subtitles": [value[2] for value in timings],
                }
            )
            progress(
                0.2 + 0.25 * ((index + 1) / len(loaded)),
                f"Prepared timing block {index + 1} of {len(loaded)}",
            )
        raw_speed = float(audio_settings.get("synchronization_speed") or 1.0)
        speed_up_percent = round(raw_speed * 100 if raw_speed <= 10 else raw_speed)
        logger.info(
            "Assembling %s with subtitle timing: blocks=%d max_speed=%.3fx max_delay=%dms sentence_gap=%dms min_block_gap=%dms slowdown=%s trim=%s",
            assembly_id,
            len(alignment_blocks),
            max(1.0, speed_up_percent / 100.0),
            max(
                0,
                int(audio_settings.get("synchronization_delay_ms") or 0),
            ),
            sentence_gap_ms_from_settings(audio_settings),
            min_block_gap_ms_from_settings(audio_settings),
            slowdown_enabled_from_settings(audio_settings),
            trim_silence_enabled_from_settings(audio_settings),
        )
        progress(
            0.48,
            f"Synchronizing {len(alignment_blocks)} speech blocks",
        )
        prove()
        synchronization_sentence_gap_ms = sentence_gap_ms_from_settings(audio_settings)
        block_speech_frames: list[tuple[int, int]] = []
        aligned_path = Path(
            align_audio_blocks(
                alignment_blocks,
                temporary_path,
                delay_start_ms=max(
                    0,
                    int(audio_settings.get("synchronization_delay_ms") or 0),
                ),
                speed_up_percent=max(100, speed_up_percent),
                allow_slowdown=slowdown_enabled_from_settings(audio_settings),
                sentence_gap_ms=synchronization_sentence_gap_ms,
                min_block_gap_ms=min_block_gap_ms_from_settings(audio_settings),
                trim_silence=trim_silence_enabled_from_settings(audio_settings),
                output_path=temporary_path / "aligned.wav",
                diagnostics=alignment_diagnostics,
                cancel_event=cancel_event,
                progress=lambda done, total: progress(
                    0.48 + 0.12 * done / max(1, total),
                    f"Synchronizing {done} of {total} speech blocks",
                ),
                speech_frames=block_speech_frames,
            )
        )
        prove()
        _place_takes_in_speech_frames(
            manifest,
            alignment_blocks,
            block_speech_frames,
            manifest_indices_by_block,
            sample_rate_hz,
            synchronization_sentence_gap_ms,
        )
        # Placement is known now, so the cue windows can say how many
        # subtitles appear after their words were spoken, and the block
        # details can be summarised for the export plan. Both stay out
        # of the CLI path: only this assembly worker records them.
        for detail in alignment_diagnostics.get("blocks") or []:
            speech_start = int(detail.get("speech_start_ms") or 0)
            speech_end = int(detail.get("speech_end_ms") or 0)
            cues = list(cues_by_block.get(str(detail.get("block")), {}).values())
            cue_metrics = late_cue_metrics([PlacedSpeechBlock(speech_start, speech_end, cues)])
            detail["late_cue_count"] = cue_metrics["late_cues"]
            detail["worst_cue_lag_ms"] = cue_metrics["worst_lag_ms"]
            detail["cue_count"] = cue_metrics["cues"]
        alignment_diagnostics["timing_drift"] = block_lag_metrics(
            alignment_diagnostics.get("blocks") or []
        )
        aligned_duration_ms = probe_audio_stream(
            aligned_path,
            cancel_event=cancel_event,
        ).duration_ms
        output_plan = build_audio_assembly_plan(
            [
                AudioAssemblyPart(
                    path=aligned_path,
                    expected_duration_ms=aligned_duration_ms,
                )
            ],
            output_format=output_format,
            bitrate=bitrate,
            sample_rate_hz=sample_rate_hz,
            channels=channels,
        )
        job.reserve(
            estimated_assembly_bytes(
                output_plan.expected_duration_ms,
                sample_rate_hz,
                channels,
                copies=3,
            ),
            "assembly",
        )
        assembly_result = assemble_audio_plan(
            output_plan,
            destination,
            work_dir=temporary_path,
            cancel_event=cancel_event,
            before_io=prove_once,
            progress=lambda fraction, detail: progress(
                0.62 + 0.2 * fraction,
                detail,
            ),
        )
    progress(0.82, "Subtitle-timed audio synchronized")
    logger.info(
        "Assembly %s synchronization applied speed-up to %d/%d blocks (max effective %.3fx, final drift %dms)",
        assembly_id,
        int(alignment_diagnostics.get("speed_adjusted_block_count") or 0),
        int(alignment_diagnostics.get("block_count") or 0),
        float(alignment_diagnostics.get("max_effective_speed_factor") or 1.0),
        int(alignment_diagnostics.get("final_drift_ms") or 0),
    )
    return Rendered(assembly_result, manifest, alignment_diagnostics)


def render_in_sequence(job: RenderJob) -> Rendered:
    """Speech one passage after the other, with the pauses of the book between them."""

    from pandrator.logic.media.audio_assembly import (
        AudioAssemblyPart,
        assemble_audio_plan,
        build_audio_assembly_plan,
    )

    from ..cast.assembly_silences import silence_manifest

    loaded, resolved, audio_settings = job.loaded, job.resolved, job.audio_settings
    sample_rate_hz, channels = job.sample_rate_hz, job.channels
    progress, cancel_event, prove_once = job.progress, job.cancel_event, job.prove_once
    fade_in_ms, fade_out_ms = _assembly_fades(audio_settings)
    output_format, bitrate, destination = job.output_format, job.bitrate, job.destination
    manifest: list[dict[str, Any]] = []
    audiobook = job.is_audiobook
    remove_breaths = audiobook and audio_settings.get("trailing_breath_removal_enabled") is True
    planned_parts: list[AudioAssemblyPart] = []
    planned_chapters: list[tuple[int, str]] = []
    for index, (
        segment,
        take,
        _artifact,
        source_path,
        duration_ms,
    ) in enumerate(loaded):
        silence_after_ms = assembly_pause(segment, resolved) if index < len(loaded) - 1 else 0
        pauses, inspect_tail = _book_tail_settings(
            audiobook,
            segment,
            _artifact.metadata_json or {},
            audio_settings,
            remove_breaths and sample_rate_hz >= 12000 and segment.id not in job.directed,
        )
        planned_parts.append(
            AudioAssemblyPart(
                path=source_path,
                expected_duration_ms=duration_ms,
                silence_after_ms=silence_after_ms,
                fade_in_ms=fade_in_ms,
                fade_out_ms=fade_out_ms,
                label=f"{segment.id} (take {take.id})",
                internal_silences=pauses,
                remove_breath=inspect_tail,
            )
        )
        if segment.node_kind == "chapter_marker":
            planned_chapters.append((index, segment.text))
    output_plan = build_audio_assembly_plan(
        planned_parts,
        output_format=output_format,
        bitrate=bitrate,
        sample_rate_hz=sample_rate_hz,
        channels=channels,
        chapters=planned_chapters,
    )
    job.reserve(
        estimated_assembly_bytes(
            output_plan.expected_duration_ms,
            sample_rate_hz,
            channels,
            copies=3,
        ),
        "assembly",
    )
    assembly_result = assemble_audio_plan(
        output_plan,
        destination,
        work_dir=job.folder,
        cancel_event=cancel_event,
        before_io=prove_once,
        progress=lambda fraction, detail: progress(
            0.2 + 0.62 * fraction,
            detail,
        ),
    )
    chapters = [
        (start_ms / 1000, chapter.title)
        for chapter, start_ms in zip(
            output_plan.chapters,
            assembly_result.chapter_starts_ms,
            strict=True,
        )
    ]
    timeline_metadata = {
        "audio_timeline": {
            "version": 1,
            "sample_rate_hz": assembly_result.sample_rate_hz,
            "total_frames": assembly_result.total_frames,
        }
    }
    for index, (
        segment,
        take,
        artifact,
        _source_path,
        _duration_ms,
    ) in enumerate(loaded):
        manifest.append(
            {
                "segment_id": segment.id,
                "segment_revision": segment.revision,
                "node_kind": segment.node_kind,
                "speaker": segment.speaker,
                "take_id": take.id,
                "take_revision": take.revision,
                "artifact_id": artifact.id,
                "kind": take.kind,
                "duration_ms": assembly_result.part_duration_ms[index],
                "start_frame": assembly_result.part_start_frames[index],
                "end_frame": assembly_result.part_end_frames[index],
                "silence_after_ms": planned_parts[index].silence_after_ms,
                "silence_policy": "assembly-v1",
                "internal_silences": silence_manifest(planned_parts[index].internal_silences),
            }
        )
    breath_diagnostics = _breath_diagnostics(
        remove_breaths, assembly_result, planned_parts, manifest
    )
    timeline_metadata.update(breath_diagnostics)
    return Rendered(
        assembly_result,
        manifest,
        _nothing_moved(len(loaded)),
        chapters=chapters,
        timeline=timeline_metadata,
        breaths=breath_diagnostics,
    )
