"""The kinds of batch work assistants do, and which runs of them are open."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from ..db import models as m

# Without a lease or any sign of life for this long, a run is left over.
IDLE_AFTER = timedelta(days=1)
_ACTIVE_JOB_STATUSES = frozenset({"queued", "running", "cancel_requested"})


AssistantKindName = Literal["subtitles", "source_cleaning", "speech_optimization", "media_edit"]


@dataclass(frozen=True, slots=True)
class AssistantKind:
    name: AssistantKindName  # as the MCP server names it
    run: Any
    batch: Any


KINDS = (
    AssistantKind("subtitles", m.DispatchRun, m.DispatchBatch),
    AssistantKind("source_cleaning", m.SourceCleaningDispatchRun, m.SourceCleaningDispatchBatch),
    AssistantKind(
        "speech_optimization",
        m.SpeechOptimizationDispatchRun,
        m.SpeechOptimizationDispatchBatch,
    ),
    AssistantKind("media_edit", m.MediaEditDispatchRun, m.MediaEditDispatchBatch),
)


@dataclass(frozen=True, slots=True)
class OpenRun:
    kind: AssistantKindName
    id: str
    session_id: str
    task: str
    target_language: str | None
    status: str
    completed: int
    total: int
    created_at: datetime
    last_activity_at: datetime
    working: bool
    idle: bool


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def open_runs(
    session: Session,
    session_ids: Collection[str],
    *,
    kinds: Sequence[str] | None = None,
    now: datetime | None = None,
) -> list[OpenRun]:
    """Every run of these projects that is not final, newest first.

    One statement for each kind, which reads no packet of any batch.
    """
    if not session_ids:
        return []
    now = now or m.utcnow()
    found: list[OpenRun] = []
    for kind in KINDS:
        if kinds is not None and kind.name not in kinds:
            continue
        run, batch = kind.run, kind.batch
        columns = [
            run.id,
            run.session_id,
            run.status,
            run.completed_batch_count,
            run.batch_count,
            run.created_at,
            run.updated_at,
            func.max(batch.updated_at).label("batch_activity"),
            func.max(case((batch.status == "leased", batch.lease_expires_at))).label("lease"),
        ]
        statement = select(*columns).outerjoin(batch, batch.dispatch_run_id == run.id)
        if run is m.DispatchRun:
            statement = statement.add_columns(run.kind.label("task"), run.target_language)
        if run is m.SourceCleaningDispatchRun:
            statement = statement.add_columns(m.Job.status.label("job_status")).outerjoin(
                m.Job, m.Job.id == run.job_id
            )
        statement = statement.where(
            run.session_id.in_(session_ids),
            run.status.not_in(sorted(m.FINAL_DISPATCH_RUN_STATUSES)),
        ).group_by(run.id)
        for row in session.execute(statement).mappings():
            last = max(
                _aware(value) for value in (row["updated_at"], row["batch_activity"]) if value
            )
            working = row["lease"] is not None and _aware(row["lease"]) > now
            busy = (
                row["status"] in {"preparing", "finalizing"}
                and row.get("job_status") in _ACTIVE_JOB_STATUSES
            )
            found.append(
                OpenRun(
                    kind=kind.name,
                    id=row["id"],
                    session_id=row["session_id"],
                    task=row.get("task") or kind.name,
                    target_language=row.get("target_language"),
                    status=row["status"],
                    completed=row["completed_batch_count"],
                    total=row["batch_count"],
                    created_at=_aware(row["created_at"]),
                    last_activity_at=last,
                    working=working,
                    idle=not working and not busy and now - last >= IDLE_AFTER,
                )
            )
    found.sort(key=lambda item: (item.created_at, item.id), reverse=True)
    return found


def translation_runs(
    session: Session, session_ids: Collection[str]
) -> dict[str, tuple[str | None, list[str]]]:
    """For each project with an open translation run: the running one and the idle ones.

    Both newest first.
    """
    found: dict[str, tuple[str | None, list[str]]] = {}
    for run in open_runs(session, session_ids, kinds=("subtitles",)):
        if run.task != "translation":
            continue
        active, idle = found.get(run.session_id, (None, []))
        if run.idle:
            idle.append(run.id)
        else:
            active = active or run.id
        found[run.session_id] = (active, idle)
    return found
