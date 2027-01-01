"""One claim, one lease, one look, one list and one end for every kind of batch work.

The kinds differ in what a run is made from and in the form of a result, so creating
and submitting stay apart. What is here takes the same arguments for each of them.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from pydantic import Field

from ..context import McpRuntime
from ..errors import PandratorMcpError
from ..schemas import dispatch, media_edit_dispatch, performance, workflow_controls
from ..schemas import source_cleaning_dispatch as cleaning
from ..schemas import speech_optimization_dispatch as speech
from ..schemas.common import IdempotencyKey
from ..tools import dispatch as subtitle_tools
from ..tools import media_edit_dispatch as recording_tools
from ..tools import source_cleaning_dispatch as cleaning_tools
from ..tools import speech_optimization_dispatch as speech_tools
from ..tools import workflow_controls as control_tools
from ..tools.performance import performance_action

RunKind = Literal["subtitles", "source_cleaning", "speech_optimization", "media_edit"]
BatchKind = Literal[
    "subtitles", "source_cleaning", "speech_optimization", "media_edit", "performance"
]
Step = tuple[Callable[..., Any], type[Any]]


@dataclass(frozen=True, slots=True)
class _Kind:
    claim: Step
    renew: Step
    release: Step
    get: Step | None = None
    list: Step | None = None
    terminate: Step | None = None


def _performance(action: str) -> Callable[..., Any]:
    return lambda runtime, arguments: performance_action(runtime, action, arguments)


KINDS: dict[str, _Kind] = {
    "subtitles": _Kind(
        claim=(subtitle_tools.claim_dispatch_batch, dispatch.ClaimDispatchBatchInput),
        renew=(subtitle_tools.renew_dispatch_batch, dispatch.RenewDispatchBatchInput),
        release=(subtitle_tools.release_dispatch_batch, dispatch.ReleaseDispatchBatchInput),
        get=(subtitle_tools.get_dispatch_run, dispatch.GetDispatchRunInput),
        list=(subtitle_tools.list_dispatch_runs, dispatch.ListDispatchRunsInput),
        terminate=(
            control_tools.terminate_dispatch_run,
            workflow_controls.TerminateDispatchRunInput,
        ),
    ),
    "source_cleaning": _Kind(
        claim=(
            cleaning_tools.claim_source_cleaning_dispatch_batch,
            cleaning.ClaimSourceCleaningDispatchBatchInput,
        ),
        renew=(
            cleaning_tools.renew_source_cleaning_dispatch_batch,
            cleaning.RenewSourceCleaningDispatchBatchInput,
        ),
        release=(
            cleaning_tools.release_source_cleaning_dispatch_batch,
            cleaning.ReleaseSourceCleaningDispatchBatchInput,
        ),
        get=(
            cleaning_tools.get_source_cleaning_dispatch_run,
            cleaning.GetSourceCleaningDispatchRunInput,
        ),
        list=(
            cleaning_tools.list_source_cleaning_dispatch_runs,
            cleaning.ListSourceCleaningDispatchRunsInput,
        ),
        terminate=(
            control_tools.terminate_source_cleaning_dispatch_run,
            workflow_controls.TerminateSourceCleaningDispatchRunInput,
        ),
    ),
    "speech_optimization": _Kind(
        claim=(
            speech_tools.claim_speech_optimization_dispatch_batch,
            speech.ClaimSpeechOptimizationDispatchBatchInput,
        ),
        renew=(
            speech_tools.renew_speech_optimization_dispatch_batch,
            speech.RenewSpeechOptimizationDispatchBatchInput,
        ),
        release=(
            speech_tools.release_speech_optimization_dispatch_batch,
            speech.ReleaseSpeechOptimizationDispatchBatchInput,
        ),
        get=(
            speech_tools.get_speech_optimization_dispatch_run,
            speech.GetSpeechOptimizationDispatchRunInput,
        ),
        list=(
            speech_tools.list_speech_optimization_dispatch_runs,
            speech.ListSpeechOptimizationDispatchRunsInput,
        ),
        terminate=(
            control_tools.terminate_speech_optimization_dispatch_run,
            workflow_controls.TerminateSpeechOptimizationDispatchRunInput,
        ),
    ),
    "media_edit": _Kind(
        claim=(
            recording_tools.claim_media_edit_dispatch_batch,
            media_edit_dispatch.ClaimMediaEditDispatchBatchInput,
        ),
        renew=(
            recording_tools.renew_media_edit_dispatch_batch,
            media_edit_dispatch.RenewMediaEditDispatchBatchInput,
        ),
        release=(
            recording_tools.release_media_edit_dispatch_batch,
            media_edit_dispatch.ReleaseMediaEditDispatchBatchInput,
        ),
        get=(
            recording_tools.get_media_edit_dispatch_run,
            media_edit_dispatch.GetMediaEditDispatchRunInput,
        ),
        list=(
            recording_tools.list_media_edit_dispatch_runs,
            media_edit_dispatch.ListMediaEditDispatchRunsInput,
        ),
        terminate=(
            control_tools.terminate_media_edit_dispatch_run,
            workflow_controls.TerminateMediaEditDispatchRunInput,
        ),
    ),
    # Speech directions: the plan is the run, and its address needs the project.
    "performance": _Kind(
        claim=(_performance("claim"), performance.ClaimPerformanceBatchInput),
        renew=(_performance("renew"), performance.RenewPerformanceBatchInput),
        release=(_performance("release"), performance.ReleasePerformanceBatchInput),
    ),
}

_KIND_OF_RUN = Field(
    description=(
        "What the run works on: subtitles (correction and translation), source_cleaning "
        "(PDF, EPUB), speech_optimization (text for speaking) or media_edit (cuts)."
    )
)
_KIND_OF_BATCH = Field(
    description=(
        "What the run works on: subtitles (correction and translation), source_cleaning "
        "(PDF, EPUB), speech_optimization (text for speaking), media_edit (cuts) or "
        "performance (speech directions)."
    )
)
_LeaseToken = Annotated[str, Field(min_length=1, max_length=160)]
_LeaseSeconds = Annotated[int, Field(ge=30, le=3_600)]


def register_shared_dispatch_tools(
    server: Any,
    runtime: McpRuntime,
    _call_with_validated_input: Callable[..., dict[str, Any]],
    _response: Callable[..., Any],
    *,
    read_only: Any,
    write_action: Any,
) -> None:
    """Register what claiming, holding, reading and ending have in common."""

    def call(kind: str, step: str, values: dict[str, Any]) -> dict[str, Any]:
        chosen: Step = getattr(KINDS[kind], step)
        handler, model = chosen
        if kind == "performance":
            values = {**values, "plan_id": values["run_id"]}

        def named(current: McpRuntime, arguments: Any) -> Any:
            try:
                return handler(current, arguments)
            except PandratorMcpError as error:
                # The run may well exist, only not among those of this kind.
                if error.code == "not_found":
                    error.details = {**(error.details or {}), "kind": kind}
                raise

        return _call_with_validated_input(
            named,
            runtime,
            model,
            {
                key: value
                for key, value in values.items()
                if key in model.model_fields and value is not None
            },
        )

    @server.tool(
        name="pandrator_list_dispatch_runs",
        title="List the runs of batch work in a project",
        annotations=read_only,
    )
    def dispatch_list_tool(
        session_id: str,
        kind: Annotated[RunKind, _KIND_OF_RUN] = "subtitles",
        limit: Annotated[int, Field(ge=1, le=100)] = 50,
    ) -> dict[str, Any]:
        """List a project's runs of one kind with their progress; texts come with a claim."""

        return call(kind, "list", {"session_id": session_id, "limit": limit})

    @server.tool(
        name="pandrator_get_dispatch_run",
        title="Inspect a run of batch work",
        annotations=read_only,
    )
    def dispatch_get_tool(
        run_id: str, kind: Annotated[RunKind, _KIND_OF_RUN] = "subtitles"
    ) -> dict[str, Any]:
        """See how far a run is and what it has made, without the texts of its batches."""

        return call(kind, "get", {"run_id": run_id})

    @server.tool(
        name="pandrator_claim_dispatch_batch",
        title="Claim the next batch of a run",
        annotations=write_action,
    )
    def dispatch_claim_tool(
        run_id: Annotated[
            str, Field(description="The run; for performance the ID of the speech direction plan.")
        ],
        idempotency_key: IdempotencyKey,
        kind: Annotated[BatchKind, _KIND_OF_BATCH] = "subtitles",
        session_id: Annotated[
            str | None, Field(max_length=80, description="Needed for performance only.")
        ] = None,
        lease_seconds: _LeaseSeconds = 900,
        packet_format: Annotated[
            Literal["standard", "compact"],
            Field(description="compact names each column once; source_cleaning has one form."),
        ] = "compact",
        known_manifest_hash: Annotated[
            str | None,
            Field(
                pattern=r"^[a-f0-9]{64}$",
                description="The manifest you still have; the packet then leaves it out.",
            ),
        ] = None,
        response_mode: Literal["standard", "structured"] = "standard",
    ) -> dict[str, Any]:
        """Take the next batch to work on: its text, the rules, and a lease. Then submit it with the tool that next_actions names."""

        envelope = call(
            kind,
            "claim",
            {
                "run_id": run_id,
                "session_id": session_id,
                "idempotency_key": idempotency_key,
                "lease_seconds": lease_seconds,
                "packet_format": packet_format,
                "known_manifest_hash": known_manifest_hash,
            },
        )
        return _response(envelope, response_mode)

    @server.tool(
        name="pandrator_update_dispatch_lease",
        title="Keep or give back a claimed batch",
        annotations=write_action,
    )
    def dispatch_lease_tool(
        action: Literal["renew", "release"],
        batch_id: str,
        lease_token: _LeaseToken,
        idempotency_key: IdempotencyKey,
        kind: Annotated[BatchKind, _KIND_OF_BATCH] = "subtitles",
        lease_seconds: Annotated[
            _LeaseSeconds, Field(description="For renew: how long from now.")
        ] = 900,
        run_id: Annotated[
            str | None,
            Field(description="Needed for performance only: the ID of the speech direction plan."),
        ] = None,
        session_id: Annotated[
            str | None, Field(max_length=80, description="Needed for performance only.")
        ] = None,
    ) -> dict[str, Any]:
        """Renew the lease of a batch that takes longer, or release a batch you will not finish so that it can be claimed again."""

        return call(
            kind,
            action,
            {
                "batch_id": batch_id,
                "lease_token": lease_token,
                "idempotency_key": idempotency_key,
                "lease_seconds": lease_seconds,
                "run_id": run_id,
                "session_id": session_id,
            },
        )

    @server.tool(
        name="pandrator_terminate_dispatch_run",
        title="End a run of batch work",
        annotations=write_action,
    )
    def dispatch_terminate_tool(
        run_id: str,
        idempotency_key: IdempotencyKey,
        kind: Annotated[RunKind, _KIND_OF_RUN] = "subtitles",
        action: Literal["cancelled", "superseded"] = "cancelled",
        reason: str | None = None,
        expected_status: Annotated[
            str | None,
            Field(description="The status you saw. Required for subtitles; it guards the others."),
        ] = None,
        replacement_run_id: Annotated[
            str | None, Field(description="For superseded: the run that takes its place.")
        ] = None,
    ) -> dict[str, Any]:
        """End an open run and free its claimed batches. Accepted work is kept. Retry with the same key."""

        return call(
            kind,
            "terminate",
            {
                "run_id": run_id,
                "idempotency_key": idempotency_key,
                # The other kinds take it for granted, and an older Pandrator does not know it.
                "action": action if kind == "subtitles" or action != "cancelled" else None,
                # The runs of subtitles ask for one, the others fill it in themselves.
                "reason": reason or (f"{action.capitalize()}." if kind == "subtitles" else None),
                "expected_status": expected_status,
                "replacement_run_id": replacement_run_id,
            },
        )
