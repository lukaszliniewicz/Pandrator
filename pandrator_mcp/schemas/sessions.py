"""Read and revision-safe session tool arguments."""

from __future__ import annotations

import json
import re
from typing import Any, Literal

from pydantic import ConfigDict, Field, PrivateAttr, StrictBool, field_validator, model_validator

from .common import ToolInput

_SAFE_KEY = r"^[A-Za-z0-9][A-Za-z0-9._:-]{7,199}$"
_LANGUAGE = re.compile(r"^[a-z]{2,8}(?:-[a-z0-9]{1,8})*$")
_STAGES = Literal[
    "transcribe",
    "correct",
    "translate",
    "clean_source",
    "prepare_text",
    "optimize_tts",
    "generate_audio",
    "export",
    "edit_media",
]
_SETTING_SECTIONS = Literal[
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
_FORBIDDEN_SETTING_KEYS = frozenset(
    {
        "api_base",
        "api_key",
        "authorization",
        "base_url",
        "ca_bundle",
        "command",
        "connection",
        "credential",
        "credential_reference",
        "endpoint",
        "external_path",
        "host",
        "origin",
        "password",
        "path",
        "port",
        "private_key",
        "qwen_aligner_executable",
        "qwen_aligner_cache_dir",
        "proxy",
        "proxy_origin",
        "secret",
        "token",
        "url",
        "workspace",
    }
)


def _guard_settings(
    value: Any,
    *,
    depth: int = 0,
    budget: list[int] | None = None,
) -> None:
    if depth > 10:
        raise ValueError("Session settings are nested too deeply.")
    counter = budget if budget is not None else [0]
    counter[0] += 1
    if counter[0] > 2_000:
        raise ValueError("Session settings contain too many values.")
    if isinstance(value, dict):
        for key, item in value.items():
            normalized = str(key).strip().lower().replace("-", "_")
            if normalized in _FORBIDDEN_SETTING_KEYS or normalized.endswith(
                (
                    "_api_key",
                    "_command",
                    "_credential",
                    "_endpoint",
                    "_origin",
                    "_password",
                    "_path",
                    "_private_key",
                    "_proxy",
                    "_secret",
                    "_token",
                    "_url",
                )
            ):
                raise ValueError(
                    "Session settings cannot contain paths, commands, "
                    "credentials, or connection endpoints."
                )
            _guard_settings(
                item,
                depth=depth + 1,
                budget=counter,
            )
    elif isinstance(value, (list, tuple)):
        for item in value:
            _guard_settings(
                item,
                depth=depth + 1,
                budget=counter,
            )


class ListSessionsInput(ToolInput):
    limit: int = Field(default=50, ge=1, le=100)
    include_trashed: bool = Field(
        default=False,
        description="Include sessions in recoverable trash in the bounded listing.",
    )
    workflow_kind: (
        Literal[
            "audiobook",
            "subtitles",
            "voiceover",
            "media_edit",
        ]
        | None
    ) = None
    state: str | None = Field(default=None, max_length=40)
    query: str | None = Field(
        default=None,
        max_length=100,
        description="Optional search term to filter sessions by name, language, or identifier.",
    )


class GetSessionInput(ToolInput):
    session_id: str = Field(min_length=1, max_length=80)


class TrashSessionInput(ToolInput):
    """Move one session to recoverable trash using its current revision."""

    session_id: str = Field(min_length=1, max_length=80)
    expected_revision: int = Field(ge=0)


class RestoreSessionInput(ToolInput):
    """Restore one trashed session using its current revision."""

    session_id: str = Field(min_length=1, max_length=80)
    expected_revision: int = Field(ge=0)


class DeleteOutputInput(ToolInput):
    """Permanently remove one requested session output by durable artifact ID."""

    session_id: str = Field(min_length=1, max_length=80)
    artifact_id: str = Field(min_length=1, max_length=80)


class GetWorkflowInput(ToolInput):
    session_id: str = Field(min_length=1, max_length=80)


SubtitleStage = Literal[
    "transcribe",
    "transcription",
    "correct",
    "correction",
    "translate",
    "translation",
    "tts_optimized",
    "tts_optimization",
]


class PreviewSubtitlesInput(ToolInput):
    session_id: str = Field(min_length=1, max_length=80)
    stage: SubtitleStage | None = None
    artifact_id: str | None = Field(default=None, max_length=80)
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=20, ge=1, le=100)
    query: str | None = Field(
        default=None,
        max_length=100,
        description="Optional search term to filter cues by text or speaker.",
    )
    around_ordinal: int | None = Field(
        default=None,
        ge=1,
        description="Center the view on a specific cue ordinal with surrounding context.",
    )
    context: int = Field(
        default=3,
        ge=0,
        le=20,
        description="Number of context cues before and after around_ordinal.",
    )
    start_ordinal: int | None = Field(
        default=None,
        ge=1,
        description="Optional 1-indexed starting cue ordinal to slice.",
    )
    end_ordinal: int | None = Field(
        default=None,
        ge=1,
        description="Optional 1-indexed ending cue ordinal (inclusive) to slice.",
    )


