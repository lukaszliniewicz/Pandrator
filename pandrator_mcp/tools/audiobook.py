"""Portable MCP tools that read a speech plan: a selection, or one segment compiled."""

from __future__ import annotations

from ..context import McpRuntime
from ..registrations.flat import register_flat_tool
from ..results import ToolOutcome
from ..schemas.audiobook import (
    PreviewSpeechSegmentInput,
    SpeechSelectionContextInput,
)


def preview_speech_segment(
    runtime: McpRuntime,
    arguments: PreviewSpeechSegmentInput,
) -> ToolOutcome:
    """Compile current or frozen speech directions without creating audio."""

    return ToolOutcome(
        result=runtime.require_application().preview_speech_segment(
            arguments.session_id,
            revision_id=arguments.revision_id,
            segment_id=arguments.segment_id,
            generation_run_id=arguments.generation_run_id,
            include_request=arguments.include_request,
        )
    )


def get_speech_selection_context(
    runtime: McpRuntime,
    arguments: SpeechSelectionContextInput,
) -> ToolOutcome:
    """Read selection metadata, editable XML, and the parser reference."""

    return ToolOutcome(
        result=runtime.require_application().get_speech_selection_context(
            arguments.session_id,
            body=arguments.model_dump(mode="json", exclude={"session_id"}),
        )
    )


def register_audiobook_tools(server, runtime: McpRuntime, validated_call, *, read_only) -> None:
    """Register flat, typed audiobook tools backed by HTTP client methods."""

    register_flat_tool(
        server,
        runtime,
        validated_call,
        model=SpeechSelectionContextInput,
        handler=get_speech_selection_context,
        name="pandrator_get_speech_selection_context",
        title="Inspect speech selection",
        description="Inspect a codepoint range or cursor (start=end), current speaker and delivery, capability feedback, editable XML and the allowed XML action reference without generating audio.",
        annotations=read_only,
    )
    register_flat_tool(
        server,
        runtime,
        validated_call,
        model=PreviewSpeechSegmentInput,
        handler=preview_speech_segment,
        name="pandrator_preview_speech_segment",
        title="Preview a speech-plan segment",
        description=(
            "Compile current or frozen casts and speech directions for one segment. "
            "This creates no performance plan and no audio; include_request opts "
            "into provider request details."
        ),
        annotations=read_only,
    )


__all__ = [
    "get_speech_selection_context",
    "preview_speech_segment",
    "register_audiobook_tools",
]
