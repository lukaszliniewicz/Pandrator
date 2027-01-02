"""Pinned, sparse guest corrections and ordinary project-editor dispositions."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Collection
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..access.contracts import AccessContext, AccessDenied, ProjectAction
from ..access.project_policy import require_project_access
from ..accounts.actor_authorization import require_actor_in_session
from ..accounts.audit import AuditService
from ..accounts.auth import Principal
from ..accounts.execution_actor import current_execution_actor
from ..artifacts.artifact_selection import selected_artifacts
from ..credentials.credentials import SecretRedactor
from ..db.database import Database
from ..db.model_base import utcnow
from ..db.models import Artifact, Document, DocumentRevision, SessionRecord
from ..http.idempotency import (
    IdempotencyConflict,
    IdempotencyInProgress,
    IdempotencyReservation,
    IdempotencyService,
)
from ..projects.models import Project
from ..subtitles.subtitle_review import SubtitleReviewService, cleanup_review_publications
from .authorization import aware, require_link_in_session, require_project_link_actor_in_session
from .contracts import PublicLinkError
from .laid_hand_in import LaidChange, lay_hand_in
from .models import ProjectLink, ProjectLinkSession, ProjectLinkSubmission
from .review_material import original_texts, video_to_play

_ACCEPT_OPERATION = "acceptLinkSubmission"
_REJECT_OPERATION = "rejectLinkSubmission"


def _page(offset: int, limit: int) -> tuple[int, int]:
    if type(offset) is not int or offset < 0 or type(limit) is not int or limit < 1:
        raise PublicLinkError("invalid_pagination")
    return offset, min(limit, 100)


def _key(value: str) -> None:
    if type(value) is not str or not value.strip() or len(value) > 100:
        raise PublicLinkError("invalid_request_key")


def _conflict() -> PublicLinkError:
    return PublicLinkError("submission_source_conflict", 409)


@dataclass(frozen=True, slots=True)
class PresentVersion:
    artifact_id: str
    hash: str
    revision: int


class PublicTranslationReviewService:
    def __init__(
        self,
        database: Database,
        subtitle_review: SubtitleReviewService,
        audit: AuditService,
        idempotency: IdempotencyService | None = None,
    ):
        self.database = database
        self.subtitle_review = subtitle_review
        self.audit = audit
        self.idempotency = idempotency or IdempotencyService(database, SecretRedactor(database))

    @staticmethod
    def _ordinary(context: AccessContext) -> None:
        if type(context) is not AccessContext or context.actor.principal_kind == "project_link":
            raise AccessDenied()

    @staticmethod
    def _principal(context: AccessContext) -> Principal:
        actor = context.actor
        return Principal(
            subject=actor.subject,
            kind=actor.principal_kind,
            scopes=actor.scopes,
            token_id=actor.token_id,
            network_zone="loopback",
            target_instance_id="",
            client_id=actor.client_id,
            user_id=actor.user_id,
            auth_revision=actor.auth_revision,
            browser_session_id=actor.browser_session_id,
        )

    def _replay_idempotency(
        self,
        session: Session,
        context: AccessContext,
        operation_id: str,
        idempotency_key: str,
        payload: dict[str, Any],
    ) -> dict[str, Any] | None:
        try:
            reservation = self.idempotency.replay_if_present(
                session,
                principal=self._principal(context),
                operation_id=operation_id,
                idempotency_key=idempotency_key,
                payload=payload,
            )
        except IdempotencyConflict as error:
            raise PublicLinkError("idempotency_key_conflict", 409) from error
        except IdempotencyInProgress as error:
            raise PublicLinkError("idempotency_in_progress", 409) from error
        if reservation is None or reservation.response is None:
            return None
        return reservation.response[0]

    def _begin_idempotency(
        self,
        session: Session,
        context: AccessContext,
        operation_id: str,
        idempotency_key: str,
        payload: dict[str, Any],
    ) -> IdempotencyReservation:
        try:
            return self.idempotency.begin(
                session,
                principal=self._principal(context),
                operation_id=operation_id,
                idempotency_key=idempotency_key,
                payload=payload,
            )
        except IdempotencyConflict as error:
            raise PublicLinkError("idempotency_key_conflict", 409) from error
        except IdempotencyInProgress as error:
            raise PublicLinkError("idempotency_in_progress", 409) from error

    def _complete_idempotency(
        self,
        session: Session,
        reservation: IdempotencyReservation,
        response: dict[str, Any],
        row_id: str,
    ) -> dict[str, Any]:
        canonical = self.idempotency.redactor.redact_value(response)
        if not isinstance(canonical, dict):
            canonical = {}
        self.idempotency.complete(
            session,
            reservation,
            response=canonical,
            status_code=200,
            resource_kind="public_link_submission",
            resource_id=row_id,
        )
        return canonical

    def _guest(self, session: Session, context: AccessContext, link_id: str) -> ProjectLink:
        if type(context) is not AccessContext or context.actor.principal_kind != "project_link":
            raise AccessDenied()
        require_actor_in_session(session, context.actor, required_scopes={"app.read"})
        require_project_link_actor_in_session(session, context.actor)
        bound = session.scalar(
            select(ProjectLinkSession.link_id).where(
                ProjectLinkSession.browser_session_id == context.actor.browser_session_id,
            )
        )
        if bound != link_id:
            raise AccessDenied()
        link = session.get(ProjectLink, link_id, populate_existing=True)
        if link is None or link.mode != "review_translation":
            raise AccessDenied()
        require_link_in_session(session, link)
        self._source(session, link)
        return link

    @staticmethod
    def _source(session: Session, link: ProjectLink) -> None:
        """Check pointers and immutable witnesses without loading subtitle bodies."""
        source = session.get(Artifact, link.target_artifact_id)
        revision = session.get(DocumentRevision, link.target_revision_id)
        document = session.get(Document, revision.document_id) if revision else None
        target = session.get(SessionRecord, link.target_session_id)
        if (
            source is None
            or revision is None
            or document is None
            or target is None
            or target.trashed_at is not None
            or target.project_id != link.project_id
            or source.state == "deleted"
            or source.role != "translation"
            or source.project_id != link.project_id
            or source.workspace_id != link.workspace_id
            or source.session_id != target.id
            or source.content_hash != link.target_hash
            or revision.revision_number != link.target_revision_number
            or document.session_id != target.id
            or document.stage != "translation"
            or (source.metadata_json or {}).get("revision_id") != revision.id
            or (source.metadata_json or {}).get("document_id") != document.id
        ):
            raise _conflict()

    def _present(self, session: Session, link: ProjectLink) -> PresentVersion:
        """The translation this language has now, which others may have changed since."""
        self._source(session, link)
        selected = selected_artifacts(session, str(link.target_session_id)).get("translate")
        metadata = (selected.metadata_json or {}) if selected is not None else {}
        revision = session.get(DocumentRevision, str(metadata.get("revision_id") or ""))
        document = session.get(Document, revision.document_id) if revision else None
        if (
            selected is None
            or not selected.content_hash
            or revision is None
            or document is None
            or document.active_revision_id != revision.id
            or document.session_id != link.target_session_id
            or document.stage != "translation"
        ):
            raise _conflict()
        return PresentVersion(selected.id, selected.content_hash, revision.revision_number)

    def _review_column(
        self, context: AccessContext, link: ProjectLink, artifact_id: str
    ) -> dict[str, Any]:
        token = current_execution_actor.set(context.actor)
        try:
            return self.subtitle_review.review(str(link.target_session_id), [artifact_id])[
                "columns"
            ][0]
        finally:
            current_execution_actor.reset(token)

    def _column(self, context: AccessContext, link: ProjectLink) -> dict[str, Any]:
        column = self._review_column(context, link, str(link.target_artifact_id))
        if (
            column["artifact_id"] != link.target_artifact_id
            or column["source_content_hash"] != link.target_hash
            or column["revision_id"] != link.target_revision_id
            or column["revision"] != link.target_revision_number
        ):
            raise _conflict()
        return column

    def _present_column(
        self, context: AccessContext, link: ProjectLink, present: PresentVersion
    ) -> dict[str, Any]:
        column = self._review_column(context, link, present.artifact_id)
        if (column["source_content_hash"], column["revision"]) != (present.hash, present.revision):
            raise _conflict()
        return column

    @staticmethod
    def _head_state(session: Session, link: ProjectLink) -> tuple[bool, int]:
        revision = session.get(DocumentRevision, link.target_revision_id)
        document = session.get(Document, revision.document_id) if revision else None
        if document is None:
            return False, 0
        selected = selected_artifacts(session, str(link.target_session_id)).get("translate")
        active = (
            session.get(DocumentRevision, document.active_revision_id)
            if document.active_revision_id
            else None
        )
        head_revision = active.revision_number if active is not None else 0
        if head_revision == 0 and selected is not None:
            head_id = str((selected.metadata_json or {}).get("revision_id") or "")
            head = session.get(DocumentRevision, head_id) if head_id else None
            head_revision = head.revision_number if head is not None else 0
        is_head = (
            selected is not None
            and selected.id == link.target_artifact_id
            and document.active_revision_id == link.target_revision_id
        )
        return is_head, head_revision

    def preview(
        self, context: AccessContext, link_id: str, *, offset: int = 0, limit: int = 50
    ) -> dict[str, Any]:
        offset, limit = _page(offset, limit)
        with self.database.snapshot_session() as session:
            link = self._guest(session, context, link_id)
            target_is_head, head_revision = self._head_state(session, link)
        column = self._column(context, link)
        rows = column["logical_passages"]
        shown = rows[offset : offset + limit]
        with self.database.snapshot_session() as session:
            link = self._guest(session, context, link_id)
            shows_original = link.original_artifact_id is not None
            originals = original_texts(session, link, shown) if shows_original else None
            video = video_to_play(session, context, link, self.subtitle_review.artifacts.paths)
        return {
            "link_id": link.id,
            "project_id": link.project_id,
            "label": link.label,
            "mode": link.mode,
            "target_artifact_id": link.target_artifact_id,
            "target_hash": link.target_hash,
            "document_revision": link.target_revision_number,
            "target_is_head": target_is_head,
            "head_revision": head_revision,
            "total": len(rows),
            "offset": offset,
            "limit": limit,
            "original": (
                None if not shows_original else "unavailable" if originals is None else "shown"
            ),
            "video_allowed": link.video_artifact_id is not None,
            "video": (
                {
                    "content_url": f"/api/v1/artifacts/{video.id}/content",
                    "mime_type": video.mime_type,
                }
                if video is not None
                else None
            ),
            "items": [
                {
                    "ordinal": offset + index,
                    **{key: row[key] for key in ("id", "start_ms", "end_ms", "text")},
                    "original": originals[index] if originals is not None else None,
                }
                for index, row in enumerate(shown)
            ],
        }

    def list_own_submissions(
        self,
        context: AccessContext,
        link_id: str,
        *,
        offset: int = 0,
        limit: int = 25,
    ) -> dict[str, Any]:
        offset, limit = _page(offset, limit)
        with self.database.snapshot_session() as session:
            self._guest(session, context, link_id)
            rows = list(
                session.scalars(
                    select(ProjectLinkSubmission)
                    .where(
                        ProjectLinkSubmission.link_id == link_id,
                        ProjectLinkSubmission.browser_session_id
                        == context.actor.browser_session_id,
                    )
                    .order_by(
                        ProjectLinkSubmission.created_at.desc(),
                        ProjectLinkSubmission.id.desc(),
                    )
                    .offset(offset)
                    .limit(limit)
                ).all()
            )
            items = [self._visitor_summary(row) for row in rows]
        with self.database.snapshot_session() as session:
            self._guest(session, context, link_id)
        return {"items": items, "offset": offset, "limit": limit}

    def _own_submission(
        self,
        session: Session,
        context: AccessContext,
        link_id: str,
        submission_id: str,
    ) -> tuple[ProjectLinkSubmission, ProjectLink]:
        link = self._guest(session, context, link_id)
        row = session.scalar(
            select(ProjectLinkSubmission).where(
                ProjectLinkSubmission.id == submission_id,
                ProjectLinkSubmission.link_id == link_id,
                ProjectLinkSubmission.browser_session_id == context.actor.browser_session_id,
            )
        )
        if row is None:
            raise PublicLinkError("submission_not_found", 404)
        return row, link

    def get_own_submission(
        self,
        context: AccessContext,
        link_id: str,
        submission_id: str,
        *,
        offset: int = 0,
        limit: int = 50,
    ) -> dict[str, Any]:
        offset, limit = _page(offset, limit)
        with self.database.snapshot_session() as session:
            row, link = self._own_submission(session, context, link_id, submission_id)
            summary = self._visitor_summary(row)
            changes_json = list(row.changes_json)
        try:
            column = self._column(context, link)
            by_id = {
                item["id"]: (index, item) for index, item in enumerate(column["logical_passages"])
            }
        except (KeyError, ValueError, PublicLinkError):
            by_id = {}
        with self.database.snapshot_session() as session:
            self._own_submission(session, context, link_id, submission_id)
        source_unavailable = any(change["segment_id"] not in by_id for change in changes_json)
        changes = []
        for change in changes_json[offset : offset + limit]:
            ordinal, original = (
                by_id[change["segment_id"]] if not source_unavailable else (None, None)
            )
            changes.append(
                {
                    "segment_id": change["segment_id"],
                    "ordinal": ordinal,
                    "start_ms": original["start_ms"] if original is not None else None,
                    "end_ms": original["end_ms"] if original is not None else None,
                    "before": original["text"] if original is not None else None,
                    "after": change["text"],
                }
            )
        return {
            "submission": summary,
            "changes": changes,
            "total": len(changes_json),
            "offset": offset,
            "limit": limit,
            "source_unavailable": source_unavailable,
        }

    @staticmethod
    def _normalize(
        changes: list[dict[str, Any]], reviewer_label: str | None, expected_source_hash: str
    ) -> tuple[list[dict[str, str]], str | None, str]:
        if (
            type(changes) is not list
            or len(changes) > 5000
            or type(expected_source_hash) is not str
        ):
            raise PublicLinkError("invalid_changes")
        if reviewer_label is not None and (
            type(reviewer_label) is not str or len(reviewer_label) > 80
        ):
            raise PublicLinkError("invalid_reviewer_label")
        label = reviewer_label.strip() or None if reviewer_label is not None else None
        normalized: list[dict[str, str]] = []
        encoded_change_bytes = 0
        seen = set()
        for change in changes:
            if (
                type(change) is not dict
                or set(change) != {"segment_id", "text"}
                or type(change["segment_id"]) is not str
                or not change["segment_id"]
                or change["segment_id"] in seen
                or type(change["text"]) is not str
                or len(change["text"]) > 20000
                or not change["text"].strip()
            ):
                raise PublicLinkError("invalid_changes")
            seen.add(change["segment_id"])
            candidate = {"segment_id": change["segment_id"], "text": change["text"]}
            try:
                encoded_change_bytes += len(
                    json.dumps(
                        candidate,
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ).encode("utf-8")
                )
            except UnicodeError:
                raise PublicLinkError("invalid_changes") from None
            if encoded_change_bytes > 200 * 1024:
                raise PublicLinkError("submission_too_large", 413)
            normalized.append(candidate)
        normalized.sort(key=lambda item: item["segment_id"])
        try:
            encoded = json.dumps(
                {
                    "changes": normalized,
                    "reviewer_label": label,
                    "expected_source_hash": expected_source_hash,
                },
                sort_keys=True,
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
        except UnicodeError:
            raise PublicLinkError("invalid_changes") from None
        if len(encoded) > 200 * 1024:
            raise PublicLinkError("submission_too_large", 413)
        return normalized, label, hashlib.sha256(encoded).hexdigest()

    @staticmethod
    def _saved(row: ProjectLinkSubmission) -> dict[str, Any]:
        return {
            "submission_id": row.id,
            "status": row.status,
            "revision": row.revision,
            "change_count": len(row.changes_json),
            "created_at": aware(row.created_at).isoformat(),
        }

    @classmethod
    def _visitor_summary(cls, row: ProjectLinkSubmission) -> dict[str, Any]:
        return {
            **cls._saved(row),
            "reviewer_label": row.reviewer_label,
            "reviewed_at": aware(row.reviewed_at).isoformat() if row.reviewed_at else None,
            "rejection_note": row.rejection_note,
        }

    def _audit(self, session: Session, context: AccessContext, row: ProjectLinkSubmission) -> None:
        project_id = session.scalar(
            select(ProjectLink.project_id).where(ProjectLink.id == row.link_id)
        )
        if project_id is None:
            raise RuntimeError("Submission project is unavailable.")
        self.audit.record_command_in_session(
            session,
            context,
            action=f"public.translation.{row.status}",
            resource_kind="public_link_submission",
            workspace_id=row.id,
            metadata={
                "revision": row.revision,
                "state": row.status,
                "source_project_id": project_id,
                "mode": "review_translation",
            },
        )

    def submit(
        self,
        context: AccessContext,
        link_id: str,
        *,
        expected_source_hash: str,
        changes: list[dict[str, Any]],
        reviewer_label: str | None = None,
        request_key: str,
    ) -> dict[str, Any]:
        _key(request_key)
        normalized, label, payload_hash = self._normalize(
            changes, reviewer_label, expected_source_hash
        )
        with self.database.snapshot_session() as session:
            link = self._guest(session, context, link_id)
            if expected_source_hash != link.target_hash:
                raise _conflict()
        column = self._column(context, link)
        by_id = {row["id"]: row for row in column["logical_passages"]}
        for change in normalized:
            if (
                change["segment_id"] not in by_id
                or by_id[change["segment_id"]]["text"] == change["text"]
            ):
                raise PublicLinkError("invalid_changes")
        with self.database.immediate_session() as session:
            self._guest(session, context, link_id)
            existing = session.scalar(
                select(ProjectLinkSubmission).where(
                    ProjectLinkSubmission.link_id == link_id,
                    ProjectLinkSubmission.request_key == request_key,
                )
            )
            if existing is not None:
                if existing.payload_hash != payload_hash:
                    raise PublicLinkError("submission_request_conflict", 409)
                # The exact draft key from a renewed visitor session keeps
                # ownership of its submission visible to that session.
                existing.browser_session_id = context.actor.browser_session_id
                return self._saved(existing)
            pending = (
                session.scalar(
                    select(func.count(ProjectLinkSubmission.id)).where(
                        ProjectLinkSubmission.link_id == link_id,
                        ProjectLinkSubmission.status == "pending",
                    )
                )
                or 0
            )
            if pending >= 100:
                raise PublicLinkError("submission_queue_full", 429)
            row = ProjectLinkSubmission(
                link_id=link_id,
                browser_session_id=context.actor.browser_session_id,
                reviewer_label=label,
                changes_json=normalized,
                request_key=request_key,
                payload_hash=payload_hash,
            )
            session.add(row)
            session.flush()
            self._audit(session, context, row)
            return self._saved(row)

    def _operator(
        self, session: Session, context: AccessContext, link: ProjectLink, action: ProjectAction
    ) -> None:
        self._ordinary(context)
        require_project_access(session, context, link.project_id, action)
        project = session.get(Project, link.project_id)
        if (
            project is None
            or project.source_session_id != link.root_session_id
            or project.workspace_id != link.workspace_id
        ):
            raise AccessDenied()
        root = session.scalar(
            select(SessionRecord.id).where(
                SessionRecord.id == link.root_session_id,
                SessionRecord.project_id == link.project_id,
                SessionRecord.trashed_at.is_(None),
            )
        )
        target_project = session.scalar(
            select(SessionRecord.project_id).where(
                SessionRecord.id == link.target_session_id,
            )
        )
        if root is None or (target_project is not None and target_project != link.project_id):
            raise AccessDenied()

    def _submission(
        self, session: Session, context: AccessContext, submission_id: str, action: ProjectAction
    ) -> tuple[ProjectLinkSubmission, ProjectLink]:
        self._ordinary(context)
        # Resolve only the ownership pointer before loading protected submission bodies.
        link_id = session.scalar(
            select(ProjectLinkSubmission.link_id).where(
                ProjectLinkSubmission.id == submission_id,
            )
        )
        link = session.get(ProjectLink, link_id) if link_id else None
        if link is None:
            raise PublicLinkError("submission_not_found", 404)
        self._operator(session, context, link, action)
        row = session.get(ProjectLinkSubmission, submission_id, populate_existing=True)
        if row is None:
            raise PublicLinkError("submission_not_found", 404)
        return row, link

    @classmethod
    def _summary(cls, row: ProjectLinkSubmission, link: ProjectLink) -> dict[str, Any]:
        return {
            **cls._saved(row),
            "link_id": link.id,
            "link_label": link.label,
            "reviewer_label": row.reviewer_label,
            "reviewer_label_verified": False,
            "reviewed_at": aware(row.reviewed_at).isoformat() if row.reviewed_at else None,
            "reviewed_by_user_id": row.reviewed_by_user_id,
            "accepted_artifact_id": row.accepted_artifact_id,
            "rejection_note": row.rejection_note,
        }

    def list_submissions(
        self,
        context: AccessContext,
        project_id: str,
        *,
        status: str = "pending",
        offset: int = 0,
        limit: int = 25,
    ) -> dict[str, Any]:
        self._ordinary(context)
        offset, limit = _page(offset, limit)
        if status not in {"pending", "accepted", "rejected"}:
            raise PublicLinkError("invalid_submission_status")
        with self.database.snapshot_session() as session:
            require_project_access(session, context, project_id, ProjectAction.REVIEW)
            pairs = session.execute(
                select(ProjectLinkSubmission, ProjectLink)
                .join(
                    ProjectLink,
                    ProjectLink.id == ProjectLinkSubmission.link_id,
                )
                .where(ProjectLink.project_id == project_id, ProjectLinkSubmission.status == status)
                .order_by(ProjectLinkSubmission.created_at, ProjectLinkSubmission.id)
                .offset(offset)
                .limit(limit)
            ).all()
            for _, link in pairs:
                self._operator(session, context, link, ProjectAction.REVIEW)
            return {
                "items": [self._summary(row, link) for row, link in pairs],
                "offset": offset,
                "limit": limit,
            }

    def get_submission(
        self, context: AccessContext, submission_id: str, *, offset: int = 0, limit: int = 50
    ) -> dict[str, Any]:
        offset, limit = _page(offset, limit)
        with self.database.snapshot_session() as session:
            row, link = self._submission(session, context, submission_id, ProjectAction.REVIEW)
            summary = self._summary(row, link)
            try:
                present = self._present(session, link)
            except PublicLinkError:
                present = None
        laid: list[LaidChange] | None = None
        try:
            base = self._column(context, link)["logical_passages"]
            if row.status == "pending" and present is not None:
                now = self._present_column(context, link, present)["logical_passages"]
                laid = lay_hand_in(base, now, row.changes_json)
            by_id = {item["id"]: (index, item) for index, item in enumerate(base)}
        except (KeyError, ValueError, PublicLinkError):
            # Retain submitted text when the immutable source can no longer
            # support a trustworthy before/after comparison.
            by_id = {}
        with self.database.snapshot_session() as session:
            self._submission(session, context, submission_id, ProjectAction.REVIEW)
        source_unavailable = any(change["segment_id"] not in by_id for change in row.changes_json)
        states = {change.segment_id: change for change in laid or ()}
        changes = []
        for change in row.changes_json[offset : offset + limit]:
            ordinal, original = (
                by_id[change["segment_id"]] if not source_unavailable else (None, None)
            )
            placed = states.get(change["segment_id"])
            changes.append(
                {
                    "segment_id": change["segment_id"],
                    "ordinal": ordinal,
                    "start_ms": original["start_ms"] if original is not None else None,
                    "end_ms": original["end_ms"] if original is not None else None,
                    "before": original["text"] if original is not None else None,
                    "after": change["text"],
                    "state": placed.state if placed is not None else None,
                    "present": (
                        " ".join(str(item["text"]) for item in placed.present)
                        if placed is not None
                        else None
                    ),
                }
            )
        return {
            "submission": summary,
            "project_id": link.project_id,
            "target_artifact_id": link.target_artifact_id,
            "target_hash": link.target_hash,
            "document_revision": link.target_revision_number,
            "target_composition_hash": link.target_composition_hash,
            "selected_artifact_id": present.artifact_id if present is not None else None,
            "selected_hash": present.hash if present is not None else None,
            "selected_revision": present.revision if present is not None else None,
            "undecided": [
                change.segment_id
                for change in laid or ()
                if change.state in {"both_changed", "no_place"}
            ],
            "source_unavailable": source_unavailable,
            "changes": changes,
            "total": len(row.changes_json),
            "offset": offset,
            "limit": limit,
        }

    @staticmethod
    def _decision(row: ProjectLinkSubmission, status: str, expected_revision: int) -> bool:
        if type(expected_revision) is not int or expected_revision < 1:
            raise PublicLinkError("invalid_submission_revision")
        if row.status == status and row.revision == expected_revision + 1:
            return True
        if row.status != "pending" or row.revision != expected_revision:
            raise PublicLinkError("submission_revision_conflict", 409)
        return False

    def _seen_version(
        self,
        session: Session,
        link: ProjectLink,
        expected_source_hash: str,
        expected_document_revision: int,
        expected_selected_artifact_id: str,
    ) -> PresentVersion:
        """The present version, if it is still the one on which the editor decided."""
        present = self._present(session, link)
        if type(expected_document_revision) is not int or present != PresentVersion(
            expected_selected_artifact_id, expected_source_hash, expected_document_revision
        ):
            raise _conflict()
        return present

    @staticmethod
    def _decided(
        laid: list[LaidChange], keep: Collection[str], take: Collection[str]
    ) -> dict[str, str]:
        """New texts by sentence of the present version; refuses what nobody has decided."""
        undecided = {
            change.segment_id: change
            for change in laid
            if change.state in {"both_changed", "no_place"}
        }
        if set(keep) & set(take) or not set(keep) | set(take) <= set(undecided):
            raise PublicLinkError("invalid_decisions")
        if any(undecided[segment_id].state == "no_place" for segment_id in take):
            raise PublicLinkError("invalid_decisions")
        if set(undecided) - set(keep) - set(take):
            raise PublicLinkError("submission_undecided", 409)
        return {
            str(change.present[0]["id"]): change.text
            for change in laid
            if change.state == "free" or change.segment_id in take
        }

    def _recover_accept_replay(
        self,
        context: AccessContext,
        submission_id: str,
        idempotency_key: str,
        payload: dict[str, Any],
    ) -> dict[str, Any] | None:
        with self.database.snapshot_session() as session:
            self._submission(session, context, submission_id, ProjectAction.EDIT)
            try:
                return self._replay_idempotency(
                    session, context, _ACCEPT_OPERATION, idempotency_key, payload
                )
            except PublicLinkError as error:
                if error.code == "idempotency_key_conflict":
                    raise
                return None

    @staticmethod
    def _note(value: str | None) -> str | None:
        if value is None:
            return None
        if type(value) is not str:
            raise PublicLinkError("invalid_note")
        trimmed = value.strip()
        if not trimmed:
            return None
        if len(trimmed) > 2000:
            raise PublicLinkError("invalid_note")
        return trimmed

    @staticmethod
    def _mark_accepted(
        context: AccessContext, row: ProjectLinkSubmission, artifact_id: str
    ) -> None:
        row.status = "accepted"
        row.accepted_artifact_id = artifact_id
        row.reviewed_at = utcnow()
        row.reviewed_by_user_id = context.actor.user_id
        row.revision += 1

    def _accept_as_it_is(
        self,
        context: AccessContext,
        submission_id: str,
        expected_revision: int,
        seen: tuple[str, int, str],
        idempotency_key: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        """Accept a hand-in that changes nothing in the present version."""
        with self.database.immediate_session() as session:
            row, link = self._submission(session, context, submission_id, ProjectAction.EDIT)
            reservation = self._begin_idempotency(
                session, context, _ACCEPT_OPERATION, idempotency_key, payload
            )
            if reservation.response is not None:
                return reservation.response[0]
            if not self._decision(row, "accepted", expected_revision):
                present = self._seen_version(session, link, *seen)
                self._mark_accepted(context, row, present.artifact_id)
                self._audit(session, context, row)
            return self._complete_idempotency(
                session, reservation, self._summary(row, link), row.id
            )

    def accept(
        self,
        context: AccessContext,
        submission_id: str,
        *,
        expected_revision: int,
        expected_source_hash: str,
        expected_document_revision: int,
        expected_selected_artifact_id: str,
        idempotency_key: str,
        keep: Collection[str] = (),
        take: Collection[str] = (),
    ) -> dict[str, Any]:
        """Take over what was handed in, on the version that is there now.

        Sentences that somebody else has changed as well need a decision: ``keep`` names
        those that stay as they are now, ``take`` those that get the volunteer's words.
        """
        _key(idempotency_key)
        payload = {
            "submission_id": submission_id,
            "expected_revision": expected_revision,
            "expected_source_hash": expected_source_hash,
            "expected_document_revision": expected_document_revision,
            "expected_selected_artifact_id": expected_selected_artifact_id,
            # Absent from older requests, whose stored retry hashes must still match.
            **({"keep": sorted(keep)} if keep else {}),
            **({"take": sorted(take)} if take else {}),
        }
        seen = (expected_source_hash, expected_document_revision, expected_selected_artifact_id)
        with self.database.snapshot_session() as session:
            row, link = self._submission(session, context, submission_id, ProjectAction.EDIT)
            replayed = self._replay_idempotency(
                session, context, _ACCEPT_OPERATION, idempotency_key, payload
            )
            if replayed is not None:
                return replayed
            already_accepted = self._decision(row, "accepted", expected_revision)
            if not already_accepted:
                present = self._seen_version(session, link, *seen)
        if already_accepted:
            with self.database.immediate_session() as session:
                row, link = self._submission(session, context, submission_id, ProjectAction.EDIT)
                reservation = self._begin_idempotency(
                    session, context, _ACCEPT_OPERATION, idempotency_key, payload
                )
                if reservation.response is not None:
                    return reservation.response[0]
                if not self._decision(row, "accepted", expected_revision):
                    raise PublicLinkError("submission_revision_conflict", 409)
                response = self._summary(row, link)
                return self._complete_idempotency(session, reservation, response, row.id)
        column = self._present_column(context, link, present)
        try:
            laid = lay_hand_in(
                self._column(context, link)["logical_passages"],
                column["logical_passages"],
                row.changes_json,
            )
        except KeyError:
            raise _conflict() from None
        texts = self._decided(laid, keep, take)
        if not texts:
            return self._accept_as_it_is(
                context, submission_id, expected_revision, seen, idempotency_key, payload
            )
        values = deepcopy(column["logical_passages"])
        for item in values:
            item["text"] = texts.get(item["id"], item["text"])
        token = current_execution_actor.set(context.actor)
        try:
            try:
                prepared = self.subtitle_review.prepare_passage_review(
                    str(link.target_session_id),
                    "translation",
                    present.revision,
                    values,
                    source_artifact_id=present.artifact_id,
                    expected_source_hash=present.hash,
                    expected_composition_hash=column["composition_hash"],
                )
            except RuntimeError as error:
                recovered = self._recover_accept_replay(
                    context, submission_id, idempotency_key, payload
                )
                if recovered is not None:
                    return recovered
                raise PublicLinkError("submission_state_changed", 409) from error
        finally:
            current_execution_actor.reset(token)
        if isinstance(prepared, dict):
            recovered = self._recover_accept_replay(
                context, submission_id, idempotency_key, payload
            )
            if recovered is not None:
                return recovered
            raise PublicLinkError("submission_state_changed", 409)
        paths: list[Path] = []
        try:
            with self.database.immediate_session() as session:
                row, link = self._submission(session, context, submission_id, ProjectAction.EDIT)
                reservation = self._begin_idempotency(
                    session, context, _ACCEPT_OPERATION, idempotency_key, payload
                )
                if reservation.response is not None:
                    return reservation.response[0]
                if self._decision(row, "accepted", expected_revision):
                    response = self._summary(row, link)
                    return self._complete_idempotency(session, reservation, response, row.id)
                self._seen_version(session, link, *seen)
                token = current_execution_actor.set(context.actor)
                try:
                    try:
                        result = self.subtitle_review.publish_prepared_review_in_session(
                            session, prepared, paths
                        )
                    except RuntimeError as error:
                        raise PublicLinkError("submission_state_changed", 409) from error
                finally:
                    current_execution_actor.reset(token)
                self._mark_accepted(context, row, str(result["artifact_id"]))
                self._audit(session, context, row)
                response = self._summary(row, link)
                canonical = self._complete_idempotency(session, reservation, response, row.id)
            return canonical
        except BaseException:
            # A context manager may raise after a successful commit. Never unlink
            # a registered immutable artifact when the transaction already won.
            with self.database.snapshot_session() as session:
                registered = session.scalar(
                    select(Artifact.id).where(
                        Artifact.relative_path == prepared.registration.relative_path,
                    )
                )
            if registered is None:
                cleanup_review_publications(paths)
            raise
        finally:
            prepared.cleanup()

    def reject(
        self,
        context: AccessContext,
        submission_id: str,
        *,
        expected_revision: int,
        idempotency_key: str,
        note: str | None = None,
    ) -> dict[str, Any]:
        _key(idempotency_key)
        rejection_note = self._note(note)
        payload = {
            "submission_id": submission_id,
            "expected_revision": expected_revision,
            "note": rejection_note,
        }
        with self.database.immediate_session() as session:
            row, link = self._submission(session, context, submission_id, ProjectAction.EDIT)
            reservation = self._begin_idempotency(
                session, context, _REJECT_OPERATION, idempotency_key, payload
            )
            if reservation.response is not None:
                return reservation.response[0]
            if self._decision(row, "rejected", expected_revision):
                response = self._summary(row, link)
                return self._complete_idempotency(session, reservation, response, row.id)
            row.status = "rejected"
            row.rejection_note = rejection_note
            row.reviewed_at = utcnow()
            row.reviewed_by_user_id = context.actor.user_id
            row.revision += 1
            self._audit(session, context, row)
            response = self._summary(row, link)
            return self._complete_idempotency(session, reservation, response, row.id)
