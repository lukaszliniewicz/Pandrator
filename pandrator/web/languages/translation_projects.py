"""Durable, explicitly pinned language projects for source subtitle sessions."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from pandrator.logic.dubbing.languages import (
    require_distinct_translation_languages,
    translation_language_conflict,
)
from pandrator.runtime import DataPaths

from ..artifacts.artifacts import sha256_file
from ..db.models import (
    Artifact,
    DispatchRun,
    Document,
    DocumentRevision,
    Job,
    MediaEditPlan,
    MediaEditPlanRevision,
    OutcomePlan,
    SessionRecord,
    SessionSetting,
    SessionStageSelection,
    TranslationProject,
    TranslationProjectBranch,
    utcnow,
)
from ..jobs.review_holds import live_holds_for_branch
from ..projects.identity import session_project, sync_project_name
from ..sessions.fork_file_preparation import _PreparedForkFiles
from ..sessions.session_forks import SessionForkService
from ..settings.outcome_plans import derive_legacy_outcome
from ..settings.settings_policy import RevisionConflict
from ..settings.workspace_settings import WorkspaceSettingsService, branch_settings_hash
from ..sources.source_management import ACTIVE_JOB
from .multilingual_setup import SECTION, MultilingualSetup, canonical_language, read_setup

TRANSLATION_PROJECT_CREATE_JOB_KIND = "translation_project.create"


class TranslationProjectConflict(RevisionConflict):
    """A pinned snapshot or project revision no longer matches the live source."""


def pending_creation_job_id(session: Session, session_id: str) -> str | None:
    """Return the unfinished durable creation job for this source, if any."""

    return session.scalar(
        select(Job.id)
        .where(
            Job.kind == TRANSLATION_PROJECT_CREATE_JOB_KIND,
            Job.session_id == session_id,
            Job.status.in_(ACTIVE_JOB),
        )
        .order_by(Job.created_at.desc(), Job.id.desc())
        .limit(1)
    )


def require_no_existing_project_or_work(session: Session, session_id: str) -> None:
    """Refuse a second creation and name what already exists."""

    project_id = session.scalar(
        select(TranslationProject.id).where(TranslationProject.source_session_id == session_id)
    )
    if project_id is not None:
        raise TranslationProjectConflict(
            f"This source already has a translation project ({project_id})."
        )
    work_id = pending_creation_job_id(session, session_id)
    if work_id is not None:
        raise TranslationProjectConflict(
            f"Translation-project creation is already queued or running as work {work_id}."
        )


def validate_new_project_request(
    session: Session,
    session_id: str,
    payload: dict[str, Any],
    *,
    paths: DataPaths,
    verify_file: bool,
) -> None:
    """Check everything a new project needs, before any branch file is written.

    The queue route validates its request with this, and its worker validates
    again inside the writer, so a refused request never enqueues and a racing
    one never creates a second project.
    """

    require_no_existing_project_or_work(session, session_id)
    _validate_new_project(
        session,
        session_id,
        str(payload["checkpoint_artifact_id"]),
        str(payload.get("name") or ""),
        int(payload["expected_revision"]),
        paths=paths,
        create_planned_branches=bool(payload.get("create_planned_branches")),
        verify_file=verify_file,
    )


def _selected_checkpoint(session: Session, source_session_id: str, role: str) -> Artifact | None:
    """Respect explicit stage selections and active documents before legacy defaults."""
    stage = "correct" if role == "correction" else "transcribe"
    selection = session.get(SessionStageSelection, (source_session_id, stage))
    if selection is not None:
        artifact = session.get(Artifact, selection.artifact_id) if selection.artifact_id else None
        return (
            artifact
            if (
                artifact is not None
                and artifact.state == "current"
                and artifact.session_id == source_session_id
                and artifact.role == role
            )
            else None
        )
    candidates = session.scalars(
        select(Artifact)
        .where(
            Artifact.session_id == source_session_id,
            Artifact.role == role,
            Artifact.state == "current",
        )
        .order_by(Artifact.created_at.desc(), Artifact.id.desc())
    )
    documents = list(
        session.scalars(
            select(Document).where(
                Document.session_id == source_session_id,
                Document.stage == role,
            )
        )
    )
    active_ids = {
        document.active_revision_id for document in documents if document.active_revision_id
    }
    for candidate in candidates:
        revision_id = (candidate.metadata_json or {}).get("revision_id")
        if not documents or revision_id in active_ids:
            return candidate
    return None


def _source_edit(session: Session, source_session_id: str) -> tuple[str | None, str | None]:
    plan = session.scalar(
        select(MediaEditPlan).where(MediaEditPlan.session_id == source_session_id)
    )
    if plan is not None and not plan.active_revision_id:
        raise TranslationProjectConflict("The source media edit plan has no active revision.")
    revision_id = plan.active_revision_id if plan else None
    revision = session.get(MediaEditPlanRevision, revision_id) if revision_id else None
    if revision_id and (plan is None or revision is None or revision.plan_id != plan.id):
        raise TranslationProjectConflict("The source media edit revision is unavailable.")
    return revision_id, revision.content_hash if revision else None


def _checkpoint(
    session: Session,
    paths: DataPaths,
    source_session_id: str,
    checkpoint_artifact_id: str,
    *,
    expected_hash: str | None = None,
    verify_file: bool = True,
) -> tuple[Artifact, str]:
    checkpoint = session.get(Artifact, checkpoint_artifact_id)
    if checkpoint is None or checkpoint.session_id != source_session_id:
        raise KeyError(checkpoint_artifact_id)
    if checkpoint.role not in {"transcription", "correction"}:
        raise TranslationProjectConflict(
            "A source checkpoint requires transcription or correction."
        )
    role = checkpoint.role
    if checkpoint.state != "current":
        raise TranslationProjectConflict(f"The pinned {role} is no longer current.")
    if not checkpoint.content_hash or (
        expected_hash is not None and checkpoint.content_hash != expected_hash
    ):
        raise TranslationProjectConflict(f"The pinned {role} hash changed.")
    try:
        source_path = paths.managed_path(checkpoint.relative_path)
    except ValueError as error:
        raise TranslationProjectConflict(f"The {role} path is invalid.") from error
    if verify_file and (
        not source_path.is_file() or sha256_file(source_path) != checkpoint.content_hash
    ):
        raise TranslationProjectConflict(f"The {role} file is missing or changed.")
    revision_id = str((checkpoint.metadata_json or {}).get("revision_id") or "")
    if revision_id:
        revision = session.get(DocumentRevision, revision_id)
        document = session.get(Document, revision.document_id) if revision else None
        if (
            revision is None
            or document is None
            or document.session_id != source_session_id
            or document.stage != role
            or document.active_revision_id != revision.id
        ):
            raise TranslationProjectConflict(f"The {role} document revision changed.")
    language = str((checkpoint.metadata_json or {}).get("language") or "").strip()
    if not language or language.lower() == "auto":
        source = session.get(SessionRecord, source_session_id)
        language = str(source.source_language or "").strip() if source else ""
    if not language or language.lower() == "auto":
        raise ValueError("Set a known source language before creating a project.")
    return checkpoint, canonical_language(language)


def _validate_new_source_checkpoint_choice(source: SessionRecord, checkpoint: Artifact) -> None:
    """A selected correction stage must be the source of new project work."""
    if "correct" in (source.included_stages_json or []) and checkpoint.role == "transcription":
        raise TranslationProjectConflict(
            "Correction is selected for this source. Choose its correction checkpoint "
            "or disable correction before creating or updating the project source."
        )


def _composition_hash_from_values(
    metadata_json: Mapping[str, Any] | None,
    revision_settings_hash: str | None,
) -> str | None:
    """The composition hash a save of this artifact was made under, or None.

    Canonical passage saves store it on the artifact; other saves carry it
    as the revision's settings hash. A revision with neither has no saved
    composition hash: reporting live settings here would change the answer
    when a settings edit did not change the revision at all.
    """
    stored = (metadata_json or {}).get("composition_hash")
    if isinstance(stored, str) and stored:
        return stored
    if revision_settings_hash:
        return revision_settings_hash
    return None


def selected_translation_payload_values(
    *,
    artifact_id: str,
    content_hash: str | None,
    metadata_json: Mapping[str, Any] | None,
    revision_number: int | None,
    revision_settings_hash: str | None,
) -> dict[str, Any]:
    """The selected translation's identity, from already read row values."""
    revision_id = str((metadata_json or {}).get("revision_id") or "") or None
    return {
        "artifact_id": artifact_id,
        "revision_id": revision_id,
        "revision": revision_number,
        "content_hash": content_hash,
        "composition_hash": _composition_hash_from_values(
            metadata_json,
            revision_settings_hash,
        ),
    }


