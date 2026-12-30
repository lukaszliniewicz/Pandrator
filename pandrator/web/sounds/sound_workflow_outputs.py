"""Apply independent sound plans at the final audio stage of a workflow."""

from __future__ import annotations

import threading
from typing import Any, Callable

from sqlalchemy import exists, select

from ..db.models import Artifact
from ..jobs.workflow_output_context import OutputWorkflowContext, require_output_access
from .sound_project_models import ProjectSoundCue, ProjectSoundPlan


def _latest_plan(session_id: str, *columns: Any):
    return (
        select(*columns)
        .where(ProjectSoundPlan.session_id == session_id)
        .order_by(ProjectSoundPlan.revision.desc())
        .limit(1)
    )


def has_output_sounds(context: OutputWorkflowContext, session_id: str, settings: dict) -> bool:
    if (
        settings.get("include_sounds", True) is False
        or getattr(context, "_render_sound_mix", None) is None
    ):
        return False
    latest = _latest_plan(session_id, ProjectSoundPlan.id).scalar_subquery()
    with context.database.snapshot_session() as session:
        require_output_access(context, session)
        return bool(
            session.scalar(
                select(
                    exists().where(
                        ProjectSoundCue.plan_id == latest,
                        ProjectSoundCue.included.is_(True),
                    )
                )
            )
        )


def render_output_sounds(
    context: OutputWorkflowContext,
    audio: Artifact,
    *,
    session_id: str,
    settings: dict[str, Any],
    progress: Callable,
    cancel_event: threading.Event,
    timeline_artifact_id: str | None = None,
    expected_revision: int | None = None,
) -> Artifact:
    """Keep the original speech/master artifact and publish a separate sound mix."""
    callback = getattr(context, "_render_sound_mix", None)
    if settings.get("include_sounds", True) is False or callback is None:
        return audio
    if context._session_record(session_id).workflow_kind == "subtitles":
        return audio
    if audio.role == "sound_mix.audio":
        if audio.state != "current":
            raise ValueError(
                "The selected sound mix is stale. Render the current sound plan first."
            )
        return audio
    if not has_output_sounds(context, session_id, settings):
        return audio
    return callback(
        session_id,
        audio.id,
        timeline_artifact_id=timeline_artifact_id,
        progress=progress,
        cancel_event=cancel_event,
        **({} if expected_revision is None else {"expected_revision": expected_revision}),
    )


def finish_sound_assembly(
    context: OutputWorkflowContext,
    result: dict[str, Any],
    payload: dict[str, Any],
    progress: Callable,
    cancel_event: threading.Event,
) -> dict[str, Any]:
    """A pending cue must not discard successfully assembled speech."""
    if not result.get("artifact_id") or getattr(context, "_render_sound_mix", None) is None:
        return result
    settings = dict(payload.get("settings") or {})
    if settings.get("include_sounds", True) is False:
        return result
    audio, _path = context._resolve_input(result["artifact_id"])
    # Timed speech is mixed after the source soundtrack master, during export.
    if context._session_record(str(audio.session_id)).workflow_kind != "audiobook":
        return result
    with context.database.snapshot_session() as session:
        require_output_access(context, session)
        # A sound that is corrected makes a new plan; an error stays with this one,
        # and so does the mix.
        plan = session.execute(
            _latest_plan(str(audio.session_id), ProjectSoundPlan.id, ProjectSoundPlan.revision)
        ).first()
    try:
        mixed = render_output_sounds(
            context,
            audio,
            session_id=str(audio.session_id),
            settings=settings,
            progress=lambda value, detail: progress(0.96 + value * 0.04, detail),
            cancel_event=cancel_event,
            expected_revision=plan.revision if plan else None,
        )
    except ValueError as error:
        return {
            **result,
            "sound_mix_status": "not_rendered",
            "sound_mix_error": str(error),
            "sound_mix_plan_id": plan.id if plan else None,
        }
    if mixed.id == audio.id:
        return result
    return {**result, "sound_mix_artifact_id": mixed.id, "sound_mix_status": "ready"}
