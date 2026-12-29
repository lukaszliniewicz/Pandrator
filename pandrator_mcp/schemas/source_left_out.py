"""List passages left out of a cleaned text, or put them back."""

from __future__ import annotations

from typing import Literal

from pydantic import Field, model_validator

from .common import ToolInput


class SourceLeftOutInput(ToolInput):
    action: Literal["list", "put_back", "take_back"]
    session_id: str = Field(min_length=1, max_length=80)
    artifact_id: str = Field(min_length=1, max_length=80)
    entry_ids: list[str] = Field(default_factory=list, max_length=500)
    reason: str | None = Field(default=None, max_length=80)
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=100, ge=1, le=500)
    expected_clean_text_artifact_id: str | None = Field(default=None, max_length=80)
    expected_content_hash: str | None = Field(default=None, max_length=256)
    idempotency_key: str | None = Field(default=None, min_length=8, max_length=200)

    @model_validator(mode="after")
    def validate_action(self) -> SourceLeftOutInput:
        if self.action != "list" and not self.entry_ids and not self.reason:
            raise ValueError("Choose passage IDs or a reason to put back or take back.")
        if self.action != "list" and not self.idempotency_key:
            raise ValueError("An idempotency_key is required when changing the left-out list.")
        return self