def selected_translation_payload(
    session: Session, artifact: Artifact | None
) -> dict[str, Any] | None:
    """The selected translation's identity, as S1 reports it per branch."""
    if artifact is None:
        return None
    revision_id = str((artifact.metadata_json or {}).get("revision_id") or "") or None
    revision = session.get(DocumentRevision, revision_id) if revision_id else None
    return selected_translation_payload_values(
        artifact_id=artifact.id,
        content_hash=artifact.content_hash,
        metadata_json=artifact.metadata_json,
        revision_number=revision.revision_number if revision is not None else None,
        revision_settings_hash=revision.settings_hash if revision is not None else None,
    )


def selected_translation_artifact(
    session: Session, branch: TranslationProjectBranch
) -> Artifact | None:
    """The branch's selected translation: an explicit choice, else the current head."""
    selection = session.get(SessionStageSelection, (branch.session_id, "translate"))
    selected = None
    if selection is not None and selection.artifact_id:
        candidate = session.get(Artifact, selection.artifact_id)
        if (
            candidate is not None
            and candidate.session_id == branch.session_id
            and candidate.role == "translation"
            and candidate.state != "deleted"
        ):
            selected = candidate
    if selected is not None:
        return selected
    return session.scalar(
        select(Artifact)
        .where(
            Artifact.session_id == branch.session_id,
            Artifact.role == "translation",
            Artifact.state == "current",
        )
        .order_by(Artifact.created_at.desc(), Artifact.id.desc())
        .limit(1)
    )


