"""Own subtitle review publication, transaction completion and retry identity."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..access.contracts import ProjectAction
from ..access.current_session_policy import require_current_session_access
from ..accounts.auth import Principal
from ..db.database import Database
from ..http.idempotency import IdempotencyService
from ..http.schemas import (
    SubtitleLayoutRequest,
    SubtitlePassageReviewRequest,
    SubtitleReviewRequest,
    SubtitleRowsRequest,
)
from .subtitle_attribution import attribution_from_principal
from .subtitle_review import (
    SubtitleReviewService,
    cleanup_review_publications,
)
from .subtitle_rows import prepare_layout, prepare_rows
from .subtitle_translation_import import (
    prepare_translation_import,
    publish_translation_import,
)


@dataclass(frozen=True, slots=True)
class SubtitleMutationResult:
    payload: dict[str, Any]
    status_code: int = 201
    replayed: bool = False


class SubtitleReviewMutationService:
    """Prepare outside the writer; keep publication and retry identity atomic."""

    def __init__(
        self,
        database: Database,
        idempotency: IdempotencyService,
        review: SubtitleReviewService,
    ):
        self.database = database
        self.idempotency = idempotency
        self.review = review

    def save_review(
        self,
        session_id: str,
        stage: str,
        payload: SubtitleReviewRequest,
        *,
        principal: Principal,
        idempotency_key: str | None,
    ) -> SubtitleMutationResult:
        request_payload = {
            "session_id": session_id,
            "stage": stage,
            **payload.model_dump(mode="json", exclude={"dry_run"}),
        }
        # Absent from older requests, whose stored retry hashes must still match.
        if not request_payload["replace_document"]:
            del request_payload["replace_document"]
        elif (
            payload.source_artifact_id is not None or payload.translation_of_artifact_id is not None
        ):
            raise ValueError(
                "replace_document is for captions from a file, without "
                "source_artifact_id or translation_of_artifact_id."
            )
        if request_payload["translation_of_artifact_id"] is None:
            del request_payload["translation_of_artifact_id"]
        else:
            if stage != "translation" or payload.source_artifact_id is not None:
                raise ValueError(
                    "translation_of_artifact_id is for importing into the translation "
                    "stage, without source_artifact_id."
                )
            source_id = str(payload.translation_of_artifact_id)
            return self._save(
                operation_id="saveSubtitleReview",
                principal=principal,
                idempotency_key=idempotency_key,
                request_payload=request_payload,
                dry_run=payload.dry_run,
                prepare=lambda: prepare_translation_import(
                    self.review,
                    session_id,
                    [item.model_dump() for item in payload.segments],
                    expected_revision=payload.expected_revision,
                    source_artifact_id=source_id,
                    dry_run=payload.dry_run,
                    attribution=attribution_from_principal(principal),
                ),
                publish=lambda session, prepared, paths: publish_translation_import(
                    self.review, session, prepared, paths
                ),
            )
        return self._save(
            operation_id="saveSubtitleReview",
            principal=principal,
            idempotency_key=idempotency_key,
            request_payload=request_payload,
            dry_run=payload.dry_run,
            prepare=lambda: self.review.prepare_review(
                session_id,
                stage,
                payload.expected_revision,
                [item.model_dump() for item in payload.segments],
                dry_run=payload.dry_run,
                source_artifact_id=payload.source_artifact_id,
                expected_source_hash=payload.expected_source_hash,
                attribution=attribution_from_principal(principal),
                replace_document=payload.replace_document,
            ),
        )

    def save_passage_review(
        self,
        session_id: str,
        stage: str,
        payload: SubtitlePassageReviewRequest,
        *,
        principal: Principal,
        idempotency_key: str | None,
    ) -> SubtitleMutationResult:
        return self._save(
            operation_id="saveSubtitlePassageReview",
            principal=principal,
            idempotency_key=idempotency_key,
            request_payload={
                "session_id": session_id,
                "stage": stage,
                **payload.model_dump(mode="json", exclude={"dry_run"}),
            },
            dry_run=payload.dry_run,
            prepare=lambda: self.review.prepare_passage_review(
                session_id,
                stage,
                payload.expected_revision,
                [item.model_dump() for item in payload.passages],
                dry_run=payload.dry_run,
                source_artifact_id=payload.source_artifact_id,
                expected_source_hash=payload.expected_source_hash,
                expected_composition_hash=payload.expected_composition_hash,
                attribution=attribution_from_principal(principal),
            ),
        )

    def save_rows(
        self,
        session_id: str,
        stage: str,
        payload: SubtitleRowsRequest,
        *,
        principal: Principal,
        idempotency_key: str | None,
    ) -> SubtitleMutationResult:
        return self._save(
            operation_id="saveSubtitleRows",
            principal=principal,
            idempotency_key=idempotency_key,
            request_payload={
                "session_id": session_id,
                "stage": stage,
                **payload.model_dump(mode="json", exclude={"dry_run"}),
            },
            dry_run=payload.dry_run,
            prepare=lambda: prepare_rows(
                self.review,
                session_id,
                stage,
                payload.expected_revision,
                [item.model_dump() for item in payload.rows],
                source_artifact_id=payload.source_artifact_id,
                expected_source_hash=payload.expected_source_hash,
                break_long_lines=payload.break_long_lines,
                dry_run=payload.dry_run,
                attribution=attribution_from_principal(principal),
            ),
        )

    def lay_out_again(
        self,
        session_id: str,
        stage: str,
        payload: SubtitleLayoutRequest,
        *,
        principal: Principal,
        idempotency_key: str | None,
    ) -> SubtitleMutationResult:
        return self._save(
            operation_id="laySubtitlesOutAgain",
            principal=principal,
            idempotency_key=idempotency_key,
            request_payload={
                "session_id": session_id,
                "stage": stage,
                **payload.model_dump(mode="json", exclude={"dry_run"}),
            },
            dry_run=payload.dry_run,
            prepare=lambda: prepare_layout(
                self.review,
                session_id,
                stage,
                payload.expected_revision,
                source_artifact_id=payload.source_artifact_id,
                expected_source_hash=payload.expected_source_hash,
                expected_composition_hash=payload.expected_composition_hash,
                dry_run=payload.dry_run,
                attribution=attribution_from_principal(principal),
            ),
        )

    def _completed_replay(
        self,
        *,
        session_id: str,
        operation_id: str,
        principal: Principal,
        idempotency_key: str,
        request_payload: dict[str, Any],
    ) -> SubtitleMutationResult | None:
        with self.database.snapshot_session() as session:
            require_current_session_access(session, session_id, ProjectAction.EDIT)
            reservation = self.idempotency.replay_if_present(
                session,
                principal=principal,
                operation_id=operation_id,
                idempotency_key=idempotency_key,
                payload=request_payload,
            )
            if reservation is not None and reservation.response is not None:
                result, status_code = reservation.response
                return SubtitleMutationResult(result, status_code, replayed=True)
        return None

    def _save(
        self,
        *,
        operation_id: str,
        principal: Principal,
        idempotency_key: str | None,
        request_payload: dict[str, Any],
        dry_run: bool,
        prepare: Callable[[], Any],
        publish: Callable[[Any, Any, list[Path]], dict[str, Any]] | None = None,
    ) -> SubtitleMutationResult:
        session_id = str(request_payload["session_id"])
        if not dry_run and idempotency_key is not None:
            replayed = self._completed_replay(
                session_id=session_id,
                operation_id=operation_id,
                principal=principal,
                idempotency_key=idempotency_key,
                request_payload=request_payload,
            )
            if replayed is not None:
                return replayed
        try:
            prepared = prepare()
        except RuntimeError:
            if not dry_run and idempotency_key is not None:
                replayed = self._completed_replay(
                    session_id=session_id,
                    operation_id=operation_id,
                    principal=principal,
                    idempotency_key=idempotency_key,
                    request_payload=request_payload,
                )
                if replayed is not None:
                    return replayed
            raise
        if isinstance(prepared, dict):
            return SubtitleMutationResult(prepared, status_code=200)
        published_paths: list[Path] = []
        try:
            with self.database.immediate_session() as session:
                require_current_session_access(session, session_id, ProjectAction.EDIT)
                reservation = (
                    self.idempotency.begin(
                        session,
                        principal=principal,
                        operation_id=operation_id,
                        idempotency_key=idempotency_key,
                        payload=request_payload,
                    )
                    if idempotency_key is not None
                    else None
                )
                if reservation is not None and reservation.response is not None:
                    result, status_code = reservation.response
                    return SubtitleMutationResult(result, status_code, replayed=True)
                result = (publish or self.review.publish_prepared_review_in_session)(
                    session, prepared, published_paths
                )
                if reservation is not None:
                    self.idempotency.complete(
                        session,
                        reservation,
                        response=result,
                        status_code=201,
                        resource_kind="subtitle_document",
                        resource_id=str(result["document_id"]),
                    )
            return SubtitleMutationResult(result)
        except BaseException:
            cleanup_review_publications(published_paths)
            raise
        finally:
            prepared.cleanup()
