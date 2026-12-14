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

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from .model_base import as_utc, utcnow
from .models import TranslationBranchHold, TranslationProjectBranch

REVIEW_HOLD_ACTIVE = "review_hold_active"


class ReviewHoldActive(Exception):
    """A new generation start is refused by a live review hold."""

    def __init__(self, holds: list[dict[str, Any]]) -> None:
        self.holds = holds
        labels = "; ".join(str(hold.get("label") or "") for hold in holds)
        super().__init__(f"A review hold is active on this branch: {labels}.")
        self.code = REVIEW_HOLD_ACTIVE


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


# Job kinds that only read the branch's selected translation and may start
# while a review hold is live. The subtitle export operation enqueues one
# ``export.create`` job with export_mode "subtitles"; every other job on the
# branch session is refused.
def job_allowed_under_review_hold(kind: str, payload: object) -> bool:
    if kind != "export.create" or not isinstance(payload, Mapping):
        return False
    settings = payload.get("settings")
    mode = settings.get("export_mode") if isinstance(settings, Mapping) else None
    if not mode:
        contract = payload.get("export_contract")
        if isinstance(contract, Mapping):
            mode = contract.get("export_mode")
    return str(mode or "").lower() == "subtitles"


def require_job_allowed_under_review_holds(
    session: Session,
    session_id: str,
    kind: str,
    payload: object,
) -> None:
    if job_allowed_under_review_hold(kind, payload):
        return
    require_no_live_review_holds(session, session_id)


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
) -> TranslationBranchHold:
    hold = TranslationBranchHold(
        branch_id=branch_id,
        revision=1,
        holder=holder,
        ref=ref,
        label=label,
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