def _branch_payload(session: Session, branch: TranslationProjectBranch) -> dict[str, Any]:
    record = session.get(SessionRecord, branch.session_id)
    if record is None:
        raise TranslationProjectConflict("A language session is missing.")
    checkpoint = session.get(Artifact, branch.source_checkpoint_artifact_id)
    selected = selected_translation_artifact(session, branch)
    current_id = session.scalar(
        select(Artifact.id)
        .where(
            Artifact.session_id == branch.session_id,
            Artifact.role == "translation",
            Artifact.state == "current",
        )
        .order_by(Artifact.created_at.desc(), Artifact.id.desc())
        .limit(1)
    )
    historical = session.scalar(
        select(Artifact.id)
        .where(Artifact.session_id == branch.session_id, Artifact.role == "translation")
        .limit(1)
    )
    active_run = session.scalar(
        select(DispatchRun)
        .where(
            DispatchRun.session_id == branch.session_id,
            DispatchRun.kind == "translation",
            DispatchRun.status.in_(("ready", "running", "finalizing")),
        )
        .order_by(DispatchRun.created_at.desc(), DispatchRun.id.desc())
        .limit(1)
    )
    active_job = session.scalar(
        select(Job.id)
        .where(
            Job.session_id == branch.session_id,
            Job.kind == "dubbing.translate",
            Job.status.in_(("queued", "running", "retrying")),
        )
        .limit(1)
    )
    translation_status = (
        "running"
        if active_run or active_job
        else "completed"
        if current_id
        else "stale"
        if historical
        else "ready"
    )
    return {
        "id": branch.id,
        "session_id": branch.session_id,
        "name": record.name,
        "workflow_kind": record.workflow_kind,
        "target_language": branch.target_language,
        "source_checkpoint_artifact_id": branch.source_checkpoint_artifact_id,
        "source_checkpoint_role": checkpoint.role if checkpoint else None,
        "source_checkpoint_revision_id": (checkpoint.metadata_json or {}).get("revision_id")
        if checkpoint
        else None,
        "source_content_hash": branch.source_content_hash,
        "status": record.status,
        "trashed_at": record.trashed_at.isoformat() if record.trashed_at else None,
        "translation_artifact_id": selected.id if selected is not None else None,
        "selected_translation": selected_translation_payload(session, selected),
        "holds": live_holds_for_branch(session, branch.id),
        "translation_status": translation_status,
        "active_translation_run_id": active_run.id if active_run else None,
        "created_at": branch.created_at.isoformat(),
    }