class ReplaceSubtitleTextInput(ToolInput):
    session_id: str = Field(min_length=1, max_length=80)
    stage: SubtitleStage
    expected_revision: int = Field(ge=1)
    search_text: str = Field(
        min_length=1,
        max_length=500,
        description="The substring, word, or pattern to find in subtitle cues.",
    )
    replacement_text: str = Field(
        max_length=500,
        description="The text to replace matching occurrences with.",
    )
    match_case: bool = Field(
        default=False,
        description="Whether case matching should be exact.",
    )
    whole_word: bool = Field(
        default=True,
        description="Whether to match whole words only (prevents accidental substring replacements).",
    )
    is_regex: bool = Field(
        default=False,
        description="Treat search_text as a regular expression.",
    )
    dry_run: bool = Field(
        default=False,
        description="If true, returns matches and proposed diff without mutating the database.",
    )
    idempotency_key: str = Field(min_length=1, max_length=120)


class CuePatchInput(ToolInput):
    model_config = ConfigDict(extra="allow")

    ordinal: int = Field(ge=1, description="The 1-indexed cue number to patch.")
    text: str | None = Field(default=None, max_length=2000, description="New text for this cue.")
    speaker: str | None = Field(default=None, max_length=160, description="New speaker label.")
    start_ms: int | None = Field(
        default=None, ge=0, description="Optional start time in milliseconds."
    )
    end_ms: int | None = Field(default=None, ge=0, description="Optional end time in milliseconds.")

    @model_validator(mode="after")
    def require_change(self) -> "CuePatchInput":
        if (
            self.text is None
            and self.speaker is None
            and self.start_ms is None
            and self.end_ms is None
        ):
            raise ValueError(
                "A cue patch must set at least one of text, speaker, start_ms and end_ms."
            )
        return self


class PatchSubtitleCuesInput(ToolInput):
    session_id: str = Field(min_length=1, max_length=80)
    stage: SubtitleStage
    expected_revision: int = Field(ge=1)
    cues: list[CuePatchInput] = Field(
        min_length=1,
        max_length=100,
        description=(
            "List of cue patches to apply by ordinal. Each item needs ordinal and at "
            "least one of text, speaker, start_ms and end_ms."
        ),
    )
    idempotency_key: str = Field(min_length=1, max_length=120)

    _ignored_cue_fields: list[dict[str, Any]] = PrivateAttr(default_factory=list)


class ImportSubtitlesInput(ToolInput):
    session_id: str = Field(min_length=1, max_length=80)
    stage: SubtitleStage
    expected_revision: int = Field(
        ge=0,
        description="Current subtitle revision; use 0 to create the first document for this stage.",
    )
    srt_content: str | None = Field(
        default=None,
        description="Raw SRT or WebVTT text content to import.",
    )
    filename: str | None = Field(
        default=None,
        max_length=255,
        description=(
            "Relative path of an SRT or WebVTT file inside the workspace exports or source root."
        ),
    )
    translation_of_artifact_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=80,
        description=(
            "Stage translation only: the source-language captions this file translates. "
            "Default: the project's current correction, or else transcription."
        ),
    )
    idempotency_key: str = Field(min_length=1, max_length=120)


class GetSessionSettingsInput(ToolInput):
    session_id: str = Field(min_length=1, max_length=80)
    section: _SETTING_SECTIONS


class ListSourcesInput(ToolInput):
    workspace_id: str | None = Field(default=None, min_length=1, max_length=80)
    state: Literal["current", "trashed"] = "current"
    query: str | None = Field(default=None, max_length=160)
    kind: str | None = Field(default=None, max_length=80)
    mime_type: str | None = Field(default=None, max_length=160)
    limit: int = Field(default=50, ge=1, le=100)


class MultilingualSetup(ToolInput):
    target_languages: list[str] = Field(min_length=1, max_length=20)
    generate_voiceover: StrictBool = False
    keep_source_subtitles: StrictBool = True
    carry_source_subtitle_settings: StrictBool = False

    @field_validator("target_languages")
    @classmethod
    def normalize_languages(cls, languages: list[str]) -> list[str]:
        normalized: list[str] = []
        for language in languages:
            language = language.strip().replace("_", "-").lower()
            if not 2 <= len(language) <= 40 or not _LANGUAGE.fullmatch(language):
                raise ValueError("Use a language code of 2-40 letters, digits, and hyphens.")
            if language == "auto":
                raise ValueError("Choose a specific target language.")
            normalized.append(language)
        if len(normalized) != len(set(normalized)):
            raise ValueError("Target languages must be unique.")
        return normalized


