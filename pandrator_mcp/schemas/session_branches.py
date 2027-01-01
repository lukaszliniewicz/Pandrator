"""Revision-safe forks and independent multilingual translation branches."""

import json
from typing import Annotated, Any, Literal

from pydantic import (
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    field_validator,
    model_validator,
)

from .common import IdempotencyKey, ToolInput
from .sessions import SettingSection, _guard_settings

_KEY = r"^[A-Za-z0-9][A-Za-z0-9._:-]{7,199}$"


class ForkSessionInput(ToolInput):
    session_id: str = Field(min_length=1, max_length=80)
    checkpoint_artifact_id: str = Field(min_length=1, max_length=80)
    expected_revision: int = Field(ge=1)
    idempotency_key: IdempotencyKey
    name: str | None = Field(default=None, min_length=1, max_length=255)
    carry_media_assets: bool = True
    target_language: str | None = Field(default=None, min_length=2, max_length=40)


class GetTranslationProjectInput(ToolInput):
    session_id: str = Field(min_length=1, max_length=80)
    view: Literal["summary", "full"] = "summary"


class CreateTranslationProjectInput(ToolInput):
    session_id: str = Field(min_length=1, max_length=80)
    checkpoint_artifact_id: str = Field(min_length=1, max_length=80)
    expected_revision: int = Field(ge=1)
    idempotency_key: IdempotencyKey
    name: str | None = Field(default=None, min_length=1, max_length=255)
    create_planned_branches: bool = False


class TranslationBranchTargetInput(ToolInput):
    target_language: str = Field(min_length=2, max_length=40)
    name: str | None = Field(default=None, min_length=1, max_length=255)
    carry_source_subtitle_settings: StrictBool = False


class CreateTranslationBranchesInput(ToolInput):
    project_id: str = Field(min_length=1, max_length=80)
    expected_revision: int = Field(ge=1)
    targets: list[TranslationBranchTargetInput] = Field(min_length=1, max_length=20)
    idempotency_key: IdempotencyKey
    view: Literal["summary", "full"] = Field(
        default="summary",
        description="The updated project as pandrator_get_translation_project returns it.",
    )