def project_payload(session: Session, project: TranslationProject) -> dict[str, Any]:
    source = session.get(SessionRecord, project.source_session_id)
    checkpoint = session.get(Artifact, project.checkpoint_artifact_id)
    checkpoint_revision_id = (
        (checkpoint.metadata_json or {}).get("revision_id") if checkpoint else None
    )
    checkpoint_revision = (
        session.get(DocumentRevision, checkpoint_revision_id) if checkpoint_revision_id else None
    )
    branches = list(
        session.scalars(
            select(TranslationProjectBranch)
            .where(TranslationProjectBranch.project_id == project.id)
            .order_by(TranslationProjectBranch.created_at, TranslationProjectBranch.id)
            .limit(101)
        ).all()
    )
    if len(branches) > 100:
        raise TranslationProjectConflict("This project exceeds the supported branch limit.")
    return {
        "project": {
            "id": project.id,
            "name": project.name,
            "source_session_id": project.source_session_id,
            "source_session_name": source.name if source else None,
            "source_language": project.source_language,
            "checkpoint_artifact_id": project.checkpoint_artifact_id,
            "checkpoint_role": checkpoint.role if checkpoint else None,
            "checkpoint_revision_id": checkpoint_revision_id,
            "checkpoint_created_at": checkpoint.created_at.isoformat() if checkpoint else None,
            "checkpoint_revision_created_at": checkpoint_revision.created_at.isoformat()
            if checkpoint_revision
            else None,
            "source_content_hash": project.source_content_hash,
            "source_media_edit_revision_id": project.source_media_edit_revision_id,
            "source_media_edit_content_hash": project.source_media_edit_content_hash,
            "revision": project.revision,
            "created_at": project.created_at.isoformat(),
            "branches": [_branch_payload(session, branch) for branch in branches],
        }
    }


def get_project(session: Session, project_id: str) -> dict[str, Any]:
    project = session.get(TranslationProject, project_id)
    if project is None:
        raise KeyError(project_id)
    return project_payload(session, project)


def rename_project_in_session(
    session: Session,
    project_id: str,
    *,
    expected_revision: int,
    name: str,
) -> dict[str, Any]:
    """Rename project metadata without changing source or branch sessions."""
    project = session.get(TranslationProject, project_id)
    if project is None:
        raise KeyError(project_id)
    if project.revision != expected_revision:
        raise RevisionConflict("The translation project changed in another client.")
    normalized = str(name).strip()
    if not normalized or len(normalized) > 255:
        raise ValueError("A project name must contain 1 to 255 characters.")
    if project.name != normalized:
        project.name = normalized
        project.revision += 1
        project.updated_at = utcnow()
        session.flush()
        sync_project_name(session, project.source_session_id)
    return get_project(session, project_id)


def update_project_source_in_session(
    db: Session,
    project_id: str,
    checkpoint_artifact_id: str,
    expected_revision: int,
    expected_source_revision: int,
    *,
    paths: DataPaths,
) -> dict[str, Any]:
    """Explicitly pin a newer source for future branches, preserving existing sessions."""
    project = db.get(TranslationProject, project_id)
    if project is None:
        raise KeyError(project_id)
    if project.revision != expected_revision:
        raise RevisionConflict("The translation project changed in another client.")
    source = db.get(SessionRecord, project.source_session_id)
    if source is None or source.trashed_at is not None:
        raise KeyError(project.source_session_id)
    if source.revision != expected_source_revision:
        raise RevisionConflict("The source session changed in another client.")
    checkpoint, language = _checkpoint(db, paths, source.id, checkpoint_artifact_id)
    _validate_new_source_checkpoint_choice(source, checkpoint)
    assert checkpoint.content_hash is not None
    if language != project.source_language:
        raise TranslationProjectConflict("The source checkpoint language changed.")
    edit_id, edit_hash = _source_edit(db, source.id)
    SessionForkService.validate_media_checkpoint(db, source, checkpoint)
    if (
        project.checkpoint_artifact_id == checkpoint.id
        and project.source_content_hash == checkpoint.content_hash
        and project.source_media_edit_revision_id == edit_id
        and project.source_media_edit_content_hash == edit_hash
    ):
        return project_payload(db, project)
    project.checkpoint_artifact_id = checkpoint.id
    project.source_content_hash = checkpoint.content_hash
    project.source_media_edit_revision_id = edit_id
    project.source_media_edit_content_hash = edit_hash
    project.revision += 1
    project.updated_at = utcnow()
    db.flush()
    return project_payload(db, project)


