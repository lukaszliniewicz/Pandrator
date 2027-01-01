"""Reject undeclared native tool arguments before the SDK can discard them."""

from __future__ import annotations

import difflib
import uuid
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

from .errors import PandratorMcpError

if TYPE_CHECKING:
    from mcp.server.extension import Extension


def _nearest(field: str, accepted: list[str]) -> str:
    close = difflib.get_close_matches(field, accepted, n=1, cutoff=0.6)
    return f"; did you mean {close[0]}?" if close else ""


def _unknown_arguments(extra_fields: list[str], accepted: list[str]) -> PandratorMcpError:
    return PandratorMcpError(
        "validation_error",
        "The tool input is invalid.",
        details={
            "errors": [
                {
                    "type": "extra_forbidden",
                    "loc": [field],
                    "msg": "Extra inputs are not permitted" + _nearest(field, accepted),
                }
                for field in extra_fields
            ],
            "accepted_arguments": accepted,
        },
    )


def create_argument_validation_extension(
    tool_schema: Callable[[str], Mapping[str, Any] | None],
    check_arguments: Callable[[str, dict[str, Any]], PandratorMcpError | None],
    tool_failure: Callable[[PandratorMcpError, str], Exception],
    not_offered: Callable[[str], PandratorMcpError | None],
) -> Extension:
    """Borrow current registration schemas and the adapter's safe failure projection."""
    from mcp.server.context import CallNext, HandlerResult, ServerRequestContext
    from mcp.server.extension import Extension
    from mcp.types import CallToolRequestParams, CallToolResult, TextContent

    def refused(error: PandratorMcpError, prefix: str = "") -> CallToolResult:
        text = prefix + str(tool_failure(error, str(uuid.uuid4())))
        return CallToolResult(content=[TextContent(type="text", text=text)], is_error=True)

    class StrictToolArguments(Extension):
        identifier = "io.pandrator/strict-tool-arguments"

        async def intercept_tool_call(
            self,
            params: CallToolRequestParams,
            ctx: ServerRequestContext[Any, Any],
            call_next: CallNext,
        ) -> HandlerResult:
            schema = tool_schema(params.name)
            if schema is None and (missing := not_offered(params.name)) is not None:
                return refused(missing)
            if schema is not None:
                accepted = sorted(schema["properties"])
                arguments = params.arguments or {}
                # A folder of this computer is root_name everywhere; its old name
                # stays good. The handler reads these same arguments.
                if "root_name" in accepted and "root" in arguments and "root_name" not in arguments:
                    arguments["root_name"] = arguments.pop("root")
                # The lease of a batch says which run it belongs to.
                if "lease_token" in accepted and "run_id" not in accepted:
                    arguments.pop("run_id", None)
                extra_fields = sorted(arguments.keys() - schema["properties"].keys())
                error = (
                    _unknown_arguments(extra_fields, accepted)
                    if extra_fields
                    else check_arguments(params.name, arguments)
                )
                # A refused value reads as the tool's own refusals do; an unknown
                # argument never reached the tool and is the bare envelope.
                prefix = "" if extra_fields else f"Error executing tool {params.name}: "
                if error is not None:
                    # An interceptor is outside the SDK's ToolError catch. Return
                    # the same native failure channel without invoking the handler.
                    return refused(error, prefix)
            return await call_next(ctx)

    return StrictToolArguments()