class PatchTranslationProjectSettingsInput(ToolInput):
    """One settings merge for every language, with per-language exceptions."""

    project_id: str = Field(min_length=1, max_length=80)
    section: SettingSection
    patch: dict[str, Any] = Field(default_factory=dict)
    idempotency_key: IdempotencyKey
    languages: list[str] | None = Field(
        default=None,
        min_length=1,
        max_length=50,
        description="Target languages to change; all of the project's languages when omitted.",
    )
    exceptions: dict[str, dict[str, Any]] = Field(
        default_factory=dict,
        description='Per language: values merged over patch, for example {"ja": {...}}.',
    )
    expected_revisions: dict[str, StrictInt] | None = Field(
        default=None,
        description="Per language: the section revision last read. Omit to use the current ones.",
    )

    @model_validator(mode="after")
    def validate_values(self):
        values = [self.patch, *self.exceptions.values()]
        for value in values:
            _guard_settings(value)
        try:
            encoded = json.dumps(values, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (TypeError, ValueError) as error:
            raise ValueError("Session settings must be finite JSON values.") from error
        if len(encoded) > 128 * 1024:
            raise ValueError("Session settings exceed the MCP size limit.")
        if not any(values):
            raise ValueError("Give at least one setting in patch or exceptions.")
        return self


class PreviewTranslationProjectOperationInput(ToolInput):
    project_id: StrictStr = Field(min_length=1, max_length=80)
    selected_branch_ids: list[Annotated[StrictStr, Field(min_length=1, max_length=80)]] = Field(
        min_length=1,
        max_length=20,
    )
    expected_project_revision: StrictInt = Field(ge=1)
    action: Literal["translate", "generate", "export", "refresh_outputs"]
    export_kind: Literal["configured", "subtitles"] = "configured"
    expected_translation_artifact_ids: dict[StrictStr, StrictStr] | None = Field(
        default=None, max_length=20
    )
    outputs: list[Literal["dub_audio", "dub_video", "subtitles"]] | None = Field(
        default=None, min_length=1, max_length=3
    )
    override_hold_ids: list[StrictStr] | None = Field(default=None, max_length=50)
    override_note: StrictStr | None = Field(default=None, max_length=2_000)
    mode: Literal["missing", "all"] = "missing"
    idempotency_key: StrictStr = Field(min_length=8, max_length=200, pattern=_KEY)

    @field_validator("selected_branch_ids")
    @classmethod
    def selected_branches_are_unique(cls, values: list[str]) -> list[str]:
        if len(set(values)) != len(values):
            raise ValueError("selected_branch_ids must contain unique branch IDs")
        return values

    @field_validator("outputs")
    @classmethod
    def outputs_are_unique(cls, values: list[str] | None) -> list[str] | None:
        if values is not None and len(set(values)) != len(values):
            raise ValueError("outputs must contain unique output kinds")
        return values


class GetTranslationProjectOperationInput(ToolInput):
    operation_id: StrictStr | None = Field(default=None, min_length=1, max_length=80)
    project_id: StrictStr | None = Field(
        default=None,
        min_length=1,
        max_length=80,
        description="Instead of operation_id: list the newest operations of this project.",
    )

    @model_validator(mode="after")
    def names_one_of_both(self):
        if (self.operation_id is None) == (self.project_id is None):
            raise ValueError("Give operation_id for one operation, or project_id for the list.")
        return self


class ExecuteTranslationProjectOperationInput(ToolInput):
    operation_id: StrictStr = Field(min_length=1, max_length=80)
    preview_digest: StrictStr = Field(
        min_length=64,
        max_length=64,
        pattern=r"^[0-9a-f]{64}$",
    )
    accepted_confirmations: list[StrictStr] = Field(default_factory=list, max_length=20)
    idempotency_key: StrictStr = Field(min_length=8, max_length=200, pattern=_KEY)


class CancelTranslationProjectOperationInput(ToolInput):
    operation_id: StrictStr = Field(min_length=1, max_length=80)
    idempotency_key: StrictStr = Field(min_length=8, max_length=200, pattern=_KEY)


class RetryTranslationProjectOperationPreviewInput(ToolInput):
    operation_id: StrictStr = Field(min_length=1, max_length=80)
    expected_project_revision: StrictInt = Field(ge=1)
    idempotency_key: StrictStr = Field(min_length=8, max_length=200, pattern=_KEY)


class GetTranslationProjectExportManifestInput(ToolInput):
    operation_id: StrictStr = Field(min_length=1, max_length=80)


class RequestTranslationProjectExportBundleInput(ToolInput):
    operation_id: StrictStr = Field(min_length=1, max_length=80)
    expected_manifest_digest: StrictStr = Field(
        min_length=64,
        max_length=64,
        pattern=r"^[0-9a-f]{64}$",
    )
    idempotency_key: StrictStr = Field(min_length=8, max_length=200, pattern=_KEY)


_UUID = r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"


class CreateTranslationBranchHoldInput(ToolInput):
    branch_id: StrictStr = Field(min_length=1, max_length=80)
    holder: StrictStr = Field(min_length=1, max_length=80)
    ref: StrictStr = Field(min_length=1, max_length=255)
    label: StrictStr = Field(min_length=1, max_length=120)
    expires_at: StrictStr | None = Field(default=None, min_length=1, max_length=64)
    request_key: StrictStr = Field(pattern=_UUID)


class ReleaseTranslationBranchHoldInput(ToolInput):
    branch_id: StrictStr = Field(min_length=1, max_length=80)
    hold_id: StrictStr = Field(min_length=1, max_length=80)
    expected_revision: StrictInt = Field(ge=1)
    note: StrictStr = Field(min_length=1, max_length=2_000)


class ListTranslationBranchHoldsInput(ToolInput):
    branch_id: StrictStr = Field(min_length=1, max_length=80)
    include: Literal["live", "all"] | None = Field(
        default=None,
        description="Use all to include released and expired holds.",
    )


class ListTranslationBranchOutputsInput(ToolInput):
    branch_id: StrictStr = Field(min_length=1, max_length=80)
    kind: Literal["dub_audio", "dub_video", "subtitles"]


SESSION_BRANCH_INPUT_MODELS = (
    ForkSessionInput,
    GetTranslationProjectInput,
    CreateTranslationProjectInput,
    CreateTranslationBranchesInput,
    PatchTranslationProjectSettingsInput,
    PreviewTranslationProjectOperationInput,
    GetTranslationProjectOperationInput,
    ExecuteTranslationProjectOperationInput,
    CancelTranslationProjectOperationInput,
    RetryTranslationProjectOperationPreviewInput,
    GetTranslationProjectExportManifestInput,
    RequestTranslationProjectExportBundleInput,
    CreateTranslationBranchHoldInput,
    ReleaseTranslationBranchHoldInput,
    ListTranslationBranchHoldsInput,
    ListTranslationBranchOutputsInput,
)
