"""Read-only provider, artifact, and voice-catalog arguments."""

from __future__ import annotations

from pydantic import Field

from .common import ToolInput
from .voice_lifecycle import VoiceCatalogInput

MAX_ARTIFACT_LIST_OFFSET = 1_000_000


class ListArtifactsInput(ToolInput):
    session_id: str | None = Field(default=None, max_length=80)
    kind: str | None = Field(default=None, max_length=80)
    role: str | None = Field(default=None, max_length=120)
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=MAX_ARTIFACT_LIST_OFFSET)


class ProviderStatusInput(ToolInput):
    include_disabled: bool = True
    workspace_id: str | None = Field(default=None, min_length=1, max_length=80, strict=True)


__all__ = [
    "MAX_ARTIFACT_LIST_OFFSET",
    "ListArtifactsInput",
    "ProviderStatusInput",
    "VoiceCatalogInput",
]
