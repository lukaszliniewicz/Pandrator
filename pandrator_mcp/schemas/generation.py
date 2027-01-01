"""Input schemas for fine-grained generation segments, takes, and assembly."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field, StrictInt, field_validator, model_validator

from .common import IdempotencyKey, ToolInput
from .generation_fields import GenerationSegmentField

# The longest manual pause an assistant can set after a block, in milliseconds.
MAX_SEGMENT_PAUSE_MS = 60_000
SEGMENT_PAUSE_DESCRIPTION = (
    "Manual pause after this block, in milliseconds (0-60000); it overrides the pause rules. "
    "Changed alone, it keeps the block, its speech-plan revision and its audio: the audio "
    "needs only re-assembly, and a reviewed speech plan reads as unreviewed until it is "
    "reviewed again."
)
CLEAR_SEGMENT_PAUSE_DESCRIPTION = (
    "Set true to clear this block's manual pause, so the pause rules apply again; only "
    "re-assembly follows for the audio. Leave silence_after_ms unset; null by itself keeps the existing value."
)


class ListGenerationSegmentsInput(ToolInput):
    session_id: str = Field(min_length=1, max_length=80)
    cursor: int = Field(default=0, ge=0)
    limit: int = Field(default=25, ge=1, le=200)
    generation_run_id: str | None = Field(default=None, max_length=80)
    plan_revision_id: str | None = Field(default=None, max_length=80)
    view: Literal["full", "compact", "provenance", "review"] = "compact"
    doubtful_only: bool = False
    fields: list[GenerationSegmentField] | None = Field(default=None, min_length=1, max_length=40)
    segment_ids: list[str] | None = Field(default=None, min_length=1, max_length=100)
    end_ordinal: int | None = Field(default=None, ge=0)
    around_ordinal: int | None = Field(default=None, ge=0)
    source_cue_id: str | None = Field(default=None, min_length=1, max_length=80)
    radius: int = Field(default=2, ge=0, le=25)
    audio_version_side: Literal["before", "after"] = "after"
    operation: Literal["summary", "full"] = "summary"
    search: str | None = Field(default=None, min_length=1, max_length=1000, pattern=r"\S")
    match_case: bool = False
    whole_word: bool = False
    text_field: Literal["text", "spoken"] = "text"

    @model_validator(mode="after")
    def validate_projection(self):
        # Only the review view pages by more than 100; another view gets a page
        # of 100 and the cursor of the next one.
        if self.view != "review":
            self.limit = min(self.limit, 100)
        if self.view != "review" and self.doubtful_only:
            raise ValueError("doubtful_only needs view=review.")
        if self.search is None and (
            self.match_case or self.whole_word or self.text_field != "text"
        ):
            raise ValueError("match_case, whole_word and text_field belong to search.")
        if self.view == "review" and self.fields is not None:
            raise ValueError("The review view has its own fields; leave out fields.")
        if self.fields is not None and len(set(self.fields)) != len(self.fields):
            raise ValueError("Projection fields must be unique.")
        if self.segment_ids is not None:
            if len(set(self.segment_ids)) != len(self.segment_ids):
                raise ValueError("segment_ids must be unique.")
            if any(not value or len(value) > 80 for value in self.segment_ids):
                raise ValueError("Each segment ID must contain 1–80 characters.")
            if self.around_ordinal is not None or self.source_cue_id is not None:
                raise ValueError("segment_ids cannot be combined with a neighbourhood selector.")
        return self


class GenerationSegmentChangesInput(ToolInput):
    text: str | None = Field(
        default=None,
        min_length=1,
        max_length=2000,
        pattern=r"\S",
    )
    optimized_text: str | None = Field(default=None, max_length=2000)
    removed: bool | None = None
    voice_id: str | None = Field(default=None, max_length=100)
    voice: str | None = Field(default=None, max_length=100)
    language: str | None = Field(default=None, max_length=20)
    silence_after_ms: int | None = Field(
        default=None, ge=0, le=MAX_SEGMENT_PAUSE_MS, description=SEGMENT_PAUSE_DESCRIPTION
    )

    @field_validator("text")
    @classmethod
    def validate_nonblank_text(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("text must not be blank.")
        return value


class UpdateGenerationSegmentInput(GenerationSegmentChangesInput):
    session_id: str = Field(min_length=1, max_length=80)
    segment_id: str = Field(min_length=1, max_length=80)
    expected_revision: int = Field(ge=0)
    idempotency_key: IdempotencyKey
    clear_voice_override: bool = Field(
        default=False,
        description="Set true to inherit the project voice. Leave voice and voice_id unset; null by itself keeps the existing value.",
    )
    clear_silence_after: bool = Field(
        default=False,
        description=CLEAR_SEGMENT_PAUSE_DESCRIPTION,
    )

    @model_validator(mode="after")
    def validate_voice_override_clear(self):
        if self.clear_voice_override and (self.voice is not None or self.voice_id is not None):
            raise ValueError("clear_voice_override cannot be combined with voice or voice_id.")
        if self.clear_silence_after and self.silence_after_ms is not None:
            raise ValueError(
                "clear_silence_after cannot be combined with silence_after_ms. Send one of them."
            )
        return self


class GenerationSegmentBatchChangesInput(ToolInput):
    text: str | None = Field(
        default=None,
        min_length=1,
        max_length=2000,
        pattern=r"\S",
        json_schema_extra={
            "anyOf": [
                {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 2000,
                    "pattern": r"\S",
                }
            ]
        },
    )
    optimized_text: str | None = Field(default=None, max_length=2000)
    removed: bool | None = Field(
        default=None,
        json_schema_extra={"anyOf": [{"type": "boolean"}]},
    )
    voice_id: str | None = Field(default=None, max_length=100)
    voice: str | None = Field(default=None, max_length=100)
    language: str | None = Field(default=None, max_length=20)
    silence_after_ms: int | None = Field(
        default=None,
        ge=0,
        le=MAX_SEGMENT_PAUSE_MS,
        description=SEGMENT_PAUSE_DESCRIPTION
        + " An explicit null clears it, so the pause rules apply again.",
    )
    clear_silence_after: bool = Field(
        default=False,
        description=(
            "Set true to clear this block's manual pause, so the pause rules apply again; "
            "an explicit silence_after_ms null clears it too. Do not combine the flag with "
            "a silence_after_ms value; only re-assembly follows for the audio."
        ),
    )

    @field_validator("text")
    @classmethod
    def validate_nonblank_text(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("text must not be blank.")
        return value

    @model_validator(mode="after")
    def validate_pause_clear(self):
        if self.clear_silence_after and self.silence_after_ms is not None:
            raise ValueError(
                "clear_silence_after cannot be combined with silence_after_ms. Send one of them."
            )
        return self


class UpdateGenerationSegmentBatchItem(ToolInput):
    id: str = Field(min_length=1, max_length=80)
    revision: StrictInt = Field(ge=1)
    changes: GenerationSegmentBatchChangesInput

    @model_validator(mode="after")
    def require_changes(self) -> "UpdateGenerationSegmentBatchItem":
        supplied = set(self.changes.model_fields_set)
        if not self.changes.clear_silence_after:
            supplied.discard("clear_silence_after")
        if not supplied:
            raise ValueError("changes must contain at least one supported field.")
        for field_name in ("text", "removed"):
            if (
                field_name in self.changes.model_fields_set
                and getattr(self.changes, field_name) is None
            ):
                raise ValueError(f"{field_name} cannot be null when supplied.")
        return self


class UpdateGenerationSegmentsInput(ToolInput):
    session_id: str = Field(min_length=1, max_length=80)
    idempotency_key: IdempotencyKey
    updates: list[UpdateGenerationSegmentBatchItem] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def require_unique_ids(self) -> "UpdateGenerationSegmentsInput":
        identifiers = [item.id for item in self.updates]
        if len(set(identifiers)) != len(identifiers):
            raise ValueError("Each generation segment ID may appear only once.")
        return self


class SelectTakeInput(ToolInput):
    segment_id: str = Field(min_length=1, max_length=80)
    take_id: str = Field(min_length=1, max_length=80)
    expected_revision: int = Field(ge=0)
    idempotency_key: IdempotencyKey


class RegenerateSegmentsInput(ToolInput):
    session_id: str = Field(min_length=1, max_length=80)
    segment_ids: list[str] = Field(min_length=1, max_length=100)
    idempotency_key: IdempotencyKey
    generation_run_id: str | None = Field(default=None, max_length=80)
    settings_source: Literal["current", "matching_run", "run"] = "current"
    settings_source_run_id: str | None = Field(default=None, min_length=1, max_length=80)
    admission: bool = True
    allow_without_speaker_plan: bool = Field(
        default=False,
        description=(
            "Start a cast run although an earlier speech-plan revision adopted a speaker "
            "plan this revision lacks; dialogue is then voiced from each block's own markup. "
            "Prefer copying that plan (pandrator_create_performance_plan with copy_from_id)."
        ),
    )

    @model_validator(mode="after")
    def validate_settings_source(self) -> "RegenerateSegmentsInput":
        if self.settings_source == "run" and not self.settings_source_run_id:
            raise ValueError("settings_source_run_id is required when settings_source is 'run'.")
        if self.settings_source in {"current", "matching_run"} and self.settings_source_run_id:
            raise ValueError(
                "settings_source_run_id can only be used when settings_source is 'run'."
            )
        return self


class AssembleGenerationRunInput(ToolInput):
    session_id: str = Field(min_length=1, max_length=80)
    generation_run_id: str | None = Field(default=None, max_length=80)
    idempotency_key: IdempotencyKey
    audio_version_side: Literal["before", "after"] = "after"


class RepairGenerationTimingInput(ToolInput):
    """Preview or queue an explicit repair of one completed voiceover run."""

    generation_run_id: str = Field(min_length=1, max_length=80)
    preview: bool = True
    idempotency_key: IdempotencyKey | None = None

    @model_validator(mode="after")
    def validate_queue_identity(self) -> "RepairGenerationTimingInput":
        if not self.preview and not self.idempotency_key:
            raise ValueError(
                "idempotency_key is required when preview is false; queueing a repair "
                "needs a stable retry identity."
            )
        return self


class ReviseSpeechBlockPlanInput(ToolInput):
    """Strict typed immutable split, merge, restore, or resegment operation."""

    session_id: str = Field(min_length=1, max_length=80)
    expected_revision_id: str = Field(min_length=1, max_length=80)
    action: Literal["split", "merge", "restore", "resegment"]
    segment_id: str | None = Field(default=None, min_length=1, max_length=80)
    cursor: StrictInt | None = None
    text_layer: Literal["display", "speech"] | None = None
    left_segment_id: str | None = Field(default=None, min_length=1, max_length=80)
    right_segment_id: str | None = Field(default=None, min_length=1, max_length=80)
    target_revision_id: str | None = Field(default=None, min_length=1, max_length=80)
    view: Literal["summary", "full"] = "summary"
    idempotency_key: IdempotencyKey

    segment_ids: list[Annotated[str, Field(min_length=1, max_length=80)]] | None = Field(
        default=None, min_length=1, max_length=100
    )
    boundaries: list[StrictInt] | None = Field(default=None, max_length=199)
    max_chars: StrictInt | None = Field(default=None, ge=40, le=4000)

    @model_validator(mode="after")
    def validate_action_shape(self) -> "ReviseSpeechBlockPlanInput":
        values = {
            "segment_ids": self.segment_ids,
            "boundaries": self.boundaries,
            "max_chars": self.max_chars,
            "segment_id": self.segment_id,
            "cursor": self.cursor,
            "text_layer": self.text_layer,
            "left_segment_id": self.left_segment_id,
            "right_segment_id": self.right_segment_id,
            "target_revision_id": self.target_revision_id,
        }
        required = {
            "split": {"segment_id", "cursor", "text_layer"},
            "merge": {"left_segment_id", "right_segment_id"},
            "restore": {"target_revision_id"},
            "resegment": {"segment_ids"},
        }[self.action]
        missing = sorted(key for key in required if values[key] is None)
        forbidden = sorted(
            key
            for key, value in values.items()
            if key not in required
            and value is not None
            and not (self.action == "resegment" and key in {"boundaries", "max_chars"})
        )
        if missing or forbidden:
            detail = []
            if missing:
                detail.append(f"missing {', '.join(missing)}")
            if forbidden:
                detail.append(f"forbidden {', '.join(forbidden)}")
            raise ValueError(f"Invalid {self.action} topology operation ({'; '.join(detail)}).")
        if self.boundaries is not None and self.max_chars is not None:
            raise ValueError("Choose explicit boundaries or max_chars, not both.")
        return self


# Kept independent of the application package for standalone MCP deployments.
class GenerationSegmentSelector(ToolInput):
    segment_id: str | None = Field(default=None, min_length=1, max_length=80)
    source_cue_ids: list[str | StrictInt] | None = Field(
        default=None, min_length=1, max_length=1000
    )
    ordinal: StrictInt | None = Field(default=None, ge=0)
    result_ref: str | None = Field(default=None, min_length=1, max_length=80)

    @model_validator(mode="after")
    def exactly_one_selector(self) -> GenerationSegmentSelector:
        if (
            sum(
                value is not None
                for value in (self.segment_id, self.source_cue_ids, self.ordinal, self.result_ref)
            )
            != 1
        ):
            raise ValueError("Choose exactly one segment selector.")
        return self


class GenerationSplitBoundary(ToolInput):
    cursor: StrictInt | None = Field(default=None, ge=1)
    before_text: str | None = Field(default=None, min_length=1, max_length=8000)
    after_text: str | None = Field(default=None, min_length=1, max_length=8000)
    before_source_cue_id: str | StrictInt | None = None
    after_source_cue_id: str | StrictInt | None = None
    after_sentence: StrictInt | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def exactly_one_boundary(self) -> GenerationSplitBoundary:
        if sum(value is not None for value in self.model_dump().values()) != 1:
            raise ValueError("Choose exactly one split boundary.")
        return self


class GenerationTopologyEdit(ToolInput):
    action: Literal["split", "merge"]
    label: str | None = Field(default=None, pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,39}$")
    segment_id: str | None = Field(default=None, min_length=1, max_length=80)
    segment: GenerationSegmentSelector | None = None
    cursor: StrictInt | None = Field(default=None, ge=1)
    boundary: GenerationSplitBoundary | None = None
    text_layer: Literal["display", "speech"] = "display"
    left_segment_id: str | None = Field(default=None, min_length=1, max_length=80)
    right_segment_id: str | None = Field(default=None, min_length=1, max_length=80)
    left: GenerationSegmentSelector | None = None
    right: GenerationSegmentSelector | None = None

    @model_validator(mode="after")
    def validate_edit_shape(self) -> GenerationTopologyEdit:
        if self.action == "split":
            if (self.segment_id is None) == (self.segment is None) or (self.cursor is None) == (
                self.boundary is None
            ):
                raise ValueError(
                    "A split needs exactly one segment selector and one boundary selector."
                )
            if any(
                value is not None
                for value in (self.left_segment_id, self.right_segment_id, self.left, self.right)
            ):
                raise ValueError("A split cannot contain merge selectors.")
        else:
            if (self.left_segment_id is None) == (self.left is None) or (
                self.right_segment_id is None
            ) == (self.right is None):
                raise ValueError("A merge needs exactly one left selector and one right selector.")
            if (
                any(
                    value is not None
                    for value in (self.segment_id, self.segment, self.cursor, self.boundary)
                )
                or self.text_layer != "display"
            ):
                raise ValueError("A merge cannot contain split selectors.")
        return self


class GenerationPlanBatchRequest(ToolInput):
    expected_revision_id: str = Field(min_length=1, max_length=80)
    operations: list[GenerationTopologyEdit] = Field(min_length=1, max_length=50)


class ReviseSpeechBlockPlanBatchInput(GenerationPlanBatchRequest):
    session_id: str = Field(min_length=1, max_length=80)
    view: Literal["summary", "full"] = "summary"
    idempotency_key: IdempotencyKey


class SpeechPlanStatusInput(ToolInput):
    session_id: str = Field(min_length=1, max_length=80)


class PrepareSpeechPlanInput(ToolInput):
    session_id: str = Field(min_length=1, max_length=80)
    expected_revision: int = Field(ge=1)
    expected_plan_revision_id: str | None = Field(default=None, min_length=1, max_length=80)
    source_artifact_id: str = Field(min_length=1, max_length=80)
    idempotency_key: IdempotencyKey


class ReviewSpeechPlanInput(ToolInput):
    session_id: str = Field(min_length=1, max_length=80)
    revision_id: str = Field(min_length=1, max_length=80)
    content_signature: str = Field(min_length=32, max_length=128)
    idempotency_key: IdempotencyKey


class ListSpeechPlanRevisionsInput(ToolInput):
    session_id: str = Field(min_length=1, max_length=80)
    limit: int = Field(default=50, ge=1, le=100)
    before_revision_number: int | None = Field(default=None, ge=1)


class GenerateSpeechPlanInput(ToolInput):
    session_id: str = Field(min_length=1, max_length=80)
    speech_plan_revision_id: str = Field(min_length=1, max_length=80)
    stale_only: bool = False
    missing_only: bool = False
    view: Literal["compact", "full"] = "compact"
    idempotency_key: IdempotencyKey
    admission: bool = True
    settings_source: Literal["current", "matching_run", "run"] = "current"
    settings_source_run_id: str | None = Field(default=None, min_length=1, max_length=80)
    allow_without_speaker_plan: bool = Field(
        default=False,
        description=(
            "Start a cast run although an earlier speech-plan revision adopted a speaker "
            "plan this revision lacks; dialogue is then voiced from each block's own markup. "
            "Prefer copying that plan (pandrator_create_performance_plan with copy_from_id)."
        ),
    )

    @model_validator(mode="after")
    def validate_settings_source(self) -> "GenerateSpeechPlanInput":
        if self.stale_only and self.missing_only:
            raise ValueError("stale_only and missing_only are mutually exclusive.")
        if self.settings_source == "run" and not self.settings_source_run_id:
            raise ValueError("settings_source_run_id is required when settings_source is 'run'.")
        if self.settings_source in {"current", "matching_run"} and self.settings_source_run_id:
            raise ValueError(
                "settings_source_run_id can only be used when settings_source is 'run'."
            )
        return self


class AdoptSubtitleSourceInput(ToolInput):
    session_id: str = Field(min_length=1, max_length=80)
    source_asset_id: str = Field(min_length=1, max_length=80)
    expected_revision: int | None = Field(default=None, ge=0)
    idempotency_key: IdempotencyKey
