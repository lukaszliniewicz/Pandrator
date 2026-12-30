"""One MCP tool for the cleaned text's left-out list and putting passages back."""

from __future__ import annotations

from collections.abc import Callable
from typing import Annotated, Any, Literal

from pydantic import Field

from ..context import McpRuntime
from ..native_text import NativeNullableString
from ..schemas.common import IDEMPOTENCY_KEY_PATTERN
from ..schemas.source_left_out import SourceLeftOutInput
from ..tools.source_left_out import source_left_out


def register_source_left_out_tools(
    server: Any,
    runtime: McpRuntime,
    call: Callable[..., dict[str, Any]],
    *,
    read_only: Any,
    write_action: Any,
) -> None:
    @server.tool(
        name="pandrator_source_left_out",
        title="List left-out passages or put one back",
        annotations=write_action,
    )
    def source_left_out_tool(
        action: Literal["list", "put_back", "take_back"],
        session_id: str,
        artifact_id: str,
        entry_ids: Annotated[list[str], Field(max_length=500)] | None = None,
        reason: NativeNullableString = None,
        offset: Annotated[int, Field(ge=0)] = 0,
        limit: Annotated[int, Field(ge=1, le=500)] = 100,
        expected_clean_text_artifact_id: NativeNullableString = None,
        expected_content_hash: NativeNullableString = None,
        idempotency_key: Annotated[
            NativeNullableString, Field(min_length=8, max_length=200, pattern=IDEMPOTENCY_KEY_PATTERN)
        ] = None,
    ) -> dict[str, Any]:
        """List passages cleaning left out of a book, grouped by reason, or put passages back by ID or a whole reason. Putting back makes a new cleaned text; it starts no job."""
        return call(
            source_left_out,
            runtime,
            SourceLeftOutInput,
            {
                key: value
                for key, value in locals().items()
                if key in SourceLeftOutInput.model_fields and value is not None
            },
        )
