"""Session settings native registrations using the shared request guard."""

from __future__ import annotations

from collections.abc import Callable
from typing import Annotated, Any, Literal

from pydantic import Field

from ..context import McpRuntime
from ..schemas import (
    GetSessionSettingsInput,
    PatchSessionSettingsInput,
)
from ..schemas.common import IdempotencyKey
from ..tools import (
    get_session_settings,
    patch_session_settings,
)


def register_session_settings_read_tools(
    server: Any,
    runtime: McpRuntime,
    _call_with_input_factory: Callable[..., dict[str, Any]],
    *,
    read_only: Any,
) -> None:
    @server.tool(
        name="pandrator_get_session_settings",
        title="Inspect effective Pandrator session settings",
        annotations=read_only,
    )
    def session_settings_get_tool(
        session_id: str,
        section: Literal[
            "text",
            "stt",
            "subtitles",
            "correction",
            "translation",
            "tts",
            "audio",
            "rvc",
            "source_cleaning",
            "output",
        ],
    ) -> dict[str, Any]:
        """Inspect one settings section, its effective values, where each key came
        from, and its revision."""

        return _call_with_input_factory(
            get_session_settings,
            runtime,
            lambda: GetSessionSettingsInput(
                session_id=session_id,
                section=section,
            ),
        )


def register_session_settings_write_tools(
    server: Any,
    runtime: McpRuntime,
    _call_with_input_factory: Callable[..., dict[str, Any]],
    *,
    write_action: Any,
) -> None:
    @server.tool(
        name="pandrator_patch_session_settings",
        title="Change the settings of one section of a project",
        annotations=write_action,
    )
    def session_settings_patch_tool(
        session_id: str,
        section: Literal[
            "text",
            "stt",
            "subtitles",
            "correction",
            "translation",
            "tts",
            "audio",
            "rvc",
            "source_cleaning",
            "output",
        ],
        expected_revision: Annotated[int, Field(ge=0)],
        value: dict[str, Any],
        idempotency_key: IdempotencyKey,
        replace: Annotated[
            bool,
            Field(description="true replaces the section's whole override: what is left out goes."),
        ] = False,
    ) -> dict[str, Any]:
        """Merge the given fields into the section's own settings and keep the rest.

        A nested value replaces its whole field, and null is a value like any other.
        """

        return _call_with_input_factory(
            patch_session_settings,
            runtime,
            lambda: PatchSessionSettingsInput(
                session_id=session_id,
                section=section,
                expected_revision=expected_revision,
                value=value,
                replace=replace,
                idempotency_key=idempotency_key,
            ),
        )