def get_session_project(
    session: Session, session_id: str, *, paths: DataPaths | None = None
) -> dict[str, Any]:
    source = session.get(SessionRecord, session_id)
    if source is None:
        raise KeyError(session_id)
    project = session.scalar(
        select(TranslationProject).where(TranslationProject.source_session_id == session_id)
    )
    branch = None
    if project is None:
        branch = session.scalar(
            select(TranslationProjectBranch).where(
                TranslationProjectBranch.session_id == session_id
            )
        )
        project = session.get(TranslationProject, branch.project_id) if branch else None
    setup = None if branch else read_setup(session, session_id)
    checkpoint_id = project.checkpoint_artifact_id if project and not branch else None
    state = "active" if setup is not None and project and not branch else "none"
    blocked_reason = None
    if setup is not None and state == "none":
        state = (
            "awaiting_correction"
            if "correct" in (source.included_stages_json or [])
            else "awaiting_source"
        )
        if paths is not None:
            required_role = (
                "correction"
                if "correct" in (source.included_stages_json or [])
                else "transcription"
            )
            candidate = _selected_checkpoint(session, session_id, required_role)
            if candidate is not None:
                try:
                    _, source_language = _checkpoint(session, paths, session_id, candidate.id)
                    _source_edit(session, session_id)
                except (KeyError, ValueError, RevisionConflict, OSError) as error:
                    blocked_reason = blocked_reason or str(error)
                else:
                    checkpoint_id = candidate.id
                    if any(
                        translation_language_conflict(source_language, target)
                        for target in setup.target_languages
                    ):
                        blocked_reason = "A planned target repeats the source language."
                    else:
                        state = "ready"
                        blocked_reason = None
            if state != "ready" and blocked_reason is not None:
                state = "blocked"
    result: dict[str, Any] = project_payload(session, project) if project else {"project": None}
    result.update(
        {
            "setup": setup.model_dump(mode="json") if setup else None,
            "setup_state": state,
            "setup_blocked_reason": blocked_reason,
            "correction_checkpoint_artifact_id": checkpoint_id,
            "source_checkpoint_artifact_id": checkpoint_id,
        }
    )
    if project is None:
        # A queued creation job is not an absent project; naming its work lets a
        # caller tell "being created" from "never started".
        pending_work_id = pending_creation_job_id(session, session_id)
        if pending_work_id is not None:
            result["pending_work_id"] = pending_work_id
    return result


def _planned_branch_targets(setup: MultilingualSetup) -> list[dict[str, Any]]:
    return [
        {
            "target_language": language,
            "carry_source_subtitle_settings": setup.carry_source_subtitle_settings,
        }
        for language in setup.target_languages
    ]


def _normalize_branch_targets(
    source: SessionRecord,
    source_language: str,
    targets: list[dict[str, Any]],
    *,
    existing: set[str],
) -> list[tuple[str, str, bool]]:
    if not 1 <= len(targets) <= 20:
        raise ValueError("Create between 1 and 20 language branches per request.")
    if source.target_language:
        existing.add(canonical_language(source.target_language))
    normalized: list[tuple[str, str, bool]] = []
    requested: set[str] = set()
    for target in targets:
        language = canonical_language(target["target_language"])
        require_distinct_translation_languages(source_language, language)
        if language in existing or language in requested:
            raise TranslationProjectConflict("A target repeats the source or an existing language.")
        requested.add(language)
        title = str(target.get("name") or "").strip() or f"{source.name} — {language}"
        if len(title) > 255:
            raise ValueError("A branch name cannot exceed 255 characters.")
        carry_source_subtitle_settings = target.get("carry_source_subtitle_settings", False)
        if type(carry_source_subtitle_settings) is not bool:
            raise ValueError("carry_source_subtitle_settings must be a boolean.")
        normalized.append((language, title, carry_source_subtitle_settings))

    return normalized


def _validate_new_project(
    db: Session,
    source_session_id: str,
    checkpoint_artifact_id: str,
    name: str,
    expected_revision: int,
    *,
    paths: DataPaths,
    create_planned_branches: bool,
    verify_file: bool,
):
    source = db.get(SessionRecord, source_session_id)
    if source is None or source.trashed_at is not None:
        raise KeyError(source_session_id)
    if source.revision != expected_revision:
        raise RevisionConflict("The source session changed in another client.")
    if db.scalar(
        select(TranslationProject.id).where(
            TranslationProject.source_session_id == source_session_id
        )
    ):
        raise TranslationProjectConflict("This source already has a translation project.")
    if db.scalar(
        select(TranslationProjectBranch.id).where(
            TranslationProjectBranch.session_id == source_session_id
        )
    ):
        raise TranslationProjectConflict("A language branch cannot become a project source.")
    checkpoint, language = _checkpoint(
        db,
        paths,
        source_session_id,
        checkpoint_artifact_id,
        verify_file=verify_file,
    )
    _validate_new_source_checkpoint_choice(source, checkpoint)
    setup = read_setup(db, source_session_id) if create_planned_branches else None
    if create_planned_branches and setup is None:
        raise ValueError("Save multilingual setup before creating planned branches.")
    if setup is not None:
        if any(
            translation_language_conflict(language, target) for target in setup.target_languages
        ):
            raise ValueError("A planned target repeats the source language.")
    title = str(name or "").strip() or f"{source.name} translations"
    if len(title) > 255:
        raise ValueError("A project name cannot exceed 255 characters.")
    edit_id, edit_hash = _source_edit(db, source_session_id)
    ownership = session_project(db, source_session_id)
    if setup is not None:
        _normalize_branch_targets(source, language, _planned_branch_targets(setup), existing=set())
    return source, checkpoint, language, setup, title, edit_id, edit_hash, ownership


