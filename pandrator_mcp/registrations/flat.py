"""Register a tool whose arguments are the fields of its input model.

The protocol library reads a tool's schema from a Python signature. This writes that
signature from the model the call is checked with, so that a field, its limits and its
description stand in one place.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field

from ..context import McpRuntime


def register_flat_tool(
    server: Any,
    runtime: McpRuntime,
    validated_call: Callable[..., dict[str, Any]],
    *,
    model: type[BaseModel],
    handler: Callable[..., Any],
    name: str,
    title: str,
    description: str,
    annotations: Any,
    response: Callable[[dict[str, Any], str], Any] | None = None,
) -> None:
    """``response`` adds response_mode, for tools whose answers are large."""

    # A list or an object that is empty by default may be left out, or be null.
    empty_by_default = {
        field_name
        for field_name, field in model.model_fields.items()
        if field.default_factory is not None
    }

    def invoke(**values: Any) -> Any:
        mode = values.pop("response_mode", "standard")
        envelope = validated_call(
            handler,
            runtime,
            model,
            {
                key: value
                for key, value in values.items()
                if not (value is None and key in empty_by_default)
            },
        )
        return envelope if response is None else response(envelope, mode)

    parameters: list[inspect.Parameter] = []
    types: dict[str, Any] = {"return": dict[str, Any]}

    def add(field_name: str, annotation: Any, default: Any) -> None:
        types[field_name] = annotation
        parameters.append(
            inspect.Parameter(
                field_name, inspect.Parameter.KEYWORD_ONLY, annotation=annotation, default=default
            )
        )

    for field_name, field in model.model_fields.items():
        annotation: Any = field.annotation
        if field_name in empty_by_default:
            add(
                field_name,
                Annotated[annotation | None, Field(description=field.description)],
                None,
            )
        else:
            add(
                field_name,
                Annotated[annotation, field],
                inspect.Parameter.empty if field.is_required() else field.default,
            )
    if response is not None:
        add("response_mode", Literal["standard", "structured"], "standard")

    invoke.__name__ = name
    invoke.__doc__ = description
    invoke.__annotations__ = types
    invoke.__signature__ = inspect.Signature(parameters, return_annotation=dict[str, Any])
    server.tool(name=name, title=title, annotations=annotations)(invoke)
