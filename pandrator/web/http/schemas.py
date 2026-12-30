"""Pydantic API schemas shared with OpenAPI generation."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    field_validator,
    model_validator,
)
from pydantic_core import PydanticCustomError

from ..dispatch.dispatch_context import (
    MAX_CONTEXT_CAPSULE_BYTES,
    MAX_CONTEXT_DELTA_BYTES,
    MAX_PARALLEL_BATCHES,
    validate_context_size,
)
from ..languages.multilingual_setup import MultilingualSetup, validate_source
from ..voices.voice_catalog_schemas import VoiceProfile

CredentialBackend = Literal["database", "environment", "keyring", "file"]
ApiScope = Literal[
    "app.read",
    "app.write",
    "app.run",
    "app.cancel",
    "app.workspaces.enroll",
    "app.credentials.read",
    "app.credentials.write",
    "manager.read",
    "manager.runtime",
    "manager.mutate",
    "app.admin",
]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _default_manager_scopes() -> list[ApiScope]:
    return [
        "app.read",
        "app.write",
        "app.run",
        "app.cancel",
        "manager.read",
        "manager.runtime",
        "manager.mutate",
    ]


class ErrorBody(StrictModel):
    code: str
    message: str
    details: Any = None
    request_id: str


class SessionCreate(StrictModel):
    name: str = Field(min_length=1, max_length=255)
    workflow_kind: Literal["audiobook", "subtitles", "voiceover", "media_edit"] = "audiobook"
    interface_mode: Literal["simple", "advanced"] = "simple"
    source_language: str = Field(default="auto", min_length=2, max_length=40)
    target_language: str | None = Field(default=None, min_length=2, max_length=40)
    workflow_preset: str = "custom"
    included_stages: list[str] = Field(default_factory=list)
    overwrite_session_id: str | None = None
    overwrite_revision: int | None = Field(default=None, ge=1)
    workspace_id: str | None = Field(default=None, min_length=1, max_length=80)
    folder_id: str | None = Field(default=None, min_length=1, max_length=80)
    folder_revision: int | None = Field(default=None, strict=True, ge=1)
    multilingual_setup: MultilingualSetup | None = None

    @model_validator(mode="after")
    def validate_multilingual_source(self) -> "SessionCreate":
        if self.multilingual_setup is not None:
            self.included_stages = validate_source(
                self.multilingual_setup,
                workflow_kind=self.workflow_kind,
                source_language=self.source_language,
                target_language=self.target_language,
                included_stages=self.included_stages,
            )
        if self.overwrite_revision is not None and self.overwrite_session_id is None:
            raise ValueError("overwrite_revision requires overwrite_session_id.")
        if (self.folder_id is None) != (self.folder_revision is None):
            raise ValueError("folder_id and folder_revision must be provided together.")
        return self


class SessionUpdate(StrictModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    workflow_kind: Literal["audiobook", "subtitles", "voiceover", "media_edit"] | None = None
    interface_mode: Literal["simple", "advanced"] | None = Field(
        default=None,
        json_schema_extra={"anyOf": [{"type": "string", "enum": ["simple", "advanced"]}]},
    )
    source_language: str | None = Field(default=None, min_length=2, max_length=40)
    target_language: str | None = Field(default=None, min_length=2, max_length=40)
    workflow_preset: str | None = None
    included_stages: list[str] | None = None
    status: str | None = None
    multilingual_setup: MultilingualSetup | None = None

    @field_validator("interface_mode", mode="before")
    @classmethod
    def reject_null_interface_mode(_cls, value: object) -> object:
        if value is None:
            raise ValueError("Interface mode cannot be null.")
        return value


class SessionForkRequest(StrictModel):
    checkpoint_artifact_id: str = Field(min_length=1, max_length=80)
    interface_mode: Literal["simple", "advanced"] | None = None
    name: str | None = Field(default=None, min_length=1, max_length=255)
    expected_revision: int | None = Field(default=None, ge=1)
    carry_media_assets: bool = True
    target_language: str | None = Field(default=None, min_length=2, max_length=40)


class JobCreate(StrictModel):
    kind: str = Field(min_length=1, max_length=120)
    session_id: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    max_attempts: int = Field(default=1, ge=1, le=10)


class LoginRequest(StrictModel):
    password: str = Field(max_length=1024)
    login_name: str | None = Field(default=None, min_length=1, max_length=64)


class BootstrapRequest(StrictModel):
    token: str


class ManagerBootstrapRequest(StrictModel):
    scopes: list[ApiScope] = Field(
        default_factory=_default_manager_scopes,
        min_length=1,
    )


class TokenCreateRequest(StrictModel):
    label: str = Field(default="CLI token", max_length=160)
    scopes: list[ApiScope] = Field(min_length=1)
    expires_in_days: int | None = Field(default=None, ge=1, le=365)


class AutomationClientCreateRequest(StrictModel):
    client_id: str = Field(
        pattern=(
            r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-"
            r"[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
        )
    )
    name: str = Field(min_length=1, max_length=160)
    redirect_uris: list[str] = Field(min_length=1, max_length=10)
    scopes: list[ApiScope] = Field(min_length=1)


class WorkflowPlanCreateRequest(StrictModel):
    target_stage: str = Field(
        default="generate_audio",
        pattern=r"^[a-z][a-z0-9_]{0,79}$",
    )
    overrides: dict[str, Any] = Field(default_factory=dict)
    continuation: bool = True
    expires_in_minutes: int = Field(default=30, ge=1, le=60)
    reuse_stages: list[Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,79}$")]] = Field(
        default_factory=list,
        max_length=20,
    )
    rerun_stages: list[Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,79}$")]] = Field(
        default_factory=list,
        max_length=20,
    )


class WorkflowPlanExecuteRequest(StrictModel):
    plan_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    accepted_confirmations: list[str] = Field(default_factory=list)


class ProviderCreate(StrictModel):
    kind: str = "llm"
    provider_key: str = Field(min_length=1, max_length=80)
    label: str = Field(min_length=1, max_length=160)
    enabled: bool = True
    base_url: str | None = None
    secret_ref: str | None = None
    api_key: str | None = Field(default=None, max_length=65536)
    credential_backend: CredentialBackend | None = None
    credential_reference: str | None = Field(default=None, max_length=4096)
    delete_previous_credential: bool = False
    options: dict[str, Any] = Field(default_factory=dict)


class ProviderUpdate(StrictModel):
    provider_key: str | None = Field(default=None, min_length=1, max_length=80)
    label: str | None = Field(default=None, min_length=1, max_length=160)
    enabled: bool | None = None
    base_url: str | None = None
    secret_ref: str | None = None
    api_key: str | None = Field(default=None, max_length=65536)
    clear_api_key: bool = False
    credential_backend: CredentialBackend | None = None
    credential_reference: str | None = Field(default=None, max_length=4096)
    delete_previous_credential: bool = False
    options: dict[str, Any] | None = None


class CredentialUpdate(StrictModel):
    api_key: str | None = Field(default=None, max_length=65536)
    clear: bool = False
    credential_backend: CredentialBackend | None = None
    credential_reference: str | None = Field(default=None, max_length=4096)
    delete_previous_credential: bool = False


class PronunciationCreate(StrictModel):
    source_form: str = Field(min_length=1, max_length=512)
    phonetic: str = Field(min_length=1, max_length=1024)
    language: str = Field(default="und", min_length=2, max_length=40)
    backend: str = Field(default="*", min_length=1, max_length=80)
    scope: Literal["global", "session"] = "global"
    session_id: str | None = None
    status: Literal["proposed", "reviewed", "disabled"] = "reviewed"
    alphabet: Literal["respelling"] = "respelling"
    notes: str | None = Field(default=None, max_length=4000)
    metadata: dict[str, Any] = Field(default_factory=dict)
    workspace_id: str | None = Field(default=None, min_length=1, max_length=80)


class PronunciationUpdate(StrictModel):
    source_form: str | None = Field(default=None, min_length=1, max_length=512)
    phonetic: str | None = Field(default=None, min_length=1, max_length=1024)
    language: str | None = Field(default=None, min_length=2, max_length=40)
    backend: str | None = Field(default=None, min_length=1, max_length=80)
    scope: Literal["global", "session"] | None = None
    session_id: str | None = None
    status: Literal["proposed", "reviewed", "disabled"] | None = None
    alphabet: Literal["respelling"] | None = None
    notes: str | None = Field(default=None, max_length=4000)
    metadata: dict[str, Any] | None = None
    workspace_id: str | None = Field(default=None, min_length=1, max_length=80)


class ProviderTestRequest(StrictModel):
    model_id: str | None = None


ModelInputModality = Literal["text", "image", "audio", "video", "pdf"]
ModelOutputModality = Literal["text", "image", "audio"]


def _normalize_modalities(value: Any) -> Any:
    if value is None:
        raise PydanticCustomError("modalities_list", "Modalities must be provided as a list.")
    if not isinstance(value, list):
        return value
    return [item.strip().lower() if isinstance(item, str) else item for item in value]


def _validate_unique_modalities(value: list[str]) -> list[str]:
    if len(set(value)) != len(value):
        raise PydanticCustomError("modalities_unique", "Modalities must be unique.")
    return value


class ModelCreate(StrictModel):
    model_id: str
    is_active: bool = False
    is_default: bool = False
    default_temperature: float | None = None
    default_reasoning_effort: str | None = None
    input_cost_per_million: float | None = Field(default=None, ge=0)
    cached_input_cost_per_million: float | None = Field(default=None, ge=0)
    output_cost_per_million: float | None = Field(default=None, ge=0)
    context_window_tokens: int = Field(default=262_144, ge=4096)
    max_output_tokens: int | None = Field(default=None, ge=1)
    input_modalities: list[ModelInputModality] = Field(
        default_factory=lambda: ["text"], min_length=1, max_length=5
    )
    output_modalities: list[ModelOutputModality] = Field(
        default_factory=lambda: ["text"], min_length=1, max_length=5
    )
    options: dict[str, Any] = Field(default_factory=dict)

    _normalize_input_modalities = field_validator("input_modalities", mode="before")(
        _normalize_modalities
    )
    _normalize_output_modalities = field_validator("output_modalities", mode="before")(
        _normalize_modalities
    )
    _unique_input_modalities = field_validator("input_modalities")(_validate_unique_modalities)
    _unique_output_modalities = field_validator("output_modalities")(_validate_unique_modalities)


class ModelUpdate(StrictModel):
    model_id: str | None = None
    is_active: bool | None = None
    is_default: bool | None = None
    default_temperature: float | None = None
    default_reasoning_effort: str | None = None
    input_cost_per_million: float | None = Field(default=None, ge=0)
    cached_input_cost_per_million: float | None = Field(default=None, ge=0)
    output_cost_per_million: float | None = Field(default=None, ge=0)
    context_window_tokens: int | None = Field(default=None, ge=4096)
    max_output_tokens: int | None = Field(default=None, ge=1)
    input_modalities: list[ModelInputModality] | None = Field(
        default=None, min_length=1, max_length=5
    )
    output_modalities: list[ModelOutputModality] | None = Field(
        default=None, min_length=1, max_length=5
    )
    options: dict[str, Any] | None = None

    _normalize_input_modalities = field_validator("input_modalities", mode="before")(
        _normalize_modalities
    )
    _normalize_output_modalities = field_validator("output_modalities", mode="before")(
        _normalize_modalities
    )
    _unique_input_modalities = field_validator("input_modalities")(_validate_unique_modalities)
    _unique_output_modalities = field_validator("output_modalities")(_validate_unique_modalities)


class PdfRectInput(StrictModel):
    x0: float
    y0: float
    x1: float
    y1: float


class PdfCropInput(StrictModel):
    original_page: int = Field(ge=0)
    rect: PdfRectInput


class PdfWhiteoutInput(PdfCropInput):
    color: list[float] = Field(default_factory=lambda: [1.0, 1.0, 1.0], min_length=3, max_length=3)


class PdfEditRequest(StrictModel):
    source_artifact_id: str
    first_page_side: Literal["left", "right"] = "right"
    crops: list[PdfCropInput] = Field(default_factory=list)
    whiteouts: list[PdfWhiteoutInput] = Field(default_factory=list)
    deleted_pages: list[int] = Field(default_factory=list)


class SubtitleSegmentInput(StrictModel):
    id: str | None = Field(default=None, max_length=80)
    turn_id: str | None = Field(default=None, max_length=120)
    source_passage_ids: list[Annotated[str, Field(min_length=1, max_length=120)]] = Field(
        default_factory=list, max_length=500
    )
    starts_new_turn: bool = Field(default=False, strict=True)
    origin_segment_id: str | None = Field(default=None, max_length=80)
    split_boundary_id: str | None = Field(default=None, max_length=120)
    start_ms: int = Field(ge=0)
    end_ms: int = Field(gt=0)
    text: str = Field(min_length=1)
    speaker: str | None = None
    review_state: Literal["clear", "uncertain"] = "clear"
    review_note: str = Field(default="", max_length=4000)
    evidence_ids: list[str] = Field(
        default_factory=list,
        min_length=0,
        max_length=20,
    )
    uncertain_source_cue_ids: list[Annotated[int, Field(ge=1)]] = Field(
        default_factory=list,
        min_length=0,
        max_length=20,
    )

    @field_validator("evidence_ids")
    @classmethod
    def _validate_evidence_ids(cls, value: list[str]) -> list[str]:
        if any(not 1 <= len(item) <= 120 for item in value):
            raise ValueError("Evidence IDs must be between 1 and 120 characters.")
        return value


class SubtitleReviewRequest(StrictModel):
    source_artifact_id: str | None = None
    translation_of_artifact_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=80,
        description=(
            "Translation stage only: the source-language captions these captions "
            "translate. The captions are then stored exactly as given."
        ),
    )
    expected_source_hash: str | None = Field(default=None, min_length=1, max_length=128)
    expected_revision: int = Field(ge=0)
    segments: list[SubtitleSegmentInput] = Field(min_length=1)
    dry_run: StrictBool = False
    replace_document: StrictBool = Field(
        default=False,
        description=(
            "These captions come from a file and replace the stage's document as a "
            "new revision, with passages of their own. Not with source_artifact_id."
        ),
    )


class SubtitlePassageInput(StrictModel):
    id: str = Field(min_length=1, max_length=120)
    text: str = Field(min_length=1)
    speaker: str | None = None
    start_ms: int = Field(ge=0)
    end_ms: int = Field(gt=0)
    starts_new_turn: bool = Field(default=False, strict=True)
    review_state: Literal["clear", "uncertain"] = "clear"
    review_note: str = Field(default="", max_length=4000)
    deleted: bool = Field(default=False, strict=True)


class SubtitlePassageReviewRequest(StrictModel):
    source_artifact_id: str = Field(min_length=1, max_length=80)
    expected_source_hash: str = Field(min_length=1, max_length=128)
    expected_revision: int = Field(ge=0)
    expected_composition_hash: str = Field(min_length=1, max_length=128)
    passages: list[SubtitlePassageInput] = Field(min_length=1)
    dry_run: StrictBool = False


class SubtitleEvidenceCreateRequest(StrictModel):
    source_artifact_id: str = Field(min_length=1, max_length=80)
    cue_id: int = Field(ge=1)
    reason: str = Field(min_length=1, max_length=4000)
    routes: list[
        Literal[
            "whisper",
            "moss",
            "azure_mai_transcribe_1_5",
            "azure_mai_transcribe_2",
            "azure_mai_transcribe_2_5",
            "parakeet",
            "qwen3",
            "audio_llm",
        ]
    ] = Field(min_length=1, max_length=8)
    audio_model_ids: list[str] = Field(default_factory=list, max_length=3)
    padding_before_ms: int = Field(default=2000, ge=0, le=15000)
    padding_after_ms: int = Field(default=2000, ge=0, le=15000)
    force_refresh: bool = False

    @field_validator("routes")
    @classmethod
    def _validate_routes(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("Routes must be unique.")
        return value

    @field_validator("audio_model_ids")
    @classmethod
    def _validate_audio_model_ids(cls, value: list[str]) -> list[str]:
        normalized = [str(item).strip() for item in value]
        if any(not 1 <= len(item) <= 80 for item in normalized):
            raise ValueError("Audio model IDs must be between 1 and 80 characters.")
        if len(set(normalized)) != len(normalized):
            raise ValueError("Audio model IDs must be unique.")
        return normalized

    @model_validator(mode="after")
    def _validate_audio_route(self) -> SubtitleEvidenceCreateRequest:
        has_route = "audio_llm" in self.routes
        if has_route != bool(self.audio_model_ids):
            raise ValueError(
                "audio_llm requires one or more audio_model_ids, and audio_model_ids "
                "require the audio_llm route."
            )
        return self


class SubtitleEvidenceResolveRequest(StrictModel):
    action: Literal["accepted", "edited", "deleted", "uncertain", "dismissed"]
    candidate_id: str | None = Field(default=None, max_length=120)
    text: str | None = Field(default=None, max_length=16000)
    note: str = Field(default="", max_length=4000)
    expected_revision: str | None = Field(
        default=None,
        pattern=r"^[0-9a-f]{64}$",
        strict=True,
        description="Latest record.revision token; required for a new decision when collaboration is enabled.",
    )

    @model_validator(mode="after")
    def _validate_resolution(self) -> SubtitleEvidenceResolveRequest:
        candidate_id = str(self.candidate_id or "").strip()
        text = str(self.text or "")
        if self.action == "accepted" and not candidate_id:
            raise ValueError("Accepted evidence requires candidate_id.")
        if self.action == "edited" and not text.strip():
            raise ValueError("Edited evidence requires nonblank text.")
        if self.action == "uncertain" and not self.note.strip():
            raise ValueError("Uncertain evidence requires a concrete note.")
        if self.action != "accepted" and candidate_id:
            raise ValueError("Only accepted evidence may select a candidate.")
        if self.action != "edited" and self.text is not None:
            raise ValueError("Only edited evidence may provide text.")
        return self


class VoiceCreate(StrictModel):
    name: str = Field(min_length=1, max_length=255)
    language: str | None = Field(default=None, max_length=40)
    description: str | None = None
    voice_category: Literal["male", "female", "androgynous", "unspecified"] = "unspecified"
    profile: VoiceProfile | None = None


class VoiceUpdate(StrictModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    language: str | None = Field(default=None, max_length=40)
    description: str | None = None
    voice_category: Literal["male", "female", "androgynous", "unspecified"] | None = None
    profile: VoiceProfile | None = None


class VoiceTranscriptReview(StrictModel):
    transcript: str = Field(min_length=1)
    language: str | None = Field(default=None, max_length=40)
    expected_voice_revision: int | None = Field(default=None, ge=1)

    @field_validator("transcript", mode="before")
    @classmethod
    def strip_transcript(cls, value: Any) -> Any:
        return value.strip() if isinstance(value, str) else value


class VoiceDesignedSampleCreate(StrictModel):
    artifact_id: str = Field(min_length=1, max_length=160)
    transcript: str = Field(min_length=1, max_length=4000)
    language: str | None = Field(default=None, max_length=40)
    expected_voice_revision: int = Field(ge=1)


class RvcModelUploadRequest(StrictModel):
    pth_artifact_id: str
    index_artifact_id: str


class RvcConvertRequest(StrictModel):
    source_artifact_id: str
    session_id: str | None = None
    settings: dict[str, Any] = Field(default_factory=dict)


class SettingUpdate(StrictModel):
    value: Any


class BundleExportRequest(StrictModel):
    include_sources: bool = True


class BundleImportRequest(StrictModel):
    source_artifact_id: str | None = None
    upload_id: str | None = Field(default=None, min_length=1, max_length=80)
    name: str | None = Field(default=None, min_length=1, max_length=255)

    @model_validator(mode="after")
    def one_bundle(self):
        if (self.source_artifact_id is None) == (self.upload_id is None):
            raise ValueError("Give either source_artifact_id or upload_id.")
        return self


class XttsModelFromUploads(StrictModel):
    """The four bundle files, each sent with the chunked upload and not completed."""

    model_id: str = Field(min_length=1, max_length=512)
    upload_ids: list[str] = Field(min_length=4, max_length=4)


class SourceUrlRequest(StrictModel):
    url: str = Field(min_length=8, max_length=4096)


class SourceReuseRequest(StrictModel):
    artifact_id: str


class SessionSettingsUpdate(StrictModel):
    value: dict[str, Any] = Field(default_factory=dict)


class OutcomePlanUpdate(StrictModel):
    value: dict[str, Any]


class SourceAttachRequest(StrictModel):
    source_asset_id: str
    role: str = Field(default="primary", min_length=1, max_length=80)


class SubtitleAlignRequest(StrictModel):
    method: Literal["ctc", "ctc_asr_fallback"] = "ctc"
    expected_revision: int = Field(ge=0)


class SourcePassagePreviewRequest(StrictModel):
    source_passages: dict[str, Any] = Field(default_factory=dict)


class SourcePassageRebuildRequest(StrictModel):
    expected_source_revision_id: str = Field(min_length=1, max_length=80)
    expected_source_content_hash: str = Field(min_length=1, max_length=256)
    expected_settings_revision: int = Field(ge=0)
    expected_settings_hash: str = Field(min_length=1, max_length=256)
    source_passages: dict[str, Any] = Field(default_factory=dict)


class LeftOutPutBackRequest(StrictModel):
    entry_ids: list[str] = Field(default_factory=list, max_length=500)
    reason: str | None = Field(default=None, max_length=80)
    expected_clean_text_artifact_id: str | None = Field(default=None, max_length=80)
    expected_content_hash: str | None = Field(default=None, max_length=256)
    take_back: bool = False


class SourceUpdateRequest(StrictModel):
    display_name: str = Field(min_length=1, max_length=255)


class MediaEditPrepareRequest(StrictModel):
    force: bool = False
    keep_cuts: bool = True


class MediaEditProposeRequest(StrictModel):
    revision: StrictInt = Field(ge=1)
    instructions: StrictStr = Field(min_length=1, max_length=10000)
    model: StrictStr | None = Field(default=None, max_length=512)

    @field_validator("instructions")
    @classmethod
    def _strip_instructions(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("instructions must not be empty")
        return normalized

    @field_validator("model")
    @classmethod
    def _strip_model(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        if not normalized:
            raise ValueError("model must not be empty")
        return normalized


class MediaEditRenderRequest(StrictModel):
    revision: StrictInt = Field(ge=1)
    subtitles_only: StrictBool = False


class MediaEditKeepRange(StrictModel):
    id: str | None = Field(default=None, min_length=1, max_length=120)
    start_ms: int = Field(ge=0)
    end_ms: int = Field(gt=0)
    label: str | None = Field(default=None, max_length=255)


class MediaEditUpdateRequest(StrictModel):
    keep_ranges: list[MediaEditKeepRange] = Field(max_length=1000)
    instructions: str | None = Field(default=None, max_length=10000)
    reviewed: bool | None = None


class MediaEditBoundaryRequest(StrictModel):
    cut_index: StrictInt = Field(ge=1)
    edge: Literal["start", "end"]
    position_ms: StrictInt | None = Field(default=None, ge=0)
    delta_ms: StrictInt | None = None

    @model_validator(mode="after")
    def validate_target(self) -> MediaEditBoundaryRequest:
        if (self.position_ms is None) == (self.delta_ms is None):
            raise ValueError("Exactly one of position_ms or delta_ms is required.")
        if self.delta_ms == 0:
            raise ValueError("delta_ms must be nonzero.")
        return self


class StageSelectionUpdate(StrictModel):
    artifact_id: str | None = None


class ChunkUploadInitialize(StrictModel):
    attach_to_session: StrictBool = True
    filename: str = Field(min_length=1, max_length=1024)
    size_bytes: int = Field(gt=0)
    mime_type: str | None = Field(default=None, max_length=160)
    session_id: str | None = None
    workspace_id: str | None = Field(default=None, min_length=1, max_length=80)
    sha256: str | None = Field(default=None, min_length=64, max_length=64)
    chunk_size: int = Field(default=8 * 1024 * 1024, ge=1024 * 1024, le=16 * 1024 * 1024)

    @model_validator(mode="after")
    def staged_upload_requires_session(self):
        if not self.attach_to_session and not self.session_id:
            raise ValueError("Staged uploads require an explicit session.")
        return self


# The longest manual pause a block can be given, in milliseconds, at creation or
# by an edit. ``pandrator_mcp`` cannot import it, so it keeps its own copy; a test
# pins the two equal.
SEGMENT_PAUSE_MAX_MS = 60_000


class GenerationSegmentCreate(StrictModel):
    text: str = Field(min_length=1)
    source_segment_ids: list[str | int] = Field(default_factory=list)
    alignment_group: str | None = Field(default=None, max_length=64)
    node_kind: Literal["paragraph", "heading", "chapter_marker", "subtitle_cue"] = "paragraph"
    paragraph_break_after: bool = False
    speaker: str | None = Field(default=None, max_length=160)
    voice_id: str | None = None
    voice: str | None = Field(default=None, max_length=255)
    language: str | None = Field(default=None, max_length=40)
    silence_after_ms: int = Field(
        default=0,
        ge=0,
        le=SEGMENT_PAUSE_MAX_MS,
        description=(
            "A supplied pause after the block, in milliseconds (0-60000); it is kept as "
            "the block's manual pause."
        ),
    )


class GenerationPlanCreate(StrictModel):
    source_revision_id: str | None = None
    segments: list[GenerationSegmentCreate] = Field(min_length=1)
    settings: dict[str, Any] = Field(default_factory=dict)


class GenerationSegmentSelector(StrictModel):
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


class GenerationSplitBoundary(StrictModel):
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


class GenerationTopologyEdit(StrictModel):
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


class GenerationPlanBatchRequest(StrictModel):
    expected_revision_id: str = Field(min_length=1, max_length=80)
    operations: list[GenerationTopologyEdit] = Field(min_length=1, max_length=50)


class GenerationPlanTopologyRequest(StrictModel):
    """One immutable, typed generation-plan topology edit."""

    expected_revision_id: str = Field(min_length=1, max_length=80)
    action: Literal["split", "merge", "restore", "resegment"]
    segment_id: str | None = Field(default=None, min_length=1, max_length=80)
    cursor: StrictInt | None = None
    text_layer: Literal["display", "speech"] | None = None
    passage_boundary_id: str | None = Field(default=None, pattern=r"^pb-[0-9a-f]{24}$")
    left_segment_id: str | None = Field(default=None, min_length=1, max_length=80)
    right_segment_id: str | None = Field(default=None, min_length=1, max_length=80)
    target_revision_id: str | None = Field(default=None, min_length=1, max_length=80)

    segment_ids: list[Annotated[str, Field(min_length=1, max_length=80)]] | None = Field(
        default=None, min_length=1, max_length=100
    )
    boundaries: list[StrictInt] | None = Field(default=None, max_length=199)
    max_chars: StrictInt | None = Field(default=None, ge=40, le=4000)

    @model_validator(mode="after")
    def validate_action_shape(self) -> GenerationPlanTopologyRequest:
        fields = {
            "segment_ids": self.segment_ids,
            "boundaries": self.boundaries,
            "max_chars": self.max_chars,
            "segment_id": self.segment_id,
            "cursor": self.cursor,
            "text_layer": self.text_layer,
            "left_segment_id": self.left_segment_id,
            "right_segment_id": self.right_segment_id,
            "target_revision_id": self.target_revision_id,
            "passage_boundary_id": self.passage_boundary_id,
        }
        required: set[str]
        if self.action == "split":
            required = {"segment_id", "cursor", "text_layer"}
        elif self.action == "merge":
            required = {"left_segment_id", "right_segment_id"}
        elif self.action == "resegment":
            required = {"segment_ids"}
        else:
            required = {"target_revision_id"}
        missing = sorted(key for key in required if fields[key] is None)
        forbidden = sorted(
            key
            for key, value in fields.items()
            if key not in required
            and value is not None
            and not (self.action == "split" and key == "passage_boundary_id")
            and not (self.action == "resegment" and key in {"boundaries", "max_chars"})
        )
        if missing or forbidden:
            details = []
            if missing:
                details.append(f"missing {', '.join(missing)}")
            if forbidden:
                details.append(f"forbidden {', '.join(forbidden)}")
            raise ValueError(f"Invalid {self.action} topology operation ({'; '.join(details)}).")
        if self.action == "split" and self.cursor is not None and not isinstance(self.cursor, int):
            raise ValueError("Split cursor must be an integer.")
        if self.boundaries is not None and self.max_chars is not None:
            raise ValueError("Choose explicit boundaries or max_chars, not both.")
        return self


class GenerationSegmentUpdate(StrictModel):
    text: str | None = Field(default=None, min_length=1)
    optimized_text: str | None = None
    node_kind: Literal["paragraph", "heading", "chapter_marker", "subtitle_cue"] | None = None
    paragraph_break_after: bool | None = None
    voice_id: str | None = None
    voice: str | None = Field(default=None, max_length=255)
    language: str | None = Field(default=None, max_length=40)
    silence_after_ms: int | None = Field(
        default=None,
        ge=0,
        le=SEGMENT_PAUSE_MAX_MS,
        description=(
            "The block's manual pause after it, in milliseconds (0-60000); it overrides the "
            "pause rules. Null clears it, so the rules apply again. Changed alone, or only with "
            "marked, on the active plan revision, it keeps "
            "the block, the revision and their audio: "
            "the audio needs only re-assembly, and a reviewed revision reads as unreviewed "
            "until it is reviewed again."
        ),
    )
    marked: bool | None = None
    removed: bool | None = None


class GenerationSegmentBatchUpdateItem(StrictModel):
    id: str = Field(min_length=1)
    revision: int = Field(ge=1)
    changes: GenerationSegmentUpdate


class GenerationSegmentBatchUpdate(StrictModel):
    updates: list[GenerationSegmentBatchUpdateItem] = Field(
        min_length=1,
        max_length=20_000,
    )


class GenerationStartRequest(StrictModel):
    speech_plan_revision_id: str | None = Field(default=None, min_length=1, max_length=80)
    stale_only: bool = False
    missing_only: bool = False
    expected_selection_hash: str | None = Field(default=None, min_length=1, max_length=128)
    run_override: dict[str, Any] = Field(default_factory=dict)
    # This intentionally remains distinct from a normal run override.  It is
    # applied only to the requested segment set, after any saved per-segment
    # voice/language choices, and is retained in the immutable run snapshot.
    selected_segment_override: dict[str, Any] = Field(default_factory=dict)
    segment_ids: list[str] = Field(default_factory=list)
    generation_run_id: str | None = None
    settings_source: Literal["current", "matching_run", "run"] | None = None
    settings_source_run_id: str | None = Field(default=None, min_length=1, max_length=80)
    operation: Literal["generate", "regenerate", "rvc"] = "generate"
    # Casting with no adopted speaker plan voices dialogue from each block's own
    # markup. A start is refused when an earlier revision adopted one, unless
    # the caller acknowledges that here.
    allow_without_speaker_plan: bool = False

    @model_validator(mode="after")
    def validate_settings_source(self) -> "GenerationStartRequest":
        if self.settings_source == "run" and not self.settings_source_run_id:
            raise ValueError("settings_source_run_id is required when settings_source is 'run'.")
        if self.settings_source in {"current", "matching_run"} and self.settings_source_run_id:
            raise ValueError(
                "settings_source_run_id can only be used when settings_source is 'run' or omitted."
            )
        return self


class OptimizationReviewItem(StrictModel):
    index: int = Field(ge=0)
    text: str = Field(min_length=1)


class OptimizationReviewRequest(StrictModel):
    items: list[OptimizationReviewItem] = Field(min_length=1)


class TimingRepairRequest(StrictModel):
    """An explicit timing repair; ``preview`` queues a read-only planning job."""

    preview: bool = Field(
        default=False,
        description=(
            "When true, queue a CPU-only `generation.repair-preview` job that "
            "lists the candidates, thresholds and synthesis calls a repair "
            "would make, without synthesising audio or changing the plan. "
            "Poll the returned job."
        ),
    )


class OutputAssemblyCreateRequest(StrictModel):
    generation_run_id: str | None = None
    audio_version_side: Literal["before", "after"] = "after"
    run_override: dict[str, Any] = Field(default_factory=dict)


class OutputMixPreviewRequest(StrictModel):
    generation_run_id: str = Field(min_length=1, max_length=160)
    audio_version_side: Literal["before", "after"] = "after"
    start_seconds: float | None = Field(default=None, ge=0.0, le=604800.0)
    duration_seconds: float = Field(default=12.0, ge=4.0, le=30.0)
    mix_source_gain_db: float = Field(default=0.0, ge=-60.0, le=12.0)
    mix_voice_gain_db: float = Field(default=0.0, ge=-30.0, le=12.0)
    mix_voice_lufs: float = Field(default=-16.0, ge=-30.0, le=-8.0)
    mix_ducking: Literal[
        "off",
        "gentle",
        "balanced",
        "strong",
        "very_strong",
    ] = "strong"
    mix_attack_ms: int = Field(default=25, ge=1, le=2000)
    mix_release_ms: int = Field(default=350, ge=10, le=5000)


class TtsEndpointDiscoveryRequest(StrictModel):
    base_url: str = Field(min_length=8, max_length=2048)
    service_id: str | None = Field(default=None, min_length=1, max_length=160)
    api_key: str | None = Field(default=None, max_length=65536)


class TtsDiscoverSampleRequest(StrictModel):
    base_url: str = Field(min_length=8, max_length=2048)
    api_key: str | None = Field(default=None, max_length=65536)
    speech_path: str = Field(min_length=1, max_length=2048)
    adapter: Literal["openai_compatible", "generic_json"]
    provider: str = Field(min_length=1, max_length=64)
    request_fields: dict[str, str] = Field(default_factory=dict)
    request_defaults: dict[str, Any] = Field(default_factory=dict)
    model: str = Field(default="", max_length=300)
    voice: str = Field(default="", max_length=300)
    text: str = Field(min_length=1, max_length=300)


class TtsVoicePreviewRequest(StrictModel):
    text: str = Field(min_length=1, max_length=1000)
    model: str = Field(default="", max_length=300)
    voice: str = Field(default="", max_length=300)
    voice_id: StrictStr | None = Field(
        default=None,
        min_length=1,
        max_length=80,
        description="Managed voice to select. Linked audio.cpp samples are retained for this audition.",
    )
    language: str = Field(default="", max_length=40)
    generation_prompt: str | None = Field(
        default=None,
        max_length=4000,
        description="Omit or use null to inherit saved directions; an empty string clears them for this audition.",
    )
    seed: int | None = Field(default=None, ge=0, le=4_294_967_295)

    @field_validator("voice_id", mode="before")
    @classmethod
    def trim_voice_identifier(cls, value: Any) -> Any:
        return value.strip() if isinstance(value, str) else value


class ManagerDesiredComponentState(StrictModel):
    present: bool = True
    compute: Literal[
        "auto",
        "cpu",
        "cuda",
        "vulkan",
        "metal",
        "rocm",
        "wgpu",
    ] = "auto"
    quantization: str | None = Field(default=None, max_length=120)
    options: dict[str, Any] = Field(default_factory=dict)


class ManagerPlanRequest(StrictModel):
    kind: Literal[
        "install",
        "update",
        "repair",
        "remove",
        "start",
        "stop",
        "restart",
        "import",
    ]
    desired: dict[str, ManagerDesiredComponentState]
    expected_revision: int | None = Field(default=None, ge=0)


class ManagerReleasePlanRequest(StrictModel):
    """Signed product release envelope forwarded without adding trust inputs."""

    manifest: dict[str, Any]
    expected_revision: int | None = Field(default=None, ge=0)
    offline: bool = False
    start_after_activation: bool = True


class ManagerOperationRequest(StrictModel):
    plan_id: str = Field(min_length=1, max_length=160)
    plan_digest: str = Field(min_length=32, max_length=256)
    accepted_confirmations: list[str] = Field(default_factory=list)


class ManagerRuntimeRequest(StrictModel):
    service_ids: list[str] = Field(default_factory=list)


class AgentRunCreateRequest(StrictModel):
    source_artifact_id: str
    settings: dict[str, Any] = Field(default_factory=dict)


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


class ReviewSplitInspection(StrictModel):
    source_artifact_id: str = Field(min_length=1, max_length=80)
    segment_id: str = Field(min_length=1, max_length=80)
    expected_revision: int = Field(ge=0)
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=30, ge=1, le=100)


class WorkflowInputSelection(StrictModel):
    consumer: Literal["translation", "generation"]
    role: Literal["source", "correction", "translation", "prepared_text", "tts_optimized"]
    artifact_id: str = Field(min_length=1, max_length=80)
    expected_outcome_revision: int = Field(ge=0)
    expected_selection_revision: int = Field(ge=0)
    expected_translation_settings_revision: int | None = Field(default=None, ge=0)
    expected_text_settings_revision: int | None = Field(default=None, ge=0)


class SpeechOptimizationConfiguration(StrictModel):
    mode: Literal["off", "document", "inline"]
    expected_outcome_revision: int = Field(ge=0)
    expected_text_settings_revision: int = Field(ge=0)
    annotation_mode: Literal["off", "dialogue", "speakers"] = "off"
    annotation_only: bool = False

    @model_validator(mode="after")
    def validate_annotations(self):
        if self.annotation_mode != "off" and self.mode != "document":
            raise ValueError("Annotations require document optimization.")
        if self.annotation_only and self.annotation_mode == "off":
            raise ValueError("annotation_only requires an annotation mode.")
        return self


class DispatchRunTerminationRequest(StrictModel):
    expected_status: str = Field(min_length=1, max_length=40)
    action: Literal["cancelled", "superseded"]
    replacement_run_id: str | None = Field(default=None, min_length=1, max_length=120)
    reason: str = Field(min_length=1, max_length=4000)


class EditingDispatchRunTerminationRequest(StrictModel):
    """Cancel or supersede one open editing dispatch run.

    Every field has a default so a bare Cancel request works; a newer
    assistant sends optional fields only when their value differs from it.
    """

    expected_status: str | None = Field(default=None, min_length=1, max_length=40)
    action: Literal["cancelled", "superseded"] = "cancelled"
    reason: str = Field(default="Cancelled.", min_length=1, max_length=4000)
    replacement_run_id: str | None = Field(default=None, min_length=1, max_length=120)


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


SCHEMA_MODELS = {
    model.__name__: model
    for model in (
        ErrorBody,
        SessionCreate,
        SessionUpdate,
        MultilingualSetup,
        SessionForkRequest,
        JobCreate,
        LoginRequest,
        BootstrapRequest,
        ManagerBootstrapRequest,
        TokenCreateRequest,
        AutomationClientCreateRequest,
        WorkflowPlanCreateRequest,
        WorkflowPlanExecuteRequest,
        ProviderCreate,
        ProviderUpdate,
        ProviderTestRequest,
        CredentialUpdate,
        PronunciationCreate,
        PronunciationUpdate,
        ModelCreate,
        ModelUpdate,
        PdfRectInput,
        PdfCropInput,
        PdfWhiteoutInput,
        PdfEditRequest,
        SubtitleSegmentInput,
        SubtitleReviewRequest,
        SubtitlePassageInput,
        SubtitlePassageReviewRequest,
        SubtitleEvidenceCreateRequest,
        SubtitleEvidenceResolveRequest,
        VoiceCreate,
        VoiceUpdate,
        VoiceTranscriptReview,
        VoiceDesignedSampleCreate,
        TtsVoicePreviewRequest,
        ManagerDesiredComponentState,
        ManagerPlanRequest,
        ManagerReleasePlanRequest,
        ManagerOperationRequest,
        ManagerRuntimeRequest,
        RvcModelUploadRequest,
        RvcConvertRequest,
        SettingUpdate,
        BundleExportRequest,
        BundleImportRequest,
        XttsModelFromUploads,
        SourceUrlRequest,
        SourceReuseRequest,
        SessionSettingsUpdate,
        OutcomePlanUpdate,
        SourceAttachRequest,
        SubtitleAlignRequest,
        SourcePassagePreviewRequest,
        SourcePassageRebuildRequest,
        LeftOutPutBackRequest,
        GenerationPlanBatchRequest,
        SourceUpdateRequest,
        MediaEditPrepareRequest,
        MediaEditProposeRequest,
        MediaEditRenderRequest,
        MediaEditKeepRange,
        MediaEditUpdateRequest,
        MediaEditBoundaryRequest,
        StageSelectionUpdate,
        ChunkUploadInitialize,
        GenerationSegmentCreate,
        GenerationPlanCreate,
        GenerationPlanTopologyRequest,
        GenerationSegmentUpdate,
        GenerationSegmentBatchUpdateItem,
        GenerationSegmentBatchUpdate,
        GenerationStartRequest,
        OptimizationReviewItem,
        OptimizationReviewRequest,
        OutputAssemblyCreateRequest,
        OutputMixPreviewRequest,
        TtsEndpointDiscoveryRequest,
        TtsDiscoverSampleRequest,
        AgentRunCreateRequest,
        DispatchRunCreateRequest,
        DispatchRunTerminationRequest,
        EditingDispatchRunTerminationRequest,
        ReviewSplitInspection,
        WorkflowInputSelection,
        SpeechOptimizationConfiguration,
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
