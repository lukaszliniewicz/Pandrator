"""Read-only durable-work tool handlers."""

from __future__ import annotations

import time
from typing import Any

from ..briefly import known
from ..context import McpRuntime
from ..errors import NextAction, PandratorMcpError
from ..next_steps import after_work, follow_work
from ..results import ToolOutcome
from ..schemas import (
    CancelWorkInput,
    GetWorkInput,
    GetWorkLogInput,
    ListWorkInput,
)
from ..waits import (
    bounded_suggestion,
    effective_wait_seconds,
    requested_wait_seconds,
    wait_ceiling,
    wait_receipt,
)
from ..work_mapping import (
    application_work_reference,
    manager_task_log,
    manager_work_projection,
    manager_work_reference,
)

_TERMINAL_WORK_STATES = frozenset({"succeeded", "failed", "cancelled"})
# The same in every row, or of use only while following one job.
_LEFT_OUT_OF_A_LIST = frozenset({"schema_version", "type", "poll_after_ms", "updated_at"})
# Bookkeeping, and tracebacks of thousands of characters.
_LEFT_OUT_OF_A_LOG = frozenset({"changed_entities", "logger", "trace"})
_ON_EVERY_LINE = frozenset({"code", "detail", "level", "message", "reason"})
# A finished job is noticed within this.
_MAXIMUM_POLL_SECONDS = 2.0


def _work_is_terminal(work: Any) -> bool:
    return bool(work is not None and work.state in _TERMINAL_WORK_STATES)


def _poll_delay_seconds(work: Any) -> float:
    poll_after_ms = getattr(work, "poll_after_ms", 0)
    return max(0.25, min(float(poll_after_ms) / 1_000.0, _MAXIMUM_POLL_SECONDS))


def list_work(
    runtime: McpRuntime,
    arguments: ListWorkInput,
) -> dict[str, Any]:
    # One more than asked for tells whether there are more.
    answer = runtime.require_application().list_work(
        session_id=arguments.session_id,
        kinds=arguments.kinds,
        states=arguments.states,
        limit=arguments.limit + 1,
    )
    rows = answer.get("items") or []
    return {
        **answer,
        "items": [
            known({key: value for key, value in row.items() if key not in _LEFT_OUT_OF_A_LIST})
            for row in rows[: arguments.limit]
        ],
        "truncated": len(rows) > arguments.limit,
    }


def get_work(
    runtime: McpRuntime,
    arguments: GetWorkInput,
) -> ToolOutcome:
    requested_seconds = requested_wait_seconds(arguments.wait_seconds)
    effective_seconds = effective_wait_seconds(runtime, requested_seconds)
    started = time.monotonic() if effective_seconds else 0.0
    deadline = started + effective_seconds
    application = runtime.require_application() if arguments.work_type == "job" else None

    if arguments.work_type == "manager_operation":
        result = manager_work_projection(runtime.manager.operation(arguments.work_id))
        work = manager_work_reference(result)

        def inspect() -> dict[str, Any]:
            return manager_work_projection(runtime.manager.operation(arguments.work_id))

    else:
        assert application is not None
        result = application.get_work(arguments.work_id)
        work = application_work_reference(result)

        def inspect() -> dict[str, Any]:
            return application.get_work(arguments.work_id)

    no_clock_progress = False
    poll_delay = _poll_delay_seconds(work)
    while effective_seconds and not _work_is_terminal(work):
        now = time.monotonic()
        remaining = deadline - now
        if remaining <= 0:
            break
        sleep_seconds = min(poll_delay, remaining)
        before_sleep = now
        time.sleep(sleep_seconds)
        after_sleep = time.monotonic()
        no_clock_progress = after_sleep <= before_sleep
        previous_work = work
        try:
            result = inspect()
        except PandratorMcpError as error:
            # One question without an answer says nothing about the work.
            if not error.retryable or no_clock_progress:
                raise
            poll_delay = _MAXIMUM_POLL_SECONDS
            continue
        if arguments.work_type == "manager_operation":
            work = manager_work_reference(result)
        else:
            work = application_work_reference(result)
        # Long stages often keep the same progress for several seconds.
        # Back off within the wait budget, resetting when any work hint changes.
        base_delay = _poll_delay_seconds(work)
        poll_delay = (
            min(_MAXIMUM_POLL_SECONDS, max(base_delay, poll_delay * 2.0))
            if work == previous_work
            else base_delay
        )
        if _work_is_terminal(work):
            break
        if no_clock_progress:
            break

    result = dict(result)
    if (
        arguments.work_type == "manager_operation"
        and work.state == "succeeded"
        and getattr(runtime, "application", None) is not None
    ):
        from .e2e import _safe_tts_service

        try:
            catalogue = runtime.require_application().tts_catalog()
            result["tts_catalogue_refresh"] = {
                "status": "inspected",
                "services": [
                    _safe_tts_service(item)
                    for item in catalogue.get("services", [])
                    if item.get("id") == "audio_cpp"
                ],
            }
        except PandratorMcpError:
            # An app restart must not hide the successful durable operation.
            result["tts_catalogue_refresh"] = {
                "status": "application_unavailable",
                "retry_tool": "pandrator_get_tts_catalog",
            }
    receipt = wait_receipt(
        requested=requested_seconds,
        effective=effective_seconds,
        terminal=_work_is_terminal(work),
    )
    result.update(receipt)
    if arguments.include_events:
        if arguments.work_type == "manager_operation":
            result["events"] = manager_task_log(runtime.manager.operation_tasks(arguments.work_id))
        else:
            assert application is not None
            result["events"] = brief_events(
                application.get_work_events(
                    arguments.work_id, limit=arguments.event_limit, newest=True
                )
            )
    next_actions: list[NextAction] = []
    if not _work_is_terminal(work):
        next_actions.append(
            follow_work(
                arguments.work_id,
                work_type=arguments.work_type,
                wait_seconds=bounded_suggestion(runtime, arguments.wait_seconds),
                reason="Continue monitoring this durable work item until terminal.",
            )
        )
    elif arguments.work_type == "job":
        next_actions.extend(after_work(result, work.state))
    admission_marker = result.get("result_summary")
    if (
        arguments.work_type == "job"
        and work.state == "succeeded"
        and result.get("kind") == "generation.admit"
        and isinstance(admission_marker, dict)
    ):
        child_job_id = admission_marker.get("job_id")
        generation_run_id = admission_marker.get("generation_run_id")
        if (
            isinstance(child_job_id, str)
            and child_job_id
            and isinstance(generation_run_id, str)
            and generation_run_id
        ):
            result["generation_run_id"] = generation_run_id
            assert application is not None
            try:
                child_result = application.get_work(child_job_id)
            except PandratorMcpError:
                child_result = None
            if isinstance(child_result, dict):
                followup_work = application_work_reference(child_result)
                result["followup_work"] = followup_work.model_dump(mode="json")
            else:
                followup_work = application_work_reference(
                    {
                        **admission_marker,
                        "job_id": child_job_id,
                        "poll_after_ms": 1_000,
                    }
                )
                result["followup_work"] = followup_work.model_dump(mode="json")
                result["followup_work_lookup_pending"] = True
            next_actions.append(
                follow_work(
                    child_job_id,
                    wait_seconds=wait_ceiling(runtime),
                    reason="Continue monitoring this durable work item until terminal.",
                )
            )
    return ToolOutcome(
        result=result,
        work=work,
        next_actions=next_actions,
    )


