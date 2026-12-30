"""Shared voice-library seeding helpers for the web workspace."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import tempfile
import wave
from collections.abc import Iterable, Mapping
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import select
from sqlalchemy.orm import Session

from pandrator.runtime import DataPaths

from ..accounts.models import Workspace
from ..artifacts.artifacts import ArtifactService, sha256_file
from ..cast.speech_input_contracts import (
    AUDIO_CPP_MAX_REFERENCE_SECONDS,
    AUDIO_LIMIT,
)
from ..db.database import Database
from ..db.models import Artifact, ArtifactEdge, Job, User, Voice, VoiceSample, utcnow
from ..ownership.voice_identity import (
    voice_creation_workspace,
    voice_sample_ownership_bundle,
    voice_sample_workspace,
    voice_workspace,
)
from ..projects.artifact_identity import resolve_artifact_ownership

AUDIO_CPP_MAX_REFERENCE_BYTES = AUDIO_LIMIT


def voice_sample_duration_seconds(path: Path) -> float | None:
    try:
        with wave.open(str(path), "rb") as wav:
            rate = wav.getframerate()
            if rate <= 0:
                return None
            return wav.getnframes() / rate
    except (OSError, EOFError, wave.Error):
        return None


def audio_cpp_reference_too_long(path: Path) -> bool:
    try:
        if path.stat().st_size > AUDIO_CPP_MAX_REFERENCE_BYTES:
            return True
    except OSError:
        return False
    duration = voice_sample_duration_seconds(path)
    return duration is not None and duration > AUDIO_CPP_MAX_REFERENCE_SECONDS


def audio_cpp_reference_too_long_message(duration_seconds: float | None) -> str:
    limit = int(AUDIO_CPP_MAX_REFERENCE_SECONDS)
    if duration_seconds is None:
        return f"The voice sample is too long for audio.cpp. Use a sample of up to {limit} s."
    return (
        f"The voice sample is {round(duration_seconds)} s long. "
        f"audio.cpp takes samples of up to {limit} s. Crop it and try again."
    )


# The file as somebody recorded or uploaded it, before a sample is made of it.
RECORDING_UPLOAD_ROLE = "recording_upload"
BUNDLED_VOICE_KEY = "pandrator-sample-male-v1"
BUNDLED_VOICE_NAME = "Pandrator sample voice"
BUNDLED_SAMPLE_TRANSCRIPT = (
    "The window was open, granted, but the room is on the second floor. Anyway, "
    "you may dismiss the window. I remember the old lady saying there was a bar "
    "across it, and that nobody could have squeezed through."
)


def resolve_voice_sample_transcription_settings(
    settings: Mapping[str, Any],
    voice_language: str | None,
) -> dict[str, Any]:
    """Freeze voice-reference transcription language and engine defaults.

    Voice samples use their voice language when the request does not select a
    language. The shared automatic policy selects a supported runtime after
    resolving that source language. Explicit engine/backend choices remain
    untouched.
    """

    resolved = deepcopy(dict(settings))
    requested_language = resolved.get("stt_language")
    if str(requested_language or "").strip():
        selected_language = requested_language
    elif str(voice_language or "").strip():
        selected_language = voice_language
    else:
        selected_language = "auto"
    resolved["stt_language"] = selected_language

    has_explicit_engine = bool(str(resolved.get("stt_engine") or "").strip())
    has_explicit_backend = bool(str(resolved.get("stt_backend") or "").strip())
    if not has_explicit_engine and not has_explicit_backend:
        resolved["stt_engine"] = "auto"
        resolved["stt_backend"] = "auto"
    return resolved


def is_bundled_voice(voice: Voice) -> bool:
    return bool(voice.id == BUNDLED_VOICE_KEY or (voice.metadata_json or {}).get("bundled_voice"))


def mark_provider_registrations_stale(
    voice: Voice,
    reason: str,
    *,
    sample_id: str | None = None,
    reference_text_only: bool = False,
) -> None:
    """Keep remote IDs while making a changed local reference explicit."""

    metadata = deepcopy(voice.metadata_json or {})
    providers = dict(metadata.get("providers") or {})
    changed = False
    for service_id, raw in list(providers.items()):
        registration = dict(raw or {})
        if registration.get("resource_kind") in {"linked_reference", "designed_voice"}:
            # A linked registration follows the local voice.  It is not a
            # provider-side copy that becomes stale when a newer sample or
            # reviewed transcript is added.
            continue
        if (
            sample_id
            and registration.get("sample_id")
            and registration.get("sample_id") != sample_id
        ):
            continue
        if reference_text_only:
            reference_text_mode = registration.get("reference_text_mode")
            if reference_text_mode is None:
                reference_text_mode = "required" if service_id == "fishs2" else "ignored"
            if reference_text_mode == "ignored":
                continue
        if registration.get("status") != "stale":
            registration["status"] = "stale"
            changed = True
        registration["stale_reason"] = reason
        registration["stale_at"] = utcnow().isoformat()
        providers[service_id] = registration
    if changed or providers:
        metadata["providers"] = providers
        voice.metadata_json = metadata


def sample_file_status(
    session: Session,
    paths: DataPaths,
    sample: VoiceSample,
    *,
    checked_owner: bool = False,
) -> tuple[str, Path | None]:
    if not checked_owner:
        voice_sample_workspace(session, sample)
    artifact = session.get(Artifact, sample.artifact_id)
    if artifact is None or artifact.state == "deleted":
        return "missing", None
    try:
        path = paths.managed_path(artifact.relative_path)
    except (OSError, ValueError):
        return "unsafe", None
    return ("ready", path) if path.is_file() else ("missing", path)


def voice_sample_payload(
    session: Session,
    paths: DataPaths,
    sample: VoiceSample,
    *,
    voice_revision: int,
) -> dict[str, Any]:
    status, _path = sample_file_status(session, paths, sample)
    artifact = session.get(Artifact, sample.artifact_id)
    return {
        "id": sample.id,
        "voice_id": sample.voice_id,
        "artifact_id": sample.artifact_id,
        "sample_sha256": artifact.content_hash if artifact else None,
        "transcript": sample.transcript,
        "transcript_language": sample.transcript_language,
        "transcript_reviewed": sample.transcript_reviewed,
        "file_status": status,
        "available": status == "ready",
        "voice_revision": voice_revision,
        "created_at": sample.created_at.isoformat(),
    }


def validate_profile_evidence(
    session: Session,
    paths: DataPaths,
    profile: dict[str, Any] | None,
    *,
    workspace_id: str | None = None,
) -> None:
    if not profile:
        return
    workspace = voice_creation_workspace(session, workspace_id=workspace_id)
    evidence = [
        *(profile.get("evidence") or {}).values(),
        *(lang.get("evidence") for lang in profile.get("languages", [])),
    ]
    for item in evidence:
        if not item or not item.get("artifact_id"):
            continue
        artifact = session.get(Artifact, item["artifact_id"])
        if artifact is None or artifact.state == "deleted" or artifact.kind != "audio":
            raise ValueError("Voice trait evidence must reference an available audio artifact.")
        owner = resolve_artifact_ownership(session, artifact=artifact)
        if owner.workspace_id != workspace.id:
            raise ValueError("Voice trait evidence belongs to another workspace.")
        try:
            exists = paths.managed_path(artifact.relative_path).is_file()
        except (OSError, ValueError):
            exists = False
        if not exists:
            raise ValueError("Voice trait evidence audio is unavailable.")


def voice_payload(
    session: Session,
    paths: DataPaths,
    voice: Voice,
    *,
    samples: list[VoiceSample] | None = None,
    workspace_id: str | None = None,
    checked_workspace: Workspace | None = None,
    artifacts_by_id: Mapping[str, Artifact] | None = None,
) -> dict[str, Any]:
    """Return a voice while deriving stale provider state from local files."""

    workspace = (
        checked_workspace
        if checked_workspace is not None
        else voice_workspace(session, voice, workspace_id=workspace_id)
    )
    checked_owner = checked_workspace is not None
    if samples is None:
        sample_rows = session.execute(
            select(VoiceSample, Artifact)
            .outerjoin(Artifact, Artifact.id == VoiceSample.artifact_id)
            .where(VoiceSample.voice_id == voice.id)
            .order_by(VoiceSample.created_at.desc())
        ).all()
        samples = [row[0] for row in sample_rows]
    for sample in samples:
        if sample.voice_id != voice.id:
            raise ValueError("A voice sample belongs to another voice.")
        if not checked_owner:
            voice_sample_workspace(session, sample, workspace_id=workspace.id)
    available_ids = {
        sample.id
        for sample in samples
        if sample_file_status(session, paths, sample, checked_owner=checked_owner)[0] == "ready"
    }
    newest_available_sample = next(
        (sample for sample in samples if sample.id in available_ids),
        None,
    )
    newest_available = newest_available_sample.id if newest_available_sample else None
    sample_duration_seconds = None
    if newest_available_sample is not None:
        status, sample_path = sample_file_status(
            session, paths, newest_available_sample, checked_owner=checked_owner
        )
        if status == "ready" and sample_path is not None:
            sample_duration_seconds = voice_sample_duration_seconds(sample_path)
    metadata = deepcopy(voice.metadata_json or {})
    voice_category = str(metadata.get("voice_category") or "").strip().casefold()
    if voice_category not in {"male", "female", "androgynous", "unspecified"}:
        voice_category = "unspecified"
    metadata["voice_category"] = voice_category
    providers = dict(metadata.get("providers") or {})
    for service_id, raw in list(providers.items()):
        registration = dict(raw or {})
        if registration.get("resource_kind") in {"linked_reference", "designed_voice"}:
            providers[service_id] = registration
            continue
        registered_sample = str(registration.get("sample_id") or "")
        if registration.get("status") == "ready" and (
            not registered_sample
            or registered_sample not in available_ids
            or registered_sample != newest_available
        ):
            registration["status"] = "stale"
            registration["stale_reason"] = (
                "The uploaded sample is missing."
                if registered_sample not in available_ids
                else "A newer local sample is available."
            )
        providers[service_id] = registration
    metadata["providers"] = providers
    from .voice_catalog import normalized_profile

    preferred_artifact = next(
        (sample.artifact_id for sample in samples if sample.id == newest_available),
        None,
    )
    source = (artifacts_by_id or {}).get(preferred_artifact) if preferred_artifact else None
    if preferred_artifact and source is None:
        source = session.get(Artifact, preferred_artifact)
    provenance = (source.metadata_json or {}).get("sample_provenance", {}) if source else {}
    origin = (
        "builtin"
        if is_bundled_voice(voice)
        else "designed"
        if provenance.get("source_kind") == "generated_voice_design"
        or metadata.get("google_voice_design")
        else "imported"
        if samples
        else "unknown"
    )
    return {
        "origin": origin,
        "id": voice.id,
        "name": voice.name,
        "language": voice.language,
        "description": voice.description,
        "voice_category": voice_category,
        "profile": normalized_profile(metadata.get("profile")),
        "metadata_json": metadata,
        "revision": voice.revision,
        "bundled": is_bundled_voice(voice),
        "sample_count": len(samples),
        "available_sample_count": len(available_ids),
        "preferred_sample_id": newest_available,
        "preferred_sample_duration_seconds": sample_duration_seconds,
        # The longest sample a service takes: the page says so before a passage is spoken.
        "sample_seconds_limits": {"audio_cpp": AUDIO_CPP_MAX_REFERENCE_SECONDS},
        "preview_artifact_id": preferred_artifact
        or (metadata.get("google_voice_design") or {}).get("preview_artifact_id"),
        "created_at": voice.created_at.isoformat(),
        "updated_at": voice.updated_at.isoformat(),
        "preferred_sample_transcript_reviewed": bool(
            newest_available
            and next(
                (sample.transcript_reviewed for sample in samples if sample.id == newest_available),
                False,
            )
        ),
    }


def voice_payloads(
    session: Session,
    paths: DataPaths,
    voices: Iterable[Voice],
    *,
    workspace_id: str | None = None,
) -> list[dict[str, Any]]:
    """Serialize a voice collection with one sample query instead of N+1."""

    records = list(voices)
    if not records:
        return []
    samples_by_voice: dict[str, list[VoiceSample]] = {voice.id: [] for voice in records}
    sample_rows = session.execute(
        select(VoiceSample, Artifact)
        .outerjoin(Artifact, Artifact.id == VoiceSample.artifact_id)
        .where(VoiceSample.voice_id.in_(samples_by_voice))
        .order_by(VoiceSample.voice_id, VoiceSample.created_at.desc())
    ).all()
    workspace, artifacts_by_id = voice_sample_ownership_bundle(
        session, records, sample_rows, workspace_id=workspace_id
    )
    for sample, _artifact in sample_rows:
        samples_by_voice.setdefault(sample.voice_id, []).append(sample)
    return [
        voice_payload(
            session,
            paths,
            voice,
            samples=samples_by_voice.get(voice.id, []),
            workspace_id=workspace.id,
            checked_workspace=workspace,
            artifacts_by_id=artifacts_by_id,
        )
        for voice in records
    ]


_TRANSCRIPT_ROLES = ("voice_transcription", "voice_word_timestamps")


def retire_sample_artifact(
    session: Session,
    paths: DataPaths,
    sample: VoiceSample,
) -> list[Path]:
    """Retire a recording that no other sample uses, with what was understood in it.

    Returns what ``remove_managed_files`` may delete once this is committed.
    """

    voice_sample_workspace(session, sample)
    artifact = session.get(Artifact, sample.artifact_id)
    if artifact is None:
        return []
    shared = session.scalar(
        select(VoiceSample.id)
        .where(VoiceSample.artifact_id == artifact.id, VoiceSample.id != sample.id)
        .limit(1)
    )
    if shared is not None:
        return []
    ArtifactService._mark_descendants_stale(session, artifact.id)
    transcripts = session.scalars(
        select(Artifact)
        .join(ArtifactEdge, ArtifactEdge.child_artifact_id == Artifact.id)
        .where(ArtifactEdge.parent_artifact_id == artifact.id, Artifact.role.in_(_TRANSCRIPT_ROLES))
    ).all()
    removable = []
    for item in (artifact, *transcripts):
        path = _retire(paths, item)
        if path is not None:
            removable.append(path)
    return list(dict.fromkeys(removable))


def _retire(paths: DataPaths, artifact: Artifact) -> Path | None:
    """Mark one file of a voice as deleted; a transcript goes with the folder it was made in."""
    artifact.state = "deleted"
    artifact.metadata_json = {
        **dict(artifact.metadata_json or {}),
        "deleted_at": utcnow().isoformat(),
    }
    artifact.updated_at = utcnow()
    try:
        voices = paths.voices.resolve(strict=False)
        path = paths.managed_path(artifact.relative_path).resolve(strict=False)
        inside = path.relative_to(voices).parts
    except (OSError, ValueError):
        return None
    # voices/<voice>/transcriptions/<run>/ or voices/transcriptions/<workspace>/<recording>/
    return voices.joinpath(*inside[:3]) if "transcriptions" in inside[:-1] else path


def remove_managed_files(paths: list[Path]) -> None:
    for path in paths:
        try:
            if path.is_dir():
                shutil.rmtree(path, ignore_errors=True)
            else:
                path.unlink(missing_ok=True)
        except OSError:
            # The database is what counts, and a file in use must not make a deletion fail.
            # The daily pass takes what a deleted voice still has.
            continue


def remove_files_without_a_voice(database: Database, paths: DataPaths) -> int:
    """Remove the recordings and transcripts that deleted voices left behind."""
    folders = [path for path in paths.voices.iterdir() if path.is_dir()]
    with database.snapshot_session() as session:
        voices = set(session.scalars(select(Voice.id)))
    return sum(
        remove_voice_folder(database, paths, folder.name)
        for folder in folders
        if folder.name not in {*voices, "transcriptions"}
    )


def remove_voice_folder(database: Database, paths: DataPaths, voice_id: str) -> bool:
    """Remove the files of a deleted voice, unless another voice has one of its recordings.

    A folder that the library knows nothing about stays: after an older copy of the database
    was put back, it can belong to a voice of the newer one.
    """
    folder = paths.voices / voice_id
    first = folder.relative_to(paths.root).as_posix() + "/"
    # "0" comes after "/", so this range is the folder, and the index of the paths finds it.
    after_last = first[:-1] + "0"
    with database.immediate_session() as session:
        files = session.scalars(
            select(Artifact).where(
                Artifact.relative_path >= first, Artifact.relative_path < after_last
            )
        ).all()
        used = select(VoiceSample.id).where(
            VoiceSample.artifact_id.in_([file.id for file in files])
        )
        if (
            not files
            or session.get(Voice, voice_id) is not None
            or session.scalar(used.limit(1)) is not None
        ):
            return False
        for file in files:
            if file.state != "deleted":
                _retire(paths, file)
    remove_managed_files([folder])
    return True


def remove_uploaded_recordings(database: Database, paths: DataPaths, before: datetime) -> int:
    """Remove raw recordings that were uploaded for a voice and came to nothing.

    One that became a sample goes when the sample is ready.
    """
    with database.snapshot_session() as session:
        waiting = select(Job.payload_json["source_artifact_id"].as_string()).where(
            Job.kind == "voice.normalize_recording",
            Job.status.in_(("queued", "running", "cancel_requested")),
        )
        found = list(
            session.scalars(
                select(Artifact.id).where(
                    Artifact.role == RECORDING_UPLOAD_ROLE,
                    Artifact.state != "deleted",
                    Artifact.created_at < before,
                    Artifact.id.not_in(waiting),
                )
            )
        )
    for identifier in found:
        remove_uploaded_recording(database, paths, identifier)
    return len(found)


def remove_uploaded_recording(database: Database, paths: DataPaths, artifact_id: str) -> None:
    """Delete a raw recording: the sample that was made of it is what every service uses."""
    with database.immediate_session() as session:
        upload = session.get(Artifact, artifact_id)
        if upload is None or upload.role != RECORDING_UPLOAD_ROLE:
            return
        _retire(paths, upload)
        path = paths.managed_path(upload.relative_path)
    remove_managed_files([path])


def _materialize_bundled_sample(source: Path, target: Path) -> None:
    """Publish a complete bundled file without replacing an existing sample."""
    if target.exists():
        return
    staged: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=target.parent, prefix=".bundled-", delete=False
        ) as output:
            staged = Path(output.name)
            with source.open("rb") as incoming:
                shutil.copyfileobj(incoming, output)
        try:
            os.link(staged, target)
        except FileExistsError:
            pass
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)


def ensure_bundled_voice(
    database: Database,
    paths: DataPaths,
    artifacts: ArtifactService,
    *,
    workspace_id: str | None = None,
) -> Voice:
    """Idempotently materialize the bundled reference in its owning workspace."""

    source = Path(__file__).with_name("sample_male_new.wav")

    with database.snapshot_session() as session:
        workspace = voice_creation_workspace(session, workspace_id=workspace_id)
        owner_id = session.scalar(select(User.id).where(User.legacy_subject == "owner"))
        legacy_workspace = (
            workspace.kind == "personal" and workspace.personal_owner_user_id == owner_id
        )
        workspace_id = workspace.id
        bundled_id = (
            BUNDLED_VOICE_KEY
            if legacy_workspace
            else str(
                uuid5(
                    NAMESPACE_URL,
                    f"pandrator:workspace:{workspace_id}:bundled-voice:{BUNDLED_VOICE_KEY}",
                )
            )
        )
        existing = session.get(Voice, bundled_id)
        if existing is not None:
            voice_workspace(session, existing, workspace_id=workspace_id)

    target_dir = paths.voices / bundled_id
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / "sample.wav"
    _materialize_bundled_sample(source, target)

    with database.snapshot_session() as session:
        workspace = voice_creation_workspace(session, workspace_id=workspace_id)
        voice = session.get(Voice, bundled_id)
        if voice is not None:
            voice_workspace(session, voice, workspace_id=workspace.id)
        if voice is None:
            name_owner = session.scalar(
                select(Voice).where(
                    Voice.name == BUNDLED_VOICE_NAME, Voice.workspace_id == workspace.id
                )
            )
            if (
                name_owner is not None
                and (name_owner.metadata_json or {}).get("bundled_voice") == BUNDLED_VOICE_KEY
            ):
                voice = name_owner
        if voice is not None:
            try:
                canonical_target = target.resolve(strict=True)
                voices_root = paths.voices.resolve(strict=True)
                if not canonical_target.is_relative_to(voices_root):
                    raise ValueError("Bundled voice sample is outside its managed directory.")
                target_hash = sha256_file(target)
            except (OSError, RuntimeError, ValueError):
                target_hash = ""
                canonical_target = None
            if target_hash and canonical_target is not None:
                samples = session.scalars(
                    select(VoiceSample).where(VoiceSample.voice_id == voice.id)
                ).all()
                for sample in samples:
                    artifact = session.get(Artifact, sample.artifact_id)
                    if (
                        artifact is None
                        or artifact.state != "current"
                        or artifact.kind != "audio"
                        or artifact.role != "voice_sample"
                        or artifact.content_hash != target_hash
                        or (artifact.metadata_json or {}).get("bundled_voice") != BUNDLED_VOICE_KEY
                    ):
                        continue
                    status, artifact_path = sample_file_status(session, paths, sample)
                    if status != "ready" or artifact_path is None:
                        continue
                    try:
                        canonical_artifact_path = artifact_path.resolve(strict=True)
                    except (OSError, RuntimeError):
                        continue
                    if canonical_artifact_path != canonical_target:
                        continue
                    session.expunge(voice)
                    return voice

    prepared = artifacts.prepare_registration(target)
    with database.immediate_session() as session:
        workspace = voice_creation_workspace(session, workspace_id=workspace_id)
        artifact = artifacts.register_in_session(
            session,
            target,
            kind="audio",
            role="voice_sample",
            workspace_id=workspace.id,
            metadata={"bundled_voice": BUNDLED_VOICE_KEY},
            _prepared=prepared,
        )
        voice = session.get(Voice, bundled_id)
        if voice is not None:
            voice_workspace(session, voice, workspace_id=workspace.id)
        if voice is None:
            display_name = BUNDLED_VOICE_NAME
            name_owner = session.scalar(
                select(Voice).where(Voice.name == display_name, Voice.workspace_id == workspace.id)
            )
            if (
                name_owner is not None
                and (name_owner.metadata_json or {}).get("bundled_voice") == BUNDLED_VOICE_KEY
            ):
                voice = name_owner
            elif name_owner is not None:
                # Never attach the bundled sample to a user-created voice that
                # happens to share the display name.
                display_name = f"{BUNDLED_VOICE_NAME} (bundled)"
            if voice is None:
                voice = Voice(
                    id=bundled_id,
                    workspace_id=workspace.id,
                    name=display_name,
                    language="en",
                    description="Bundled reference sample for local voice-cloning backends.",
                    metadata_json={"bundled_voice": BUNDLED_VOICE_KEY, "providers": {}},
                )
                session.add(voice)
                session.flush()
        sample = session.scalar(
            select(VoiceSample).where(
                VoiceSample.voice_id == voice.id,
                VoiceSample.artifact_id == artifact.id,
            )
        )
        if sample is None:
            session.add(
                VoiceSample(
                    workspace_id=workspace.id,
                    voice_id=voice.id,
                    artifact_id=artifact.id,
                    transcript=BUNDLED_SAMPLE_TRANSCRIPT,
                    transcript_language="en",
                    transcript_reviewed=True,
                )
            )
        session.flush()
        voice_workspace(session, voice, workspace_id=workspace.id)
        session.expunge(voice)
        return voice


def _reference_registration_id(value: object) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(value or "").strip().casefold()).strip("_")


def resolve_audio_cpp_voice_reference(
    session: Session,
    paths: DataPaths,
    settings: dict[str, Any],
    _service_config_cache=None,
    *,
    workspace_id: str | None = None,
    voice_id: str | None = None,
    strict_selection: bool = False,
    _metadata_only: bool = False,
) -> tuple[str, Path, Artifact, VoiceSample] | None:
    """Select exactly the linked reference that audio.cpp synthesis will use."""
    from pandrator.logic import tts_handler

    registration_ids = {"audio_cpp"}
    endpoint, _error = tts_handler.resolve_openai_audio_endpoint(settings, _service_config_cache)
    if endpoint is not None and (
        str(endpoint.get("adapter") or "").strip().casefold().replace("-", "_") == "audio_cpp"
    ):
        registration_ids.add(_reference_registration_id(endpoint.get("name")))

    selected = str(settings.get("voice") or settings.get("speaker") or "").strip()
    if not selected:
        return None
    workspace = voice_creation_workspace(session, workspace_id=workspace_id)
    selected_key = selected.casefold()
    match: tuple[str, Path, Artifact, VoiceSample] | None = None
    voices = select(Voice).where(Voice.workspace_id == workspace.id)
    if voice_id is not None:
        voices = voices.where(Voice.id == voice_id)
    matched_voice_id: str | None = None
    for voice in session.scalars(voices).all():
        providers = dict((voice.metadata_json or {}).get("providers") or {})
        registration = None
        for provider_id, raw_registration in providers.items():
            normalized_provider = _reference_registration_id(provider_id)
            if normalized_provider not in registration_ids or not isinstance(
                raw_registration, dict
            ):
                continue
            if (
                str(raw_registration.get("resource_kind") or "") != "linked_reference"
                or str(raw_registration.get("status") or "") != "ready"
            ):
                continue
            candidate_names = {
                voice.name,
                str(raw_registration.get("voice_id") or ""),
                str(raw_registration.get("provider_voice_id") or ""),
            }
            if selected_key not in {
                name.strip().casefold() for name in candidate_names if name.strip()
            }:
                continue
            registration = raw_registration
            break
        if registration is None:
            continue
        if strict_selection and matched_voice_id is not None:
            raise ValueError("The selected audio.cpp voice alias is ambiguous.")
        matched_voice_id = voice.id

        samples = list(
            session.scalars(
                select(VoiceSample)
                .where(VoiceSample.voice_id == voice.id)
                .order_by(VoiceSample.created_at.desc(), VoiceSample.id.desc())
            ).all()
        )
        sample = next(
            (item for item in samples if sample_file_status(session, paths, item)[0] == "ready"),
            None,
        )
        if sample is None:
            raise ValueError(f"Linked audio.cpp voice '{voice.name}' has no readable sample.")
        artifact = session.get(Artifact, sample.artifact_id)
        status, path = sample_file_status(session, paths, sample)
        if artifact is None or status != "ready" or path is None:
            raise ValueError(f"Linked audio.cpp voice '{voice.name}' has no readable sample.")
        if path.suffix.lower() != ".wav":
            raise ValueError("audio.cpp linked voice references require a normalized WAV sample.")
        if audio_cpp_reference_too_long(path):
            raise ValueError(
                audio_cpp_reference_too_long_message(voice_sample_duration_seconds(path))
            )
        content_hash = str(artifact.content_hash or "").strip()
        if not content_hash:
            if _metadata_only:
                raise ValueError("The audio.cpp reference has no published content hash.")
            digest = hashlib.sha256()
            with path.open("rb") as handle:
                while chunk := handle.read(1024 * 1024):
                    digest.update(chunk)
            content_hash = digest.hexdigest()
        match = (content_hash, path, artifact, sample)
        if not strict_selection:
            break

    return match
