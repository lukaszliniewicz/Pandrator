"""Reviewed workflow-plan tool arguments."""

from __future__ import annotations

import json
import re
from typing import Annotated, Any, Literal

from pydantic import Field, field_validator, model_validator

from .common import IdempotencyKey, ToolInput, is_private_setting_name
from .delegation import DelegationExecutionMixin

_SAFE_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{7,199}$")
_PASSIVE_STAGE_ORDER = (
    "correction",
    "translation",
    "speech_optimization",
)


def _guard_overrides(
    value: Any,
    *,
    depth: int = 0,
    budget: list[int] | None = None,
) -> None:
    if depth > 10:
        raise ValueError("Workflow overrides are nested too deeply.")
    counter = budget if budget is not None else [0]
    counter[0] += 1
    if counter[0] > 2_000:
        raise ValueError("Workflow overrides contain too many values.")
    if isinstance(value, dict):
        for key, item in value.items():
            if is_private_setting_name(key):
                raise ValueError(
                    "Workflow overrides cannot contain paths, commands, credentials, or connection endpoints "
                    f"(refused: {str(key)[:80]})."
                )
            _guard_overrides(
                item,
                depth=depth + 1,
                budget=counter,
            )
    elif isinstance(value, (list, tuple)):
        for item in value:
            _guard_overrides(
                item,
                depth=depth + 1,
                budget=counter,
            )


PassiveStage = Literal["correction", "translation", "speech_optimization"]
TargetStage = Literal[
    "transcribe",
    "correct",
    "translate",
    "clean_source",
    "prepare_text",
    "optimize_tts",
    "generate_audio",
    "export",
]
#: What an export may set for itself; all of it left out, the project's own settings hold.
EXPORT_OPTIONS = (
    "generation_run_id",
    "current_recordings",
    "audio_version_side",
    "export_mode",
    "audio_mode",
    "subtitle_mode",
    "subtitle_text_source",
    "subtitle_selection",
    "subtitle_format",
)


