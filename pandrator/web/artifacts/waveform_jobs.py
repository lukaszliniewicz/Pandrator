"""The peaks of a sound file, for the picture of its waveform."""

from __future__ import annotations

import json

from pandrator.logic.media.media_process import MediaProcessCancelled
from pandrator.runtime import DataPaths

from ..access.media_execution_policy import (
    MediaSourceSnapshot,
    require_media_execution_artifact,
)
from ..db.database import Database
from ..db.models import new_id
from .artifacts import ArtifactService
from .stage_files import StageFiles
from .waveform import generate_waveform_peaks


def run_waveform(
    database: Database,
    paths: DataPaths,
    artifacts: ArtifactService,
    files: StageFiles,
    payload,
    progress,
    cancel_event,
):
    """Create an independent peak file and fence its publication."""

    if cancel_event.is_set():
        return {}
    with database.snapshot_session() as session:
        source = require_media_execution_artifact(session, payload, "audio.waveform")
        snapshot = MediaSourceSnapshot.from_artifact(source)
        source_path = paths.managed_path(source.relative_path)
        if not source_path.is_file():
            raise FileNotFoundError("The source audio file is missing.")
    max_points = max(128, min(5000, int(payload.get("max_points") or 1600)))
    start_ms = max(0, int(payload.get("start_ms") or 0))
    raw_end_ms = payload.get("end_ms")
    end_ms = int(raw_end_ms) if raw_end_ms is not None else None
    bounded = raw_end_ms is not None or start_ms > 0
    destination_dir = (
        files.session_dir(source.session_id) if source.session_id else paths.artifacts / "waveforms"
    )
    destination_dir.mkdir(parents=True, exist_ok=True)
    progress(0.1, "Downsampling audio for waveform")
    try:
        waveform = generate_waveform_peaks(
            source_path,
            max_points=max_points,
            cancel_event=cancel_event,
            start_ms=start_ms,
            end_ms=end_ms,
        )
    except MediaProcessCancelled:
        return {}
    if cancel_event.is_set():
        return {}
    progress(0.9, "Writing waveform peaks")
    destination = destination_dir / (
        f"waveform-{source.id}-{waveform.start_ms}-{waveform.end_ms}-{max_points}-{new_id()}.json"
    )
    created = False
    committed = False
    settings = {
        "max_points": max_points,
        "start_ms": waveform.start_ms,
        "end_ms": waveform.end_ms,
        "timeline": 2,
    }
    try:
        with destination.open("x", encoding="utf-8") as output:
            created = True
            output.write(
                json.dumps(
                    {
                        "duration_ms": waveform.duration_ms,
                        "start_ms": waveform.start_ms,
                        "end_ms": waveform.end_ms,
                        "channels": waveform.channels,
                        "points": waveform.points,
                    },
                    separators=(",", ":"),
                )
                + "\n"
            )
        prepared = artifacts.prepare_registration(destination, settings=settings)
        if cancel_event.is_set():
            return {}
        with database.immediate_session() as session:
            current = require_media_execution_artifact(
                session,
                payload,
                "audio.waveform",
                expected_source=snapshot,
            )
            if cancel_event.is_set():
                return {}
            artifact = artifacts.register_in_session(
                session,
                destination,
                kind="json",
                role="waveform_peaks_window" if bounded else "waveform_peaks",
                session_id=current.session_id,
                workspace_id=current.workspace_id,
                project_id=current.project_id,
                parent_ids=[current.id],
                settings=settings,
                metadata={
                    "source_artifact_id": current.id,
                    "duration_ms": waveform.duration_ms,
                    "start_ms": waveform.start_ms,
                    "end_ms": waveform.end_ms,
                    "max_points": max_points,
                    "timeline": 2,
                    "analysis_sample_rate_hz": waveform.analysis_sample_rate_hz,
                },
                _prepared=prepared,
            )
        committed = True
        progress(1.0, "Waveform ready")
        return {
            "artifact_id": artifact.id,
            "source_artifact_id": source.id,
            "point_count": len(waveform.points),
            "start_ms": waveform.start_ms,
            "end_ms": waveform.end_ms,
        }
    finally:
        if created and not committed:
            destination.unlink(missing_ok=True)
