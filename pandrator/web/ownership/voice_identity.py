"""Persisted ownership checks for voices, samples, and training runs."""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..accounts.identity import active_workspace, initial_personal_workspace
from ..accounts.models import Workspace
from ..db.models import Artifact, SourceAsset, Voice, VoiceSample
from ..projects.artifact_identity import OwnershipReads, resolve_artifact_ownership


def voice_creation_workspace(
    session: Session,
    *,
    workspace_id: str | None = None,
) -> Workspace:
    """Resolve an active requested owner or the migration-seeded personal workspace."""
    with session.no_autoflush:
        if workspace_id is None:
            return initial_personal_workspace(session)
        return active_workspace(session, workspace_id, "Requested voice workspace")


def _stored_workspace(
    session: Session,
    workspace_id: str | None,
    *,
    owner_kind: str,
    owner_id: str,
) -> Workspace:
    if workspace_id is None:
        raise ValueError(f"{owner_kind} {owner_id!r} has no stored workspace ownership.")
    return active_workspace(session, workspace_id, f"{owner_kind} {owner_id!r} ownership")


def _require_requested_workspace(
    session: Session,
    *,
    requested_workspace_id: str | None,
    stored_workspace: Workspace,
    owner_kind: str,
    owner_id: str,
) -> None:
    if requested_workspace_id is None:
        return
    requested = active_workspace(
        session, requested_workspace_id, f"Requested {owner_kind.lower()} workspace"
    )
    if requested.id != stored_workspace.id:
        raise ValueError(
            f"{owner_kind} {owner_id!r} belongs to workspace {stored_workspace.id!r}, "
            f"not requested workspace {requested.id!r}."
        )


def voice_workspace(
    session: Session,
    voice: Voice,
    *,
    workspace_id: str | None = None,
) -> Workspace:
    """Validate a voice's stored active owner and any requested scope."""
    with session.no_autoflush:
        workspace = _stored_workspace(
            session,
            voice.workspace_id,
            owner_kind="Voice",
            owner_id=voice.id,
        )
        _require_requested_workspace(
            session,
            requested_workspace_id=workspace_id,
            stored_workspace=workspace,
            owner_kind="Voice",
            owner_id=voice.id,
        )
        return workspace


def voice_sample_workspace(
    session: Session,
    sample: VoiceSample,
    *,
    workspace_id: str | None = None,
) -> Workspace:
    """Validate a sample owner and its linked voice and artifact ownership."""
    with session.no_autoflush:
        workspace = _stored_workspace(
            session,
            sample.workspace_id,
            owner_kind="Voice sample",
            owner_id=sample.id,
        )
        _require_requested_workspace(
            session,
            requested_workspace_id=workspace_id,
            stored_workspace=workspace,
            owner_kind="Voice sample",
            owner_id=sample.id,
        )

        voice = session.get(Voice, sample.voice_id)
        if voice is None:
            raise ValueError(
                f"Voice sample {sample.id!r} references missing voice {sample.voice_id!r}."
            )
        voice_workspace(session, voice, workspace_id=workspace.id)

        artifact = session.get(Artifact, sample.artifact_id)
        if artifact is None:
            raise ValueError(
                f"Voice sample {sample.id!r} references missing artifact {sample.artifact_id!r}."
            )
        artifact_owner = resolve_artifact_ownership(session, artifact=artifact)
        if artifact_owner.workspace_id != workspace.id:
            raise ValueError(
                f"Voice sample {sample.id!r} and artifact {artifact.id!r} have "
                "different workspace ownership."
            )
        return workspace


def voice_sample_ownership_bundle(
    session: Session,
    voices: Sequence[Voice],
    sample_rows: Sequence[tuple[VoiceSample, Artifact | None]],
    *,
    workspace_id: str | None = None,
) -> tuple[Workspace, dict[str, Artifact]]:
    """Validate a voice collection and all its sample owners in one sample query.

    ``sample_rows`` must come from a single joined read of ``VoiceSample`` and
    ``Artifact``. Every check ``voice_workspace`` and ``voice_sample_workspace``
    would perform is applied, with one bulk linked-asset read instead of one
    per sample. Callers pass the returned workspace and artifacts down so no
    row is checked again while its files are projected.
    """
    if not voices:
        raise ValueError("A voice collection cannot be empty.")
    workspace = voice_workspace(session, voices[0], workspace_id=workspace_id)
    voice_ids: set[str] = set()
    for voice in voices:
        if voice.workspace_id is None:
            raise ValueError(f"Voice {voice.id!r} has no stored workspace ownership.")
        if voice.workspace_id != workspace.id:
            raise ValueError(
                f"Voice {voice.id!r} belongs to workspace {voice.workspace_id!r}, "
                f"not requested workspace {workspace.id!r}."
            )
        voice_ids.add(voice.id)

    artifacts_by_id: dict[str, Artifact] = {}
    for sample, artifact in sample_rows:
        if sample.voice_id not in voice_ids:
            raise ValueError(
                f"Voice sample {sample.id!r} references missing voice {sample.voice_id!r}."
            )
        if sample.workspace_id is None:
            raise ValueError(f"Voice sample {sample.id!r} has no stored workspace ownership.")
        if sample.workspace_id != workspace.id:
            raise ValueError(
                f"Voice sample {sample.id!r} belongs to workspace {sample.workspace_id!r}, "
                f"not requested workspace {workspace.id!r}."
            )
        if artifact is None:
            raise ValueError(
                f"Voice sample {sample.id!r} references missing artifact {sample.artifact_id!r}."
            )
        if artifact.workspace_id is None:
            raise ValueError(f"Artifact {artifact.id!r} has no stored workspace ownership.")
        if artifact.workspace_id != workspace.id:
            raise ValueError(
                f"Voice sample {sample.id!r} and artifact {artifact.id!r} have "
                "different workspace ownership."
            )
        artifacts_by_id[artifact.id] = artifact

    linked_by_artifact: dict[str, list[tuple[str, str | None]]] = {}
    if artifacts_by_id:
        linked_rows = session.execute(
            select(SourceAsset.id, SourceAsset.workspace_id, SourceAsset.artifact_id)
            .where(SourceAsset.artifact_id.in_(artifacts_by_id))
            .order_by(SourceAsset.id)
        ).all()
        for asset_id, asset_workspace_id, artifact_id in linked_rows:
            if artifact_id is None:
                continue
            linked_by_artifact.setdefault(artifact_id, []).append((asset_id, asset_workspace_id))
    reads = OwnershipReads()
    for artifact in artifacts_by_id.values():
        if artifact.session_id is not None or artifact.project_id is not None:
            owner = resolve_artifact_ownership(session, artifact=artifact, reads=reads)
            if owner.workspace_id != workspace.id:
                raise ValueError(
                    f"Voice sample artifact {artifact.id!r} belongs to another workspace."
                )
        for asset_id, asset_workspace_id in linked_by_artifact.get(artifact.id, []):
            if asset_workspace_id is None:
                raise ValueError(f"Source asset {asset_id!r} has no workspace ownership.")
            if asset_workspace_id != workspace.id:
                raise ValueError(
                    f"Source asset {asset_id!r} belongs to workspace "
                    f"{asset_workspace_id!r}, not artifact workspace {workspace.id!r}."
                )
    return workspace, artifacts_by_id


__all__ = [
    "voice_creation_workspace",
    "voice_sample_ownership_bundle",
    "voice_sample_workspace",
    "voice_workspace",
]