def _validate_branch_creation(
    db: Session,
    project_id: str,
    expected_revision: int,
    targets: list[dict[str, Any]],
    *,
    paths: DataPaths,
    verify_file: bool,
):
    project = db.get(TranslationProject, project_id)
    if project is None:
        raise KeyError(project_id)
    if project.revision != expected_revision:
        raise RevisionConflict("The translation project changed in another client.")
    source = db.get(SessionRecord, project.source_session_id)
    if source is None or source.trashed_at is not None:
        raise TranslationProjectConflict("The source session is unavailable.")
    ownership = session_project(db, source.id)
    if project.project_root_id != ownership.id:
        raise TranslationProjectConflict("The translation project's ownership is inconsistent.")
    setup = read_setup(db, source.id)
    pinned_checkpoint, live_language = _checkpoint(
        db,
        paths,
        source.id,
        project.checkpoint_artifact_id,
        expected_hash=project.source_content_hash,
        verify_file=verify_file,
    )
    if (
        "correct" in (source.included_stages_json or [])
        and pinned_checkpoint.role == "transcription"
    ):
        raise TranslationProjectConflict(
            "Correction is selected for this source, but the project is pinned to a "
            "transcription checkpoint. Refresh the project source to its correction "
            "checkpoint or disable correction before adding branches."
        )
    if live_language != project.source_language:
        raise TranslationProjectConflict("The source checkpoint language changed.")
    if _source_edit(db, source.id) != (
        project.source_media_edit_revision_id,
        project.source_media_edit_content_hash,
    ):
        raise TranslationProjectConflict(
            "The source media edit plan changed since project creation."
        )
    existing = set(
        db.scalars(
            select(TranslationProjectBranch.target_language).where(
                TranslationProjectBranch.project_id == project.id
            )
        ).all()
    )
    normalized = _normalize_branch_targets(
        source,
        project.source_language,
        targets,
        existing=existing,
    )
    return project, source, ownership, setup, pinned_checkpoint, normalized


def prepare_branch_files(
    db: Session,
    resource_id: str,
    payload: dict[str, Any],
    *,
    session_resource: bool,
    session_forks: SessionForkService,
    paths: DataPaths,
) -> _PreparedForkFiles | None:
    """Validate cheaply and collect an authorized snapshot before any file IO."""
    project_id = None
    if session_resource:
        if not payload.get("create_planned_branches"):
            return None
        source, checkpoint, _language, setup, *_context = _validate_new_project(
            db,
            resource_id,
            payload["checkpoint_artifact_id"],
            payload["name"],
            payload["expected_revision"],
            paths=paths,
            create_planned_branches=True,
            verify_file=False,
        )
        assert setup is not None
        target_count = len(setup.target_languages)
    else:
        project, source, _ownership, _setup, checkpoint, normalized = _validate_branch_creation(
            db,
            resource_id,
            payload["expected_revision"],
            payload["targets"],
            paths=paths,
            verify_file=False,
        )
        project_id = project.id
        target_count = len(normalized)
    return _PreparedForkFiles.collect(
        db,
        session_forks,
        source.id,
        checkpoint.id,
        target_count,
        project_id=project_id,
    )


def create_project_in_session(
    db: Session,
    source_session_id: str,
    checkpoint_artifact_id: str,
    name: str,
    expected_revision: int,
    *,
    paths: DataPaths,
    create_planned_branches: bool = False,
    session_forks: SessionForkService | None = None,
    created_directories: list[Path] | None = None,
    prepared_files: _PreparedForkFiles | None = None,
) -> dict[str, Any]:
    source, checkpoint, language, setup, title, edit_id, edit_hash, ownership = (
        _validate_new_project(
            db,
            source_session_id,
            checkpoint_artifact_id,
            name,
            expected_revision,
            paths=paths,
            create_planned_branches=create_planned_branches,
            verify_file=prepared_files is None,
        )
    )
    project = TranslationProject(
        project_root_id=ownership.id,
        name=title,
        source_session_id=source_session_id,
        checkpoint_artifact_id=checkpoint.id,
        source_content_hash=checkpoint.content_hash,
        source_language=language,
        source_media_edit_revision_id=edit_id,
        source_media_edit_content_hash=edit_hash,
    )
    db.add(project)
    db.flush()
    sync_project_name(db, source_session_id)
    if setup is not None:
        if session_forks is None or created_directories is None:
            raise ValueError("Planned branch creation requires a fork service and cleanup list.")
        create_branches_in_session(
            db,
            project.id,
            project.revision,
            _planned_branch_targets(setup),
            session_forks=session_forks,
            paths=paths,
            created_directories=created_directories,
            prepared_files=prepared_files,
        )
    return get_session_project(db, source_session_id, paths=paths)


