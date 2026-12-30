"""What voice conversion (RVC) works on: a run's new recordings, or the ones there are."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, aliased

from .generation_run_selection import resolve_generation_run_take_ids
from .models import Artifact, AudioTake, GenerationRun
from .settings_policy import adapt_runtime_settings

_BATCH_SIZE = 500


def new_recording_conversion(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    """The RVC settings of a run's new recordings; empty where they stay as spoken.

    What was chosen for the passages of one run decides before the project's own switch.
    """

    selected = snapshot.get("selected_segment_override") or {}
    chosen = (selected.get("rvc") if isinstance(selected, Mapping) else None) or {}
    settings = chosen or snapshot.get("rvc") or {}
    return dict(settings) if settings.get("enabled") else {}


def recordings_to_convert(
    session: Session,
    *,
    session_id: str,
    plan_revision_id: str,
    segment_ids: Sequence[str],
    source_run_id: str = "",
) -> dict[str, str]:
    """The recording to convert for each passage that has one.

    A named run answers with the recordings it plays, kept ones of earlier runs
    included. Without a run it is the recording chosen for the passage. A converted
    recording is never converted again: the one it was made from is, so that two
    voices can be compared from the same speech.

    A recording that was converted while it was spoken (``tts_rvc``) has no unconverted
    sound behind it. In the chosen model's voice it is left as it is (``in_voice``). With
    another model it is converted from what there is: that works, but the original voice
    is not kept.
    """

    chosen: dict[str, str] = {}
    if source_run_id:
        run = session.get(GenerationRun, source_run_id)
        if (
            run is None
            or run.session_id != session_id
            or run.plan_revision_id != plan_revision_id
        ):
            raise ValueError("The selected source generation run is unavailable.")
        chosen = resolve_generation_run_take_ids(session, run, segment_ids=segment_ids)
    else:
        for start in range(0, len(segment_ids), _BATCH_SIZE):
            chosen.update(
                (segment_id, take_id)
                for segment_id, take_id in session.execute(
                    select(AudioTake.generation_segment_id, AudioTake.id).where(
                        AudioTake.generation_segment_id.in_(
                            segment_ids[start : start + _BATCH_SIZE]
                        ),
                        AudioTake.is_active.is_(True),
                        AudioTake.status.in_(("completed", "stale")),
                        AudioTake.artifact_id.is_not(None),
                    )
                )
            )
    return _as_spoken(session, chosen)


def in_voice(session: Session, chosen: Mapping[str, str], model: str) -> dict[str, str]:
    """The recordings to convert that were already spoken in this model's voice."""

    take_ids = list(chosen.values())
    made: list[tuple[str, str]] = []
    for start in range(0, len(take_ids), _BATCH_SIZE):
        for take_id, run_id, metadata in session.execute(
            select(AudioTake.id, AudioTake.generation_run_id, Artifact.metadata_json)
            .join(Artifact, Artifact.id == AudioTake.artifact_id)
            .where(
                AudioTake.id.in_(take_ids[start : start + _BATCH_SIZE]),
                AudioTake.kind == "tts_rvc",
            )
        ):
            # A regeneration can store its recording under another run than its own.
            task_run_id = str((metadata or {}).get("generation_task_run_id") or run_id or "")
            made.append((take_id, task_run_id))
    models = {run_id: _model_of_run(session, run_id) for run_id in {run for _, run in made}}
    done = {take_id for take_id, run_id in made if models[run_id] == model}
    return {segment_id: take_id for segment_id, take_id in chosen.items() if take_id in done}


def _model_of_run(session: Session, run_id: str) -> str:
    """The model a run converted its new recordings with; empty where that is not known."""

    snapshot = session.scalar(
        select(GenerationRun.settings_snapshot_json).where(GenerationRun.id == run_id)
    )
    settings = new_recording_conversion(snapshot or {})
    if not settings:
        return ""
    project = dict((snapshot or {}).get("rvc") or {})
    used = {**adapt_runtime_settings("rvc", project), **adapt_runtime_settings("rvc", settings)}
    return str(used.get("rvc_model") or "").strip()


def _as_spoken(session: Session, chosen: dict[str, str]) -> dict[str, str]:
    """Go back from converted recordings to the ones they were made from."""

    source = aliased(AudioTake)
    while True:
        take_ids = list(chosen.values())
        made_from: dict[str, str] = {}
        for start in range(0, len(take_ids), _BATCH_SIZE):
            made_from.update(
                (take_id, source_id)
                for take_id, source_id in session.execute(
                    select(AudioTake.id, source.id)
                    .join(source, source.id == AudioTake.parent_take_id)
                    .where(
                        AudioTake.id.in_(take_ids[start : start + _BATCH_SIZE]),
                        AudioTake.kind == "rvc",
                        source.artifact_id.is_not(None),
                        source.status.in_(("completed", "stale")),
                    )
                )
            )
        if not made_from:
            return chosen
        chosen = {
            segment_id: made_from.get(take_id, take_id)
            for segment_id, take_id in chosen.items()
        }