class PlanWorkflowInput(DelegationExecutionMixin):
    session_id: str = Field(min_length=1, max_length=80)
    target_stage: TargetStage = "generate_audio"
    overrides: dict[str, Any] = Field(default_factory=dict)
    continuation: bool = Field(
        default=True,
        description=(
            "Include the stages before the target that are not finished. false exports only "
            "what is there; naming recordings to export has the same effect."
        ),
    )
    reuse_stages: list[str] = Field(
        default_factory=list,
        max_length=20,
        description=(
            "Prerequisite stages to keep even if their settings or source "
            "changed, such as an accepted passive correction or translation."
        ),
    )
    rerun_stages: list[str] = Field(
        default_factory=list,
        max_length=20,
        description="Prerequisite stages to run again even if their results are current.",
    )
    generation_run_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=80,
        description="Export: what this run recorded.",
    )
    current_recordings: bool = Field(
        default=False,
        description=(
            "Export: the recording chosen now for every passage, whichever run made it. "
            "Leave out generation_run_id."
        ),
    )
    audio_version_side: Literal["before", "after"] | None = Field(
        default=None,
        description="Export, for a run that changed voices: after the change, or before it.",
    )
    export_mode: Literal["media", "audio", "subtitles", "text", "video_book"] | None = Field(
        default=None,
        description="Export: this and what follows, left out, are the project's own settings.",
    )
    audio_mode: Literal["preserve", "mixed", "dubbing_only"] | None = Field(
        default=None,
        description=(
            "mixed keeps the original soundtrack under the voice; dubbing_only replaces it."
        ),
    )
    subtitle_mode: Literal["none", "soft", "burned"] | None = None
    subtitle_text_source: Literal["current", "generation_run", "selected_artifact"] | None = None
    subtitle_selection: Literal["auto", "source", "translation", "dual"] | None = None
    subtitle_format: Literal["srt", "vtt"] | None = None
    passive_stages: tuple[PassiveStage, ...] = Field(
        default=(),
        max_length=3,
        description=(
            "Stages whose text you write yourself, batch by batch. The answer is then the "
            "order of the work with the first call, and no plan to execute yet."
        ),
    )
    expires_in_minutes: int = Field(default=30, ge=1, le=60)
    view: Literal["summary", "full"] = Field(
        default="summary",
        description=(
            "Summary keeps the steps, warnings, confirmations, digest, expiry and "
            "effective settings; full also returns their origins and settings.resolved_snapshot. "
            "Execution accepts either view."
        ),
    )

    @model_validator(mode="after")
    def validate_what_goes_together(self):
        chosen = [name for name in EXPORT_OPTIONS if getattr(self, name)]
        if chosen and self.target_stage != "export":
            raise ValueError(f"{', '.join(chosen)} belongs to an export: target_stage 'export'.")
        if self.generation_run_id and self.current_recordings:
            raise ValueError(
                "Choose one: generation_run_id exports what that run recorded, "
                "current_recordings the recording chosen now for every passage."
            )
        if self.passive_stages:
            if self.target_stage not in {"generate_audio", "export"}:
                raise ValueError(
                    "passive_stages lead to target_stage 'generate_audio' or 'export'."
                )
            if self.generation_run_id or self.current_recordings:
                raise ValueError(
                    "An export of recordings that are there has no passive stages before it."
                )
        return self

    @field_validator("passive_stages")
    @classmethod
    def normalize_passive_stages(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(value) != len(set(value)):
            raise ValueError("Passive workflow stages must be unique.")
        order = {stage: index for index, stage in enumerate(_PASSIVE_STAGE_ORDER)}
        return tuple(sorted(value, key=order.__getitem__))

    def export_options(self) -> dict[str, Any]:
        """What this plan sets for the export, by the names of the output settings."""

        return {name: value for name in EXPORT_OPTIONS if (value := getattr(self, name))}

    @field_validator("overrides")
    @classmethod
    def validate_overrides(
        cls,
        value: dict[str, Any],
    ) -> dict[str, Any]:
        _guard_overrides(value)
        try:
            encoded = json.dumps(
                value,
                ensure_ascii=False,
                separators=(",", ":"),
                allow_nan=False,
            ).encode("utf-8")
        except (TypeError, ValueError) as error:
            raise ValueError("Workflow overrides must be finite JSON values.") from error
        if len(encoded) > 128 * 1024:
            raise ValueError("Workflow overrides exceed the MCP size limit.")
        return value


_PARAMETER_SECTIONS = Literal[
    "text",
    "stt",
    "subtitles",
    "correction",
    "translation",
    "tts",
    "audio",
    "rvc",
    "source_cleaning",
    "output",
]


class DescribeParametersInput(ToolInput):
    """Filtered parameter-definition discovery arguments."""

    sections: tuple[_PARAMETER_SECTIONS, ...] = Field(default=(), max_length=10)
    names: tuple[Annotated[str, Field(min_length=1, max_length=50)], ...] = Field(
        default=(),
        max_length=50,
    )
    workflow_kind: Literal["audiobook", "subtitles", "voiceover", "media_edit"] | None = None
    query: str | None = Field(default=None, max_length=100)
    limit: int = Field(default=100, ge=1, le=300)

    @field_validator("sections")
    @classmethod
    def validate_sections(
        cls,
        value: tuple[str, ...],
    ) -> tuple[str, ...]:
        if len(value) != len(set(value)):
            raise ValueError("Parameter sections must be unique.")
        return value

    @field_validator("names")
    @classmethod
    def validate_names(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not name.strip() for name in value):
            raise ValueError("Parameter names must not be blank.")
        if len(value) != len(set(value)):
            raise ValueError("Parameter names must be unique.")
        return value

    @field_validator("query")
    @classmethod
    def validate_query(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("Parameter query must not be blank.")
        return value

    @model_validator(mode="after")
    def require_filter(self) -> "DescribeParametersInput":
        if not (self.sections or self.names or self.workflow_kind or self.query):
            raise ValueError("Provide at least one section, name, workflow_kind, or query filter.")
        return self


class ExecuteWorkflowPlanInput(ToolInput):
    plan_id: str = Field(min_length=1, max_length=120)
    plan_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    accepted_confirmations: tuple[str, ...] = Field(
        default=(),
        max_length=20,
    )
    idempotency_key: IdempotencyKey
