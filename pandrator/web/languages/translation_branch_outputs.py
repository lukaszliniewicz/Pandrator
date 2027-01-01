"""S7: a translation branch's outputs, with the translation each came from."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from ..artifacts.artifact_lineage import translation_lineage
from ..db.model_base import as_utc
from ..db.models import Artifact, ArtifactEdge, TranslationProjectBranch
from ..subtitles.export_contract import normalize_audio_mode

OUTPUT_KINDS = ("dub_audio", "dub_video", "subtitles")

_DUB_AUDIO_ROLES = frozenset({"assembled_audio", "dubbing_audio", "audiobook_audio"})
_DUB_AUDIO_EXPORT_ROLES = frozenset(
    {
        "export_assembled_audio",
        "export_dubbing_audio",
        "export_audiobook_audio",
        "export_dubbed_audio",
        "export_mixed_audio",
    }
)


def _dubbed_video(metadata: object) -> bool:
    if not isinstance(metadata, dict):
        return False
    try:
        mode = normalize_audio_mode(metadata.get("audio_mode"))
    except ValueError:
        return False
    return mode in {"dubbing_only", "mixed"}


def output_kind_for_role(role: str | None, metadata: dict[str, Any] | None = None) -> str | None:
    """Map an artifact role to the S7 output kind it represents."""
    value = str(role or "")
    if value.startswith("export_subtitle_"):
        return "subtitles"
    if value == "export":
        return "dub_video" if _dubbed_video(metadata) else None
    if value in _DUB_AUDIO_ROLES or value in _DUB_AUDIO_EXPORT_ROLES:
        return "dub_audio"
    return None


def _roles_of(kind: str) -> ColumnElement[bool]:
    """The roles that ``output_kind_for_role`` can map to this kind, for a query."""
    if kind == "subtitles":
        return Artifact.role.startswith("export_subtitle_", autoescape=True)
    if kind == "dub_video":
        return Artifact.role == "export"
    return Artifact.role.in_(sorted(_DUB_AUDIO_ROLES | _DUB_AUDIO_EXPORT_ROLES))


def _iso(value: datetime) -> str:
    return as_utc(value).isoformat()


def _recorded_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _audio_parent_lineage(db: Session, artifact: Artifact) -> tuple[str | None, int | None]:
    """Lineage from an unstamped dub video's audio parents only."""
    parent_ids = list(
        db.scalars(
            select(ArtifactEdge.parent_artifact_id).where(
                ArtifactEdge.child_artifact_id == artifact.id
            )
        )
    )
    if not parent_ids:
        return None, None
    audio_roles = _DUB_AUDIO_ROLES | _DUB_AUDIO_EXPORT_ROLES | {"soundtrack_master"}
    parents = list(db.scalars(select(Artifact).where(Artifact.id.in_(parent_ids))).all())
    for parent in parents:
        if parent.kind != "audio" and parent.role not in audio_roles:
            continue
        walked = translation_lineage(db, parent.id)
        if walked is not None:
            return walked[0], walked[1]
    return None, None


def _lineage(db: Session, artifact: Artifact) -> tuple[str | None, int | None]:
    metadata = artifact.metadata_json or {}
    recorded_id = metadata.get("source_translation_artifact_id")
    if "source_translation_artifact_id" in metadata and recorded_id is None:
        return None, None
    if isinstance(recorded_id, str) and recorded_id:
        recorded_revision = _recorded_int(metadata.get("source_translation_revision"))
        if recorded_revision is None:
            walked = translation_lineage(db, recorded_id)
            if walked is not None and walked[0] == recorded_id:
                recorded_revision = walked[1]
        return recorded_id, recorded_revision
    if artifact.role == "export" and _dubbed_video(metadata):
        return _audio_parent_lineage(db, artifact)
    walked = translation_lineage(db, artifact.id)
    if walked is None:
        return None, None
    return walked[0], walked[1]


def _operation_id(artifact: Artifact) -> str | None:
    metadata = artifact.metadata_json or {}
    for key in ("operation_id", "source_operation_id"):
        value = metadata.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def list_branch_outputs(
    db: Session,
    branch: TranslationProjectBranch,
    *,
    kind: str,
) -> dict[str, Any]:
    """Return the branch's non-deleted outputs of one kind, newest first."""
    if kind not in OUTPUT_KINDS:
        raise ValueError("kind must be dub_audio, dub_video or subtitles.")
    artifacts = list(
        db.scalars(
            select(Artifact)
            .where(
                Artifact.session_id == branch.session_id,
                Artifact.state != "deleted",
                _roles_of(kind),
            )
            .order_by(Artifact.created_at.desc(), Artifact.id.desc())
        ).all()
    )
    items: list[dict[str, Any]] = []
    for artifact in artifacts:
        if output_kind_for_role(artifact.role, artifact.metadata_json) != kind:
            continue
        lineage_id, lineage_revision = _lineage(db, artifact)
        items.append(
            {
                "artifact_id": artifact.id,
                "kind": kind,
                "sha256": str(artifact.content_hash or "").lower(),
                "size_bytes": int(artifact.size_bytes or 0),
                "created_at": _iso(artifact.created_at),
                "source_translation_artifact_id": lineage_id,
                "source_translation_revision": lineage_revision,
                "operation_id": _operation_id(artifact),
            }
        )
    return {"items": items}
