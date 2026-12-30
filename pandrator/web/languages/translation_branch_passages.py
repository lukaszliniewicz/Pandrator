"""Translation-branch passages: read the head, write back only what changed.

S2 reads one revision of a branch's translation with the English source
passage beside each translation passage. S3 is the sparse, head-guarded
write built on the canonical passage save: only the passages sent change,
each guarded by the hash of the text the caller based it on. S4 lists the
branch's translation revisions newest first.

The English correspondence is the one Pandrator itself stores: a
translation passage's ``source_passage_ids`` name the source passages it
was mapped from, and their combined window is the translation passage's
window. A passage whose stored references do not resolve that way falls
back to a single source passage with exactly its window; anything else
has no English beside it and reports nulls.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..access.contracts import ProjectAction
from ..access.current_session_policy import require_current_session_access
from ..accounts.auth import Principal
from ..artifacts.media_types import media_type
from ..artifacts.source_resolution import classify_source
from ..db.models import (
    Artifact,
    ArtifactEdge,
    DocumentRevision,
    SessionStageSelection,
    TranslationProject,
    TranslationProjectBranch,
)
from ..http.idempotency import IdempotencyConflict, IdempotencyInProgress
from ..subtitles.logical_passages import source_passages
from ..subtitles.subtitle_attribution import attribution_from_principal
from ..subtitles.subtitle_media import resolve_subtitle_media
from ..subtitles.subtitle_review import PreparedSubtitleReview, cleanup_review_publications
from .translation_projects import selected_translation_payload

WRITE_OPERATION_ID = "saveTranslationBranchPassages"
MAX_PASSAGE_TEXT = 20_000


class PassageInvalid(ValueError):
    """Sent passages that cannot be written, with a reason per passage."""

    def __init__(self, passages: list[dict[str, Any]]) -> None:
        super().__init__("Some passages cannot be written as sent.")
        self.passages = passages


class NoSelectedTranslation(LookupError):
    """The branch has no selected-or-current translation to serve as its head."""


class HeadMoved(Exception):
    """The guarded write cannot land on the current head as sent."""

    def __init__(self, head: dict[str, Any] | None, conflicts: list[dict[str, Any]]) -> None:
        super().__init__("The translation head moved; refresh and retry.")
        self.head = head
        self.conflicts = conflicts


@dataclass(frozen=True, slots=True)
class WritePlan:
    """What a sparse write would do to the live head, computed read-only."""

    live_head: Artifact | None
    live_revision: int | None
    composition_hash: str
    values: list[dict[str, Any]]
    applied: list[str]
    conflicts: list[dict[str, Any]]
    rebased_from: str | None
    # Every applied passage already equals the live text (and review
    # fields), so landing the write would only mint an identical revision.
    noop: bool = False


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _normalized_note(value: object) -> str:
    """The review note as a save stores it: whitespace collapsed, bounded."""
    return " ".join(str(value or "").split())[:4_000].strip()


def _iso(value: datetime) -> str:
    """ISO 8601 with an offset; stored naive timestamps are UTC."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.isoformat()


def resolve_branch(
    session: Session, branch_id: str
) -> tuple[TranslationProjectBranch, TranslationProject]:
    branch = session.get(TranslationProjectBranch, branch_id)
    if branch is None:
        raise KeyError(branch_id)
    project = session.get(TranslationProject, branch.project_id)
    if project is None:
        raise KeyError(branch_id)
    return branch, project


def _translation_artifacts(session: Session, branch: TranslationProjectBranch) -> list[Artifact]:
    return list(
        session.scalars(
            select(Artifact)
            .where(
                Artifact.session_id == branch.session_id,
                Artifact.role == "translation",
                Artifact.state != "deleted",
            )
            .order_by(Artifact.created_at.desc(), Artifact.id.desc())
        ).all()
    )


