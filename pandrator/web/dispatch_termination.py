"""Shared termination of open passive editing dispatch runs."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from .dispatch_errors import DispatchError
from .models import (
    FINAL_DISPATCH_RUN_STATUSES,
    MediaEditDispatchBatch,
    MediaEditDispatchRun,
    SourceCleaningDispatchBatch,
    SourceCleaningDispatchRun,
    SpeechOptimizationDispatchBatch,
    SpeechOptimizationDispatchRun,
    utcnow,
)

_EDITING_MODELS = {
    "media_edit": (MediaEditDispatchRun, MediaEditDispatchBatch),
    "source_cleaning": (SourceCleaningDispatchRun, SourceCleaningDispatchBatch),
    "speech_optimization": (SpeechOptimizationDispatchRun, SpeechOptimizationDispatchBatch),
}


def require_active_editing_run(run: Any, label: str) -> None:
    """Refuse work on a run that has been cancelled or superseded."""

    if run is not None and run.status in FINAL_DISPATCH_RUN_STATUSES - {"completed"}:
        raise DispatchError(
            "run_terminated",
            run.error_message or f"The {label} dispatch run was terminated.",
            409,
        )


def require_run_not_withdrawn(run: Any, label: str) -> None:
    """Refuse a run that somebody ended; one that failed can still answer for its work."""

    if run is not None and run.status in {"cancelled", "superseded"}:
        require_active_editing_run(run, label)


def terminate_editing_dispatch_run_in_session(
    session: Session,
    *,
    kind: str,
    run_id: str,
    expected_status: str | None = None,
    action: str = "cancelled",
    reason: str = "Cancelled.",
    replacement_run_id: str | None = None,
    require_replacement: bool = True,
    release_batches: bool = True,
    payload_for_run: Callable[[Any], dict[str, Any]],
) -> dict[str, Any]:
    """Cancel or supersede one open editing run and release its batches."""

    models = _EDITING_MODELS.get(kind)
    if models is None:
        raise DispatchError("invalid_dispatch_kind", "Unknown editing dispatch kind.", 422)
    run_model, batch_model = models
    label = kind.replace("_", "-")
    run = session.get(run_model, run_id)
    if run is None:
        raise DispatchError("not_found", f"{label} dispatch run not found.", 404)
    if not isinstance(action, str) or action not in {"cancelled", "superseded"}:
        raise DispatchError(
            "invalid_termination_action",
            "Termination action must be cancelled or superseded.",
            422,
        )
    if not isinstance(reason, str) or not reason.strip():
        raise DispatchError(
            "termination_reason_required",
            "A nonblank reason is required to terminate a dispatch run.",
            422,
        )
    if replacement_run_id is not None and (
        not isinstance(replacement_run_id, str) or not replacement_run_id.strip()
    ):
        raise DispatchError(
            "invalid_replacement_run",
            "Replacement run ID must be a nonblank string.",
            422,
        )
    if action == "superseded" and require_replacement and replacement_run_id is None:
        raise DispatchError(
            "replacement_run_required",
            "Supersession requires a replacement dispatch run.",
            422,
        )
    if action == "cancelled" and replacement_run_id is not None:
        raise DispatchError(
            "unexpected_replacement_run",
            "A replacement run is only valid for supersession.",
            422,
        )
    expected = str(expected_status or "").strip() or None
    if expected is not None and run.status != expected:
        raise DispatchError(
            "run_status_conflict",
            "Dispatch run status changed before termination.",
            409,
            details={"expected_status": expected, "actual_status": run.status},
        )
    if run.status in FINAL_DISPATCH_RUN_STATUSES:
        raise DispatchError(
            "run_terminal",
            "A finished dispatch run cannot be terminated again.",
            409,
        )
    replacement = None
    if replacement_run_id is not None:
        replacement = session.get(run_model, replacement_run_id.strip())
        if (
            replacement is None
            or replacement.id == run.id
            or replacement.session_id != run.session_id
            or (
                replacement.status in FINAL_DISPATCH_RUN_STATUSES
                and replacement.status != "completed"
            )
        ):
            raise DispatchError(
                "replacement_run_conflict",
                "Replacement must be another usable run of the same project and kind.",
                409,
                details={"replacement_run_id": replacement_run_id},
            )

    now = utcnow()
    batches = list(
        session.scalars(
            select(batch_model).where(batch_model.dispatch_run_id == run.id)
        ).all()
    )
    if release_batches:
        for batch in batches:
            if batch.status == "completed":
                continue
            batch.status = action
            batch.lease_token = None
            batch.claim_key = None
            batch.lease_expires_at = None
            batch.updated_at = now
    run.status = action
    run.error_code = action
    run.error_message = reason.strip()
    run.updated_at = now
    session.flush()
    result = payload_for_run(run)
    result["termination"] = {
        "action": action,
        "reason": reason.strip(),
        "replacement_run_id": replacement.id if replacement is not None else None,
    }
    return result
