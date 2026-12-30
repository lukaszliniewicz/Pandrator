"""Durable, conservative cleanup of trashed session data."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import time
from collections.abc import Iterator
from contextlib import ExitStack
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import ForeignKey, Table, and_, delete, literal, or_, select
from sqlalchemy.orm import Session

from pandrator.runtime import DataPaths

from ..access.contracts import AccessDenied
from ..access.purge_policy import (
    require_purge_deletion_access,
    require_purge_inspection_access,
    require_purge_policy_administration,
    require_purge_sweep_access,
)
from ..accounts.actor_authorization import ActorAuthorizationDenied
from ..accounts.execution_actor import current_execution_actor
from ..artifacts.upload_activity import UploadBusy, upload_activity
from ..artifacts.uploads import managed_upload_directory
from ..db.database import Database
from ..db.models import (
    FINAL_DISPATCH_RUN_STATUSES,
    AgentRun,
    AppSetting,
    Artifact,
    ArtifactEdge,
    Base,
    DispatchBatch,
    DispatchRun,
    GenerationPlan,
    GenerationRun,
    Job,
    MediaEditDispatchBatch,
    MediaEditDispatchRun,
    MediaEditPlan,
    OutputAssembly,
    PerformancePlan,
    SessionPurge,
    SessionRecord,
    SourceAsset,
    SourceCleaningDispatchBatch,
    SourceCleaningDispatchRun,
    SourceRecord,
    SpeechOptimizationDispatchBatch,
    SpeechOptimizationDispatchRun,
    SubtitleEvidence,
    TrainingRun,
    TranslationProject,
    TranslationProjectBranch,
    TranslationProjectOperation,
    UploadSessionRecord,
    VoiceSample,
    generation_blocks_table,
    utcnow,
)
from ..plans.performance_entries import delete_plans as delete_performance_plan_entries
from ..projects.identity import delete_empty_project, project_waits_for_upload
from ..projects.models import Project
from ..projects.speech_reference_models import ProjectSpeechReference
from ..public_links.withdrawal import withdraw_links_to_session
from ..settings.settings_policy import stable_hash
from .sessions import RevisionConflict


class PurgeBlocked(ValueError):
    def __init__(self, blockers: list[str]):
        self.blockers = blockers
        super().__init__("Project cannot be deleted: " + ", ".join(blockers))


_TERMINAL = {
    "complete",
    "completed",
    "succeeded",
    "success",
    "cancelled",
    "canceled",
    "failed",
    "error",
    "partial",
    "interrupted",
}
# A paused voiceover has no job; one that goes on has, and that blocks.
_ENDED_HERE = {GenerationRun: _TERMINAL | {"paused"}, OutputAssembly: _TERMINAL | {"stale"}}
_WORK = (Job, GenerationRun, AgentRun, OutputAssembly)
_ASSISTANT_WORK = (
    (DispatchRun, DispatchBatch),
    (SourceCleaningDispatchRun, SourceCleaningDispatchBatch),
    (SpeechOptimizationDispatchRun, SpeechOptimizationDispatchBatch),
    (MediaEditDispatchRun, MediaEditDispatchBatch),
)
_NAMES_ITS_SOURCE = (
    SubtitleEvidence,
    *(run for run, _batch in _ASSISTANT_WORK),
    MediaEditPlan,
    ProjectSpeechReference,
    GenerationRun,
)
# The result of the last batch is written within the request that brought it.
_FINALIZING = timedelta(minutes=10)
_JUNCTION = 0xA0000003  # IO_REPARSE_TAG_MOUNT_POINT, which Python names on Windows only
# A long book has tens of thousands of rows and thousands of files for its
# passages. They go in parts, and others get the writer between two of them.
_PASSAGES_AT_ONCE = 500
_RECORDINGS_AT_ONCE = 250
_TURN_FOR_OTHERS = 0.05
_SINGLE_RECORDINGS = ("generation_take", "rvc_audio")


class ManagedFiles:
    """Managed files by their stored paths. A folder is checked once, not for each file in it."""

    def __init__(self, root: Path):
        self.root = root.resolve(strict=True)
        self._folders: dict[tuple[str, ...], Path] = {(): self.root}

    def _folder(self, parts: tuple[str, ...], relative: str) -> Path:
        known = self._folders.get(parts)
        if known is not None:
            return known
        path = self._folder(parts[:-1], relative) / parts[-1]
        try:
            info = path.lstat()
        except FileNotFoundError:
            pass
        else:
            if stat.S_ISLNK(info.st_mode):
                raise ValueError(f"Symlink in managed path: {relative}")
            # A junction of Windows leads elsewhere as well.
            if getattr(info, "st_reparse_tag", 0) == _JUNCTION:
                raise ValueError(f"Path escapes managed root: {relative}")
        self._folders[parts] = path
        return path

    @staticmethod
    def parts(relative: str) -> tuple[str, ...]:
        """The path as stored, without "./" and doubled separators; never one that climbs."""
        candidate = Path(relative)
        if candidate.is_absolute() or not candidate.parts or ".." in candidate.parts:
            raise ValueError(f"Unsafe managed path: {relative}")
        return candidate.parts

    def find(self, relative: str) -> tuple[Path, os.stat_result | None]:
        """The file and what the disk says about it, or None for one that is not there.

        Refuses traversal, symlinks at every step, and what is not a regular file.
        """
        parts = self.parts(relative)
        path = self._folder(parts[:-1], relative) / parts[-1]
        try:
            info = path.lstat()
        except FileNotFoundError:
            return path, None
        if stat.S_ISLNK(info.st_mode):
            raise ValueError(f"Symlink in managed path: {relative}")
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"Managed path is not a regular file: {relative}")
        return path, info

    def canonical(self, relative: str) -> str:
        self.find(relative)
        return "/".join(self.parts(relative))


def _with_project(table: Table) -> tuple[Any, Any, Any]:
    """The table, joined as far as the column that names its project, and that column."""
    rows = table.alias()
    if table is SessionRecord.__table__:
        return rows, rows, rows.c.id
    if "session_id" in table.c:
        return rows, rows, rows.c.session_id
    for key in table.foreign_keys:
        owner = key.column.table
        if key.ondelete == "CASCADE" and "session_id" in owner.c:
            owners = owner.alias()
            joined = rows.outerjoin(owners, rows.c[key.parent.name] == owners.c[key.column.name])
            return rows, joined, owners.c.session_id
    return rows, rows, None


def _refers(kept: Any, key: ForeignKey, held: Any) -> Any:
    return kept.c[key.parent.name] == held.c[key.column.name]


def refusing_references() -> list[tuple[Table, ForeignKey]]:
    """Every reference to a part of a project that keeps the database from deleting it.

    The files of a voice's samples are missing on purpose: a deletion keeps them.
    What refers to the project's own row is the subject of ``delete_empty_project``.
    """
    return [
        (table, key)
        for table in Base.metadata.sorted_tables
        for key in sorted(table.foreign_keys, key=lambda item: item.parent.name)
        if key.ondelete not in {"CASCADE", "SET NULL"}
        and table is not VoiceSample.__table__
        and _with_project(key.column.table)[2] is not None
    ]


class SessionPurgeService:
    def __init__(self, database: Database, paths: DataPaths):
        self.database = database
        self.paths = paths

    def policy(self) -> dict[str, Any]:
        with self.database.session() as session:
            row = session.get(AppSetting, "session.trash_policy")
            return {
                "days": (row.value_json or {}).get("days") if row else None,
                "revision": row.revision if row else 0,
            }

    def update_policy(self, expected_revision: int, days: int | None) -> dict[str, Any]:
        if days is not None and (
            isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= 3650
        ):
            raise ValueError("days must be null or an integer from 1 to 3650.")
        with self.database.immediate_session() as session:
            require_purge_policy_administration(session)
            row = session.get(AppSetting, "session.trash_policy")
            current = row.revision if row else 0
            if current != expected_revision:
                raise RevisionConflict(f"Expected revision {expected_revision}, found {current}.")
            if row is None:
                row = AppSetting(key="session.trash_policy", value_json={"days": days}, revision=1)
                session.add(row)
            else:
                row.value_json = {"days": days}
                row.revision += 1
                row.updated_at = utcnow()
            return {"days": days, "revision": row.revision}

    @staticmethod
    def _absolute(root: Path, relative: str) -> Path:
        return ManagedFiles(root).find(relative)[0]

    def _session_files(self, storage_key: str) -> list[str]:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", storage_key):
            raise ValueError("Session storage key is not a safe directory name.")
        base = self.paths.sessions / storage_key
        if base.is_symlink():
            raise ValueError("Session directory is a symlink.")
        if not base.exists():
            return []
        if (
            not base.is_dir()
            or base.resolve() == self.paths.sessions.resolve()
            or not base.resolve().is_relative_to(self.paths.sessions.resolve())
        ):
            raise ValueError("Session directory is outside managed storage.")
        paths: list[str] = []
        folders = [f"sessions/{storage_key}"]
        while folders:
            folder = folders.pop()
            with os.scandir(self.paths.root / folder) as entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False):
                        folders.append(f"{folder}/{entry.name}")
                    elif entry.is_file(follow_symlinks=False):
                        paths.append(f"{folder}/{entry.name}")
                    else:
                        raise ValueError("Session directory contains an unsafe file.")
        return sorted(paths)

    def _upload_storage(self, upload: UploadSessionRecord) -> tuple[list[str], list[str]]:
        base = managed_upload_directory(self.paths, upload.id, upload.temporary_relative_path)
        files: list[str] = []
        if not base.exists():
            return files, []
        directories = [upload.temporary_relative_path]

        def walk_error(error: OSError) -> None:
            raise error

        for directory, dirs, names in os.walk(base, followlinks=False, onerror=walk_error):
            for name in dirs:
                path = Path(directory) / name
                if not stat.S_ISDIR(path.lstat().st_mode):
                    raise ValueError("Upload directory contains a symlink or non-directory.")
                directories.append(path.relative_to(self.paths.root).as_posix())
            for name in names:
                path = Path(directory) / name
                if not stat.S_ISREG(path.lstat().st_mode):
                    raise ValueError("Upload directory contains a symlink or nonregular file.")
                files.append(path.relative_to(self.paths.root).as_posix())
        return files, directories

    def _canonical_shared_path(self, managed: ManagedFiles, raw: str) -> str | None:
        candidate = Path(raw)
        if ".." in candidate.parts:
            raise ValueError("Shared path traverses directories.")
        if candidate.is_absolute():
            try:
                relative = candidate.relative_to(self.paths.root)
            except ValueError:
                if candidate.resolve().is_relative_to(self.paths.root.resolve()):
                    raise ValueError(
                        "Shared path enters managed storage through an alias."
                    ) from None
                return None
        else:
            relative = candidate
        return managed.canonical(str(relative))

    def _remove_managed_entry(self, relative: str, *, directory: bool = False) -> None:
        """Remove through no-follow directory descriptors where supported."""
        path = self.paths.root / relative
        if (
            os.open not in os.supports_dir_fd
            or (os.rmdir if directory else os.unlink) not in os.supports_dir_fd
        ):
            if directory:
                path.rmdir()
            else:
                path.unlink(missing_ok=True)
            return
        parts = Path(relative).parts
        descriptors: list[int] = []
        try:
            flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0)
            parent_fd = os.open(self.paths.root, flags)
            descriptors.append(parent_fd)
            for part in parts[:-1]:
                parent_fd = os.open(part, flags, dir_fd=parent_fd)
                descriptors.append(parent_fd)
            name = parts[-1]
            if directory:
                os.rmdir(name, dir_fd=parent_fd)
            else:
                try:
                    mode = os.stat(name, dir_fd=parent_fd, follow_symlinks=False).st_mode
                except FileNotFoundError:
                    return
                if not stat.S_ISREG(mode):
                    raise ValueError(f"Managed path is no longer a regular file: {relative}")
                os.unlink(name, dir_fd=parent_fd)
        finally:
            for descriptor in reversed(descriptors):
                os.close(descriptor)

    def _busy(self, session: Session, session_id: str) -> list[str]:
        blockers: list[str] = []
        for model in _WORK:
            row = session.scalar(
                select(model)
                .where(
                    model.session_id == session_id,
                    model.status.not_in(_ENDED_HERE.get(model, _TERMINAL)),
                )
                .limit(1)
            )
            if row is not None:
                blockers.append(f"unfinished:{model.__tablename__}:{row.status}")
        # An assistant that stopped half way leaves a run nobody ends. Only one
        # that still holds a batch, or whose result is being written, is at work.
        now = utcnow()
        for model, batch in _ASSISTANT_WORK:
            row = session.scalar(
                select(model)
                .join(batch, batch.dispatch_run_id == model.id)
                .where(
                    model.session_id == session_id,
                    model.status.not_in(FINAL_DISPATCH_RUN_STATUSES),
                    or_(
                        and_(batch.status == "leased", batch.lease_expires_at > now),
                        and_(model.status == "finalizing", batch.updated_at > now - _FINALIZING),
                    ),
                )
                .limit(1)
            )
            if row is not None:
                blockers.append(f"unfinished:{model.__tablename__}:{row.status}")
        # Training runs have no session_id; jobs and artifacts connect them.
        job_ids = select(Job.id).where(Job.session_id == session_id)
        artifact_ids = select(Artifact.id).where(Artifact.session_id == session_id)
        training = session.scalar(
            select(TrainingRun)
            .where(
                TrainingRun.status.not_in(_TERMINAL),
                (
                    TrainingRun.job_id.in_(job_ids)
                    | TrainingRun.source_artifact_id.in_(artifact_ids)
                    | TrainingRun.source_text_artifact_id.in_(artifact_ids)
                    | TrainingRun.output_artifact_id.in_(artifact_ids)
                ),
            )
            .limit(1)
        )
        if training is not None:
            blockers.append(f"unfinished:training_runs:{training.status}")
        # Project bundle jobs belong to the source session, but their frozen
        # input files still require each selected language session to survive.
        owned_artifacts = set(session.scalars(artifact_ids).all())
        for job in session.scalars(
            select(Job).where(
                Job.kind == "project.exports.bundle",
                Job.status.in_(("queued", "running", "cancel_requested")),
            )
        ).all():
            languages = (job.payload_json or {}).get("languages") or []
            references_owner = any(
                isinstance(language, dict)
                and (
                    language.get("session_id") == session_id
                    or any(
                        isinstance(file, dict)
                        and (
                            file.get("session_id") == session_id
                            or file.get("artifact_id") in owned_artifacts
                        )
                        for file in language.get("files") or []
                    )
                )
                for language in languages
            )
            if references_owner:
                blockers.append(f"unfinished:project.exports.bundle:{job.status}")
        return blockers

    def _committed_project_export_pair(
        self, session: Session, job: Job, source_ids: list[str], source_id: str
    ) -> bool:
        """Recognize both outputs committed before a worker's terminal failure."""
        payload, result = job.payload_json or {}, job.result_json or {}
        receipt = result.get("publication_receipt")
        if (
            not isinstance(receipt, dict)
            or type(receipt.get("schema_version")) is not int
            or payload.get("bundle_job_id") != job.id
        ):
            return False
        expected = {
            "schema_version": 1,
            "job_id": job.id,
            "project_id": payload.get("project_id"),
            "source_operation_id": payload.get("operation_id"),
            "source_session_id": job.session_id,
            "source_artifact_ids": source_ids,
            "input_digest": payload.get("input_digest"),
            "manifest_digest": payload.get("manifest_digest"),
            "bundle_artifact_id": result.get("artifact_id"),
            "bundle_sha256": result.get("sha256"),
            "bundle_size_bytes": result.get("size_bytes"),
            "manifest_artifact_id": result.get("manifest_artifact_id"),
            "manifest_sha256": result.get("manifest_sha256"),
            "manifest_size_bytes": result.get("manifest_size_bytes"),
        }
        if any(receipt.get(key) != value for key, value in expected.items()):
            return False
        # Earlier language purges legitimately cascade their source rows/edges.
        # Every surviving source parent, including this branch, must still be
        # linked to both members of the committed pair, without extra parents.
        surviving_sources = set(
            session.scalars(select(Artifact.id).where(Artifact.id.in_(source_ids))).all()
        )
        if source_id not in surviving_sources:
            return False
        for role, kind, prefix in (
            ("project_export_bundle", "zip", "bundle"),
            ("project_export_manifest", "json", "manifest"),
        ):
            artifact_id = receipt.get(f"{prefix}_artifact_id")
            if not isinstance(artifact_id, str) or not artifact_id:
                return False
            artifact = session.get(Artifact, artifact_id)
            expected_hash, expected_size = (
                receipt.get(f"{prefix}_sha256"),
                receipt.get(f"{prefix}_size_bytes"),
            )
            if (
                artifact is None
                or artifact.session_id != job.session_id
                or artifact.state != "current"
                or artifact.role != role
                or artifact.kind != kind
                or not isinstance(expected_hash, str)
                or not re.fullmatch(r"[0-9a-fA-F]{64}", expected_hash)
                or type(expected_size) is not int
                or expected_size <= 0
                or artifact.content_hash != expected_hash
                or artifact.size_bytes != expected_size
            ):
                return False
            metadata = artifact.metadata_json or {}
            if any(
                metadata.get(key) != value
                for key, value in {
                    "project_id": payload.get("project_id"),
                    "operation_id": payload.get("operation_id"),
                    "source_operation_id": payload.get("operation_id"),
                    "source_artifact_ids": source_ids,
                    "input_digest": payload.get("input_digest"),
                    "manifest_digest": payload.get("manifest_digest"),
                    "output_kind": role,
                }.items()
            ):
                return False
            parents = set(
                session.scalars(
                    select(ArtifactEdge.parent_artifact_id).where(
                        ArtifactEdge.child_artifact_id == artifact.id,
                    )
                ).all()
            )
            if parents != surviving_sources:
                return False
            try:
                path = self._absolute(self.paths.root, artifact.relative_path)
                if not path.is_file() or path.stat().st_size != expected_size:
                    return False
            except (OSError, ValueError):
                return False
        return True

    def _retained_project_export(
        self, session: Session, output: Artifact, source: Artifact
    ) -> bool:
        """Recognize a committed independent bundle copy from its exact receipt."""
        roles = {
            "project_export_bundle": ("zip", "artifact_id", "sha256", "size_bytes"),
            "project_export_manifest": (
                "json",
                "manifest_artifact_id",
                "manifest_sha256",
                "manifest_size_bytes",
            ),
        }
        contract = roles.get(output.role)
        if contract is None or output.state != "current" or output.kind != contract[0]:
            return False
        metadata = output.metadata_json or {}
        operation_id = metadata.get("source_operation_id")
        project_id = metadata.get("project_id")
        if not operation_id or not project_id or metadata.get("operation_id") != operation_id:
            return False
        operation = session.get(TranslationProjectOperation, operation_id)
        project = session.get(TranslationProject, project_id)
        if (
            operation is None
            or project is None
            or operation.project_id != project.id
            or operation.action != "export"
            or output.session_id != project.source_session_id
            or metadata.get("output_kind") != output.role
        ):
            return False
        try:
            path = self._absolute(self.paths.root, output.relative_path)
            if (
                not path.is_file()
                or path.stat().st_size <= 0
                or path.stat().st_size != output.size_bytes
            ):
                return False
        except (OSError, ValueError):
            return False
        branch = session.scalar(
            select(TranslationProjectBranch).where(
                TranslationProjectBranch.project_id == project.id,
                TranslationProjectBranch.session_id == source.session_id,
            )
        )
        if branch is None or not any(
            child.get("branch_id") == branch.id
            and child.get("session_id") == source.session_id
            and not child.get("session_deleted")
            for child in operation.children_json or []
        ):
            return False
        for job in session.scalars(
            select(Job).where(
                Job.kind == "project.exports.bundle",
                Job.status.in_(("succeeded", "failed")),
                Job.session_id == project.source_session_id,
            )
        ).all():
            payload, result = job.payload_json or {}, job.result_json or {}
            if (
                payload.get("operation_id") != operation.id
                or payload.get("project_id") != project.id
                or payload.get("source_session_id") != project.source_session_id
                or payload.get("principal_subject") != operation.principal_subject
                or (payload.get("target_identity") or {}).get("instance_id")
                != operation.target_instance_id
                or payload.get("project_revision") != operation.preview_json.get("project_revision")
                or result.get(contract[1]) != output.id
                or not output.content_hash
                or result.get(contract[2]) != output.content_hash
                or result.get(contract[3]) != output.size_bytes
            ):
                continue
            if any(
                not metadata.get(key)
                or metadata.get(key) != payload.get(key)
                or metadata.get(key) != result.get(key)
                for key in ("input_digest", "manifest_digest")
            ):
                continue
            languages = payload.get("languages") or []
            files = [file for language in languages for file in language.get("files") or []]
            source_ids = sorted(
                {file.get("artifact_id") for file in files if file.get("artifact_id")}
            )
            if metadata.get("source_artifact_ids") != source_ids:
                continue
            if job.status == "failed" and not self._committed_project_export_pair(
                session, job, source_ids, source.id
            ):
                continue
            for language in languages:
                if (
                    language.get("branch_id") != branch.id
                    or language.get("session_id") != source.session_id
                ):
                    continue
                if language.get("language") != branch.target_language:
                    continue
                if language.get("operation_state") not in {"completed", "existing"}:
                    continue
                if any(
                    file.get("artifact_id") == source.id
                    and file.get("session_id") == source.session_id
                    and file.get("relative_path") == source.relative_path
                    and file.get("role") == source.role
                    and file.get("sha256") == source.content_hash
                    and source.role.startswith("export")
                    for file in language.get("files") or []
                ):
                    return True
        return False

    def _artifact_reference_impacts(
        self,
        session: Session,
        artifacts: list[Artifact],
        owner_id: str,
    ) -> tuple[set[str], dict[str, list[str]], dict[str, set[str]]]:
        """Batch shared refs, external FKs, and outgoing artifact provenance."""
        retained_project_exports: dict[str, set[str]] = {
            "project_export_bundle": set(),
            "project_export_manifest": set(),
        }
        owned_by_id = {artifact.id: artifact for artifact in artifacts}
        owned_ids = list(owned_by_id)
        if not owned_ids:
            return set(), {}, retained_project_exports

        batch_size = 500
        batches = [
            owned_ids[start : start + batch_size] for start in range(0, len(owned_ids), batch_size)
        ]
        shared_ids: set[str] = set()
        external_by_id: dict[str, list[str]] = {}
        for batch in batches:
            shared_ids.update(
                artifact_id
                for artifact_id in session.scalars(
                    select(SourceAsset.artifact_id)
                    .where(
                        SourceAsset.artifact_id.in_(batch),
                    )
                    .distinct()
                ).all()
                if artifact_id is not None
            )
            shared_ids.update(
                session.scalars(
                    select(VoiceSample.artifact_id)
                    .where(
                        VoiceSample.artifact_id.in_(batch),
                    )
                    .distinct()
                ).all()
            )

        for table in Base.metadata.tables.values():
            if table.name in {
                "source_assets",
                "voice_samples",
                "artifacts",
                "session_purges",
                "artifact_edges",
                "training_runs",
            }:
                continue
            for column in table.columns:
                if not any(fk.target_fullname == "artifacts.id" for fk in column.foreign_keys):
                    continue
                if "session_id" not in table.c:
                    # No owner identity: preserve the row only when explicitly known.
                    continue
                blocker = f"external_reference:{table.name}.{column.name}"
                for batch in batches:
                    referenced_ids = session.scalars(
                        select(column)
                        .where(
                            column.in_(batch),
                            table.c.session_id != owner_id,
                        )
                        .distinct()
                    ).all()
                    for artifact_id in referenced_ids:
                        external_by_id.setdefault(artifact_id, []).append(blocker)

        edge_pairs: list[tuple[str, str]] = []
        for batch in batches:
            edge_pairs.extend(
                (parent_id, child_id)
                for parent_id, child_id in session.execute(
                    select(ArtifactEdge.parent_artifact_id, ArtifactEdge.child_artifact_id).where(
                        ArtifactEdge.parent_artifact_id.in_(batch),
                    )
                )
            )
        child_by_id = dict(owned_by_id)
        missing_child_ids = sorted(
            {child_id for _parent_id, child_id in edge_pairs if child_id not in child_by_id}
        )
        for start in range(0, len(missing_child_ids), batch_size):
            batch = missing_child_ids[start : start + batch_size]
            child_by_id.update(
                {
                    artifact.id: artifact
                    for artifact in session.scalars(
                        select(Artifact).where(Artifact.id.in_(batch))
                    ).all()
                }
            )
        for parent_id, child_id in edge_pairs:
            output = child_by_id.get(child_id)
            if output is None:
                continue
            source = owned_by_id[parent_id]
            retained = self._retained_project_export(session, output, source)
            if retained:
                retained_project_exports[output.role].add(output.id)
            if output.session_id != owner_id and not retained:
                external_by_id.setdefault(parent_id, []).append("external_reference:artifact_edges")
        return shared_ids, external_by_id, retained_project_exports

    @staticmethod
    def _refusals(session: Session, record: SessionRecord) -> list[str]:
        """References from outside the project that the database does not let go.

        The database refuses to delete what such a row refers to. Asking for them
        takes no write lock; trying the deletion did, for seconds with a long book.
        Files that others use are not among them: they are kept.
        """
        refusals = []
        for table, key in refusing_references():
            kept, kept_from, kept_project = _with_project(table)
            held, held_from, held_project = _with_project(key.column.table)
            query = (
                select(literal(1))
                .select_from(held_from.join(kept_from, _refers(kept, key, held)))
                .where(held_project == record.id)
            )
            if kept_project is not None:
                query = query.where(or_(kept_project != record.id, kept_project.is_(None)))
            if session.scalar(query.limit(1)) is not None:
                refusals.append(f"delete_constraint:{table.name}.{key.parent.name}")
        if project_waits_for_upload(session, record):
            refusals.append("delete_constraint:upload_sessions.project_id")
        return refusals

    def _named_by_sources(
        self, session: Session, managed: ManagedFiles, session_id: str
    ) -> tuple[set[str], list[str]]:
        """Managed files that a source names by path, without a file record.

        Older versions wrote such rows. The file and its folder stay in place.
        """
        named: set[str] = set()
        unsafe: list[str] = []
        assets = select(SourceAsset.id, SourceAsset.external_path).where(
            SourceAsset.external_path.is_not(None)
        )
        records = select(SourceRecord.id, SourceRecord.external_path).where(
            SourceRecord.session_id != session_id, SourceRecord.external_path.is_not(None)
        )
        for kind, query in (("source_assets", assets), ("sources", records)):
            for source_id, external_path in session.execute(query):
                assert external_path is not None
                try:
                    relative = self._canonical_shared_path(managed, external_path)
                except (OSError, ValueError):
                    unsafe.append(f"unsafe_shared_path:{kind}:{source_id}")
                    continue
                if relative is not None:
                    named.add(relative)
        return named, unsafe

    @staticmethod
    def _named_by_others(
        session: Session, managed: ManagedFiles, record: SessionRecord
    ) -> set[str]:
        """Files in this project's folder that belong to somebody else, in small letters."""
        found: set[str] = set()
        for path in session.scalars(
            select(Artifact.relative_path).where(
                Artifact.relative_path.contains(record.storage_key, autoescape=True),
                or_(Artifact.session_id != record.id, Artifact.session_id.is_(None)),
            )
        ):
            try:
                found.add(managed.canonical(path).casefold())
            except ValueError:
                continue
        return found

    @staticmethod
    def _files_of_others(
        session: Session,
        managed: ManagedFiles,
        owned: list[Artifact],
        roots: tuple[str, ...],
        single_files: set[str],
    ) -> Iterator[tuple[str, str]]:
        """Other projects' files, id and path, that lie under these roots or are one of these.

        Such a path names the folder of this project or upload, however it is spelt. The
        database finds the name in its index of paths, so the rest of the library is
        neither loaded nor looked up on the disk. Windows takes two spellings that differ
        in capitals for one file, so they count as one here.
        """
        names = {root.rstrip("/").rsplit("/", 1)[-1] for root in roots}
        names |= {relative.split("/")[1] for relative in single_files}
        spelt = or_(*(Artifact.relative_path.contains(name, autoescape=True) for name in names))
        own = {artifact.relative_path for artifact in owned}
        others = [
            path
            for path in session.scalars(select(Artifact.relative_path).where(spelt))
            if path not in own
        ]
        folded_roots = tuple(root.casefold() for root in roots)
        folded_files = {relative.casefold() for relative in single_files}
        for start in range(0, len(others), 500):
            for other_id, other_path in session.execute(
                select(Artifact.id, Artifact.relative_path)
                .where(Artifact.relative_path.in_(others[start : start + 500]))
                .order_by(Artifact.id)
            ):
                try:
                    relative = managed.canonical(other_path)
                except ValueError:
                    continue
                folded = relative.casefold()
                if folded.startswith(folded_roots) or folded in folded_files:
                    yield other_id, relative

    def _inspect(
        self, session: Session, record: SessionRecord, *, activity_blockers: list[str] | None = None
    ) -> dict[str, Any]:
        blockers = self._busy(session, record.id)
        blockers.extend(activity_blockers or [])
        blockers.extend(self._refusals(session, record))
        if record.trashed_at is None or record.status not in {"trashed", "purging"}:
            blockers.append("not_trashed")
        managed = ManagedFiles(self.paths.root)
        retained: set[str] = set()
        artifacts = list(
            session.scalars(select(Artifact).where(Artifact.session_id == record.id)).all()
        )
        shared_artifact_ids, external_artifact_refs, retained_project_exports = (
            self._artifact_reference_impacts(session, artifacts, record.id)
        )
        try:
            files = set(self._session_files(record.storage_key))
        except ValueError as error:
            blockers.append(f"unsafe_session_storage:{error}")
            files = set()
        uploads = list(
            session.scalars(
                select(UploadSessionRecord).where(UploadSessionRecord.session_id == record.id)
            ).all()
        )
        upload_directories: set[str] = set()
        upload_prefixes: list[str] = []
        upload_identity: list[dict[str, str]] = []
        legacy_storage_token = re.fullmatch(r"[A-Za-z0-9_-]{1,80}", record.id) is not None
        legacy_storage_owner = (
            legacy_storage_token
            and session.scalar(
                select(SessionRecord.id)
                .where(
                    SessionRecord.id != record.id,
                    SessionRecord.storage_key == record.id,
                )
                .limit(1)
            )
            is not None
        )
        legacy_subtitle_files: set[str] = set()
        other_uploads = list(
            session.scalars(
                select(UploadSessionRecord).where(
                    or_(
                        UploadSessionRecord.session_id != record.id,
                        UploadSessionRecord.session_id.is_(None),
                    )
                )
            ).all()
        )
        for upload in uploads:
            upload_identity.append(
                {
                    "id": upload.id,
                    "state": upload.state,
                    "temporary_relative_path": upload.temporary_relative_path,
                }
            )
            try:
                base = managed_upload_directory(
                    self.paths, upload.id, upload.temporary_relative_path
                )
                collision = False
                for other in other_uploads:
                    # Check aliases too, but never inventory another owner's tree.
                    other_path = Path(
                        os.path.abspath(self.paths.root / other.temporary_relative_path)
                    )
                    aliases = [other_path]
                    try:
                        aliases.append(other_path.resolve())
                    except (OSError, RuntimeError):
                        pass
                    if any(
                        path.is_relative_to(base) or base.is_relative_to(path) for path in aliases
                    ):
                        blockers.append(f"external_upload_owner:{other.id}")
                        collision = True
                if collision:
                    continue
                upload_files, directories = self._upload_storage(upload)
                files.update(upload_files)
                upload_directories.update(directories)
                upload_prefixes.append(upload.temporary_relative_path + "/")
            except (OSError, ValueError) as error:
                blockers.append(f"unsafe_upload_storage:{upload.id}:{error}")
        owned_artifact_ids: list[str] = []
        for artifact in artifacts:
            blockers.extend(external_artifact_refs.get(artifact.id, []))
            try:
                relative = managed.canonical(artifact.relative_path)
            except ValueError:
                blockers.append(f"unsafe_artifact_path:{artifact.id}")
                continue
            if artifact.id in shared_artifact_ids:
                retained.add(relative)
                continue
            owned_artifact_ids.append(artifact.id)
            metadata = artifact.metadata_json or {}
            source_hash = metadata.get("imported_source_hash")
            legacy_relative = (
                f"sessions/{record.id}/imported-subtitles/{source_hash}.srt"
                if legacy_storage_token
                and isinstance(source_hash, str)
                and re.fullmatch(r"[0-9a-f]{64}", source_hash)
                else None
            )
            is_legacy_subtitle = (
                not legacy_storage_owner
                and artifact.kind == "srt"
                and artifact.role == "transcription"
                and metadata.get("text_origin") == "imported_subtitles"
                and artifact.relative_path == legacy_relative
                and relative == legacy_relative
            )
            if is_legacy_subtitle:
                legacy_subtitle_files.add(relative)
            if (
                relative.startswith(f"sessions/{record.storage_key}/")
                or relative.startswith("artifacts/")
                or any(relative.startswith(prefix) for prefix in upload_prefixes)
                or is_legacy_subtitle
            ):
                files.add(relative)
            else:
                blockers.append(f"unmanaged_artifact:{artifact.id}")
        named, unsafe = self._named_by_sources(session, managed, record.id)
        blockers.extend(unsafe)
        retained |= named & files
        files -= retained
        # A different session may own an artifact physically stored under this
        # directory. Its row would survive deletion of the target session.
        roots = (f"sessions/{record.storage_key}/", *upload_prefixes)
        for other_id, relative in self._files_of_others(
            session, managed, artifacts, roots, legacy_subtitle_files
        ):
            retained.add(relative)
            blockers.append(f"external_file_owner:{other_id}")
        files -= retained
        if any(relative.startswith(prefix) for relative in retained for prefix in upload_prefixes):
            blockers.append("shared_upload_storage")
        safe: list[str] = []
        freed_bytes = 0
        for relative in sorted(files):
            try:
                _path, info = managed.find(relative)
                # A file another session still links to is not freed.
                if info is not None and info.st_nlink <= 1:
                    freed_bytes += info.st_size
                safe.append(relative)
            except ValueError:
                blockers.append(f"unsafe_path:{relative}")
        payload = {
            "revision": record.revision,
            "owned_file_count": len(safe),
            "retained_shared_count": len(retained),
            "scheduled_delete_at": record.purge_after.isoformat() if record.purge_after else None,
            "blockers": sorted(set(blockers)),
        }
        payload["retained_project_exports"] = {
            "bundle_count": len(retained_project_exports["project_export_bundle"]),
            "manifest_count": len(retained_project_exports["project_export_manifest"]),
            "artifact_ids": sorted(set().union(*retained_project_exports.values())),
        }
        token_input = {
            **payload,
            "files": safe,
            "retained": sorted(retained),
            "uploads": sorted(upload_identity, key=lambda upload: upload["id"]),
            "upload_directories": sorted(upload_directories),
        }
        payload["impact_token"] = hashlib.sha256(
            json.dumps(token_input, sort_keys=True).encode()
        ).hexdigest()
        # Outside the token: linking or purging another branch changes link
        # counts without changing what this purge deletes.
        payload["owned_bytes"] = freed_bytes
        payload["can_purge"] = not payload["blockers"]
        payload["_files"] = safe
        payload["_retained"] = retained
        payload["_owned_artifact_ids"] = owned_artifact_ids
        payload["_upload_directories"] = upload_directories
        return payload

    def _scrub_project_operations(self, session: Session, session_id: str) -> None:
        """Drop private branch captures in the same transaction as its cascade."""
        branches = {
            branch.id: branch
            for branch in session.scalars(
                select(TranslationProjectBranch).where(
                    TranslationProjectBranch.session_id == session_id,
                )
            ).all()
        }
        for operation in session.scalars(select(TranslationProjectOperation)).all():
            private = deepcopy(operation.preview_json or {})
            children = deepcopy(operation.children_json or [])
            deleted_ids = set(branches)
            for child in [*children, *(private.get("children") or [])]:
                if child.get("session_id") == session_id:
                    deleted_ids.add(child["branch_id"])
            captures = private.get("captures") or {}
            for branch_id, capture in captures.items():
                if (capture.get("guard") or {}).get("session_id") == session_id:
                    deleted_ids.add(branch_id)

            def scrub_child(child: dict[str, Any], removed_ids: set[str]) -> dict[str, Any]:
                branch_id = child.get("branch_id")
                if branch_id not in removed_ids and child.get("session_id") != session_id:
                    return child
                branch = branches.get(branch_id) if isinstance(branch_id, str) else None
                return {
                    "branch_id": branch_id,
                    "target_language": child.get("target_language")
                    or (branch.target_language if branch else ""),
                    "attempt": child.get("attempt", 1),
                    "state": "skipped",
                    "eligible": False,
                    "reason": "Language session permanently deleted.",
                    "session_deleted": True,
                }

            scrubbed = [scrub_child(child, deleted_ids) for child in children]
            if "children" in private:
                private["children"] = [
                    scrub_child(child, deleted_ids) for child in private["children"]
                ]
            if "captures" in private:
                private["captures"] = {
                    branch_id: capture
                    for branch_id, capture in captures.items()
                    if branch_id not in deleted_ids
                }
            if scrubbed != operation.children_json or private != operation.preview_json:
                operation.children_json = scrubbed
                operation.preview_json = private
                operation.preview_digest = stable_hash(private)
                operation.revision += 1
                operation.updated_at = utcnow()

    @staticmethod
    def _delete_session_rows(session: Session, session_id: str) -> None:
        project_id = session.scalar(
            select(SessionRecord.project_id).where(
                SessionRecord.id == session_id,
            )
        )
        # A branch's checkpoint can belong to that same session. Remove its
        # branch link first, so an immediate RESTRICT check does not depend on
        # SQLite choosing the branch cascade before the artifact cascade.
        session.execute(
            delete(TranslationProjectBranch).where(
                TranslationProjectBranch.session_id == session_id,
            )
        )
        # The same for what names a file or a revision of this session as its
        # source: a finished run of an assistant would keep the session as well.
        for model in _NAMES_ITS_SOURCE:
            session.execute(delete(model).where(model.session_id == session_id))
        withdraw_links_to_session(session, session_id)
        # A speaker plan's entries and the list rows that name them go first:
        # the plan and the session below are removed by cascade, and an entry
        # belongs to both. Nothing else deletes performance_plans rows.
        delete_performance_plan_entries(
            session,
            list(
                session.scalars(
                    select(PerformancePlan.id).where(PerformancePlan.session_id == session_id)
                )
            ),
        )
        session.execute(delete(SessionRecord).where(SessionRecord.id == session_id))
        delete_empty_project(session, project_id)

    @staticmethod
    def _keep_shared_files(session: Session, session_id: str, retained: set[str]) -> None:
        """Take the files that others use out of the project before it goes."""
        if not retained:
            return
        for artifact in session.scalars(
            select(Artifact).where(Artifact.session_id == session_id)
        ).all():
            if "/".join(ManagedFiles.parts(artifact.relative_path)) in retained:
                artifact.session_id = None
        session.flush()

    def preview(self, session_id: str) -> dict[str, Any]:
        if current_execution_actor.get() is not None:
            with self.database.snapshot_session() as session:
                require_purge_inspection_access(session, session_id)
        with ExitStack() as stack:
            blockers = []
            try:
                stack.enter_context(upload_activity(self.paths, session_id=session_id))
            except UploadBusy:
                blockers.append("upload_writer_active")
            except (OSError, ValueError) as error:
                blockers.append(f"unsafe_upload_activity:{error}")
            return self._preview(session_id, blockers)

    def _preview(self, session_id: str, activity_blockers: list[str]) -> dict[str, Any]:
        with self.database.snapshot_session() as session:
            require_purge_inspection_access(session, session_id)
            record = session.get(SessionRecord, session_id)
            if record is None:
                raise KeyError(session_id)
            inspected_revision = record.revision
            result = self._inspect(session, record, activity_blockers=activity_blockers)
        # The inspection of a large project takes a while. What was claimed or
        # changed meanwhile counts.
        with self.database.snapshot_session() as session:
            require_purge_inspection_access(session, session_id)
            current = session.get(SessionRecord, session_id)
            if current is None:
                raise KeyError(session_id)
            journal = session.get(SessionPurge, session_id)
            if journal is not None and journal.state in {"purging", "failed"}:
                result["revision"] = journal.expected_revision
                result["impact_token"] = journal.impact_token
            elif current.revision != inspected_revision:
                raise RevisionConflict(
                    "Session changed during purge inspection; refresh the preview."
                )
        return {key: value for key, value in result.items() if not key.startswith("_")}

    def purge(
        self,
        session_id: str,
        expected_revision: int,
        impact_token: str,
        *,
        job_id: str | None = None,
        lease_generation: int | None = None,
    ) -> dict[str, Any]:
        if current_execution_actor.get() is not None:
            with self.database.snapshot_session() as session:
                require_purge_deletion_access(
                    session, session_id, job_id=job_id, lease_generation=lease_generation
                )
        try:
            with upload_activity(self.paths, session_id=session_id):
                return self._purge_locked(
                    session_id,
                    expected_revision,
                    impact_token,
                    job_id=job_id,
                    lease_generation=lease_generation,
                )
        except UploadBusy as error:
            raise PurgeBlocked(["upload_writer_active"]) from error
        except (AccessDenied, ActorAuthorizationDenied):
            raise
        except (OSError, ValueError) as error:
            if isinstance(error, (PurgeBlocked, RevisionConflict)):
                raise
            raise PurgeBlocked([f"unsafe_upload_activity:{error}"]) from error

    def _purge_locked(
        self,
        session_id: str,
        expected_revision: int,
        impact_token: str,
        *,
        job_id: str | None = None,
        lease_generation: int | None = None,
    ) -> dict[str, Any]:
        with self.database.immediate_session() as session:
            require_purge_deletion_access(
                session, session_id, job_id=job_id, lease_generation=lease_generation
            )
            journal = session.get(SessionPurge, session_id)
            if journal is not None:
                if (
                    journal.expected_revision != expected_revision
                    or journal.impact_token != impact_token
                ):
                    raise RevisionConflict(
                        "Purge request does not match the claimed revision and impact token."
                    )
                if journal.state == "complete":
                    return {"state": "complete"}
            if job_id is not None:
                job = session.get(Job, job_id)
                if (
                    job is None
                    or job.kind != "maintenance.session_purge"
                    or (job.payload_json or {}).get("target_session_id") != session_id
                    or job.status != "running"
                    or lease_generation is None
                    or job.lease_generation != lease_generation
                ):
                    raise PurgeBlocked(["purge_job_cancelled_or_unclaimed"])
                if current_execution_actor.get() is not None:
                    owner = session.execute(
                        select(SessionRecord.project_id, Project.workspace_id)
                        .outerjoin(Project, Project.id == SessionRecord.project_id)
                        .where(SessionRecord.id == session_id)
                    ).one_or_none()
                    if owner is not None and (
                        owner.project_id is None
                        or owner.workspace_id is None
                        or job.project_id != owner.project_id
                        or job.workspace_id != owner.workspace_id
                    ):
                        raise PurgeBlocked(["purge_job_cancelled_or_unclaimed"])
            if journal is None:
                record = session.get(SessionRecord, session_id)
                if record is None:
                    raise KeyError(session_id)
                if record.revision != expected_revision:
                    raise RevisionConflict(
                        f"Expected revision {expected_revision}, found {record.revision}."
                    )
                impact = self._inspect(session, record)
                if impact["impact_token"] != impact_token:
                    raise RevisionConflict("Purge impact changed; refresh the preview.")
                if impact["blockers"]:
                    raise PurgeBlocked(impact["blockers"])
                journal = SessionPurge(
                    session_id=session_id,
                    state="purging",
                    manifest_json=impact["_files"],
                    expected_revision=expected_revision,
                    impact_token=impact_token,
                )
                session.add(journal)
                record.status = "purging"
                record.revision += 1
                record.updated_at = utcnow()
        return self._finish_locked(session_id)

    @staticmethod
    def _claimed(session: Session, session_id: str) -> SessionRecord | None:
        """The project, if it is being deleted. Nobody can restore it any more."""
        record = session.get(SessionRecord, session_id)
        return record if record is not None and record.status == "purging" else None

    def _delete_passages(self, session_id: str) -> None:
        """Remove the largest tables' rows of a claimed project, a part at a time.

        Nothing outside the project refers to them. A part that is gone when this
        stops needs no second look.
        """
        with self.database.snapshot_session() as session:
            plans = session.scalars(
                select(PerformancePlan.id).where(PerformancePlan.session_id == session_id)
            ).all()
        for plan_id in plans:
            with self.database.immediate_session(durable=False) as session:
                if self._claimed(session, session_id) is None:
                    return
                delete_performance_plan_entries(session, [plan_id])
            time.sleep(_TURN_FOR_OTHERS)
        blocks = generation_blocks_table
        part = (
            select(blocks.c.id)
            .join(GenerationPlan, GenerationPlan.id == blocks.c.plan_id)
            .where(GenerationPlan.session_id == session_id)
            .limit(_PASSAGES_AT_ONCE)
        )
        while True:
            with self.database.immediate_session(durable=False) as session:
                if self._claimed(session, session_id) is None:
                    return
                passages = session.scalars(part).all()
                if not passages:
                    return
                session.execute(delete(blocks).where(blocks.c.id.in_(passages)))
            time.sleep(_TURN_FOR_OTHERS)

    def _delete_recordings(self, session_id: str) -> None:
        """Remove the single recordings with their files, a part at a time.

        What somebody else uses stays for the last step, which knows what to do
        with it. No reference can be added to a file while its part is removed.
        """
        after = ""
        while True:
            with self.database.immediate_session(durable=False) as session:
                record = self._claimed(session, session_id)
                if record is None:
                    return
                part = list(
                    session.scalars(
                        select(Artifact)
                        .where(
                            Artifact.session_id == session_id,
                            Artifact.role.in_(_SINGLE_RECORDINGS),
                            Artifact.id > after,
                        )
                        .order_by(Artifact.id)
                        .limit(_RECORDINGS_AT_ONCE)
                    )
                )
                if not part:
                    return
                after = part[-1].id
                shared, external, _exports = self._artifact_reference_impacts(
                    session, part, session_id
                )
                managed = ManagedFiles(self.paths.root)
                named = self._named_by_sources(session, managed, session_id)[0]
                named |= self._named_by_others(session, managed, record)
                folder = f"sessions/{record.storage_key}/"
                files = {
                    item.id: relative
                    for item in part
                    if item.id not in shared
                    and item.id not in external
                    and (relative := managed.canonical(item.relative_path)).startswith(folder)
                    and relative not in named
                    and relative.casefold() not in named
                }
                session.execute(
                    delete(Artifact).where(Artifact.id.in_(files)),
                    execution_options={"synchronize_session": False},
                )
                self._remove_files(list(files.values()), set(), None)
            time.sleep(_TURN_FOR_OTHERS)

    def _remove_files(
        self, manifest: list[str], upload_directories: set[str], base: Path | None
    ) -> None:
        managed = ManagedFiles(self.paths.root)
        for relative in manifest:
            if managed.find(relative)[1] is not None:
                self._remove_managed_entry(relative)
        # Every temporary directory of an upload is empty now, and goes.
        for relative in sorted(upload_directories, key=lambda path: (-len(Path(path).parts), path)):
            try:
                self._remove_managed_entry(relative, directory=True)
            except FileNotFoundError:
                pass
        # rmdir only empties; shared files keep their containing directory.
        if base is not None and base.is_dir() and not base.is_symlink():
            for directory, _dirs, _files in os.walk(base, topdown=False, followlinks=False):
                try:
                    relative = Path(directory).relative_to(self.paths.root).as_posix()
                    self._remove_managed_entry(relative, directory=True)
                except OSError:
                    pass

    def _finish_locked(self, session_id: str) -> dict[str, Any]:
        try:
            self._delete_passages(session_id)
            self._delete_recordings(session_id)
            # Hold the writer reservation through reference checks and unlink;
            # a failed unlink leaves the durable claim available for retry.
            with self.database.immediate_session() as session:
                journal = session.get(SessionPurge, session_id)
                if journal is None:
                    raise KeyError(session_id)
                if journal.state == "complete":
                    return {"state": "complete"}
                record = session.get(SessionRecord, session_id)
                if record is None or record.status != "purging":
                    raise PurgeBlocked(["purge_claim_lost"])
                impact = self._inspect(session, record)
                if impact["blockers"]:
                    raise PurgeBlocked(impact["blockers"])
                manifest = sorted(set(journal.manifest_json) | set(impact["_files"]))
                journal.manifest_json = manifest
                for relative in manifest:
                    if relative in impact["_retained"]:
                        raise PurgeBlocked([f"new_shared_reference:{relative}"])
                base = self.paths.sessions / record.storage_key
                # The rows go first. If one cannot go, no file has been touched; if
                # a file cannot go, this transaction ends and the rows are back.
                self._keep_shared_files(session, session_id, impact["_retained"])
                self._scrub_project_operations(session, session_id)
                session.flush()
                self._delete_session_rows(session, session_id)
                session.flush()
                self._remove_files(manifest, impact["_upload_directories"], base)
                journal.state = "complete"
                journal.error_message = None
                journal.updated_at = utcnow()
            return {"state": "complete"}
        except Exception as error:
            with self.database.immediate_session() as session:
                journal = session.get(SessionPurge, session_id)
                if journal is not None and journal.state != "complete":
                    journal.state = "failed"
                    journal.error_message = f"{type(error).__name__}: {error}"[:2000]
                    journal.updated_at = utcnow()
            return {"state": "failed", "error": str(error)}

    def sweep(self, *, limit: int = 20, now: datetime | None = None) -> dict[str, int]:
        if current_execution_actor.get() is not None:
            with self.database.snapshot_session() as session:
                require_purge_sweep_access(session)
        now = now or datetime.now(UTC)
        policy = self.policy()
        with self.database.session() as session:
            ids = []
            if policy["days"] is not None:
                ids = list(
                    session.scalars(
                        select(SessionRecord.id)
                        .where(
                            SessionRecord.trashed_at.is_not(None),
                            SessionRecord.purge_after.is_not(None),
                            SessionRecord.purge_after <= now,
                            SessionRecord.status == "trashed",
                        )
                        .order_by(SessionRecord.purge_after)
                        .limit(limit)
                    ).all()
                )
            retry_ids = list(
                session.scalars(
                    select(SessionPurge.session_id)
                    .where(SessionPurge.state.in_(("purging", "failed")))
                    .limit(limit)
                ).all()
            )
        counts = {"attempted": 0, "complete": 0, "failed": 0}
        for session_id in list(dict.fromkeys(retry_ids + ids))[:limit]:
            try:
                with self.database.session() as session:
                    journal = session.get(SessionPurge, session_id)
                    params = (journal.expected_revision, journal.impact_token) if journal else None
                if params is None:
                    preview = self.preview(session_id)
                    if not preview["can_purge"]:
                        continue
                    params = (preview["revision"], preview["impact_token"])
                counts["attempted"] += 1
                counts[self.purge(session_id, *params)["state"]] += 1
            except (KeyError, PurgeBlocked, RevisionConflict, ValueError):
                counts["failed"] += 1
        return counts