def _explicit_selection(
    session: Session, branch: TranslationProjectBranch, artifacts: list[Artifact]
) -> Artifact | None:
    selection = session.get(SessionStageSelection, (branch.session_id, "translate"))
    if selection is not None and selection.artifact_id:
        for artifact in artifacts:
            if artifact.id == selection.artifact_id:
                return artifact
    return None


def _selected_artifact(
    session: Session, branch: TranslationProjectBranch, artifacts: list[Artifact]
) -> Artifact | None:
    """The F1 selected-or-current translation artifact, when one exists."""
    selected = _explicit_selection(session, branch, artifacts)
    if selected is not None:
        return selected
    for artifact in artifacts:
        if artifact.state == "current":
            return artifact
    return None


def head_artifact(session: Session, branch: TranslationProjectBranch) -> Artifact | None:
    """The branch's head translation artifact, by S1's rule.

    Explicit selection, else the current artifact, else none: the same
    selected-or-current rule S1 reports in ``translation_projects`` and
    ``translation_project_summary``, so S1, S2 and S3 always agree and a
    write never lands on a stale artifact S1 does not name.
    """
    return _selected_artifact(session, branch, _translation_artifacts(session, branch))


def _revision_of(session: Session, artifact: Artifact) -> DocumentRevision | None:
    revision_id = str((artifact.metadata_json or {}).get("revision_id") or "")
    return session.get(DocumentRevision, revision_id) if revision_id else None


def _head_payload(session: Session, artifact: Artifact | None) -> dict[str, Any] | None:
    if artifact is None:
        return None
    payload = selected_translation_payload(session, artifact)
    assert payload is not None
    revision = _revision_of(session, artifact)
    payload["created_at"] = _iso(artifact.created_at)
    payload["attribution"] = deepcopy(revision.attribution_json) if revision is not None else None
    return payload


def _english_text(
    row: Mapping[str, Any],
    source_by_id: Mapping[str, dict[str, Any]],
    source_rows: list[dict[str, Any]],
) -> str | None:
    """The English for one translation passage, by stored correspondence."""
    ids = [str(value) for value in row.get("source_passage_ids") or []]
    candidates = [source_by_id[row_id] for row_id in ids if row_id in source_by_id]
    if candidates:
        combined = (
            min(int(item["start_ms"]) for item in candidates),
            max(int(item["end_ms"]) for item in candidates),
        )
        if combined == (int(row["start_ms"]), int(row["end_ms"])):
            return " ".join(str(item["text"]).strip() for item in candidates)
    exact = [
        item
        for item in source_rows
        if int(item["start_ms"]) == int(row["start_ms"])
        and int(item["end_ms"]) == int(row["end_ms"])
    ]
    speaker = str(row.get("speaker") or "").strip().casefold()
    if speaker:
        spoken = [
            item for item in exact if str(item.get("speaker") or "").strip().casefold() == speaker
        ]
        if len(spoken) == 1:
            return str(spoken[0]["text"])
    if len(exact) == 1:
        return str(exact[0]["text"])
    return None


_DERIVED_SOURCE_ROLES = frozenset({"translation", "tts_optimized"})


