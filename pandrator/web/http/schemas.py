"""Pydantic API schemas shared with OpenAPI generation."""

from __future__ import annotations

from typing import Annotated, Any, Literal, get_args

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


def _not_null(*names: str):
    """Leave a field out to keep its value; null is for those that may be empty."""

    def refuse(value: object) -> object:
        if value is None:
            raise ValueError("This cannot be null. Leave it out to keep its value.")
        return value

    return field_validator(*names, mode="before")(refuse)


WorkflowKind = Literal["audiobook", "subtitles", "voiceover", "media_edit"]


class SessionCreate(StrictModel):
    name: str = Field(min_length=1, max_length=255)
    workflow_kind: WorkflowKind = "audiobook"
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
    workflow_kind: WorkflowKind | None = None
    interface_mode: Literal["simple", "advanced"] | None = Field(
        default=None,
        json_schema_extra={"anyOf": [{"type": "string", "enum": ["simple", "advanced"]}]},
    )
    source_language: str | None = Field(default=None, min_length=2, max_length=40)
    target_language: str | None = Field(default=None, min_length=2, max_length=40)
    workflow_preset: str | None = None
    included_stages: list[str] | None = None
    multilingual_setup: MultilingualSetup | None = None

    _keep_or_change = _not_null(
        "name",
        "workflow_kind",
        "interface_mode",
        "source_language",
        "workflow_preset",
        "included_stages",
    )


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

    _keep_or_change = _not_null("provider_key", "label", "enabled", "options")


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
    model_id: str = Field(min_length=1, max_length=255, pattern=r"\S")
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
    model_id: str | None = Field(default=None, min_length=1, max_length=255, pattern=r"\S")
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

    _keep_or_change = _not_null(
        "model_id",
        "is_active",
        "is_default",
        "context_window_tokens",
        "input_modalities",
        "output_modalities",
        "options",
    )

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


class SubtitleRowInput(StrictModel):
    """One subtitle as it is to be shown."""

    origin_ids: list[str] = Field(
        default_factory=list,
        max_length=50,
        description=(
            "The rows of the version named in source_artifact_id that this one was made from: "
            "one for a row that was kept, moved or changed, and for each half of a divided one; "
            "several for joined rows; none for a new row."
        ),
    )
    start_ms: int = Field(ge=0)
    end_ms: int = Field(gt=0)
    text: str = Field(min_length=1)
    speaker: str | None = None
    starts_new_turn: StrictBool = Field(
        default=False, description="A new utterance begins with this row."
    )
    review_state: Literal["clear", "uncertain"] = "clear"
    review_note: str = Field(default="", max_length=4000)
    evidence_ids: list[str] = Field(default_factory=list, max_length=20)
    uncertain_source_cue_ids: list[int] = Field(default_factory=list, max_length=20)


class SubtitleLayoutRequest(StrictModel):
    source_artifact_id: str = Field(min_length=1, max_length=80)
    expected_source_hash: str = Field(min_length=1, max_length=128)
    expected_revision: int = Field(ge=0)
    expected_composition_hash: str = Field(min_length=1, max_length=128)
    dry_run: StrictBool = False


class SubtitleRowsRequest(StrictModel):
    source_artifact_id: str = Field(min_length=1, max_length=80)
    expected_source_hash: str = Field(min_length=1, max_length=128)
    expected_revision: int = Field(ge=0)
    rows: list[SubtitleRowInput] = Field(min_length=1)
    break_long_lines: StrictBool = Field(
        default=False,
        description=(
            "Divide the text of a new or changed row into lines where it has no line break "
            "of its own and is longer than the project's line length."
        ),
    )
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

    @field_validator("value")
    @classmethod
    def names_a_kind_of_project(cls, value: dict[str, Any]) -> dict[str, Any]:
        # It becomes the kind of the project.
        if value.get("workflow_kind") not in (None, "", *get_args(WorkflowKind)):
            raise ValueError(f"workflow_kind must be one of {', '.join(get_args(WorkflowKind))}.")
        return value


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


class EditingDispatchRunTerminationRequest(StrictModel):
    """Cancel or supersede one open editing dispatch run.

    Every field has a default so a bare Cancel request works; a newer
    assistant sends optional fields only when their value differs from it.
    """

    expected_status: str | None = Field(default=None, min_length=1, max_length=40)
    action: Literal["cancelled", "superseded"] = "cancelled"
    reason: str = Field(default="Cancelled.", min_length=1, max_length=4000)
    replacement_run_id: str | None = Field(default=None, min_length=1, max_length=120)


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
        SubtitleLayoutRequest,
        SubtitleRowInput,
        SubtitleRowsRequest,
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
        EditingDispatchRunTerminationRequest,
        ReviewSplitInspection,
        WorkflowInputSelection,
        SpeechOptimizationConfiguration,
    )
}
