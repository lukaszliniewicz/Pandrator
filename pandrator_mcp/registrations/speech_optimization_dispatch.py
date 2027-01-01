"""Speech-optimization dispatch registrations borrow the adapter's validation guard."""

from __future__ import annotations

from collections.abc import Callable
from typing import Annotated, Any, Literal

from pydantic import Field

from ..context import McpRuntime
from ..schemas.common import IdempotencyKey
from ..schemas.delegation import DelegationContextCapsuleInput, DelegationContextDeltaInput
from ..schemas.speech_optimization_dispatch import (
    CreateSpeechOptimizationDispatchRunInput,
    SpeechOptimizationDispatchResultInput,
    SubmitSpeechOptimizationDispatchBatchInput,
)
from ..tools.speech_optimization_dispatch import (
    create_speech_optimization_dispatch_run,
    submit_speech_optimization_dispatch_batch,
)


def register_speech_optimization_dispatch_tools(
    server: Any,
    runtime: McpRuntime,
    _call_with_validated_input: Callable[..., dict[str, Any]],
    *,
    write_action: Any,
) -> None:
    """Register speech-optimization dispatch tools at their existing inventory position."""

    @server.tool(
        name="pandrator_create_speech_optimization_dispatch_run",
        title="Create a passive speech-optimization run",
        annotations=write_action,
    )
    def speech_optimization_dispatch_create_tool(
        session_id: str,
        idempotency_key: IdempotencyKey,
        source_artifact_id: Annotated[
            str | None,
            Field(min_length=1, max_length=80),
        ] = None,
        language: Annotated[
            str | None,
            Field(min_length=1, max_length=40),
        ] = None,
        voice_language: Annotated[
            str | None,
            Field(min_length=1, max_length=40),
        ] = None,
        tts_service: Annotated[
            str | None,
            Field(min_length=1, max_length=80),
        ] = None,
        instructions: Annotated[str, Field(max_length=16_000)] = "",
        char_limit: Annotated[int, Field(ge=1, le=1_000_000)] = 20_000,
        max_units_per_batch: Annotated[int, Field(ge=1, le=500)] = 100,
        context_before: Annotated[int, Field(ge=0, le=20)] = 4,
        context_after: Annotated[int, Field(ge=0, le=20)] = 2,
        include_timing: bool = True,
        annotation_mode: Literal["off", "dialogue", "speakers"] = "off",
        annotation_only: bool = False,
        execution_mode: Literal["serial", "parallel"] = "serial",
        max_parallel_batches: Annotated[int, Field(ge=1, le=8)] = 1,
        context_capsule: DelegationContextCapsuleInput | None = None,
    ) -> dict[str, Any]:
        """Queue serial or bounded-parallel speech-text batches for this MCP model."""

        return _call_with_validated_input(
            create_speech_optimization_dispatch_run,
            runtime,
            CreateSpeechOptimizationDispatchRunInput,
            {
                key: value
                for key, value in locals().items()
                if key in CreateSpeechOptimizationDispatchRunInput.model_fields
                and value is not None
            },
        )

    @server.tool(
        name="pandrator_submit_speech_optimization_dispatch_batch",
        title="Submit a passive speech-text batch",
        annotations=write_action,
    )
    def speech_optimization_dispatch_submit_tool(
        batch_id: str,
        lease_token: Annotated[str, Field(min_length=1, max_length=160)],
        result: SpeechOptimizationDispatchResultInput,
        idempotency_key: IdempotencyKey,
        character_proposals: list[dict[str, Any]] | None = None,
        context_delta: DelegationContextDeltaInput | None = None,
    ) -> dict[str, Any]:
        """Return every unit exactly once so Pandrator can materialize the revision."""

        return _call_with_validated_input(
            submit_speech_optimization_dispatch_batch,
            runtime,
            SubmitSpeechOptimizationDispatchBatchInput,
            {
                "batch_id": batch_id,
                "lease_token": lease_token,
                "result": result,
                "character_proposals": character_proposals or [],
                "context_delta": context_delta or DelegationContextDeltaInput(),
                "idempotency_key": idempotency_key,
            },
        )