class CreateSessionInput(ToolInput):
    name: str = Field(min_length=1, max_length=200)
    workspace_id: str | None = Field(default=None, min_length=1, max_length=80)
    workflow_kind: Literal[
        "audiobook",
        "subtitles",
        "voiceover",
        "media_edit",
    ] = "audiobook"
    interface_mode: Literal["simple", "advanced"] = "simple"
    source_language: str = Field(
        default="auto",
        min_length=2,
        max_length=40,
    )
    target_language: str | None = Field(
        default=None,
        min_length=2,
        max_length=40,
    )
    workflow_preset: str = Field(
        default="custom",
        min_length=1,
        max_length=64,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$",
    )
    included_stages: tuple[_STAGES, ...] = Field(
        default=(),
        max_length=12,
    )
    idempotency_key: str = Field(
        min_length=8,
        max_length=200,
        pattern=_SAFE_KEY,
    )
    multilingual_setup: MultilingualSetup | None = None

    @field_validator("included_stages")
    @classmethod
    def unique_stages(
        cls,
        value: tuple[str, ...],
    ) -> tuple[str, ...]:
        if len(value) != len(set(value)):
            raise ValueError("Included workflow stages must be unique.")
        return value


class UpdateSessionInput(ToolInput):
    session_id: str = Field(min_length=1, max_length=80)
    expected_revision: int = Field(ge=1)
    name: str | None = Field(default=None, min_length=1, max_length=200)
    workflow_kind: (
        Literal[
            "audiobook",
            "subtitles",
            "voiceover",
            "media_edit",
        ]
        | None
    ) = None
    source_language: str | None = Field(
        default=None,
        min_length=2,
        max_length=40,
    )
    target_language: str | None = Field(
        default=None,
        min_length=2,
        max_length=40,
    )
    workflow_preset: str | None = Field(
        default=None,
        min_length=1,
        max_length=64,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$",
    )
    included_stages: tuple[_STAGES, ...] | None = Field(
        default=None,
        max_length=12,
    )
    idempotency_key: str = Field(
        min_length=8,
        max_length=200,
        pattern=_SAFE_KEY,
    )
    multilingual_setup: MultilingualSetup | None = None

    @model_validator(mode="after")
    def require_change(self) -> "UpdateSessionInput":
        changes = self.model_fields_set - {
            "session_id",
            "expected_revision",
            "idempotency_key",
        }
        if not changes:
            raise ValueError("At least one session field must be changed.")
        if self.included_stages is not None and len(self.included_stages) != len(
            set(self.included_stages)
        ):
            raise ValueError("Included workflow stages must be unique.")
        return self

    def changes(self) -> dict[str, Any]:
        return self.model_dump(
            mode="json",
            exclude={
                "session_id",
                "expected_revision",
                "idempotency_key",
            },
            exclude_unset=True,
        )


class ImportSourceUrlInput(ToolInput):
    """Download one public http(s) source on the Pandrator host."""

    session_id: str = Field(min_length=1, max_length=80)
    url: str = Field(
        min_length=8,
        max_length=4_096,
        description=(
            "Public http(s) URL to download on the Pandrator host, such as a "
            "video page. Private, loopback and non-http(s) targets are refused."
        ),
    )


class AttachExistingSourceInput(ToolInput):
    session_id: str = Field(min_length=1, max_length=80)
    source_asset_id: str = Field(min_length=1, max_length=80)
    role: Literal["primary", "reference", "transcript", "media"] = "primary"
    expected_session_revision: int = Field(ge=1)
    idempotency_key: str = Field(
        min_length=8,
        max_length=200,
        pattern=_SAFE_KEY,
    )


class UpdateSessionSettingsInput(ToolInput):
    """Replace the complete override; omitted fields are removed.

    Use ``PatchSessionSettingsInput`` for ordinary partial edits.
    """

    session_id: str = Field(min_length=1, max_length=80)
    section: _SETTING_SECTIONS
    expected_revision: int = Field(ge=0)
    value: dict[str, Any] = Field(default_factory=dict)
    idempotency_key: str = Field(
        min_length=8,
        max_length=200,
        pattern=_SAFE_KEY,
    )

    @field_validator("value")
    @classmethod
    def validate_value(
        cls,
        value: dict[str, Any],
    ) -> dict[str, Any]:
        _guard_settings(value)
        try:
            encoded = json.dumps(
                value,
                ensure_ascii=False,
                separators=(",", ":"),
                allow_nan=False,
            ).encode("utf-8")
        except (TypeError, ValueError) as error:
            raise ValueError("Session settings must be finite JSON values.") from error
        if len(encoded) > 128 * 1024:
            raise ValueError("Session settings exceed the MCP size limit.")
        return value


class PatchSessionSettingsInput(UpdateSessionSettingsInput):
    """Top-level merge into one existing session settings override."""
