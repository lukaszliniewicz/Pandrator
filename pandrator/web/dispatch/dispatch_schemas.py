"""What the routes of the work for assistants take in and answer."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import (
    ConfigDict,
    Field,
    StrictInt,
    field_validator,
    model_validator,
)

from ..dispatch.dispatch_context import (
    MAX_CONTEXT_CAPSULE_BYTES,
    MAX_CONTEXT_DELTA_BYTES,
    MAX_PARALLEL_BATCHES,
    validate_context_size,
)
from ..http.schemas import MediaEditKeepRange, StrictModel

_ContextKey = Annotated[str, Field(min_length=1, max_length=200)]


_ContextValue = Annotated[str, Field(min_length=1, max_length=2_000)]


_ContextNote = Annotated[str, Field(min_length=1, max_length=2_000)]


def _blank_context(value: object) -> bool:
    return isinstance(value, str) and not value.strip()


class _DispatchContextFields(StrictModel):
    terminology: dict[_ContextKey, _ContextValue] = Field(
        default_factory=dict,
        max_length=500,
        description="Source term to preferred renderings. Empty values are ignored.",
    )
    entities: dict[_ContextKey, _ContextValue] = Field(
        default_factory=dict,
        max_length=500,
        description="Named entity to a short note. Empty values are ignored.",
    )
    style_rules: list[_ContextNote] = Field(
        default_factory=list,
        max_length=200,
        description="Standing style rules. Empty items are ignored.",
    )
    decisions: list[_ContextNote] = Field(
        default_factory=list,
        max_length=200,
        description="Accepted decisions that later batches must respect. Empty items are ignored.",
    )
    notes: list[_ContextNote] = Field(
        default_factory=list,
        max_length=200,
        description="Free-form context notes. Empty items are ignored.",
    )

    @model_validator(mode="before")
    @classmethod
    def drop_empty_values(cls, value: Any) -> Any:
        """Ignore blank values exactly as the MCP schema and normalisers do."""

        if not isinstance(value, dict):
            return value
        cleaned = dict(value)
        for name in ("terminology", "entities"):
            entries = cleaned.get(name)
            if isinstance(entries, dict):
                cleaned[name] = {
                    key: item for key, item in entries.items() if not _blank_context(item)
                }
        for name in ("style_rules", "decisions", "notes"):
            entries = cleaned.get(name)
            if isinstance(entries, list):
                cleaned[name] = [item for item in entries if not _blank_context(item)]
        return cleaned


class DispatchContextDelta(_DispatchContextFields):
    """Bounded knowledge learned while processing one delegated batch."""

    @model_validator(mode="after")
    def validate_encoded_size(self):
        validate_context_size(
            self.model_dump(mode="json"),
            maximum_bytes=MAX_CONTEXT_DELTA_BYTES,
            label="Context delta",
        )
        return self


class DispatchContextCapsule(_DispatchContextFields):
    """Shared, parent-supplied or accumulated context for delegated batches."""

    overview: str = Field(default="", max_length=16_000)

    @model_validator(mode="after")
    def validate_capsule_encoded_size(self):
        validate_context_size(
            self.model_dump(mode="json"),
            maximum_bytes=MAX_CONTEXT_CAPSULE_BYTES,
            label="Context capsule",
        )
        return self


class DispatchDelegationContext(StrictModel):
    execution_mode: Literal["serial", "parallel"]
    max_parallel_batches: int = Field(ge=1, le=MAX_PARALLEL_BATCHES)
    wave_number: int = Field(ge=1)
    wave_batch_count: int = Field(ge=1, le=MAX_PARALLEL_BATCHES)
    context_capsule: DispatchContextCapsule


class DispatchExecutionMixin(StrictModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "oneOf": [
                {
                    "properties": {
                        "execution_mode": {"const": "serial"},
                        "max_parallel_batches": {"const": 1},
                    }
                },
                {
                    "required": ["execution_mode", "max_parallel_batches"],
                    "properties": {
                        "execution_mode": {"const": "parallel"},
                        "max_parallel_batches": {"minimum": 2, "maximum": 8},
                    },
                },
            ]
        },
    )
    execution_mode: Literal["serial", "parallel"] = "serial"
    max_parallel_batches: int = Field(default=1, ge=1, le=MAX_PARALLEL_BATCHES)
    context_capsule: DispatchContextCapsule = Field(default_factory=DispatchContextCapsule)

    @model_validator(mode="after")
    def validate_execution_width(self):
        if self.execution_mode == "serial" and self.max_parallel_batches != 1:
            raise ValueError("Serial execution requires max_parallel_batches=1.")
        if self.execution_mode == "parallel" and self.max_parallel_batches < 2:
            raise ValueError("Parallel execution requires max_parallel_batches from 2 to 8.")
        return self


class DispatchRunTerminationRequest(StrictModel):
    expected_status: str = Field(min_length=1, max_length=40)
    action: Literal["cancelled", "superseded"]
    replacement_run_id: str | None = Field(default=None, min_length=1, max_length=120)
    reason: str = Field(min_length=1, max_length=4000)


class DispatchRunCreateRequest(DispatchExecutionMixin):
    kind: Literal["correction", "translation"]
    source_artifact_id: str | None = Field(default=None, min_length=1, max_length=80)
    source_language: str | None = Field(default=None, max_length=40)
    target_language: str | None = Field(default=None, max_length=40)
    instructions: str = Field(default="", max_length=16_000)
    char_limit: int = Field(default=6000, ge=1, le=100_000)
    max_segments_per_batch: int = Field(default=40, ge=1, le=500)
    no_remove_subtitles: bool = False
    correction_style: Literal["publishable", "faithful"] = "publishable"
    context_before: int = Field(default=8, ge=0, le=20)
    context_after: int = Field(default=2, ge=0, le=20)
    timing_context_mode: Literal["full", "overlap_only", "none"] = "full"
    include_timing_context: bool | None = Field(
        default=None,
        exclude=True,
        deprecated=True,
        description=(
            "Deprecated compatibility input. False maps to timing_context_mode=none; "
            "true maps to full."
        ),
    )
    substantial_gap_ms: int = Field(default=2000, ge=0, le=60_000)
    glossary: dict[str, str] = Field(default_factory=dict, max_length=2_000)

    @model_validator(mode="before")
    @classmethod
    def migrate_legacy_timing_context(cls, value: Any) -> Any:
        if not isinstance(value, dict) or "include_timing_context" not in value:
            return value
        legacy = value.get("include_timing_context")
        if legacy is None:
            return value
        migrated = dict(value)
        legacy_enabled = (
            legacy.strip().lower() not in {"0", "false", "no", "off"}
            if isinstance(legacy, str)
            else bool(legacy)
        )
        requested = "full" if legacy_enabled else "none"
        canonical = migrated.get("timing_context_mode")
        if canonical is not None and canonical != requested:
            raise ValueError("include_timing_context conflicts with timing_context_mode.")
        migrated["timing_context_mode"] = requested
        return migrated

    @field_validator("glossary")
    @classmethod
    def validate_dispatch_glossary(cls, value: dict[str, str]) -> dict[str, str]:
        for term, replacement in value.items():
            if not term.strip() or len(term) > 500:
                raise ValueError("Glossary terms must be 1-500 characters.")
            if not replacement.strip() or len(replacement) > 2_000:
                raise ValueError("Glossary replacements must be 1-2,000 characters.")
        return value


class DispatchBatchClaimRequest(StrictModel):
    lease_seconds: int = Field(default=900, ge=30, le=3600)


class DispatchBatchRenewRequest(StrictModel):
    lease_token: str = Field(min_length=1, max_length=160)
    lease_seconds: int = Field(default=900, ge=30, le=3600)


class DispatchBatchReleaseRequest(StrictModel):
    lease_token: str = Field(min_length=1, max_length=160)


class DispatchSplitBoundariesRequest(StrictModel):
    lease_token: str = Field(min_length=1, max_length=160)
    cue_id: int = Field(ge=1, strict=True)
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=30, ge=1, le=100)


class DispatchCorrectionOperation(StrictModel):
    split_boundary_ids: list[Annotated[str, Field(min_length=1, max_length=120)]] = Field(
        default_factory=list, max_length=499
    )
    new_turn_boundary_ids: list[Annotated[str, Field(min_length=1, max_length=120)]] = Field(
        default_factory=list,
        max_length=499,
        description="Those of split_boundary_ids after which another person speaks. A split alone keeps one turn.",
    )
    starts_new_turn: bool = Field(default=False, strict=True)
    action: Literal["edit", "delete", "merge", "split"]
    cue_ids: list[Annotated[int, Field(ge=1)]] = Field(
        min_length=1,
        max_length=500,
    )
    texts: list[Annotated[str, Field(min_length=1, max_length=16_000)]] = Field(
        default_factory=list,
        max_length=500,
    )
    speakers: list[Annotated[str, Field(min_length=1, max_length=500)]] = Field(
        default_factory=list,
        max_length=500,
    )

    @model_validator(mode="after")
    def validate_operation_shape(self) -> DispatchCorrectionOperation:
        if self.split_boundary_ids and (
            self.action != "split" or len(self.split_boundary_ids) != len(self.texts) - 1
        ):
            raise ValueError("split_boundary_ids must match the boundaries between split texts.")
        if set(self.new_turn_boundary_ids) - set(self.split_boundary_ids):
            raise ValueError("new_turn_boundary_ids must be among split_boundary_ids.")
        if self.starts_new_turn and self.action == "delete":
            raise ValueError("starts_new_turn requires edit, merge or split.")
        ids = self.cue_ids
        texts = self.texts
        valid = (
            (self.action == "edit" and len(ids) == 1 and len(texts) == 1)
            or (self.action == "delete" and not texts)
            or (self.action == "merge" and len(ids) >= 2 and bool(texts))
            or (self.action == "split" and len(ids) == 1 and len(texts) >= 2)
        )
        if not valid:
            raise ValueError("Correction operation fields do not match its action.")
        if len(set(ids)) != len(ids):
            raise ValueError("Correction operation cue_ids must be unique.")
        if self.speakers and len(self.speakers) != len(texts):
            raise ValueError("speakers must be empty or match texts one-for-one.")
        return self


class DispatchCorrectionUncertainty(StrictModel):
    cue_id: int = Field(ge=1)
    reason: str = Field(min_length=1, max_length=4_000)
    evidence_ids: list[str] = Field(default_factory=list, max_length=20)

    @field_validator("evidence_ids")
    @classmethod
    def validate_evidence_ids(cls, value: list[str]) -> list[str]:
        normalized = [str(item).strip() for item in value]
        if any(not 1 <= len(item) <= 120 for item in normalized):
            raise ValueError("Evidence IDs must be between 1 and 120 characters.")
        if len(set(normalized)) != len(normalized):
            raise ValueError("Evidence IDs must be unique.")
        return normalized


class DispatchCorrectionResult(StrictModel):
    kind: Literal["correction"]
    operations: list[DispatchCorrectionOperation] = Field(
        default_factory=list,
        max_length=500,
    )
    uncertainties: list[DispatchCorrectionUncertainty] = Field(
        default_factory=list,
        max_length=500,
    )


class DispatchTranslationItem(StrictModel):
    cue_id: int | None = Field(default=None, ge=1, strict=True)
    cue_ids: list[Annotated[int, Field(ge=1, strict=True)]] | None = Field(
        default=None,
        min_length=1,
        max_length=500,
    )
    text: str = Field(min_length=1, max_length=16_000)
    speaker: str | None = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def validate_passage_identity(self):
        if (self.cue_id is None) == (self.cue_ids is None):
            raise ValueError("Provide cue_id for one passage or cue_ids for an adjacent merge.")
        return self


class DispatchTranslationResult(StrictModel):
    kind: Literal["translation"]
    translations: list[DispatchTranslationItem] = Field(
        min_length=1,
        max_length=500,
    )
    glossary_updates: dict[str, str] = Field(default_factory=dict, max_length=2_000)

    @field_validator("glossary_updates")
    @classmethod
    def validate_glossary_updates(cls, value: dict[str, str]) -> dict[str, str]:
        for term, replacement in value.items():
            if not term.strip() or len(term) > 500:
                raise ValueError("Glossary terms must be 1-500 characters.")
            if not replacement.strip() or len(replacement) > 2_000:
                raise ValueError("Glossary replacements must be 1-2,000 characters.")
        return value


DispatchStructuredResult = Annotated[
    DispatchCorrectionResult | DispatchTranslationResult,
    Field(discriminator="kind"),
]


class DispatchBatchSubmitRequest(StrictModel):
    lease_token: str = Field(min_length=1, max_length=160)
    result: DispatchStructuredResult | None = None
    response_text: str | None = Field(default=None, max_length=512 * 1024)
    context_delta: DispatchContextDelta = Field(default_factory=DispatchContextDelta)

    @model_validator(mode="after")
    def validate_exactly_one_result(self):
        if (self.result is None) == (self.response_text is None):
            raise ValueError("Provide exactly one of result or response_text.")
        return self

    @field_validator("response_text")
    @classmethod
    def validate_dispatch_response_bytes(cls, value: str | None) -> str | None:
        if value is not None and len(value.encode("utf-8")) > 512 * 1024:
            raise ValueError("Model response exceeds the 512 KiB limit.")
        return value


class DispatchCueTiming(StrictModel):
    start_ms: int | None = Field(default=None, ge=0)
    end_ms: int | None = Field(default=None, gt=0)
    gap_from_previous_ms: int | None = Field(default=None, ge=0)
    overlap_with_previous_ms: int | None = Field(default=None, ge=0)


class DispatchCue(StrictModel):
    turn_id: str | None = None
    cue_id: int = Field(ge=1)
    text: str
    speaker: str | None = None
    timing: DispatchCueTiming | None = None
    evidence_cue_ids: list[int] | None = None
    timing_basis: str | None = None


class DispatchBoundaryCue(StrictModel):
    text: str
    speaker: str | None = None


class DispatchBoundaryContext(StrictModel):
    previous_output: list[DispatchBoundaryCue]
    previous_source: list[DispatchBoundaryCue]
    following_source: list[DispatchBoundaryCue]


class DispatchClaimedBatch(StrictModel):
    id_namespace: Literal["source_revision_cue", "logical_passage"]
    source_revision_id: str
    cue_count: int = Field(ge=1, le=500)
    valid_cue_ids: list[int]
    cues: list[DispatchCue]
    context: DispatchBoundaryContext


class DispatchTaskContract(StrictModel):
    session_id: str
    kind: Literal["correction", "translation"]
    output_role: Literal["correction", "translation"]
    source_artifact_id: str
    source_content_hash: str | None = None
    source_language: str
    target_language: str | None = None
    instructions: str
    result_contract: dict[str, Any]
    no_remove_subtitles: bool
    correction_style: Literal["publishable", "faithful"]
    known_speakers: list[str]
    glossary: dict[str, str]
    timing_context_mode: Literal["full", "overlap_only", "none"]
    substantial_gap_ms: int | None = Field(default=None, ge=0, le=60_000)
    quality_policy: dict[str, Any] | None = None


class DispatchBatchClaimResponse(StrictModel):
    schema_version: Literal["1"] = "1"
    run_id: str
    batch_id: str
    batch_ordinal: int = Field(ge=1)
    status: str
    run_status: str
    batch_status: str
    task: DispatchTaskContract
    batch: DispatchClaimedBatch
    delegation: DispatchDelegationContext
    lease_token: str
    lease_expires_at: str | None


class DispatchFillerCheckPassage(StrictModel):
    """One finalised passage that still contains a filler token."""

    cue_id: int | str | None = None
    passage_id: int | str | None = None
    text: str = ""


class DispatchFillerCheck(StrictModel):
    """Post-correction scan of the declared filler-removal policy."""

    status: Literal["clean", "fillers_remaining", "not_checked"]
    policy: str
    count: int = Field(ge=0)
    passages: list[DispatchFillerCheckPassage] = Field(default_factory=list)
    reason: str | None = None


class DispatchBatchSubmitResponse(StrictModel):
    run_id: str
    batch_id: str
    output_role: Literal["correction", "translation"]
    status: str
    run_status: str
    batch_status: str
    accepted: bool
    completed_batch_count: int = Field(ge=0)
    completed_batches: int = Field(ge=0)
    batch_count: int = Field(ge=1)
    total_batches: int = Field(ge=1)
    remaining_batches: int = Field(ge=0)
    result_artifact_id: str | None = None
    final_artifact_id: str | None = None
    finalized: bool
    result_revision_id: str | None = None
    filler_check: DispatchFillerCheck | None = None
    error_code: str | None = None
    error_message: str | None = None


class SpeechOptimizationDispatchRunCreateRequest(DispatchExecutionMixin):
    source_artifact_id: str | None = Field(default=None, min_length=1, max_length=80)
    language: str | None = Field(default=None, min_length=1, max_length=40)
    voice_language: str | None = Field(default=None, min_length=1, max_length=40)
    tts_service: str | None = Field(default=None, min_length=1, max_length=80)
    instructions: str = Field(default="", max_length=16_000)
    char_limit: int = Field(
        default=20_000,
        ge=1,
        le=1_000_000,
        description=(
            "Target source characters per transport batch. A single source unit "
            "is never split and may exceed this value. This is not a model-token "
            "or iteration budget."
        ),
    )
    max_units_per_batch: int = Field(default=100, ge=1, le=500)
    context_before: int = Field(default=4, ge=0, le=20)
    context_after: int = Field(default=2, ge=0, le=20)
    include_timing: bool = True
    annotation_mode: Literal["off", "dialogue", "speakers"] = "off"
    annotation_only: bool = False


class SpeechOptimizationDispatchAnnotationInput(StrictModel):
    start: StrictInt = Field(ge=0)
    end: StrictInt = Field(gt=0)
    speaker_ref: str | None = Field(default=None, min_length=1, max_length=160)

    @model_validator(mode="after")
    def validate_span(self):
        if self.end <= self.start:
            raise ValueError("Annotation end must be greater than start.")
        return self


class SpeechOptimizationDispatchItem(StrictModel):
    unit_id: int = Field(ge=1)
    text: str | None = Field(default=None, min_length=1, max_length=4 * 1024 * 1024)
    speech_xml: str | None = Field(default=None, max_length=256 * 1024)
    annotations: list[SpeechOptimizationDispatchAnnotationInput] | None = Field(
        default=None, max_length=500
    )
    source_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    boundary_after: (
        Literal["continuation", "dialogue_turn", "paragraph", "scene", "chapter"] | None
    ) = None

    @model_validator(mode="after")
    def validate_annotation_payload(self):
        if self.annotations is not None:
            if self.source_sha256 is None:
                raise ValueError("Annotations require source_sha256.")
            if self.text is not None or self.speech_xml is not None:
                raise ValueError("Annotations cannot include text or speech_xml.")
        elif self.source_sha256 is not None or self.boundary_after is not None:
            raise ValueError("source_sha256 and boundary_after require annotations.")
        return self


class SpeechOptimizationDispatchResult(StrictModel):
    kind: Literal["speech_optimization"]
    items: list[SpeechOptimizationDispatchItem] = Field(
        min_length=1,
        max_length=500,
    )


class SpeechOptimizationDispatchBatchSubmitRequest(StrictModel):
    lease_token: str = Field(min_length=1, max_length=160)
    result: SpeechOptimizationDispatchResult
    context_delta: DispatchContextDelta = Field(default_factory=DispatchContextDelta)
    character_proposals: list[dict[str, Any]] = Field(
        default_factory=list,
        max_length=100,
    )


class SpeechOptimizationDispatchUnitTiming(StrictModel):
    start_ms: int = Field(ge=0)
    end_ms: int = Field(gt=0)
    duration_ms: int = Field(gt=0)


class SpeechOptimizationDispatchUnit(StrictModel):
    unit_id: int = Field(ge=1)
    source_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    text: str
    language: str
    speaker: str | None = None
    timing: SpeechOptimizationDispatchUnitTiming | None = None
    speech_xml: str | None = Field(default=None, max_length=256 * 1024)


class SpeechOptimizationDispatchBoundaryUnit(StrictModel):
    text: str
    language: str
    speaker: str | None = None
    speech_xml: str | None = Field(default=None, max_length=256 * 1024)


class SpeechOptimizationDispatchContext(StrictModel):
    previous_output: list[SpeechOptimizationDispatchBoundaryUnit]
    previous_source: list[SpeechOptimizationDispatchBoundaryUnit]
    following_source: list[SpeechOptimizationDispatchBoundaryUnit]


class SpeechOptimizationDispatchClaimedBatch(StrictModel):
    id_namespace: Literal["speech_optimization_unit"]
    unit_count: int = Field(ge=1, le=500)
    valid_unit_ids: list[int]
    units: list[SpeechOptimizationDispatchUnit]
    context: SpeechOptimizationDispatchContext


class SpeechOptimizationDispatchTaskContract(StrictModel):
    kind: Literal["speech_optimization"]
    output_role: Literal["tts_optimized"]
    language: str
    voice_language: str | None = None
    tts_service: str | None = None
    instructions: str
    result_contract: dict[str, Any]
    annotation_mode: Literal["off", "dialogue", "speakers"] = "off"
    annotation_only: bool = False


class SpeechOptimizationDispatchBatchClaimResponse(StrictModel):
    schema_version: Literal["1"] = "1"
    run_id: str
    batch_id: str
    batch_ordinal: int = Field(ge=1)
    status: str
    run_status: str
    batch_status: str
    task: SpeechOptimizationDispatchTaskContract
    batch: SpeechOptimizationDispatchClaimedBatch
    character_dictionary: dict[str, Any] = Field(default_factory=dict)
    delegation: DispatchDelegationContext
    lease_token: str
    lease_expires_at: str | None


class SpeechOptimizationDispatchBatchSubmitResponse(StrictModel):
    run_id: str
    batch_id: str
    output_role: Literal["tts_optimized"]
    status: str
    run_status: str
    batch_status: str
    accepted: bool
    completed_batch_count: int = Field(ge=0)
    completed_batches: int = Field(ge=0)
    batch_count: int = Field(ge=1)
    total_batches: int = Field(ge=1)
    remaining_batches: int = Field(ge=0)
    result_artifact_id: str | None = None
    final_artifact_id: str | None = None
    finalized: bool
    result_revision_id: str | None = None
    error_code: str | None = None
    error_message: str | None = None


class MediaEditDispatchRunCreateRequest(StrictModel):
    revision: int = Field(ge=1)
    instructions: str = Field(min_length=1, max_length=16_000)

    @field_validator("instructions")
    @classmethod
    def _strip_instructions(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("instructions must not be empty")
        return normalized


class MediaEditDispatchCut(StrictModel):
    start_cue_id: str | None = Field(default=None, min_length=1, max_length=120)
    start_at_media_start: bool = False
    end_cue_id: str | None = Field(default=None, min_length=1, max_length=120)
    end_at_media_end: bool = False
    reason: str = Field(min_length=1, max_length=500)

    @model_validator(mode="after")
    def validate_boundaries(self) -> MediaEditDispatchCut:
        if (self.start_cue_id is not None) == self.start_at_media_start:
            raise ValueError(
                "Exactly one of start_cue_id or start_at_media_start=true is required."
            )
        if (self.end_cue_id is not None) == self.end_at_media_end:
            raise ValueError("Exactly one of end_cue_id or end_at_media_end=true is required.")
        return self


class MediaEditDispatchResult(StrictModel):
    kind: Literal["media_edit"]
    cuts: list[MediaEditDispatchCut] = Field(max_length=1000)


class MediaEditDispatchBatchSubmitRequest(StrictModel):
    lease_token: str = Field(min_length=1, max_length=160)
    result: MediaEditDispatchResult


class MediaEditDispatchCue(StrictModel):
    id: str
    start_ms: int = Field(ge=0)
    end_ms: int = Field(gt=0)
    text: str
    speaker: str | None = None
    timing_source: str
    timing_confidence: float | None = None


class MediaEditDispatchBatch(StrictModel):
    duration_ms: int = Field(gt=0)
    keep_ranges: list[MediaEditKeepRange]
    cues: list[MediaEditDispatchCue]
    cue_count: int = Field(ge=0)
    valid_cue_ids: list[str]
    evidence: dict[str, Any]
    artifact_ids: dict[str, str | None]


class MediaEditDispatchTaskContract(StrictModel):
    kind: Literal["media_edit"]
    instructions: str
    result_contract: dict[str, Any]


class MediaEditDispatchBatchClaimResponse(StrictModel):
    schema_version: Literal["1"] = "1"
    run_id: str
    batch_id: str
    batch_ordinal: int = Field(ge=1)
    status: str
    run_status: str
    batch_status: str
    source_revision: dict[str, Any]
    task: MediaEditDispatchTaskContract
    batch: MediaEditDispatchBatch
    lease_token: str
    lease_expires_at: str | None


class MediaEditDispatchBatchSubmitResponse(StrictModel):
    run_id: str
    batch_id: str
    session_id: str
    kind: Literal["media_edit"]
    status: str
    run_status: str
    batch_status: str
    accepted: bool
    completed_batch_count: int = Field(ge=0)
    completed_batches: int = Field(ge=0)
    batch_count: int = Field(ge=1)
    total_batches: int = Field(ge=1)
    remaining_batches: int = Field(ge=0)
    finalized: bool
    source_revision_number: int = Field(ge=1)
    result_revision_id: str | None = None
    result_revision: int | None = Field(default=None, ge=1)
    error_code: str | None = None
    error_message: str | None = None


class SourceCleaningDispatchRunCreateRequest(StrictModel):
    source_artifact_id: str | None = Field(default=None, min_length=1, max_length=80)
    instructions: str = Field(default="", max_length=16_000)
    evidence_limit: int = Field(
        default=500,
        ge=20,
        le=2_000,
        description=(
            "Maximum evidence items exposed in each phase packet. This is a "
            "transport bound, not a model-token or iteration budget."
        ),
    )
    remove_footnotes: bool | None = None
    filter_citations: bool | None = None
    pdf_ocr_mode: Literal["auto", "off", "force"] | None = None
    pdf_ocr_language: str | None = Field(default=None, min_length=2, max_length=80)
    pdf_ocr_dpi: int | None = Field(default=None, ge=120, le=400)
    pdf_remove_toc: bool | None = None
    pdf_remove_repeated_marginals: bool | None = None
    epub_table_mode: Literal["headers", "rows", "skip"] | None = None
    epub_image_mode: Literal["descriptions", "captions", "skip"] | None = None


class SourceCleaningDispatchDecision(StrictModel):
    operation_id: str = Field(min_length=1, max_length=200)
    verdict: Literal["accept", "reject"]


class SourceCleaningDispatchOperation(StrictModel):
    op: Literal[
        "set_metadata",
        "delete_blocks",
        "mark_chapter",
        "unmark_chapter",
        "replace_block",
    ]
    metadata: dict[
        Annotated[str, Field(min_length=1, max_length=40)],
        Annotated[str, Field(min_length=1, max_length=2_000)],
    ] = Field(default_factory=dict, max_length=20)
    block_ids: list[Annotated[str, Field(min_length=1, max_length=200)]] = Field(
        default_factory=list,
        max_length=2_000,
    )
    block_id: str | None = Field(default=None, min_length=1, max_length=200)
    title: str | None = Field(default=None, max_length=2_000)
    replacement: str = Field(default="", max_length=50_000)
    reason: str = Field(default="", max_length=4_000)

    @model_validator(mode="after")
    def validate_operation_shape(self):
        if self.op == "set_metadata":
            valid = (
                bool(self.metadata)
                and not self.block_ids
                and self.block_id is None
                and not self.replacement
            )
        elif self.op == "delete_blocks":
            valid = (
                bool(self.block_ids)
                and not self.metadata
                and self.block_id is None
                and not self.replacement
            )
        elif self.op == "mark_chapter":
            valid = (
                self.block_id is not None
                and not self.metadata
                and not self.block_ids
                and not self.replacement
            )
        elif self.op == "unmark_chapter":
            valid = (
                self.block_id is not None
                and not self.metadata
                and not self.block_ids
                and self.title is None
                and not self.replacement
            )
        else:
            valid = (
                self.block_id is not None
                and bool(self.replacement.strip())
                and not self.metadata
                and not self.block_ids
                and self.title is None
            )
        if not valid:
            raise ValueError("Source-cleaning operation fields do not match its op.")
        if len(set(self.block_ids)) != len(self.block_ids):
            raise ValueError("delete_blocks block_ids must be unique.")
        return self


class SourceCleaningDispatchResult(StrictModel):
    kind: Literal["source_cleaning"]
    phase: Literal[
        "metadata",
        "navigation",
        "boilerplate",
        "repeated_elements",
        "chapter_marking",
        "text_repair",
    ]
    decisions: list[SourceCleaningDispatchDecision] = Field(
        default_factory=list,
        max_length=5_000,
    )
    operations: list[SourceCleaningDispatchOperation] = Field(
        default_factory=list,
        max_length=2_000,
    )
    summary: str = Field(default="", max_length=8_000)
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)


class SourceCleaningDispatchBatchSubmitRequest(StrictModel):
    lease_token: str = Field(min_length=1, max_length=160)
    result: SourceCleaningDispatchResult


class SourceCleaningDispatchInspectionRequest(StrictModel):
    lease_token: str = Field(min_length=1, max_length=160)
    action: Literal[
        "batch",
        "inspect_document_structure",
        "inspect_navigation",
        "search",
        "regex_search",
        "preview",
        "inspect_block",
        "get_epub_markup_for_text",
        "preview_raw_markup_range",
        "list_epub_selectors",
        "preview_selector",
        "list_repeated_lines",
        "find_heading_candidates",
        "analyze_chapter_structure",
        "analyze_cleanup_structure",
        "find_footnote_candidates",
        "find_metadata_candidates",
    ]
    arguments: dict[str, Any] = Field(default_factory=dict, max_length=100)
    view: Literal["working", "baseline", "source"] = "working"


class SourceCleaningDispatchInspectionResponse(StrictModel):
    schema_version: Literal["1"] = "1"
    run_id: str
    batch_id: str
    phase: str
    inspection_id: str
    view: Literal["working", "baseline", "source"]
    action: str
    observation: Any
    promoted_block_ids: list[str]
    baseline_only_block_ids: list[str]
    source_only_block_ids: list[str]
    valid_block_id_count: int = Field(ge=0)
    lease_expires_at: str | None


class SourceCleaningDispatchBatchClaimResponse(StrictModel):
    schema_version: Literal["1"] = "1"
    run_id: str
    batch_id: str
    batch_ordinal: int = Field(ge=1)
    status: str
    run_status: str
    batch_status: str
    task: dict[str, Any]
    batch: dict[str, Any]
    lease_token: str
    lease_expires_at: str | None


class SourceCleaningDispatchBatchSubmitResponse(StrictModel):
    run_id: str
    batch_id: str
    output_role: Literal["clean_text"]
    status: str
    run_status: str
    batch_status: str
    accepted: bool
    completed_batch_count: int = Field(ge=0)
    completed_batches: int = Field(ge=0)
    batch_count: int = Field(ge=1)
    total_batches: int = Field(ge=1)
    remaining_batches: int = Field(ge=0)
    accepted_operation_count: int = Field(ge=0)
    rejected_proposal_count: int = Field(ge=0)
    result_artifact_id: str | None = None
    final_artifact_id: str | None = None
    finalized: bool
    requires_review: bool
    validation: dict[str, Any]
    error_code: str | None = None
    error_message: str | None = None


DISPATCH_SCHEMA_MODELS = {
    model.__name__: model
    for model in (
        DispatchRunCreateRequest,
        DispatchRunTerminationRequest,
        DispatchBatchClaimRequest,
        DispatchBatchRenewRequest,
        DispatchBatchReleaseRequest,
        DispatchSplitBoundariesRequest,
        DispatchCorrectionOperation,
        DispatchCorrectionUncertainty,
        DispatchCorrectionResult,
        DispatchTranslationItem,
        DispatchTranslationResult,
        DispatchBatchSubmitRequest,
        DispatchCueTiming,
        DispatchCue,
        DispatchBoundaryCue,
        DispatchBoundaryContext,
        DispatchClaimedBatch,
        DispatchTaskContract,
        DispatchBatchClaimResponse,
        DispatchBatchSubmitResponse,
        SpeechOptimizationDispatchRunCreateRequest,
        SpeechOptimizationDispatchItem,
        SpeechOptimizationDispatchAnnotationInput,
        SpeechOptimizationDispatchResult,
        SpeechOptimizationDispatchBatchSubmitRequest,
        SpeechOptimizationDispatchUnitTiming,
        SpeechOptimizationDispatchUnit,
        SpeechOptimizationDispatchBoundaryUnit,
        SpeechOptimizationDispatchContext,
        SpeechOptimizationDispatchClaimedBatch,
        SpeechOptimizationDispatchTaskContract,
        SpeechOptimizationDispatchBatchClaimResponse,
        SpeechOptimizationDispatchBatchSubmitResponse,
        MediaEditDispatchRunCreateRequest,
        MediaEditDispatchCut,
        MediaEditDispatchResult,
        MediaEditDispatchBatchSubmitRequest,
        MediaEditDispatchCue,
        MediaEditDispatchBatch,
        MediaEditDispatchTaskContract,
        MediaEditDispatchBatchClaimResponse,
        MediaEditDispatchBatchSubmitResponse,
        SourceCleaningDispatchRunCreateRequest,
        SourceCleaningDispatchDecision,
        SourceCleaningDispatchOperation,
        SourceCleaningDispatchResult,
        SourceCleaningDispatchInspectionRequest,
        SourceCleaningDispatchInspectionResponse,
        SourceCleaningDispatchBatchSubmitRequest,
        SourceCleaningDispatchBatchClaimResponse,
        SourceCleaningDispatchBatchSubmitResponse,
    )
}
