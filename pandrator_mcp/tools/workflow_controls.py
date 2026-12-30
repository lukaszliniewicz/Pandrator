"""Native durable workflow lifecycle adapters."""

from typing import Any

from ..context import McpRuntime
from ..schemas.workflow_controls import (
    GetDispatchPreviewInput,
    TerminateDispatchRunInput,
    TerminateMediaEditDispatchRunInput,
    TerminateSourceCleaningDispatchRunInput,
    TerminateSpeechOptimizationDispatchRunInput,
)


def terminate_dispatch_run(
    runtime: McpRuntime, arguments: TerminateDispatchRunInput
) -> dict[str, Any]:
    return runtime.require_application().terminate_dispatch_run(**arguments.model_dump())


def terminate_media_edit_dispatch_run(
    runtime: McpRuntime, arguments: TerminateMediaEditDispatchRunInput
) -> dict[str, Any]:
    return runtime.require_application().terminate_media_edit_dispatch_run(
        **arguments.model_dump(exclude_unset=True)
    )


def terminate_source_cleaning_dispatch_run(
    runtime: McpRuntime, arguments: TerminateSourceCleaningDispatchRunInput
) -> dict[str, Any]:
    return runtime.require_application().terminate_source_cleaning_dispatch_run(
        **arguments.model_dump(exclude_unset=True)
    )


def terminate_speech_optimization_dispatch_run(
    runtime: McpRuntime, arguments: TerminateSpeechOptimizationDispatchRunInput
) -> dict[str, Any]:
    return runtime.require_application().terminate_speech_optimization_dispatch_run(
        **arguments.model_dump(exclude_unset=True)
    )


def get_dispatch_preview(runtime: McpRuntime, arguments: GetDispatchPreviewInput) -> dict[str, Any]:
    return runtime.require_application().get_dispatch_preview(**arguments.model_dump())
