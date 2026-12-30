"""Immutable export intent shared by queue submission and worker execution."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .source_resolution import PrimarySourceResolution

EXPORT_CONTRACT_VERSION = 1
EXPORT_MODES = frozenset({"media", "audio", "subtitles", "text", "video_book"})
AUDIO_MODE_ALIASES = {
    "preserve": "preserve",
    "source": "preserve",
    "mixed": "mixed",
    "dubbing_only": "dubbing_only",
    "dubbed": "dubbing_only",
}


def normalize_export_mode(value: Any, *, workflow_kind: str) -> str:
    fallback = "subtitles" if workflow_kind == "subtitles" else "media"
    normalized = str(value or fallback).strip().lower()
    if workflow_kind == "subtitles" and normalized not in {"subtitles", "text"}:
        raise ValueError("A subtitle workspace export must be subtitles or text.")
    if normalized not in EXPORT_MODES:
        raise ValueError(f"Unsupported export mode: {normalized or '(empty)'}")
    if normalized == "video_book" and workflow_kind != "audiobook":
        raise ValueError("Video-book export is available for audiobook projects.")
    if workflow_kind == "audiobook" and normalized == "text":
        raise ValueError("Choose audio, a video book, or timed subtitles for an audiobook project.")
    return normalized


def normalize_audio_mode(value: Any) -> str:
    normalized = str(value or "").strip().lower()
    result = AUDIO_MODE_ALIASES.get(normalized)
    if result is None:
        raise ValueError(
            "Voiceover media exports require an explicit audio mode: "
            "preserve, mixed, or dubbing_only."
        )
    return result


def resolve_export_audio_mode(
    *, workflow_kind: str, settings: dict[str, Any]
) -> str | None:
    """Resolve audio intent only for exports that explicitly consume it."""

    if workflow_kind not in {"voiceover", "media_edit"}:
        return None
    # A media edit has a voiceover only where the export chooses one.
    if workflow_kind == "media_edit" and not (
        str(settings.get("generation_run_id") or "").strip()
        or exports_current_recordings(settings)
    ):
        return None
    export_mode = normalize_export_mode(
        settings.get("export_mode"),
        workflow_kind=workflow_kind,
    )
    if export_mode not in {"media", "audio"}:
        return None
    return normalize_audio_mode(settings.get("audio_mode"))


def export_uses_generated_audio(
    *, workflow_kind: str, settings: dict[str, Any]
) -> bool:
    """Return whether this export intent consumes generated speech audio."""

    if workflow_kind == "audiobook":
        return True
    audio_mode = resolve_export_audio_mode(
        workflow_kind=workflow_kind,
        settings=settings,
    )
    return audio_mode in {"mixed", "dubbing_only"}


def exports_current_recordings(settings: Mapping[str, Any]) -> bool:
    """Whether the export asks for the recordings chosen now, whichever run made them."""

    return (
        settings.get("current_recordings") is True
        and not str(settings.get("generation_run_id") or "").strip()
    )


def export_requires_generation_assembly(
    *, workflow_kind: str, settings: dict[str, Any]
) -> bool:
    """Return whether the chosen recordings must be assembled for this export."""

    chosen = bool(
        str(settings.get("generation_run_id") or "").strip()
    ) or exports_current_recordings(settings)
    return chosen and export_uses_generated_audio(
        workflow_kind=workflow_kind,
        settings=settings,
    )


def build_export_contract(
    *,
    workflow_kind: str,
    settings: dict[str, Any],
    source: PrimarySourceResolution,
) -> dict[str, Any]:
    """Build and validate the exact export intent before a job is queued."""

    export_mode = normalize_export_mode(
        settings.get("export_mode"),
        workflow_kind=workflow_kind,
    )
    audio_mode = resolve_export_audio_mode(
        workflow_kind=workflow_kind,
        settings=settings,
    )
    if audio_mode in {"preserve", "mixed"} and (
        source.artifact is None or not source.has_audio
    ):
        label = "Preserving" if audio_mode == "preserve" else "Mixing"
        raise ValueError(
            f"{label} source audio requires an attached audio or video source. "
            "Attach the intended source or choose Voiceover only."
        )
    return {
        "version": EXPORT_CONTRACT_VERSION,
        "workflow_kind": workflow_kind,
        "export_mode": export_mode,
        "audio_mode": audio_mode,
        "source_artifact_id": source.artifact.id if source.artifact else None,
        "source_content_hash": source.artifact.content_hash if source.artifact else None,
        "source_profile": source.profile,
        "source_resolution": source.resolution,
    }


def export_target_audio_format(
    *, workflow_kind: str, settings: dict[str, Any]
) -> str | None:
    """Return the audio format chosen for an export of assembled narration, if one is."""

    try:
        export_mode = normalize_export_mode(
            settings.get("export_mode"), workflow_kind=workflow_kind
        )
    except ValueError:
        return None
    if workflow_kind != "audiobook" or export_mode not in {"media", "audio"}:
        return None
    return str(settings.get("format") or "").strip().lower() or None


def assembled_format_refusal(
    assembled_artifact: Any, requested_format: str | None
) -> str | None:
    """Refuse a no-run export whose current assembly has another format."""

    if requested_format is None or assembled_artifact is None:
        return None
    suffix = Path(str(assembled_artifact.relative_path or "")).suffix.lower().lstrip(".")
    if not suffix or suffix == requested_format:
        return None
    return (
        f"This narration was assembled as {suffix.upper()}. "
        f"Assemble it again to export it as {requested_format.upper()}."
    )


@dataclass(frozen=True, slots=True)
class ExportContract:
    workflow_kind: str
    export_mode: str
    audio_mode: str | None
    source_artifact_id: str | None
    source_content_hash: str | None
    source_profile: str
    source_resolution: str | None

    @classmethod
    def verify(
        cls,
        payload: Any,
        *,
        workflow_kind: str,
        settings: dict[str, Any],
    ) -> "ExportContract":
        if not isinstance(payload, dict):
            raise ValueError(
                "This voiceover export predates the explicit export contract. "
                "Submit it again from the Output page."
            )
        if payload.get("version") != EXPORT_CONTRACT_VERSION:
            raise ValueError("The export contract version is unsupported; submit the export again.")
        contract_workflow = str(payload.get("workflow_kind") or "")
        if contract_workflow != workflow_kind:
            raise ValueError("The export contract does not match this session workflow.")
        export_mode = normalize_export_mode(
            payload.get("export_mode"),
            workflow_kind=workflow_kind,
        )
        requested_export_mode = normalize_export_mode(
            settings.get("export_mode"),
            workflow_kind=workflow_kind,
        )
        if export_mode != requested_export_mode:
            raise ValueError("The queued export mode does not match its immutable export contract.")
        audio_mode = resolve_export_audio_mode(
            workflow_kind=workflow_kind,
            settings=settings,
        )
        if audio_mode is not None:
            contract_audio_mode = normalize_audio_mode(payload.get("audio_mode"))
            if contract_audio_mode != audio_mode:
                raise ValueError(
                    "The queued audio mode does not match its immutable export contract."
                )
        return cls(
            workflow_kind=workflow_kind,
            export_mode=export_mode,
            audio_mode=audio_mode,
            source_artifact_id=(
                str(payload.get("source_artifact_id"))
                if payload.get("source_artifact_id")
                else None
            ),
            source_content_hash=(
                str(payload.get("source_content_hash"))
                if payload.get("source_content_hash")
                else None
            ),
            source_profile=str(payload.get("source_profile") or "none"),
            source_resolution=(
                str(payload.get("source_resolution"))
                if payload.get("source_resolution")
                else None
            ),
        )
