"""Strict MCP arguments for audiobook setup and speech-plan preview."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import ConfigDict, Field, field_validator, model_validator

from .common import IDEMPOTENCY_KEY_PATTERN, ToolInput

_SESSION_ID = Field(min_length=1, max_length=80)
_IDENTIFIER = Field(min_length=1, max_length=128)
_IDEMPOTENCY_KEY = Field(
    min_length=8,
    max_length=200,
    pattern=IDEMPOTENCY_KEY_PATTERN,
)


def _trim_nonblank(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    normalized = value.strip()
    if not normalized:
        raise ValueError("This value may not be blank.")
    return normalized


def _hide_signature_default(schema: dict[str, Any]) -> None:
    schema.pop("default", None)


class PreviewSpeechSegmentInput(ToolInput):
    session_id: str = _SESSION_ID
    revision_id: str = _IDENTIFIER
    segment_id: str = _IDENTIFIER
    generation_run_id: str | None = Field(default=None, min_length=1, max_length=128)
    include_request: bool = False

    @field_validator("session_id", "revision_id", "segment_id", "generation_run_id", mode="before")
    @classmethod
    def trim_identifiers(cls, value: Any) -> Any:
        return _trim_nonblank(value) if value is not None else value


class SpeechSelectionDeliveryInput(ToolInput):
    model_config = ConfigDict(extra="forbid", strict=True)

    instruction: str | None = Field(default=None, max_length=1200)
    emotion: str | None = Field(default=None, max_length=80)
    emotion_intensity: float | None = Field(default=None, ge=0, le=2, allow_inf_nan=False)
    pace: Literal["", "natural", "slower", "brisk"] | None = None
    cadence: Literal["", "continuing", "concluding", "questioning", "contrast"] | None = None
    emphasis: Literal["", "light", "moderate", "strong"] | None = None


class SpeechSelectionVocalEventInput(ToolInput):
    model_config = ConfigDict(extra="forbid", strict=True)

    kind: Literal[
        "pause",
        "laugh",
        "chuckle",
        "sigh",
        "inhale",
        "exhale",
        "cough",
        "gasp",
        "clear_throat",
    ]
    position: Literal["before", "after"] = "before"
    duration_ms: int | None = Field(default=None, ge=50, le=5000)

    @model_validator(mode="after")
    def duration_is_pause_only(self):
        if self.duration_ms is not None and self.kind != "pause":
            raise ValueError("Only a pause can request a duration.")
        return self


class SpeechSelectionContextInput(ToolInput):
    model_config = ConfigDict(extra="forbid", strict=True)

    session_id: str = _SESSION_ID
    revision_id: str = _IDENTIFIER
    segment_id: str = _IDENTIFIER
    expected_segment_revision: int = Field(ge=1)
    start: int = Field(ge=0)
    end: int = Field(ge=0)

    @model_validator(mode="after")
    def validate_selection(self):
        if self.end < self.start:
            raise ValueError("The selected speech range cannot be reversed.")
        return self


AUDIOBOOK_INPUT_MODELS = (
    PreviewSpeechSegmentInput,
    SpeechSelectionContextInput,
)


__all__ = [
    "AUDIOBOOK_INPUT_MODELS",
    "PreviewSpeechSegmentInput",
    "SpeechSelectionContextInput",
    "SpeechSelectionVocalEventInput",
    "SpeechSelectionDeliveryInput",
]
