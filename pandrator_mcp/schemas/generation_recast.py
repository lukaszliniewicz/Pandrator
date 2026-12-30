"""Portable, revision-fenced casting and audio-version requests."""

from pydantic import Field

from .common import IdempotencyKey, ToolInput


class PreviewRecastInput(ToolInput):
    session_id: str = Field(min_length=1, max_length=80)
    selector_keys: list[str] | None = Field(default=None, max_length=1000)
    speech_plan_revision_id: str | None = Field(default=None, min_length=1, max_length=80)
    force: bool = False
    include_missing: bool = False


class RecastVoicesInput(PreviewRecastInput):
    expected_selection_hash: str = Field(min_length=1, max_length=128)
    idempotency_key: IdempotencyKey


class PreviewUndoRecastInput(ToolInput):
    generation_run_id: str = Field(min_length=1, max_length=80)


class UndoRecastInput(PreviewUndoRecastInput):
    expected_selection_hash: str = Field(min_length=1, max_length=128)
    idempotency_key: IdempotencyKey


GENERATION_RECAST_INPUT_MODELS = (
    PreviewRecastInput,
    RecastVoicesInput,
    PreviewUndoRecastInput,
    UndoRecastInput,
)