def _source_rows(
    session: Session,
    branch: TranslationProjectBranch,
    head: Artifact | None = None,
) -> tuple[Artifact | None, list[dict[str, Any]]]:
    """The English source rows for a translation revision.

    Walk recorded source inputs and same-session derived parents from the
    translation head to the nearest readable source-role artifact, so a
    translation made from a corrected subtitle is paired with the English it
    was actually translated from even after a correction run or an S3 write
    publishes a new head. A publication's parent is the previous head; a
    translation or tts_optimized artifact is never English itself. Otherwise
    use the branch's pinned checkpoint as before.
    """
    if head is not None:
        pending = [head.id]
        seen: set[str] = set()
        while pending:
            current_id = pending.pop(0)
            if current_id in seen:
                continue
            seen.add(current_id)
            current = session.get(Artifact, current_id)
            if (
                current is None
                or current.state == "deleted"
                or current.session_id != branch.session_id
            ):
                continue
            metadata = current.metadata_json or {}
            references: list[str] = []
            recorded_id = str(metadata.get("source_artifact_id") or "")
            if recorded_id:
                references.append(recorded_id)
            references.extend(
                str(value)
                for value in session.scalars(
                    select(ArtifactEdge.parent_artifact_id)
                    .where(ArtifactEdge.child_artifact_id == current.id)
                    .order_by(ArtifactEdge.parent_artifact_id)
                )
            )
            for reference in references:
                if reference in seen:
                    continue
                candidate = session.get(Artifact, reference)
                if (
                    candidate is None
                    or candidate.state == "deleted"
                    or candidate.session_id != branch.session_id
                ):
                    continue
                if candidate.role in _DERIVED_SOURCE_ROLES:
                    pending.append(candidate.id)
                    continue
                rows = source_passages(session, candidate)
                if rows:
                    return candidate, rows
    source = session.get(Artifact, branch.source_checkpoint_artifact_id)
    if source is None:
        return None, []
    return source, source_passages(session, source)


def _media_payload(
    session: Session, branch: TranslationProjectBranch, artifact: Artifact
) -> dict[str, Any] | None:
    try:
        media = resolve_subtitle_media(session, branch.session_id, artifact)
    except ValueError:
        return None
    kind = classify_source(
        name=str(media.relative_path or ""),
        kind=str(media.kind or ""),
        mime_type=str(media.mime_type or ""),
    )
    if kind not in {"video", "audio"}:
        return None
    metadata = media.metadata_json or {}
    edit_revision_id = metadata.get("media_edit_revision_id")
    if not isinstance(edit_revision_id, str) or not edit_revision_id:
        edit_revision_id = (
            str(metadata.get("revision_id"))
            if media.role == "media_edit_media" and metadata.get("revision_id")
            else None
        )
    mime_type = (
        media.mime_type or media_type(str(media.relative_path or "")) or "application/octet-stream"
    )
    return {
        "artifact_id": media.id,
        "kind": kind,
        "mime_type": mime_type,
        "media_edit_revision_id": edit_revision_id,
    }


def read_passages(
    session: Session,
    branch: TranslationProjectBranch,
    project: TranslationProject,
    *,
    artifact_id: str | None = None,
    offset: int = 0,
    limit: int = 200,
) -> dict[str, Any]:
    """S2: one revision's passages with their English, paged."""
    artifacts = _translation_artifacts(session, branch)
    if artifact_id:
        artifact = next((item for item in artifacts if item.id == artifact_id), None)
        if artifact is None:
            raise KeyError(artifact_id)
    else:
        artifact = head_artifact(session, branch)
        if artifact is None:
            raise NoSelectedTranslation(branch.id)
    rows = source_passages(session, artifact)
    source_artifact, english_rows = _source_rows(session, branch, artifact)
    english_by_id = {str(row["id"]): row for row in english_rows}
    passages: list[dict[str, Any]] = []
    for ordinal, row in enumerate(rows):
        if not offset <= ordinal < offset + limit:
            continue
        text = str(row["text"])
        english = _english_text(row, english_by_id, english_rows)
        passages.append(
            {
                "id": str(row["id"]),
                "ordinal": ordinal,
                "start_ms": int(row["start_ms"]),
                "end_ms": int(row["end_ms"]),
                "text": text,
                "text_sha256": _sha(text),
                "source_text": english,
                "source_sha256": _sha(english) if english is not None else None,
                "speaker": str(row.get("speaker") or "") or None,
                "review_state": str(row.get("review_state") or "clear"),
                "review_note": str(row.get("review_note") or ""),
            }
        )
    return {
        "branch_id": branch.id,
        "session_id": branch.session_id,
        "project_id": project.id,
        "source_language": project.source_language,
        "target_language": branch.target_language,
        "head": _head_payload(session, artifact),
        "source": {
            "artifact_id": (
                source_artifact.id
                if source_artifact is not None
                else branch.source_checkpoint_artifact_id
            ),
            "content_hash": (
                source_artifact.content_hash
                if source_artifact is not None
                else branch.source_content_hash
            ),
        },
        "media": _media_payload(session, branch, artifact) if artifact is not None else None,
        "total": len(rows),
        "offset": offset,
        "limit": limit,
        "passages": passages,
    }


