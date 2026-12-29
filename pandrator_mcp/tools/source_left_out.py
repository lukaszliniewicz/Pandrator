"""List what cleaning left out of a book, and put a passage back."""

from __future__ import annotations

from typing import Any

from ..context import McpRuntime
from ..schemas.source_left_out import SourceLeftOutInput


def source_left_out(runtime: McpRuntime, arguments: SourceLeftOutInput) -> dict[str, Any]:
    application = runtime.require_application()
    if arguments.action == "list":
        return application.list_left_out(
            arguments.session_id,
            arguments.artifact_id,
            offset=arguments.offset,
            limit=arguments.limit,
            reason=arguments.reason,
        )
    return application.put_back_left_out(
        arguments.session_id,
        arguments.artifact_id,
        entry_ids=arguments.entry_ids or None,
        reason=arguments.reason,
        expected_clean_text_artifact_id=arguments.expected_clean_text_artifact_id,
        expected_content_hash=arguments.expected_content_hash,
        take_back=arguments.action == "take_back",
        idempotency_key=arguments.idempotency_key,
    )
