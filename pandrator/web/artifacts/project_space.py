"""How much of the disk each project takes, by kind of file."""

from __future__ import annotations

from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from pandrator.runtime import DataPaths

from ..access.artifact_policy import visible_artifact_clause
from ..access.contracts import AccessContext, ProjectAction
from ..access.current_session_policy import require_current_session_access
from ..db.models import Artifact, SourceAsset
from .artifacts import COMPARISON_AUDIO, REMOVABLE_GENERATED_AUDIO_ROLES, ArtifactService
from .working_files import PREVIEWS, SOUNDTRACK, ProjectBusy, project_is_busy, remove_working_files

#: What people see, in this order. The first two can be made again.
GROUPS = ("working", "joined", "exports", "edits", "recordings", "sources", "other")
CLEARABLE = ("working", "joined")
_ROLES = {
    SOUNDTRACK: "working",
    **dict.fromkeys(PREVIEWS, "working"),
    **dict.fromkeys(REMOVABLE_GENERATED_AUDIO_ROLES, "joined"),
    "export": "exports",
    COMPARISON_AUDIO: "exports",
    "media_edit_media": "edits",
    "generation_take": "recordings",
    "rvc_audio": "recordings",
    "upload": "sources",
}


def _group(role: str, is_source: bool) -> str:
    if is_source:
        return "sources"
    return _ROLES.get(role) or ("exports" if role.startswith("export_") else "other")


def made_from_the_rest(session: Session) -> dict[str, str]:
    """The files of all projects that can be made again, exports included: id and path."""
    is_source = select(SourceAsset.id).where(SourceAsset.artifact_id == Artifact.id).exists()
    again: dict[str, str] = {}
    needed = set()
    for artifact_id, path, role, project, source in session.execute(
        select(
            Artifact.id, Artifact.relative_path, Artifact.role, Artifact.session_id, is_source
        ).where(Artifact.state != "deleted")
    ):
        if project and _group(role or "", bool(source)) in (*CLEARABLE, "exports"):
            again[artifact_id] = path
        else:
            needed.add(path)
    return {artifact_id: path for artifact_id, path in again.items() if path not in needed}


def project_sizes(session: Session, access: AccessContext) -> dict[str, int]:
    """The bytes of every project this person sees, as the library has them listed."""
    rows = session.execute(
        select(Artifact.session_id, func.sum(func.coalesce(Artifact.size_bytes, 0)))
        .where(
            Artifact.session_id.is_not(None),
            Artifact.state != "deleted",
            visible_artifact_clause(session, access),
        )
        .group_by(Artifact.session_id)
    )
    return {session_id: int(size) for session_id, size in rows if session_id}


def project_space(session: Session, session_id: str) -> dict[str, Any]:
    """The files of one project by kind."""
    is_source = select(SourceAsset.id).where(SourceAsset.artifact_id == Artifact.id).exists()
    # Grouped by the bare column, SQLite takes the index of the roles, which has no sizes, and
    # reads every row of a long book.
    role_name = func.coalesce(Artifact.role, "")
    found = {group: {"bytes": 0, "files": 0} for group in GROUPS}
    for role, source, size, files in session.execute(
        select(
            role_name,
            is_source,
            func.sum(func.coalesce(Artifact.size_bytes, 0)),
            func.count(),
        )
        .where(Artifact.session_id == session_id, Artifact.state != "deleted")
        .group_by(role_name, is_source)
    ):
        entry = found[_group(role, bool(source))]
        entry["bytes"] += int(size)
        entry["files"] += int(files)
    return {
        "bytes": sum(entry["bytes"] for entry in found.values()),
        "groups": [
            {"kind": group, **found[group], "can_be_made_again": group in CLEARABLE}
            for group in GROUPS
            if found[group]["files"]
        ],
    }


def clear_project_files(
    artifacts: ArtifactService, paths: DataPaths, session_id: str, group: str
) -> dict[str, Any]:
    """Remove the files of one kind that can be made again."""
    database = artifacts.database
    with database.snapshot_session() as session:
        require_current_session_access(session, session_id, ProjectAction.EDIT)
        if project_is_busy(session, session_id):
            raise ProjectBusy()
        joined = (
            session.execute(
                select(Artifact.id, Artifact.size_bytes).where(
                    Artifact.session_id == session_id,
                    Artifact.state != "deleted",
                    Artifact.role.in_(REMOVABLE_GENERATED_AUDIO_ROLES),
                )
            ).all()
            if group == "joined"
            else []
        )
    if group == "working":
        freed = remove_working_files(database, paths, Artifact.session_id == session_id)
        return {"freed_bytes": freed, "kept": 0, "reason": None}
    freed, kept, reason = 0, 0, None
    for artifact_id, size in joined:
        try:
            artifacts.remove_output(session_id, artifact_id)
        except KeyError:
            continue
        except (ValueError, OSError) as error:
            kept += 1
            reason = reason or str(error)
        else:
            freed += int(size or 0)
    return {"freed_bytes": freed, "kept": kept, "reason": reason}