def brief_events(page: dict[str, Any]) -> dict[str, Any]:
    """The log as somebody reads it: when, what, and what was said.

    Which project or run a line belongs to stands where it changes. A traceback is left
    out: the full log has it.
    """

    lines: list[dict[str, Any]] = []
    known: dict[str, Any] = {}
    traces = 0
    for event in page.get("items") or []:
        data = event.get("data") or {}
        traces += bool(data.get("trace"))
        said = {
            key: value
            for key, value in data.items()
            if key not in _LEFT_OUT_OF_A_LOG
            and value not in (None, "")
            and (key, value) != ("level", "INFO")
            and (key in _ON_EVERY_LINE or known.get(key) != value)
        }
        known |= data
        lines.append(
            {
                "at": str(event.get("created_at") or "")[:19],
                "event": event.get("event_type"),
                **said,
            }
        )
    return {
        **{key: value for key, value in page.items() if key != "items"},
        "items": lines,
        **({"tracebacks_left_out": traces} if traces else {}),
    }


def get_work_log(
    runtime: McpRuntime,
    arguments: GetWorkLogInput,
) -> dict[str, Any]:
    if arguments.work_type == "manager_operation":
        return manager_task_log(runtime.manager.operation_tasks(arguments.work_id))
    events = runtime.require_application().get_work_events(
        arguments.work_id,
        after=arguments.after,
        limit=arguments.limit,
    )
    return events if arguments.full else brief_events(events)


def cancel_work(
    runtime: McpRuntime,
    arguments: CancelWorkInput,
) -> ToolOutcome:
    if arguments.work_type == "manager_operation":
        result = runtime.manager.cancel_operation(
            arguments.work_id,
            idempotency_key=arguments.idempotency_key,
        )
        work = manager_work_reference(
            {
                "id": arguments.work_id,
                "state": "running",
                "progress": 0.0,
            }
        )
        return ToolOutcome(
            result={
                "schema_version": "1",
                "type": "manager_operation",
                "id": arguments.work_id,
                "cancellation_requested": (
                    result.get("status") == "cancellation_requested"
                    or bool(result.get("cancellation_requested"))
                ),
            },
            work=work,
            next_actions=[
                follow_work(
                    work.id,
                    work_type="manager_operation",
                    reason="Confirm the durable Manager cancellation state and task boundary.",
                )
            ],
        )
    result = runtime.require_application().cancel_work(
        arguments.work_id,
        idempotency_key=arguments.idempotency_key,
    )
    work = application_work_reference(result)
    return ToolOutcome(
        result=result,
        work=work,
        next_actions=[
            follow_work(work.id, reason="Confirm the durable cancellation state and event.")
        ],
    )
