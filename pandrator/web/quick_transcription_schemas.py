"""Bounded public settings for quick transcription (no credentials or paths)."""

from pathlib import PurePath
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

MAX_SOURCE_BYTES = 256 * 1024 * 1024
CHUNK_SIZE = 8 * 1024 * 1024
INLINE_BYTES = 32768
TranscriptFormat = Literal["txt", "srt", "json"]


class TranscriptionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    filename: str = Field(min_length=1, max_length=255)
    size_bytes: int = Field(gt=0, le=MAX_SOURCE_BYTES)
    sha256: str = Field(pattern=r"^[a-fA-F0-9]{64}$")
    format: TranscriptFormat = "txt"
    language: str | None = Field(
        default=None, max_length=40, pattern=r"^[A-Za-z0-9_-]+$"
    )
    engine: str | None = Field(default=None, max_length=80, pattern=r"^[A-Za-z0-9_-]+$")
    model_quantization: str | None = Field(
        default=None, max_length=40, pattern=r"^[A-Za-z0-9_.-]+$"
    )
    compute_backend: Literal["auto", "cpu", "cuda", "vulkan", "metal"] | None = None
    qwen_asr_model: Literal["qwen3_asr_0_6b", "qwen3_asr_1_7b"] | None = None
    transcription_vocal_isolation: Literal[
        "off", "bs_roformer", "mel_band_roformer", "htdemucs"
    ] | None = None

    @field_validator("filename")
    @classmethod
    def media_filename(_cls, value: str) -> str:
        if "/" in value or "\\" in value or "\x00" in value:
            raise ValueError("Supply a filename, not a filesystem path.")
        if PurePath(value).suffix.lower() not in {
            ".wav",
            ".mp3",
            ".m4a",
            ".mp4",
            ".webm",
            ".ogg",
            ".opus",
            ".flac",
            ".aac",
            ".aiff",
            ".aif",
            ".wma",
            ".mkv",
            ".mov",
            ".avi",
            ".mpeg",
            ".mpg",
        }:
            raise ValueError("Supply a supported audio or video file.")
        return value


class TranscriptionWait(BaseModel):
    model_config = ConfigDict(extra="forbid")
    wait_seconds: float = Field(default=0, ge=0, le=30)


class TranscriptionResult(BaseModel):
    format: TranscriptFormat
    mime_type: str
    content: str | dict[str, Any]
    size_bytes: int


class RequestedTranscriptionSelection(BaseModel):
    engine: str | None
    language: str | None
    model_quantization: str | None
    compute_backend: str | None


class ResolvedTranscriptionSelection(BaseModel):
    engine: str | None
    language: str | None
    model: str | None
    model_quantization: str | None
    compute_backend: str | None


class RuntimeTranscriptionSelection(BaseModel):
    engine: str | None
    model: str | None
    model_quantization: str | None
    compute_backend: str | None
    language: str | None


class TranscriptionSelection(BaseModel):
    requested: RequestedTranscriptionSelection
    resolved: ResolvedTranscriptionSelection
    runtime: RuntimeTranscriptionSelection
    normalization: dict[str, Any] = Field(default_factory=dict)


class TranscriptionSnapshot(BaseModel):
    id: str
    job_id: str | None
    status: str
    progress: float
    progress_detail: str | None
    expires_at: str
    format: TranscriptFormat
    chunk_size: int
    next_chunk_index: int
    uploaded_bytes: int
    size_bytes: int
    result_available: bool
    inline_result: bool
    result_url: str
    selection: TranscriptionSelection
    available_formats: list[TranscriptFormat] = Field(default_factory=list)
    warnings: list[str] = Field(
        default_factory=list,
        description="Advisories about the finished transcript, such as a recording that seems to mix languages.",
    )
    result: TranscriptionResult | None = None
    error: dict[str, str] | None = None


class TranscriptionResultPage(BaseModel):
    format: TranscriptFormat
    content: str
    offset: int
    total_chars: int
    next_offset: int | None
