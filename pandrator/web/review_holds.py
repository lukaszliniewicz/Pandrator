"""Review holds on translation branches: live checks, payloads and mutations.

A hold belongs to one branch and is live while it has not been released and
its optional expiry is absent or in the future. The shared helpers here are
used by the HTTP routes, job admission, passive dispatch creation and the
translation-project payloads, so every entry point applies one rule.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from .model_base import as_utc, utcnow
from .models import (
    DispatchRun,
    Job,
    MediaEditDispatchRun,
    SourceCleaningDispatchRun,
    SpeechOptimizationDispatchRun,
    TranslationBranchHold,
    TranslationProjectBranch,
)

REVIEW_HOLD_ACTIVE = "review_hold_active"
MAX_LIVE_HOLDS_PER_BRANCH = 50


class ReviewHoldLimit(Exception):
    """A branch already holds the maximum number of live review holds."""

    code = "too_many_holds"


class ReviewHoldActive(Exception):
    """A new generation start is refused by a live review hold."""

    def __init__(self, holds: list[dict[str, Any]]) -> None:
        self.holds = holds
        labels = "; ".join(str(hold.get("label") or "") for hold in holds)
        super().__init__(f"A review hold is active on this branch: {labels}.")
        self.code = REVIEW_HOLD_ACTIVE


def hold_summary(hold: Mapping[str, Any]) -> dict[str, Any]:
    """The bounded live-hold projection used by compact project views."""
    return {
        "id": hold.get("id"),
        "revision": hold.get("revision"),
        "holder": hold.get("holder"),
        "ref": hold.get("ref"),
        "label": hold.get("label"),
        "created_at": hold.get("created_at"),
        "expires_at": hold.get("expires_at"),
        "override_count": len(hold.get("overrides") or []),
    }


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return as_utc(value).isoformat()


def hold_payload(hold: TranslationBranchHold) -> dict[str, Any]:
    """Shape H of the shared contract."""
    return {
        "id": hold.id,
        "revision": int(hold.revision),
        "holder": hold.holder,
        "ref": hold.ref,
        "label": hold.label,
        "created_at": _iso(hold.created_at),
        "expires_at": _iso(hold.expires_at),
        "released_at": _iso(hold.released_at),
        "attribution": deepcopy(hold.attribution_json),
        "release_note": hold.release_note,
        "release_attribution": deepcopy(hold.release_attribution_json),
        "overrides": deepcopy(hold.overrides_json or []),
    }


def _live_clause(now: datetime):
    return and_(
        TranslationBranchHold.released_at.is_(None),
        or_(
            TranslationBranchHold.expires_at.is_(None),
            TranslationBranchHold.expires_at > now,
        ),
    )


def live_holds_for_branch(
    session: Session, branch_id: str
) -> list[dict[str, Any]]:
    rows = session.scalars(
        select(TranslationBranchHold)
        .where(
            TranslationBranchHold.branch_id == branch_id,
            _live_clause(utcnow()),
        )
        .order_by(TranslationBranchHold.created_at, TranslationBranchHold.id)
    ).all()
    return [hold_payload(row) for row in rows]


def holds_for_branch(
    session: Session, branch_id: str, *, include_all: bool = False
) -> list[dict[str, Any]]:
    statement = select(TranslationBranchHold).where(
        TranslationBranchHold.branch_id == branch_id
    )
    if not include_all:
        statement = statement.where(_live_clause(utcnow()))
    rows = session.scalars(
        statement.order_by(
            TranslationBranchHold.created_at, TranslationBranchHold.id
        )
    ).all()
    return [hold_payload(row) for row in rows]


def live_holds_by_branch(
    session: Session, branch_ids: Sequence[str]
) -> dict[str, list[dict[str, Any]]]:
    """Live holds for many branches in one query, keyed by branch id."""
    ids = [str(branch_id) for branch_id in branch_ids if branch_id]
    if not ids:
        return {}
    rows = session.scalars(
        select(TranslationBranchHold)
        .where(
            TranslationBranchHold.branch_id.in_(ids),
            _live_clause(utcnow()),
        )
        .order_by(TranslationBranchHold.created_at, TranslationBranchHold.id)
    ).all()
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(row.branch_id, []).append(hold_payload(row))
    return grouped


def live_holds_for_session(
    session: Session, session_id: str
) -> list[dict[str, Any]]:
    rows = session.scalars(
        select(TranslationBranchHold)
        .join(
            TranslationProjectBranch,
            TranslationProjectBranch.id == TranslationBranchHold.branch_id,
        )
        .where(
            TranslationProjectBranch.session_id == session_id,
            _live_clause(utcnow()),
        )
        .order_by(TranslationBranchHold.created_at, TranslationBranchHold.id)
    ).all()
    return [hold_payload(row) for row in rows]


def require_no_live_review_holds(session: Session, session_id: str) -> None:
    holds = live_holds_for_session(session, session_id)
    if holds:
        raise ReviewHoldActive(holds)


def valid_hold_override_note(value: object) -> str | None:
    """The trimmed override note when it has 1 to 2,000 characters."""
    if not isinstance(value, str):
        return None
    trimmed = value.strip()
    return trimmed if 1 <= len(trimmed) <= 2_000 else None


def hold_overrides_cover(
    live_holds: Sequence[dict[str, Any]],
    override_hold_ids: object,
    override_note: object,
) -> bool:
    """Whether the named override ids and a valid note cover every live hold."""
    if not live_holds:
        return True
    if valid_hold_override_note(override_note) is None:
        return False
    if not isinstance(override_hold_ids, (list, tuple, set, frozenset)):
        return False
    named = {str(value) for value in override_hold_ids if isinstance(value, str)}
    return {str(hold.get("id") or "") for hold in live_holds} <= named


# Job kinds that only read the branch's selected translation and may start
# while a review hold is live. The subtitle export operation enqueues one
# ``export.create`` job with export_mode "subtitles". Only an admitted refresh
# whose preview covered the live holds with a note may proceed under a hold;
# every other job on the branch session is refused.
def job_allowed_under_review_hold(kind: str, payload: object) -> bool:
    if kind != "export.create" or not isinstance(payload, Mapping):
        return False
    settings = payload.get("settings")
    mode = settings.get("export_mode") if isinstance(settings, Mapping) else None
    if not mode:
        contract = payload.get("export_contract")
        if isinstance(contract, Mapping):
            mode = contract.get("export_mode")
    if not mode:
        return False
    from .export_contract import normalize_export_mode

    try:
        normalized = normalize_export_mode(mode, workflow_kind="subtitles")
    except ValueError:
        return False
    return normalized == "subtitles"


def require_job_allowed_under_review_holds(
    session: Session,
    session_id: str,
    kind: str,
    payload: object,
) -> None:
    if job_allowed_under_review_hold(kind, payload):
        return
    holds = live_holds_for_session(session, session_id)
    if not holds:
        return
    if (
        kind == "outputs.refresh"
        and isinstance(payload, Mapping)
        and hold_overrides_cover(
            holds,
            payload.get("override_hold_ids"),
            payload.get("override_note"),
        )
    ):
        return
    raise ReviewHoldActive(holds)


_TERMINAL_DISPATCH_STATUSES = frozenset(
    {"completed", "failed", "canceled", "cancelled"}
)


def open_work_for_session(
    session: Session, session_id: str
) -> dict[str, list[dict[str, Any]]]:
    """Open dispatch runs and queued or running jobs on one session."""
    runs: list[tuple[datetime, str, dict[str, Any]]] = []

    def add_runs(model, kind) -> None:
        rows = session.scalars(
            select(model)
            .where(
                model.session_id == session_id,
                model.status.not_in(_TERMINAL_DISPATCH_STATUSES),
            )
            .order_by(model.created_at, model.id)
        ).all()
        for row in rows:
            run_kind = kind(row) if callable(kind) else kind
            runs.append(
                (
                    row.created_at,
                    row.id,
                    {"id": row.id, "kind": run_kind, "status": row.status},
                )
            )

    add_runs(DispatchRun, lambda row: str(row.kind or "translation"))
    add_runs(SpeechOptimizationDispatchRun, "speech_optimization")
    add_runs(MediaEditDispatchRun, "media_edit")
    add_runs(SourceCleaningDispatchRun, "source_cleaning")
    runs.sort(key=lambda item: (item[0], item[1]))
    jobs = list(
        session.scalars(
            select(Job)
            .where(
                Job.session_id == session_id,
                Job.status.in_(("queued", "running", "cancel_requested")),
            )
            .order_by(Job.created_at, Job.id)
        ).all()
    )
    return {
        "dispatch_runs": [item[2] for item in runs],
        "jobs": [
            {
                "id": job.id,
                "kind": job.kind,
                "status": job.status,
            }
            for job in jobs
        ],
    }


def normalize_expiry(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def create_hold(
    session: Session,
    branch_id: str,
    *,
    holder: str,
    ref: str,
    label: str,
    expires_at: datetime | None,
    attribution: dict[str, Any],
    request_key: str,
) -> TranslationBranchHold:
    live_count = session.scalar(
        select(func.count())
        .select_from(TranslationBranchHold)
        .where(
            TranslationBranchHold.branch_id == branch_id,
            _live_clause(utcnow()),
        )
    )
    if int(live_count or 0) >= MAX_LIVE_HOLDS_PER_BRANCH:
        raise ReviewHoldLimit(
            f"This branch already has {MAX_LIVE_HOLDS_PER_BRANCH} live review holds."
        )
    hold = TranslationBranchHold(
        branch_id=branch_id,
        revision=1,
        holder=holder,
        ref=ref,
        label=label,
        request_key=request_key,
        expires_at=normalize_expiry(expires_at),
        attribution_json=deepcopy(attribution),
        overrides_json=[],
    )
    session.add(hold)
    session.flush()
    return hold


class HoldRevisionConflict(ValueError):
    """The hold changed, or was already released, since it was read."""


def release_hold(
    session: Session,
    hold: TranslationBranchHold,
    *,
    expected_revision: int,
    note: str,
    attribution: dict[str, Any],
) -> TranslationBranchHold:
    if int(hold.revision) != int(expected_revision):
        raise HoldRevisionConflict("The review hold changed in another request.")
    if hold.released_at is not None:
        raise HoldRevisionConflict("The review hold was already released.")
    hold.release_note = note
    hold.release_attribution_json = deepcopy(attribution)
    hold.released_at = utcnow()
    hold.revision = int(hold.revision) + 1
    session.flush()
    return hold


def record_hold_override(
    session: Session,
    hold: TranslationBranchHold,
    *,
    operation_id: str,
    note: str,
    attribution: dict[str, Any],
) -> TranslationBranchHold:
    """Append one attributed refresh override and rise the hold's revision."""
    if hold.released_at is not None:
        raise HoldRevisionConflict("The review hold was already released.")
    entries = [deepcopy(entry) for entry in (hold.overrides_json or [])]
    entries.append(
        {
            "operation_id": operation_id,
            "note": note,
            "attribution": deepcopy(attribution),
            "created_at": utcnow().isoformat(),
        }
    )
    hold.overrides_json = entries
    hold.revision = int(hold.revision) + 1
    session.flush()
    return hold