def list_revisions(
    session: Session,
    branch: TranslationProjectBranch,
    *,
    offset: int = 0,
    limit: int = 50,
) -> dict[str, Any]:
    """S4: the branch's translation revisions, newest first."""
    artifacts = _translation_artifacts(session, branch)
    selected = _selected_artifact(session, branch, artifacts)
    items = [
        {
            "artifact_id": artifact.id,
            "revision": (
                revision.revision_number if (revision := _revision_of(session, artifact)) else None
            ),
            "created_at": _iso(artifact.created_at),
            "selected": bool(selected is not None and artifact.id == selected.id),
            "attribution": (deepcopy(revision.attribution_json) if revision is not None else None),
        }
        for artifact in artifacts[offset : offset + limit]
    ]
    return {"items": items}


def _live_revision_number(session: Session, artifact: Artifact | None) -> int | None:
    if artifact is None:
        return None
    revision = _revision_of(session, artifact)
    return revision.revision_number if revision is not None else None


def plan_write(
    session: Session,
    branch: TranslationProjectBranch,
    body: Mapping[str, Any],
    settings_service,
) -> WritePlan:
    """Compute a sparse write against the live head, without writing.

    Raises :class:`PassageInvalid` for passages the sent body cannot name
    (unknown against the expected head, empty, or too long) and
    :class:`HeadMoved` when the write cannot land as sent.
    """
    artifacts = _translation_artifacts(session, branch)
    live = head_artifact(session, branch)
    expected_id = str(body["expected_head_artifact_id"])
    expected = next((item for item in artifacts if item.id == expected_id), None)
    expected_rows = source_passages(session, expected) if expected is not None else []
    expected_by_id = {str(row["id"]): row for row in expected_rows}

    sent: list[Mapping[str, Any]] = list(body["passages"])
    if live is None:
        # A branch without a live head refuses every passage as gone, and that
        # must win over passage validation: an expected revision that cannot
        # be read has no passage map to validate against, and a readable one
        # still names which of the sent passages are beyond recovery.
        raise HeadMoved(
            None,
            [
                {
                    "id": str(passage["id"]),
                    "reason": "gone",
                    "current_text": None,
                    "current_sha256": None,
                }
                for passage in sent
                if str(passage["id"]) in expected_by_id
            ],
        )

    invalid: list[dict[str, Any]] = []
    for passage in sent:
        passage_id = str(passage["id"])
        trimmed = str(passage["text"]).strip()
        if passage_id not in expected_by_id:
            invalid.append({"id": passage_id, "reason": "unknown_passage"})
        elif not trimmed:
            invalid.append({"id": passage_id, "reason": "empty"})
        elif len(trimmed) > MAX_PASSAGE_TEXT:
            invalid.append({"id": passage_id, "reason": "too_long"})
    if invalid:
        raise PassageInvalid(invalid)

    live_rows = source_passages(session, live) if live is not None else []
    live_by_id = {str(row["id"]): row for row in live_rows}
    live_revision = _live_revision_number(session, live)
    head_moved = (
        live is None
        or live.id != expected_id
        or live_revision != int(body["expected_head_revision"])
    )
    applied: list[str] = []
    applied_by_id: dict[str, Mapping[str, Any]] = {}
    conflicts: list[dict[str, Any]] = []
    changed = False
    for passage in sent:
        passage_id = str(passage["id"])
        trimmed = str(passage["text"]).strip()
        live_row = live_by_id.get(passage_id)
        expected_row = expected_by_id[passage_id]
        # Passage ids are positional and a cue save can renumber them, so
        # after a move the same id can name a different passage. Only a
        # live row still covering the expected window is the same passage;
        # anything else is gone, however alike its text may be.
        shifted = (
            head_moved
            and live_row is not None
            and (
                (int(live_row["start_ms"]), int(live_row["end_ms"]))
                != (int(expected_row["start_ms"]), int(expected_row["end_ms"]))
            )
        )
        if live_row is None or shifted:
            conflicts.append(
                {
                    "id": passage_id,
                    "reason": "gone",
                    "current_text": None,
                    "current_sha256": None,
                }
            )
        else:
            live_text = str(live_row["text"])
            review_changed = (
                passage.get("review_state") is not None
                and str(passage["review_state"]) != str(live_row.get("review_state") or "clear")
            ) or (
                passage.get("review_note") is not None
                and _normalized_note(passage["review_note"])
                != _normalized_note(live_row.get("review_note"))
            )
            hash_matches = _sha(live_text) == str(passage["expected_text_sha256"])
            # Equal text excuses a stale hash only for a true no-op. A write
            # that changes a review field must prove it read the live text, or
            # it would publish fields based on text it never saw.
            if hash_matches:
                applied.append(passage_id)
                applied_by_id[passage_id] = passage
                if live_text != trimmed or review_changed:
                    changed = True
            elif live_text == trimmed and not review_changed:
                applied.append(passage_id)
                applied_by_id[passage_id] = passage
            else:
                conflicts.append(
                    {
                        "id": passage_id,
                        "reason": "changed",
                        "current_text": live_text,
                        "current_sha256": _sha(live_text),
                    }
                )
    if head_moved and (str(body["rebase"]) == "none" or not applied):
        raise HeadMoved(_head_payload(session, live), conflicts)
    if not applied:
        raise HeadMoved(_head_payload(session, live), conflicts)

    _, composition_hash = settings_service.resolve_in_session(
        session, branch.session_id, sections=["subtitles"]
    )

    values: list[dict[str, Any]] = []
    for row in live_rows:
        passage_id = str(row["id"])
        passage = applied_by_id.get(passage_id)
        values.append(
            {
                "id": passage_id,
                "text": (str(passage["text"]).strip() if passage is not None else str(row["text"])),
                "speaker": str(row.get("speaker") or ""),
                "start_ms": int(row["start_ms"]),
                "end_ms": int(row["end_ms"]),
                "starts_new_turn": False,
                "review_state": (
                    str(passage["review_state"])
                    if passage is not None and passage.get("review_state") is not None
                    else str(row.get("review_state") or "clear")
                ),
                "review_note": (
                    str(passage["review_note"])
                    if passage is not None and passage.get("review_note") is not None
                    else str(row.get("review_note") or "")
                ),
                "deleted": False,
            }
        )
    return WritePlan(
        live_head=live,
        live_revision=live_revision,
        composition_hash=composition_hash,
        values=values,
        applied=applied,
        conflicts=conflicts,
        rebased_from=expected_id if head_moved else None,
        noop=bool(applied) and not changed,
    )


