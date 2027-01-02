"""Strict bounded request and response contracts for public project links."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

_UUID_PATTERN = (
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
UuidString = Annotated[
    str,
    StringConstraints(
        strict=True,
        min_length=36,
        max_length=36,
        pattern=_UUID_PATTERN,
    ),
]
LinkMode = Literal["manage_project", "review_translation"]
SubmissionStatus = Literal["pending", "accepted", "rejected"]
_MAX_OFFSET = 2**63 - 1


class _StrictRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class PublicSharingSettingsRequest(_StrictRequest):
    expected_revision: int = Field(ge=0)
    enabled: bool
    public_origin: str | None


class PublicSharingHosting(BaseModel):
    observed_origin: str
    canonical_origin: str
    secure_transport: bool
    secure_cookies: bool
    trusted_hosts: list[str]
    proxy_hops: int = Field(ge=0)


class PublicSharingSettingsResponse(BaseModel):
    enabled: bool
    public_origin: str | None
    revision: int = Field(ge=0)
    hosting: PublicSharingHosting


class ProjectLinkCreateRequest(_StrictRequest):
    label: str = Field(min_length=1, max_length=80)
    mode: LinkMode
    expires_in_days: int = Field(default=7, ge=1, le=30)
    target_artifact_id: UuidString | None = None
    show_original: bool = Field(
        default=False, description="Reviewers see the original text above each passage."
    )
    allow_video: bool = Field(
        default=False, description="Reviewers can play the video of the project."
    )
    request_key: UuidString

    @field_validator("label")
    @classmethod
    def nonblank_label(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("label must not be blank")
        return value

    @model_validator(mode="after")
    def target_matches_mode(self) -> ProjectLinkCreateRequest:
        if (self.mode == "review_translation") != (self.target_artifact_id is not None):
            raise ValueError("target_artifact_id must match the selected link mode")
        if self.mode != "review_translation" and (self.show_original or self.allow_video):
            raise ValueError("show_original and allow_video are for review links only")
        return self


class ProjectLinkRevokeRequest(_StrictRequest):
    expected_revision: int = Field(ge=1)


class PublicLinkRedeemRequest(_StrictRequest):
    token: str = Field(min_length=1, max_length=256)


class PublicReviewQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=50, ge=1, le=100)


SegmentId = Annotated[str, Field(min_length=1, max_length=36)]


class TranslationChange(_StrictRequest):
    segment_id: SegmentId
    text: str = Field(min_length=1, max_length=20_000)


class PublicTranslationSubmissionRequest(_StrictRequest):
    expected_source_hash: str = Field(min_length=1, max_length=128)
    changes: list[TranslationChange] = Field(
        max_length=5000, description="Empty if everything was read and nothing has to change."
    )
    reviewer_label: str | None = Field(default=None, max_length=80)


class LinkSubmissionsQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: SubmissionStatus = "pending"
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=25, ge=1, le=100)


class SubmissionDetailQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    offset: int = Field(default=0, ge=0, le=_MAX_OFFSET)
    limit: int = Field(default=50, ge=1, le=100)


class PublicSubmissionListQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    offset: int = Field(default=0, ge=0, le=_MAX_OFFSET)
    limit: int = Field(default=25, ge=1, le=100)


class SubmissionAcceptRequest(_StrictRequest):
    expected_revision: int = Field(ge=1)
    expected_source_hash: str = Field(min_length=1, max_length=128)
    expected_document_revision: int = Field(ge=1)
    expected_selected_artifact_id: UuidString
    keep: list[SegmentId] = Field(
        default_factory=list,
        max_length=5000,
        description="Undecided sentences that stay as they are in the present version.",
    )
    take: list[SegmentId] = Field(
        default_factory=list,
        max_length=5000,
        description="Undecided sentences that get the words that were handed in.",
    )


class SubmissionRejectRequest(_StrictRequest):
    expected_revision: int = Field(ge=1)
    note: str | None = Field(default=None, max_length=2000)


class ProjectLink(BaseModel):
    id: UuidString
    project_id: UuidString
    root_session_id: UuidString
    label: str
    mode: LinkMode
    revision: int = Field(ge=1)
    target_session_id: UuidString | None
    target_artifact_id: UuidString | None
    target_revision_id: UuidString | None
    target_hash: str | None
    target_revision_number: int | None
    target_composition_hash: str | None
    original_artifact_id: UuidString | None = Field(
        description="The captions shown as the original, or null when the link shows none."
    )
    video_artifact_id: UuidString | None = Field(
        description="The video that the link plays, or null when it plays none."
    )
    expires_at: str
    revoked_at: str | None


class ListedProjectLink(ProjectLink):
    ended: (
        Literal[
            "revoked",
            "expired",
            "password_changed",
            "issuer_left",
            "translation_changed",
            "unavailable",
        ]
        | None
    ) = Field(description="Why the link opens nothing any more, or null while it works.")


class ProjectLinkListResponse(BaseModel):
    items: list[ListedProjectLink]


class ProjectLinkCreateResponse(BaseModel):
    link: ProjectLink
    url: str | None
    already_created: bool


class ProjectLinkResponse(BaseModel):
    link: ProjectLink


class PublicLinkRedeemResponse(BaseModel):
    link: ProjectLink
    csrf_token: str


class PublicReviewItem(BaseModel):
    id: str
    ordinal: int
    start_ms: int | None
    end_ms: int | None
    text: str
    original: str | None = Field(description="What is said during the passage, if it is shown.")


class PublicReviewVideo(BaseModel):
    content_url: str
    mime_type: str | None


class PublicTranslationReviewResponse(BaseModel):
    link_id: UuidString
    project_id: UuidString
    label: str
    mode: Literal["review_translation"]
    target_artifact_id: UuidString
    target_hash: str
    document_revision: int = Field(ge=1)
    target_is_head: bool
    head_revision: int = Field(ge=0)
    total: int = Field(ge=0)
    offset: int = Field(ge=0)
    limit: int = Field(ge=1, le=100)
    original: Literal["shown", "unavailable"] | None = Field(
        description="Null when this link does not show the original text."
    )
    video_allowed: bool
    video: PublicReviewVideo | None = Field(
        description="Null when this link plays no video, or when its file is no longer there."
    )
    items: list[PublicReviewItem]


class PublicTranslationSubmissionResponse(BaseModel):
    submission_id: UuidString
    status: SubmissionStatus
    revision: int = Field(ge=1)
    change_count: int = Field(ge=0)
    created_at: str


class LinkSubmissionSummary(PublicTranslationSubmissionResponse):
    link_id: UuidString
    link_label: str
    reviewer_label: str | None
    reviewer_label_verified: bool
    reviewed_at: str | None
    reviewed_by_user_id: UuidString | None
    accepted_artifact_id: UuidString | None
    rejection_note: str | None


class PublicSubmissionSummary(PublicTranslationSubmissionResponse):
    reviewer_label: str | None
    reviewed_at: str | None
    rejection_note: str | None


class PublicSubmissionsResponse(BaseModel):
    items: list[PublicSubmissionSummary]
    offset: int = Field(ge=0)
    limit: int = Field(ge=1, le=100)


class LinkSubmissionsResponse(BaseModel):
    items: list[LinkSubmissionSummary]
    offset: int = Field(ge=0)
    limit: int = Field(ge=1, le=100)


class SubmissionChangeDetail(BaseModel):
    segment_id: str
    ordinal: int | None
    start_ms: int | None
    end_ms: int | None
    before: str | None
    after: str


class LaidSubmissionChange(SubmissionChangeDetail):
    state: Literal["free", "already_there", "both_changed", "no_place"] | None = Field(
        default=None,
        description=(
            "How the change meets the present version: nobody else touched the sentence, it reads "
            "like this already, somebody else has changed it as well, or it is gone, divided or "
            "joined. Null once the submission is settled."
        ),
    )
    present: str | None = Field(default=None, description="What the sentence reads now.")


class LinkSubmissionDetailResponse(BaseModel):
    submission: LinkSubmissionSummary
    project_id: UuidString
    target_artifact_id: UuidString
    target_hash: str
    document_revision: int = Field(ge=1)
    target_composition_hash: str
    selected_artifact_id: UuidString | None
    selected_hash: str | None = None
    selected_revision: int | None = None
    undecided: list[str] = Field(description="Sentences that need a decision before accepting.")
    changes: list[LaidSubmissionChange]
    total: int = Field(ge=0)
    offset: int = Field(ge=0)
    limit: int = Field(ge=1, le=100)
    source_unavailable: bool = False


class PublicSubmissionDetailResponse(BaseModel):
    submission: PublicSubmissionSummary
    changes: list[SubmissionChangeDetail]
    total: int = Field(ge=0)
    offset: int = Field(ge=0)
    limit: int = Field(ge=1, le=100)
    source_unavailable: bool = False


class ProjectLinkServiceModel(BaseModel):
    id: str
    label: str | None = None
    family: str | None = None
    voice_mode: str | None = None
    available: bool | None = None
    online: bool | None = None
    loaded: bool | None = None
    supported_languages: list[str] | None = None


class ProjectLinkService(BaseModel):
    id: str
    name: str | None = None
    adapter: str | None = None
    available: bool | None = None
    online: bool | None = None
    supports_voice_cloning: bool | None = None
    supports_predefined_voices: bool | None = None
    has_multiple_models: bool | None = None
    models: list[str]
    model_catalog: list[ProjectLinkServiceModel]


class ProjectLinkServiceWarning(BaseModel):
    code: str
    service_id: str
    model_id: str


class ProjectLinkServicesResponse(BaseModel):
    services: list[ProjectLinkService]
    session_id: UuidString
    scope: Literal["project"]
    can_edit: Literal[False]
    warnings: list[ProjectLinkServiceWarning]


PUBLIC_LINK_SCHEMAS = {
    model.__name__: model
    for model in (
        PublicSharingSettingsRequest,
        PublicSharingHosting,
        PublicSharingSettingsResponse,
        ProjectLinkCreateRequest,
        ProjectLinkRevokeRequest,
        PublicLinkRedeemRequest,
        TranslationChange,
        PublicTranslationSubmissionRequest,
        SubmissionAcceptRequest,
        SubmissionRejectRequest,
        ProjectLink,
        ListedProjectLink,
        ProjectLinkListResponse,
        ProjectLinkCreateResponse,
        ProjectLinkResponse,
        PublicLinkRedeemResponse,
        PublicReviewItem,
        PublicReviewVideo,
        PublicTranslationReviewResponse,
        PublicTranslationSubmissionResponse,
        LinkSubmissionSummary,
        PublicSubmissionSummary,
        PublicSubmissionsResponse,
        LinkSubmissionsResponse,
        SubmissionChangeDetail,
        LinkSubmissionDetailResponse,
        PublicSubmissionDetailResponse,
        ProjectLinkServiceModel,
        ProjectLinkService,
        ProjectLinkServiceWarning,
        ProjectLinkServicesResponse,
    )
}
