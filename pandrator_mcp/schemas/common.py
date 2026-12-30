"""Shared, strict schemas for model-visible MCP arguments and results."""

from __future__ import annotations

import re
from typing import Annotated, Any, Generic, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field

from ..errors import NextAction

# The one rule for a retry key; the application client holds requests to it too.
IDEMPOTENCY_KEY_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._:-]{7,199}$"
IDEMPOTENCY_KEY = re.compile(IDEMPOTENCY_KEY_PATTERN)
IdempotencyKey = Annotated[
    str, Field(min_length=8, max_length=200, pattern=IDEMPOTENCY_KEY_PATTERN)
]

# Names of settings and overrides that hold a path, a command, a secret or an
# address. No tool takes or repeats them.
_PRIVATE_SETTING_NAMES = frozenset(
    {
        "api_base",
        "api_key",
        "application_origin",
        "authorization",
        "base_url",
        "ca_bundle",
        "command",
        "connection",
        "credential",
        "credential_reference",
        "endpoint",
        "external_path",
        "host",
        "origin",
        "password",
        "path",
        "port",
        "private_key",
        "proxy",
        "proxy_origin",
        "qwen_aligner_cache_dir",
        "qwen_aligner_executable",
        "secret",
        "token",
        "url",
        "workspace",
    }
)
_PRIVATE_SETTING_ENDINGS = (
    "_api_key",
    "_command",
    "_credential",
    "_endpoint",
    "_origin",
    "_password",
    "_path",
    "_private_key",
    "_proxy",
    "_secret",
    "_token",
    "_url",
)


def is_private_setting_name(key: object) -> bool:
    name = str(key).strip().lower().replace("-", "_")
    # A saved speech endpoint is chosen by its ID in the catalogue, not by address.
    if name == "openai_audio_endpoint":
        return False
    return name in _PRIVATE_SETTING_NAMES or name.endswith(_PRIVATE_SETTING_ENDINGS)


class ToolInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class WarningMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str
    message: str


class WorkReference(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["job", "manager_operation", "automation"]
    id: str
    state: Literal[
        "queued",
        "running",
        "waiting",
        "succeeded",
        "failed",
        "cancelled",
    ]
    progress: float | None = Field(default=None, ge=0.0, le=1.0)
    detail: str | None = None
    cancellable: bool
    poll_after_ms: int = Field(ge=0, le=60_000)


T = TypeVar("T")


class ToolEnvelope(BaseModel, Generic[T]):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["1"] = "1"
    request_id: str
    result: T | None = None
    work: WorkReference | None = None
    warnings: list[WarningMessage] = Field(default_factory=list)
    next_actions: list[NextAction] = Field(default_factory=list)


JsonObject = dict[str, Any]
