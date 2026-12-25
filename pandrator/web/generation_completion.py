"""Which interrupted voiceover a missing-only run finishes.

A run that voices what is missing keeps the takes it finds, so it renders only
part of its plan. That is a correction when the rest was finished before, and
it is the second half of one voiceover when an earlier run of the whole plan
stopped. Only the second gets the optional pass the interrupted run never
reached (``passage_regroup.select_second_pass``).
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from pandrator.logic.dubbing.passage_regroup import (
    COMPLETES_RUN_KEY,
    SELECTION_SCOPE_KEY,
    WHOLE_PLAN_SCOPES,
)

from .models import GenerationPlanRevision, GenerationRun

# A run in one of these states left blocks of its plan without audio, or is
# stopping and will.
_INTERRUPTED = frozenset(
    {"pausing", "paused", "cancel_requested", "canceled", "failed", "partial"}
)
# As far as a replayed settings source is followed (``workspace``).
_MAX_ANCESTORS = 50


def _plan_history(session: Session, revision_id: str) -> set[str]:
    """The revision and the ones it was edited from."""

    seen: set[str] = set()
    current: str | None = revision_id
    while current and current not in seen and len(seen) < _MAX_ANCESTORS:
        seen.add(current)
        current = session.scalar(
            select(GenerationPlanRevision.parent_revision_id).where(
                GenerationPlanRevision.id == current
            )
        )
    return seen


def interrupted_run_to_complete(
    session: Session, session_id: str, revision_id: str
) -> str | None:
    """The interrupted whole-plan run that voicing the missing blocks completes.

    The newest run of the whole plan decides, and so does one that was itself
    completing such a run. If it finished, the plan was voiced, and what is
    missing now was changed since. A run of some of the blocks says nothing,
    whether it finished or stopped, so the search goes on behind it.
    Edits made between the two runs do not matter: a passage is often changed
    exactly because it made the first run fail.
    """

    rows = session.execute(
        select(GenerationRun.id, GenerationRun.plan_revision_id, GenerationRun.status)
        .where(
            GenerationRun.session_id == session_id,
            GenerationRun.operation.in_(("generate", "resume")),
            GenerationRun.output_generation_run_id.is_(None),
            GenerationRun.audio_version_json.is_(None),
        )
        .order_by(GenerationRun.sequence_number.desc())
    ).all()
    if not rows:
        return None
    history = _plan_history(session, revision_id)
    for run_id, run_revision_id, status in rows:
        if run_revision_id not in history:
            continue
        # A snapshot is large, so its keys are read only for a run that asks.
        scope, completes = session.execute(
            select(
                GenerationRun.settings_snapshot_json[SELECTION_SCOPE_KEY].as_string(),
                GenerationRun.settings_snapshot_json[COMPLETES_RUN_KEY].as_string(),
            ).where(GenerationRun.id == run_id)
        ).one()
        if scope in WHOLE_PLAN_SCOPES:
            return (completes or run_id) if status in _INTERRUPTED else None
        if scope is None and status not in _INTERRUPTED:
            # From before runs recorded what they were to voice.
            return None
    return None