def create_branches_in_session(
    db: Session,
    project_id: str,
    expected_revision: int,
    targets: list[dict[str, Any]],
    *,
    session_forks: SessionForkService,
    paths: DataPaths,
    created_directories: list[Path],
    prepared_files: _PreparedForkFiles | None = None,
) -> dict[str, Any]:
    project, source, ownership, setup, pinned_checkpoint, normalized = _validate_branch_creation(
        db,
        project_id,
        expected_revision,
        targets,
        paths=paths,
        verify_file=prepared_files is None,
    )

    settings_service = WorkspaceSettingsService(session_forks.database)
    source_settings = {
        section: settings_service.get_in_session(db, source.id, section)
        for section in ("subtitles", "tts")
    }
    source_subtitle_settings = None
    if any(carry for _, _, carry in normalized):
        # get_in_session uses the caller's SQLAlchemy session and does not open
        # another transaction, so carried settings share the branch write.
        source_subtitle_settings = source_settings["subtitles"]["effective"]
    # The caller owns BEGIN IMMEDIATE and directory cleanup if any later fork or
    # commit fails. Each fork also removes its own partial directory on failure.
    for language, title, carry_source_subtitle_settings in normalized:
        fork = session_forks.fork_in_session(
            db,
            source.id,
            project.checkpoint_artifact_id,
            name=title,
            carry_media_assets=True,
            target_language=language,
            expected_revision=source.revision,
            allow_source_checkpoint=True,
            project_id=ownership.id,
            prepared_files=prepared_files,
        )
        created_directories.append(fork.directory)
        record = fork.record
        inherited_setup = db.get(SessionSetting, (record.id, SECTION))
        if inherited_setup is not None:
            db.delete(inherited_setup)
        for copied_setting in db.scalars(
            select(SessionSetting).where(SessionSetting.session_id == record.id)
        ).all():
            if copied_setting.section == "subtitles":
                continue
            child_value = copied_setting.value_json
            if not isinstance(child_value, dict):
                continue
            child_value = dict(child_value)
            for key in (
                "subtitle_language_defaults",
                "subtitle_max_chars_per_line",
                "subtitle_max_cps",
            ):
                child_value.pop(key, None)
            copied_setting.value_json = child_value
        subtitle_setting = db.get(SessionSetting, (record.id, "subtitles"))
        if subtitle_setting is None:
            subtitle_setting = SessionSetting(
                session_id=record.id, section="subtitles", value_json={}
            )
            db.add(subtitle_setting)
        if carry_source_subtitle_settings:
            subtitle_value = deepcopy(source_subtitle_settings or {})
            for key in (
                "subtitle_language_defaults",
                "subtitle_max_chars_per_line",
                "subtitle_max_cps",
            ):
                subtitle_value.pop(key, None)
            subtitle_setting.value_json = subtitle_value
        else:
            subtitle_value = dict(subtitle_setting.value_json or {})
            subtitle_value["language_defaults"] = True
            for key in (
                "subtitle_language_defaults",
                "max_chars_per_line",
                "max_cps",
                "subtitle_max_chars_per_line",
                "subtitle_max_cps",
            ):
                subtitle_value.pop(key, None)
            subtitle_setting.value_json = subtitle_value
        record.workflow_kind = (
            ("voiceover" if setup.generate_voiceover else "subtitles")
            if setup is not None
            else (
                "voiceover" if source.workflow_kind in {"voiceover", "media_edit"} else "subtitles"
            )
        )
        record.target_language = language
        stages = (
            []
            if setup is not None
            else [
                stage
                for stage in (record.included_stages_json or [])
                if stage not in {"transcribe", "correct", "edit_media"}
            ]
        )
        required = (
            ["translate", "generate_audio", "export"]
            if record.workflow_kind == "voiceover"
            else ["translate", "export"]
        )
        record.included_stages_json = list(dict.fromkeys([*stages, *required]))
        setting = db.get(SessionSetting, (record.id, "translation"))
        if setting is None:
            setting = SessionSetting(session_id=record.id, section="translation", value_json={})
            db.add(setting)
        setting.value_json = {
            **dict(setting.value_json or {}),
            "enabled": True,
            "source_artifact_id": fork.checkpoint_artifact_id,
            "source_language": project.source_language,
            "target_language": language,
        }
        branch_output: dict[str, Any] | None = None
        for section in ("tts", "output"):
            child_setting = db.get(SessionSetting, (record.id, section))
            if child_setting is None:
                child_setting = SessionSetting(session_id=record.id, section=section, value_json={})
                db.add(child_setting)
            child_value = dict(child_setting.value_json or {})
            child_value.pop("target_language", None)
            child_value["language"] = language
            if section == "output" and setup is not None:
                child_value["subtitle_selection"] = (
                    "dual" if setup.keep_source_subtitles else "translation"
                )
                if setup.generate_voiceover:
                    context = WorkspaceSettingsService._output_context(db, record)
                    child_value["export_mode"] = "media"
                    child_value["audio_mode"] = (
                        "mixed" if context["has_source_audio"] else "dubbing_only"
                    )
                    if source.workflow_kind == "subtitles" or child_value.get(
                        "subtitle_mode"
                    ) not in {
                        "none",
                        "soft",
                        "burned",
                    }:
                        child_value["subtitle_mode"] = (
                            "soft" if context["has_source_video"] else "none"
                        )
                else:
                    child_value.update(
                        {
                            "export_mode": "subtitles",
                            "audio_mode": "preserve",
                            "subtitle_mode": "none",
                        }
                    )
            child_setting.value_json = child_value
            if section == "output":
                branch_output = child_value
        outcome = db.get(OutcomePlan, record.id)
        if outcome is None:
            outcome = OutcomePlan(session_id=record.id, value_json=derive_legacy_outcome(record))
            db.add(outcome)
        value = deepcopy(outcome.value_json or {})
        value["workflow_kind"] = record.workflow_kind
        transformations = dict(value.get("transformations") or {})
        transformations.update(
            {
                "transcribe": False,
                "correct": False,
                "media_edit": False,
                "translate": True,
                "generate_audio": record.workflow_kind == "voiceover",
            }
        )
        value["transformations"] = transformations
        inputs = dict(value.get("inputs") or {})
        inputs["translation"] = (
            "source" if pinned_checkpoint.role == "transcription" else "correction"
        )
        inputs["generation"] = "translation"
        value["inputs"] = inputs
        deliverables = dict(value.get("deliverables") or {})
        deliverables.update(
            {
                "audiobook": False,
                "subtitles": True,
                "voiceover": record.workflow_kind == "voiceover",
                "edited_media": False,
            }
        )
        value["deliverables"] = deliverables
        export = dict(value.get("export") or {})
        export["subtitles"] = "dual" if setup and setup.keep_source_subtitles else "translation"
        export["audio"] = "generated" if record.workflow_kind == "voiceover" else "preserve"
        export["target_language"] = language
        if setup is not None and branch_output is not None:
            export["mode"] = branch_output["export_mode"]
            export["subtitle_mode"] = branch_output["subtitle_mode"]
            export["audio_mode"] = branch_output["audio_mode"]
        value["export"] = export
        outcome.value_json = value
        cloned = db.get(Artifact, fork.checkpoint_artifact_id)
        if cloned is None or cloned.content_hash != project.source_content_hash:
            raise TranslationProjectConflict("The fork did not preserve the pinned source hash.")
        db.flush()
        initial_settings = {
            section: settings_service.get_in_session(db, record.id, section)
            for section in ("subtitles", "tts")
        }

        def settings_identity(snapshot):
            return {
                "revision": snapshot["revision"],
                "global_revision": snapshot["global_revision"],
                "settings_hash": branch_settings_hash(snapshot),
            }

        cloned.metadata_json = {
            **(cloned.metadata_json or {}),
            "translation_project_settings_origin": {
                "subtitles_mode": "copied_source"
                if carry_source_subtitle_settings
                else "automatic_language_defaults",
                "source_session_id": source.id,
                "source_settings": {
                    section: settings_identity(snapshot)
                    for section, snapshot in source_settings.items()
                },
                "initial_branch_settings": {
                    section: settings_identity(snapshot)
                    for section, snapshot in initial_settings.items()
                },
            },
        }
        db.add(
            TranslationProjectBranch(
                project_id=project.id,
                session_id=record.id,
                target_language=language,
                source_checkpoint_artifact_id=cloned.id,
                source_content_hash=cloned.content_hash,
            )
        )
        db.flush()
    project.revision += 1
    project.updated_at = utcnow()
    db.flush()
    return project_payload(db, project)