class _RetryWrite(Exception):
    """Internal: the head moved under us; re-plan once and retry."""


class BranchPassageWriter:
    """S3 orchestration over Pandrator's idempotency and review services."""

    def __init__(self, services: Any) -> None:
        self.services = services

    def _head_moved_error(
        self, authorize, branch_id: str, body: Mapping[str, Any], cause: Exception
    ) -> HeadMoved:
        with self.services.database.snapshot_session() as session:
            # The caller's live passage text may only be quoted to someone
            # who still has EDIT authority over it.
            authorize(session, ProjectAction.EDIT)
            branch, _project = resolve_branch(session, branch_id)
            try:
                fresh = plan_write(session, branch, body, self.services.workspace_settings)
            except HeadMoved as moved:
                return moved
            unmoved = (
                fresh.live_head is not None
                and fresh.live_head.id == str(body["expected_head_artifact_id"])
                and fresh.live_revision == int(body["expected_head_revision"])
            )
            if unmoved:
                # The head the caller wrote against is still the head, so the
                # failure was not a conflict: surface what actually broke
                # rather than asking them to refresh a head that never moved.
                if isinstance(cause, _RetryWrite):
                    raise RuntimeError("Subtitle revision changed.") from cause
                raise cause
            return HeadMoved(_head_payload(session, fresh.live_head), fresh.conflicts)

    def _replay(
        self,
        session: Session,
        *,
        principal: Principal,
        payload: dict[str, Any],
        key: str,
    ) -> tuple[dict[str, Any], int] | None:
        reservation = self.services.idempotency.replay_if_present(
            session,
            principal=principal,
            operation_id=WRITE_OPERATION_ID,
            idempotency_key=key,
            payload=payload,
        )
        if reservation is None or reservation.response is None:
            return None
        return reservation.response

    def write(
        self,
        *,
        principal: Principal,
        branch_id: str,
        body: Mapping[str, Any],
        idempotency_key: object,
        authorize,
    ) -> tuple[dict[str, Any], int, bool]:
        """Apply a sparse write; ``authorize(session, action)`` gates access.

        If another write lands between planning and publishing, the write
        is re-planned once against the fresh head and retried; a second
        failure answers from that fresh plan.
        """
        services = self.services
        key = services.idempotency.validate_key(idempotency_key)
        digest_payload = {
            "branch_id": branch_id,
            **{k: v for k, v in body.items() if k != "dry_run"},
        }
        attribution = attribution_from_principal(
            principal, on_behalf_of=body.get("on_behalf_of"), note=str(body.get("note") or "")
        )
        dry_run = bool(body.get("dry_run"))
        last_cause: Exception | None = None

        for _attempt in range(2):
            prepared: PreparedSubtitleReview | None = None
            published_paths: list[Path] = []
            try:
                with services.database.snapshot_session() as session:
                    authorize(session, ProjectAction.EDIT)
                    if not dry_run:
                        replayed = self._replay(
                            session,
                            principal=principal,
                            payload=digest_payload,
                            key=key,
                        )
                        if replayed is not None:
                            return replayed[0], replayed[1], True
                    branch, _project = resolve_branch(session, branch_id)
                    branch_session_id = branch.session_id
                    plan = plan_write(session, branch, body, services.workspace_settings)
                    assert plan.live_head is not None and plan.live_revision is not None

                    if plan.noop and dry_run:
                        return (
                            {
                                "head": _head_payload(session, plan.live_head),
                                "applied": plan.applied,
                                "conflicts": plan.conflicts,
                                "rebased_from": plan.rebased_from,
                            },
                            200,
                            False,
                        )

                    if plan.noop:
                        # A no-op is a real answer: reserve its key like any
                        # other write, so a retry replays it and another body
                        # for the same key is still refused.
                        with services.database.immediate_session() as session:
                            authorize(session, ProjectAction.EDIT)
                            reservation = services.idempotency.begin(
                                session,
                                principal=principal,
                                operation_id=WRITE_OPERATION_ID,
                                idempotency_key=key,
                                payload=digest_payload,
                            )
                            if reservation.response is not None:
                                result, status = reservation.response
                                return result, status, True
                            require_current_session_access(
                                session, branch_session_id, ProjectAction.EDIT
                            )
                            # A real write is guarded by the publication's
                            # expected hashes; a no-op writes nothing, so it
                            # checks the head itself. If another write landed
                            # between planning and this writer, roll the
                            # reservation back and re-plan once.
                            branch, _project = resolve_branch(session, branch_id)
                            live_head = head_artifact(session, branch)
                            if (
                                live_head is None
                                or live_head.id != plan.live_head.id
                                or _live_revision_number(session, live_head) != plan.live_revision
                            ):
                                raise _RetryWrite
                            response_payload = {
                                "head": _head_payload(session, live_head),
                                "applied": plan.applied,
                                "conflicts": plan.conflicts,
                                "rebased_from": plan.rebased_from,
                            }
                            services.idempotency.complete(
                                session,
                                reservation,
                                response=response_payload,
                                status_code=201,
                                resource_kind="translation_branch",
                                resource_id=branch_id,
                            )
                        return response_payload, 201, False

                    if dry_run:
                        try:
                            validated = services.subtitle_review.prepare_passage_review(
                                branch_session_id,
                                "translation",
                                plan.live_revision,
                                plan.values,
                                dry_run=True,
                                source_artifact_id=plan.live_head.id,
                                expected_source_hash=plan.live_head.content_hash or "",
                                expected_composition_hash=plan.composition_hash,
                                attribution=attribution,
                            )
                        except RuntimeError as error:
                            raise _RetryWrite from error
                        assert isinstance(validated, dict)
                        return (
                            {
                                "head": _head_payload(session, plan.live_head),
                                "applied": plan.applied,
                                "conflicts": plan.conflicts,
                                "rebased_from": plan.rebased_from,
                            },
                            200,
                            False,
                        )

                    try:
                        prepared = services.subtitle_review.prepare_passage_review(
                            branch_session_id,
                            "translation",
                            plan.live_revision,
                            plan.values,
                            source_artifact_id=plan.live_head.id,
                            expected_source_hash=plan.live_head.content_hash or "",
                            expected_composition_hash=plan.composition_hash,
                            attribution=attribution,
                        )
                    except RuntimeError as error:
                        raise _RetryWrite from error
                    assert isinstance(prepared, PreparedSubtitleReview)

                with services.database.immediate_session() as session:
                    authorize(session, ProjectAction.EDIT)
                    reservation = services.idempotency.begin(
                        session,
                        principal=principal,
                        operation_id=WRITE_OPERATION_ID,
                        idempotency_key=key,
                        payload=digest_payload,
                    )
                    if reservation.response is not None:
                        result, status = reservation.response
                        return result, status, True
                    require_current_session_access(session, branch_session_id, ProjectAction.EDIT)
                    # The publication guards the head's content, but not which
                    # revision is selected: a selection change after planning
                    # would publish from the wrong revision. Recheck it here
                    # and re-plan once, as the no-op write does.
                    branch, _project = resolve_branch(session, branch_id)
                    live_head = head_artifact(session, branch)
                    if (
                        live_head is None
                        or live_head.id != plan.live_head.id
                        or _live_revision_number(session, live_head) != plan.live_revision
                    ):
                        raise _RetryWrite
                    result = services.subtitle_review.publish_prepared_review_in_session(
                        session, prepared, published_paths
                    )
                    artifact = session.get(Artifact, str(result["artifact_id"]))
                    assert artifact is not None
                    response_payload = {
                        "head": _head_payload(session, artifact),
                        "applied": plan.applied,
                        "conflicts": plan.conflicts,
                        "rebased_from": plan.rebased_from,
                    }
                    services.idempotency.complete(
                        session,
                        reservation,
                        response=response_payload,
                        status_code=201,
                        resource_kind="translation_branch",
                        resource_id=branch_id,
                    )
                return response_payload, 201, False
            except (IdempotencyConflict, IdempotencyInProgress):
                cleanup_review_publications(published_paths)
                raise
            except _RetryWrite as retry:
                cleanup_review_publications(published_paths)
                cause = retry.__cause__
                last_cause = cause if isinstance(cause, Exception) else retry
                continue
            except RuntimeError as error:
                cleanup_review_publications(published_paths)
                last_cause = error
                continue
            except BaseException:
                cleanup_review_publications(published_paths)
                raise
            finally:
                if prepared is not None:
                    prepared.cleanup()

        raise self._head_moved_error(
            authorize,
            branch_id,
            body,
            last_cause or RuntimeError("Subtitle revision changed."),
        )
