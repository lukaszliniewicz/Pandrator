"""What an assistant is told when the text it works on was changed."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from sqlalchemy.orm import Session

from ..db.models import utcnow
from ..jobs.dispatch_errors import DispatchError

_CHANGED = frozenset({"finalization_conflict", "source_changed"})


def fail_run(session: Session, run: Any, error: DispatchError) -> None:
    run.status = "failed"
    run.error_code = error.code
    run.error_message = str(error)[:2000]
    run.updated_at = utcnow()
    session.flush()


def end_changed_run(session: Session, run: Any, check: Callable[[], object]) -> None:
    """End a run whose result could not be used any more, before more work goes into it.

    ``check`` is the one that the end of the run makes, so nothing is refused here
    that would have been accepted there.
    """

    try:
        check()
    except DispatchError as error:
        if error.code not in _CHANGED:
            raise
        ended = DispatchError(
            error.code,
            f"{error} This run has ended; create a new one for the present text.",
            409,
            details={**(error.details or {}), "run_id": run.id, "run_status": "failed"},
        )
        fail_run(session, run, ended)
        raise ended from error


def why_it_ended(run: Any) -> str:
    if run.status == "completed":
        return "The dispatch run is complete: every batch is accepted and the result is there."
    return run.error_message or f"The dispatch run has ended ({run.status})."
