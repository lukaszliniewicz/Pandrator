"""Shared helpers for fast, isolated web tests."""

from __future__ import annotations

import atexit
import shutil
import tempfile
import threading
from copy import deepcopy
from pathlib import Path

from pandrator.runtime import DataPaths
from pandrator.web import models as m
from pandrator.web.database import upgrade_database

_TEMPLATE_DIRECTORY = tempfile.TemporaryDirectory(prefix="pandrator-web-test-schema-")
atexit.register(_TEMPLATE_DIRECTORY.cleanup)
_TEMPLATE_LOCK = threading.Lock()
_TEMPLATE_DATABASE: Path | None = None


def prepare_web_test_data_root(value: str | Path) -> DataPaths:
    """Create an isolated data root seeded from one migrated database template."""
    global _TEMPLATE_DATABASE

    paths = DataPaths.from_value(value).ensure()
    with _TEMPLATE_LOCK:
        if _TEMPLATE_DATABASE is None:
            template_paths = DataPaths.from_value(_TEMPLATE_DIRECTORY.name).ensure()
            upgrade_database(template_paths.database)
            _TEMPLATE_DATABASE = template_paths.database
        shutil.copy2(_TEMPLATE_DATABASE, paths.database)
    return paths


def narrow_stored_run(database, run_id: str, block_ids) -> dict:
    """Cut a stored run's per-block freezes to ``block_ids``, as a narrowed run.

    The cast ``segments`` and the performance ``annotations`` keep only those
    blocks, and each map names its scope, where the snapshot has them. Returns
    the snapshot as it was stored, so a test can put it back.
    """
    kept = {str(value) for value in block_ids}
    with database.immediate_session() as session:
        run = session.get_one(m.GenerationRun, run_id)
        original = deepcopy(run.settings_snapshot_json)
        cut = deepcopy(original)
        for key, entries in (
            ("generation_control_snapshot", "segments"),
            ("performance_snapshot", "annotations"),
        ):
            frozen = cut.get(key)
            if not isinstance(frozen, dict):
                continue
            frozen[entries] = {
                block: value
                for block, value in (frozen.get(entries) or {}).items()
                if block in kept
            }
            frozen["scope"] = sorted(kept)
        run.settings_snapshot_json = cut
    return original


def place_test_sounds(
    database, session_id: str, revision_id: str, anchors, artifact_id: str | None = None
) -> list[str]:
    """Give the project a sound plan with one bell per anchor; return the cue IDs.

    ``artifact_id`` is a second of audio registered as a sound, for a test that
    mixes it; without one the bell has no file.
    """
    from pandrator.web.projects.identity import initial_personal_workspace
    from pandrator.web.sound_project_commands import new_cue, write_version

    with database.immediate_session() as session:
        artifact = session.get(m.Artifact, artifact_id) if artifact_id else None
        if artifact is None:
            artifact = m.Artifact(
                workspace_id=initial_personal_workspace(session).id,
                kind="audio",
                role="sound.original",
                relative_path="bell.wav",
                content_hash="bell",
            )
            session.add(artifact)
            session.flush()
        variant = m.SoundVariant(
            workspace_id=artifact.workspace_id,
            artifact_id=artifact.id,
            state="ready",
            duration_seconds=1.0,
            provenance_json={"display_name": "Station bell"},
        )
        session.add(variant)
        session.flush()
        cues = [
            new_cue(variant.id, anchor, {"mode": "overlay"}, True, "ready")
            for anchor in anchors
        ]
        write_version(session, session_id, None, revision_id, cues)
        return [cue["logical_id"] for cue in cues]


def placed_test_sounds(database, session_id: str, cue_ids) -> list[tuple[str, str | None]]:
    """Each cue's status and block, after checking that the plans agree."""
    from pandrator.web.sound_project_commands import latest_cues
    from pandrator.web.sound_project_queries import current_header

    with database.snapshot_session() as session:
        _record, sounds, active = current_header(session, session_id)
        assert sounds is not None and sounds.speech_plan_revision_id == active
        cues = {cue["logical_id"]: cue for cue in latest_cues(session, sounds)}
        assert set(cues) == set(cue_ids)
        return [
            (cues[key]["placement_status"], cues[key]["anchor_json"].get("segment_id"))
            for key in cue_ids
        ]
