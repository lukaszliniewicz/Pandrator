"""Passive external subtitle correction and translation dispatch."""

from __future__ import annotations

import hashlib
import json
import secrets
from collections.abc import Callable, Sequence
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from sqlalchemy import case, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from pandrator.logic.dubbing.correction_splits import split_boundaries
from pandrator.logic.dubbing.llm_correction import (
    apply_correction_operations,
    build_correction_task_instructions,
    parse_correction_operations,
    validate_correction_operations,
)
from pandrator.logic.dubbing.llm_translation import (
    build_translation_task_instructions,
    merge_glossaries,
    parse_translation_items_details,
    parse_translation_passage_items_details,
    parse_translation_passage_response_details,
    parse_translation_response_details,
)
from pandrator.logic.dubbing.models import SubtitleSegment
from pandrator.logic.dubbing.settings import normalize_correction_style
from pandrator.logic.dubbing.srt_utils import (
    compose_srt,
    create_translation_blocks,
    normalize_timing_context_mode,
    subtitle_boundary_cue,
    subtitle_task_cue,
)
from pandrator.logic.dubbing.subtitle_integrity import (
    first_differing_cue,
    subtitle_text_integrity,
)
from pandrator.logic.dubbing.subtitle_projection import project_subtitle_display

from .access.contracts import ProjectAction
from .access.current_session_policy import require_current_session_access
from .artifact_lineage import artifact_ancestor_ids
from .artifact_selection import ROLE_TO_STAGE
from .artifacts import ArtifactService, PreparedArtifactRegistration, sha256_file
from .database import Database, is_sqlite_busy
from .dispatch_context import (
    context_capsule_for_wave,
    execution_policy,
    normalize_context_capsule,
    normalize_context_delta,
    store_context_delta,
    wave_bounds,
)
from .export_subtitles import subtitle_export_diagnostics
from .filler_check import filler_check
from .logical_passages import (
    attach_passages,
    load_timing_reference,
    map_output_passages,
    passage_srt,
    pin_raw_source_passages,
    same_timing_language,
    source_passages,
)
from .models import (
    Artifact,
    DispatchBatch,
    DispatchRun,
    Document,
    DocumentRevision,
    MediaEditPlan,
    MediaEditPlanRevision,
    Provider,
    ProviderModel,
    Segment,
    SegmentLineage,
    SessionRecord,
    SessionStageSelection,
    SubtitleEvidence,
    utcnow,
)
from .provider_identity import provider_namespace
from .review_holds import require_no_live_review_holds
from .settings_policy import adapt_runtime_settings
from .subtitle_evidence import evidence_route_catalog, evidence_stt_routes
from .temporal_overlap import overlap_indexes
from .workflow_fingerprints import dispatch_settings_fingerprint
from .workspace_settings import WorkspaceSettingsService

TERMINAL_DISPATCH_RUN_STATUSES = frozenset(
    {"completed", "failed", "cancelled", "superseded"}
)


class DispatchError(RuntimeError):
    """A bounded, API-safe failure from the dispatch state machine."""

    def __init__(
        self,
        code: str,
        message: str,
        status: int = 409,
        *,
        retryable: bool = False,
        details: Any = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status = int(status)
        self.retryable = bool(retryable)
        self.details = details


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _canonical_hash(value: Any) -> str:
    payload = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _response_hash(value: Any) -> str:
    if isinstance(value, str):
        return hashlib.sha256(value.encode("utf-8")).hexdigest()
    return _canonical_hash(value)


def _segment_hash(items: list[dict[str, Any]]) -> str:
    return _canonical_hash(
        [
            {
                "start_ms": int(item["start_ms"]),
                "end_ms": int(item["end_ms"]),
                "text": str(item["text"]),
                "speaker": item.get("speaker") or None,
                "review_state": item.get("review_state") or "clear",
                "review_note": item.get("review_note") or "",
                "evidence_ids": list(item.get("evidence_ids") or []),
                "uncertain_source_cue_ids": list(item.get("uncertain_source_cue_ids") or []),
            }
            for item in items
        ]
    )


class _TextRefused(ValueError):
    """Text that cannot become subtitles, and the rows it is in."""

    def __init__(self, code: str, message: str, rows: list[int]) -> None:
        super().__init__(message)
        self.code = code
        self.rows = rows


class _BatchReopened(DispatchError):
    """The last step refused text of these batches, so they are open again."""

    def __init__(self, code: str, message: str, batches: list[DispatchBatch]) -> None:
        super().__init__(code, message, 422)
        self.outputs = {batch.id: batch.output_hash for batch in batches}


def _values_srt(values: list[dict[str, Any]]) -> str:
    return compose_srt(
        [
            SubtitleSegment(
                index=ordinal + 1,
                start_ms=int(item["start_ms"]),
                end_ms=int(item["end_ms"]),
                text=str(item["text"]),
                speaker=str(item.get("speaker") or ""),
            )
            for ordinal, item in enumerate(values)
        ]
    )


def _display_integrity(
    rows: list[dict[str, Any]], shown: list[dict[str, Any]]
) -> dict[str, bool | str]:
    """Compare the text of accepted rows with the subtitles made from them.

    A long row is split around what another person says meanwhile, which changes
    the order of the subtitles and not the text. So the text may also match per
    speaker, or, where speakers are unknown, per row. ``_row`` names the row of
    each subtitle; only rows of a known speaker exchange words.
    """

    def speaker(item: dict[str, Any]) -> tuple[str, str, int]:
        return str(item.get("turn_id") or ""), str(item.get("speaker") or ""), int(item["start_ms"])

    by_row = sorted(shown, key=lambda item: int(item["_row"]))
    results = (
        subtitle_text_integrity(passage_srt(source), _values_srt(final))
        for source, final in (
            (rows, shown),
            (sorted(rows, key=speaker), sorted(shown, key=speaker)),
            (rows, by_row),
        )
    )
    first = next(results)
    return first if first["matches"] else next((one for one in results if one["matches"]), first)


def _finalize_dispatch_values(
    values: list[dict[str, Any]], settings: dict[str, Any],
    *, timing_words: list[dict[str, Any]] | None = None,
    match_source_words: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, bool | str]]:
    """Fit the text into subtitles without changing it, or name what does not fit."""

    def fit(
        rows: list[dict[str, Any]], **timing: Any
    ) -> tuple[list[dict[str, Any]], dict[str, bool | str]]:
        tagged = [{**row, "_row": index} for index, row in enumerate(rows)]
        shown = project_subtitle_display(tagged, settings, **timing)
        integrity = _display_integrity(rows, shown)
        if not integrity["matches"]:
            by_row = sorted(shown, key=lambda item: int(item["_row"]))
            cue = first_differing_cue(passage_srt(rows), _values_srt(by_row))
            raise _TextRefused(
                "subtitle_text_changed",
                "The text changes when it is laid out as subtitles.",
                [] if cue is None else list(range(max(0, cue - 1), cue + 1)),
            )
        for row in shown:
            del row["_row"]
        return shown, integrity

    def refused(row: dict[str, Any]) -> bool:
        try:
            fit([row])
        except ValueError:
            return True
        return False

    try:
        return fit(values, timing_words=timing_words, match_source_words=match_source_words)
    except ValueError as error:
        # Without a row that fails alone, it is the seam at the first difference.
        rows = [index for index, row in enumerate(values) if refused(row)]
        if isinstance(error, _TextRefused):
            raise _TextRefused(error.code, str(error), rows or error.rows) from error
        raise _TextRefused("subtitle_timing_capacity", str(error), rows) from error


def _with_turns(
    values: list[dict[str, Any]], block: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Give one batch's rows the turns that the finished text will have."""
    passages = {int(item["index"]): item.get("_passage") or {} for item in block}
    turn = previous = ""
    result = []
    for ordinal, item in enumerate(values):
        ids = item.get("source_cue_ids") or []
        source_turn = str(passages.get(int(ids[0]), {}).get("turn_id") or "") if ids else ""
        if source_turn and source_turn != previous:
            turn = source_turn
        previous = source_turn
        if item.get("starts_new_turn"):
            turn = f"new-{ordinal}"
        result.append({**item, "turn_id": turn} if turn else item)
    return result


def _name_rows(values: list[dict[str, Any]], rows: list[int]) -> str:
    named = []
    for row in rows[:5]:
        ids = values[row].get("source_cue_ids") or []
        cue = f"cue {'+'.join(str(value) for value in ids)}" if ids else "a cue"
        named.append(f"{cue} {str(values[row]['text'])[:80]!r}")
    more = len(rows) - len(named)
    return ", ".join(named) + (f" and {more} more" if more > 0 else "")


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _lease_is_active(value: datetime | None, now: datetime) -> bool:
    expires_at = _aware(value)
    return expires_at is not None and expires_at > now


def _lease_is_expired(value: datetime | None, now: datetime) -> bool:
    expires_at = _aware(value)
    return expires_at is not None and expires_at <= now



@dataclass(frozen=True)
class _MaterializationSnapshot:
    run: Any
    source: Any
    revision: Any
    batches: list[Any]
    source_segments: list[Any]
    timing_words: list[dict[str, Any]]
    split_words: list[dict[str, Any]]
    timing_reference: dict[str, Any] | None
    witness: dict[str, Any]


@dataclass(frozen=True)
class _PreparedMaterialization:
    snapshot: _MaterializationSnapshot
    destination: Path
    registration: PreparedArtifactRegistration
    values: list[dict[str, Any]]
    logical_values: list[dict[str, Any]] | None
    content_hash: str
    parent_indexes: list[list[int]]
    metadata: dict[str, Any]
    source_stat: tuple[int, int, int, int]


def _plain_row(row: Any) -> Any:
    return SimpleNamespace(**{
        column.key: deepcopy(getattr(row, column.key))
        for column in row.__table__.columns
    })


def _stat_witness(path: Path) -> tuple[int, int, int, int]:
    try:
        stat = path.stat()
    except OSError as error:
        raise DispatchError("source_changed", "The pinned source content is no longer available.", 409) from error
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


class DispatchRunService:
    """Persistence and validation for externally processed subtitle blocks."""

    def __init__(
        self,
        database: Database,
        artifacts: ArtifactService,
        session_dir_resolver,
    ) -> None:
        self.database = database
        self.artifacts = artifacts
        self.session_dir_resolver = session_dir_resolver

    @staticmethod
    def _context_count(settings: dict[str, Any], key: str, default: int) -> int:
        raw = settings.get(key)
        try:
            return max(0, min(20, int(default if raw is None else raw)))
        except (TypeError, ValueError):
            return default

    def _with_split_evidence(self, session: Session, run: DispatchRun, block: list[dict[str, Any]], ids: set[int]) -> list[dict[str, Any]]:
        source = session.get(Artifact, run.source_artifact_id)
        if source is None or source.content_hash != run.source_content_hash:
            raise DispatchError("source_changed", "The pinned source no longer matches this run.", 409)
        words, reference = load_timing_reference(session, source)
        if not same_timing_language(run.source_language, (reference or {}).get("language")):
            words = []
        return [
            {**item, "_passage": {**item["_passage"], "split_boundaries": split_boundaries(
                item["_passage"], words, str((reference or {}).get("revision_id") or run.source_revision_id),
            )}}
            if int(item["index"]) in ids and item.get("_passage") else item
            for item in block
        ]

    def inspect_split_boundaries_in_session(self, session: Session, *, batch_id: str, lease_token: str, cue_id: int, offset: int = 0, limit: int = 30) -> dict[str, Any]:
        batch = session.get(DispatchBatch, batch_id)
        if batch is None:
            raise DispatchError("not_found", "Dispatch batch not found.", 404)
        if batch.status != "leased" or batch.lease_token != lease_token:
            raise DispatchError("lease_conflict", "The lease token is not current.", 409)
        if not _lease_is_active(batch.lease_expires_at, utcnow()):
            raise DispatchError("lease_expired", "The dispatch lease has expired.", 409)
        run = session.get(DispatchRun, batch.dispatch_run_id)
        if run is None or run.kind != "correction":
            raise DispatchError("split_unavailable", "Split inspection requires a correction batch.", 422)
        block = list(batch.input_json or [])
        if cue_id not in {int(item["index"]) for item in block}:
            raise DispatchError("invalid_cue_id", "Only actionable passages from this batch can be inspected.", 422)
        block = self._with_split_evidence(session, run, block, {cue_id})
        item = next(item for item in block if int(item["index"]) == cue_id)
        boundaries = (item.get("_passage") or {}).get("split_boundaries", [])
        return {"batch_id": batch_id, "cue_id": cue_id, "source_revision_id": run.source_revision_id,
                "status": "available" if boundaries else "unavailable",
                "reason": None if boundaries else "Complete matching source-word timing is unavailable; no split timings are guessed.",
                "total": len(boundaries), "offset": offset,
                "boundaries": boundaries[offset:offset + limit],
                "next_offset": offset + limit if offset + limit < len(boundaries) else None}

    @staticmethod
    def _run_payload(run: DispatchRun) -> dict[str, Any]:
        settings = dict(run.settings_json or {})
        execution_mode, max_parallel_batches = execution_policy(settings)
        timing_context_mode = normalize_timing_context_mode(
            settings.get("timing_context_mode"),
            legacy_enabled=settings.get("include_timing_context"),
        )
        return {
            "id": run.id,
            "session_id": run.session_id,
            "kind": run.kind,
            "output_role": run.output_role,
            "source_artifact_id": run.source_artifact_id,
            "source_revision_id": run.source_revision_id,
            "source_state": run.source_state,
            "source_content_hash": run.source_content_hash,
            "source_language": run.source_language,
            "target_language": run.target_language,
            "execution_mode": execution_mode,
            "max_parallel_batches": max_parallel_batches,
            "char_limit": int(settings.get("char_limit") or 6000),
            "max_segments_per_batch": int(settings.get("max_segments_per_batch") or 40),
            "no_remove_subtitles": bool(settings.get("no_remove_subtitles")),
            "correction_style": normalize_correction_style(
                settings.get("correction_style")
            ),
            "context_before": DispatchRunService._context_count(
                settings, "context_before", 8
            ),
            "context_after": DispatchRunService._context_count(
                settings, "context_after", 2
            ),
            "timing_context_mode": timing_context_mode,
            "substantial_gap_ms": int(
                2000
                if settings.get("substantial_gap_ms") is None
                else settings["substantial_gap_ms"]
            ),
            "status": run.status,
            "batch_count": run.batch_count,
            "total_batches": run.batch_count,
            "completed_batch_count": run.completed_batch_count,
            "accepted_batch_count": run.completed_batch_count,
            "remaining_batch_count": max(
                0, run.batch_count - run.completed_batch_count
            ),
            "result_artifact_id": run.result_artifact_id,
            "final_artifact_id": run.result_artifact_id,
            "result_revision_id": run.result_revision_id,
            "error_code": run.error_code,
            "error_message": run.error_message,
            "created_at": run.created_at.isoformat(),
            "updated_at": run.updated_at.isoformat(),
        }

    @classmethod
    def _run_detail_payload(
        cls,
        run: DispatchRun,
        batches: list[DispatchBatch],
    ) -> dict[str, Any]:
        payload = cls._run_payload(run)
        payload["batches"] = [
            {
                "id": batch.id,
                "batch_ordinal": batch.ordinal + 1,
                "status": batch.status,
                "lease_expires_at": _iso(batch.lease_expires_at),
                "accepted_at": _iso(batch.accepted_at),
            }
            for batch in batches
        ]
        return payload

    def list_runs(
        self,
        session_id: str,
        *,
        limit: int = 50,
        db_session: Session | None = None,
    ) -> list[dict[str, Any]]:
        if db_session is not None:
            require_current_session_access(db_session, session_id, ProjectAction.READ)
            runs = list(
                db_session.scalars(
                    select(DispatchRun)
                    .where(DispatchRun.session_id == session_id)
                    .order_by(DispatchRun.created_at.desc(), DispatchRun.id.desc())
                    .limit(max(1, min(int(limit), 100)))
                ).all()
            )
            return [self._run_payload(run) for run in runs]
        with self.database.session() as session:
            return self.list_runs(session_id, limit=limit, db_session=session)

    def get(self, run_id: str, *, db_session: Session | None = None) -> dict[str, Any]:
        if db_session is not None:
            header = db_session.execute(
                select(DispatchRun.id, DispatchRun.session_id).where(DispatchRun.id == run_id)
            ).one_or_none()
            if header is None:
                raise DispatchError("not_found", "Dispatch run not found.", 404)
            require_current_session_access(db_session, header.session_id, ProjectAction.READ)
            run = db_session.get(DispatchRun, header.id)
            if run is None:
                raise DispatchError("not_found", "Dispatch run not found.", 404)
            batches = list(
                db_session.scalars(
                    select(DispatchBatch)
                    .where(DispatchBatch.dispatch_run_id == run.id)
                    .order_by(DispatchBatch.ordinal)
                ).all()
            )
            return self._with_filler_check(
                db_session, run, self._run_detail_payload(run, batches)
            )
        with self.database.session() as session:
            return self.get(run_id, db_session=session)

    @staticmethod
    def _with_filler_check(
        session: Session, run: DispatchRun, payload: dict[str, Any]
    ) -> dict[str, Any]:
        """Attach the stored post-correction filler scan, when the run has one."""

        if run.kind != "correction" or not run.result_artifact_id:
            return payload
        artifact = session.get(Artifact, run.result_artifact_id)
        if artifact is None:
            return payload
        check = (artifact.metadata_json or {}).get("filler_check")
        if isinstance(check, dict):
            payload["filler_check"] = dict(check)
        return payload

    def terminate_in_session(
        self,
        session: Session,
        *,
        run_id: str,
        expected_status: str,
        action: str,
        reason: str,
        replacement_run_id: str | None = None,
    ) -> dict[str, Any]:
        """Cancel or supersede an open run without discarding accepted batches."""
        run = session.get(DispatchRun, run_id)
        if run is None:
            raise DispatchError("not_found", "Dispatch run not found.", 404)
        if not isinstance(expected_status, str) or not expected_status.strip():
            raise DispatchError(
                "invalid_expected_status",
                "Expected status must be a nonblank dispatch run status.",
                422,
            )
        if not isinstance(action, str) or action not in {"cancelled", "superseded"}:
            raise DispatchError(
                "invalid_termination_action",
                "Termination action must be cancelled or superseded.",
                422,
            )
        if not isinstance(reason, str) or not reason.strip():
            raise DispatchError(
                "termination_reason_required",
                "A nonblank reason is required to terminate a dispatch run.",
                422,
            )
        if replacement_run_id is not None:
            if not isinstance(replacement_run_id, str) or not replacement_run_id.strip():
                raise DispatchError(
                    "invalid_replacement_run",
                    "Replacement run ID must be a nonblank string.",
                    422,
                )
            replacement_run_id = replacement_run_id.strip()
        if action == "superseded" and replacement_run_id is None:
            raise DispatchError(
                "replacement_run_required",
                "Supersession requires a replacement dispatch run.",
                422,
            )
        if action == "cancelled" and replacement_run_id is not None:
            raise DispatchError(
                "unexpected_replacement_run",
                "A replacement run is only valid for supersession.",
                422,
            )

        if run.status != expected_status:
            raise DispatchError(
                "run_status_conflict",
                "Dispatch run status changed before termination.",
                409,
                details={
                    "expected_status": expected_status,
                    "actual_status": run.status,
                },
            )
        if run.status in TERMINAL_DISPATCH_RUN_STATUSES:
            raise DispatchError(
                "run_terminal",
                "A terminal dispatch run cannot be terminated again.",
                409,
            )

        replacement = None
        if replacement_run_id is not None:
            replacement = session.get(DispatchRun, replacement_run_id)
            if (
                replacement is None
                or replacement.id == run.id
                or replacement.session_id != run.session_id
                or replacement.kind != run.kind
                or replacement.source_revision_id != run.source_revision_id
                or (
                    replacement.status in TERMINAL_DISPATCH_RUN_STATUSES
                    and replacement.status != "completed"
                )
            ):
                raise DispatchError(
                    "replacement_run_conflict",
                    "Replacement must be another usable run for the same session, kind, and source revision.",
                    409,
                    details={"replacement_run_id": replacement_run_id},
                )

        now = utcnow()
        batches = list(
            session.scalars(
                select(DispatchBatch).where(
                    DispatchBatch.dispatch_run_id == run.id
                )
            ).all()
        )
        for batch in batches:
            if batch.status == "completed":
                continue
            batch.status = action
            batch.lease_token = None
            batch.lease_expires_at = None
            batch.updated_at = now

        run.status = action
        run.error_code = action
        run.error_message = reason.strip()
        run.updated_at = now
        session.flush()
        result = self._run_payload(run)
        result["termination"] = {
            "action": action,
            "reason": reason.strip(),
            "replacement_run_id": replacement.id if replacement is not None else None,
        }
        return result

    @staticmethod
    def _validate_kind(value: object) -> str:
        kind = str(value or "").strip().lower()
        if kind not in {"correction", "translation"}:
            raise DispatchError(
                "invalid_kind",
                "Dispatch kind must be correction or translation.",
                422,
            )
        return kind

    @staticmethod
    def _normalize_language(value: object, *, fallback: str = "") -> str:
        return str(value or fallback or "").strip()

    def _load_source(
        self,
        session: Session,
        *,
        session_id: str,
        kind: str,
        source_artifact_id: str | None,
    ) -> tuple[Artifact, DocumentRevision, list[Segment], Path]:
        allowed_roles = (
            ("media_edit_subtitles", "transcription", "translation")
            if kind == "correction"
            else (
                "correction",
                "media_edit_subtitles",
                "transcription",
            )
        )
        if source_artifact_id:
            # A deliberate follow-up pass may refine an already corrected
            # artifact. Keep automatic source selection on its existing path.
            if kind == "correction":
                allowed_roles = (*allowed_roles, "correction")
            artifact = session.get(Artifact, source_artifact_id)
            if artifact is None:
                raise DispatchError("not_found", "Source artifact not found.", 404)
            if artifact.session_id != session_id:
                raise DispatchError(
                    "source_session_mismatch",
                    "Source artifact belongs to a different session.",
                    409,
                )
            if artifact.role not in allowed_roles:
                raise DispatchError(
                    "ineligible_source",
                    "The selected source artifact is not eligible for this dispatch.",
                    422,
                )
        else:
            artifact = session.scalar(
                select(Artifact)
                .where(
                    Artifact.session_id == session_id,
                    Artifact.role.in_(allowed_roles),
                    Artifact.state == "current",
                )
                .order_by(
                    case(
                        {
                            "correction": 0,
                            "media_edit_subtitles": 1,
                            "transcription": 2,
                        }
                        if kind == "translation"
                        else {
                            "media_edit_subtitles": 0,
                            "transcription": 1,
                            "translation": 2,
                        },
                        value=Artifact.role,
                        else_=2,
                    ),
                    Artifact.created_at.desc(),
                    Artifact.id.desc(),
                )
            )
            if artifact is None:
                raise DispatchError(
                    "source_not_found",
                    "No current eligible subtitle source was found.",
                    422,
                )
        if artifact.state == "deleted":
            raise DispatchError(
                "source_deleted", "The source artifact was deleted.", 409
            )
        revision_id = str((artifact.metadata_json or {}).get("revision_id") or "")
        if not revision_id:
            raise DispatchError(
                "source_unmaterialized",
                "The source artifact has no exact subtitle revision metadata.",
                422,
            )
        revision = session.get(DocumentRevision, revision_id)
        if revision is None:
            raise DispatchError(
                "source_revision_missing", "Source revision not found.", 409
            )
        document = session.get(Document, revision.document_id)
        if document is None or document.session_id != session_id:
            raise DispatchError(
                "source_revision_mismatch",
                "Source revision belongs to a different session.",
                409,
            )
        if document.stage != artifact.role:
            raise DispatchError(
                "source_revision_mismatch",
                "Source artifact and revision stages do not match.",
                409,
            )
        segments = list(
            session.scalars(
                select(Segment)
                .where(Segment.revision_id == revision.id)
                .order_by(Segment.ordinal, Segment.id)
            ).all()
        )
        if not segments or any(
            item.start_ms is None
            or item.end_ms is None
            or item.end_ms <= item.start_ms
            or not str(item.text or "").strip()
            for item in segments
        ):
            raise DispatchError(
                "source_segments_invalid",
                "The source revision must contain ordered timed subtitle segments.",
                422,
            )
        if not artifact.content_hash:
            raise DispatchError(
                "source_hash_missing",
                "The source artifact has no content hash.",
                409,
            )
        try:
            path = self.artifacts.paths.managed_path(artifact.relative_path)
            actual_hash = sha256_file(path)
        except (OSError, ValueError) as error:
            raise DispatchError(
                "source_unavailable",
                "The source artifact content is unavailable.",
                409,
                retryable=True,
            ) from error
        if actual_hash != artifact.content_hash:
            raise DispatchError(
                "source_changed",
                "The source artifact content no longer matches its stored hash.",
                409,
            )
        return artifact, revision, segments, path

    @staticmethod
    def _subtitle_records(segments: list[Segment]) -> tuple[str, dict[int, str]]:
        values = [
            SubtitleSegment(
                index=segment.ordinal + 1,
                start_ms=int(segment.start_ms or 0),
                end_ms=int(segment.end_ms or 0),
                text=str(segment.text),
                speaker=str(segment.speaker or ""),
            )
            for segment in segments
        ]
        return compose_srt(values), {
            segment.ordinal + 1: str(segment.speaker or "")
            for segment in segments
            if str(segment.speaker or "").strip()
        }

    @staticmethod
    def _review_metadata(item: Any) -> dict[str, Any]:
        metadata = item if isinstance(item, dict) else {}
        return {
            "review_state": str(metadata.get("review_state") or "clear"),
            "review_note": str(metadata.get("review_note") or ""),
            "evidence_ids": list(metadata.get("evidence_ids") or []),
            "uncertain_source_cue_ids": list(
                metadata.get("uncertain_source_cue_ids") or []
            ),
        }

    @classmethod
    def _source_review_metadata(
        cls, segments: list[Segment]
    ) -> dict[int, dict[str, Any]]:
        return {
            segment.ordinal + 1: cls._review_metadata(segment.metadata_json)
            for segment in segments
        }

    @staticmethod
    def _pre_edit_timeline_warnings(
        session: Session, session_id: str, source: Artifact
    ) -> list[str]:
        """Warn when dispatch starts on text the reviewed edit no longer carries."""
        plan = session.scalar(
            select(MediaEditPlan).where(MediaEditPlan.session_id == session_id)
        )
        if plan is None or not plan.active_revision_id:
            return []
        revision = session.get(MediaEditPlanRevision, plan.active_revision_id)
        if revision is None or not revision.reviewed:
            return []
        edited = session.scalar(
            select(Artifact)
            .where(
                Artifact.session_id == session_id,
                Artifact.role == "media_edit_subtitles",
                Artifact.state == "current",
            )
            .order_by(Artifact.created_at.desc(), Artifact.id.desc())
        )
        if edited is None:
            return [
                "This session has a reviewed media edit, but the selected source is on "
                "the pre-edit timeline. Render the reviewed edit first, then correct or "
                "translate its media_edit_subtitles artifact."
            ]
        if edited.id in artifact_ancestor_ids(session, source.id):
            return []
        return [
            "This session has a reviewed media edit, but the selected source is on the "
            "pre-edit timeline. The result will not carry onto the edited video, and a "
            "translation project needs text derived from the edited subtitles. Use "
            f"source_artifact_id={edited.id} (media_edit_subtitles) instead."
        ]

    def create_in_session(
        self,
        session: Session,
        *,
        session_id: str,
        kind: str,
        source_artifact_id: str | None,
        source_language: str | None,
        target_language: str | None,
        instructions: str,
        char_limit: int,
        max_segments_per_batch: int,
        no_remove_subtitles: bool,
        context_before: int,
        context_after: int,
        timing_context_mode: str,
        substantial_gap_ms: int,
        glossary: dict[str, str],
        execution_mode: str = "serial",
        max_parallel_batches: int = 1,
        context_capsule: dict[str, Any] | None = None,
        correction_style: str = "publishable",
    ) -> dict[str, Any]:
        kind = self._validate_kind(kind)
        record = session.get(SessionRecord, session_id)
        if record is None or record.trashed_at is not None:
            raise DispatchError("not_found", "Session not found.", 404)
        require_no_live_review_holds(session, session_id)
        source, revision, segments, _path = self._load_source(
            session,
            session_id=session_id,
            kind=kind,
            source_artifact_id=source_artifact_id,
        )
        document = session.get(Document, revision.document_id)
        warnings = self._pre_edit_timeline_warnings(session, session_id, source)
        output_role = (
            "translation"
            if kind == "correction" and source.role == "translation"
            else kind
        )
        if output_role not in ROLE_TO_STAGE:
            raise DispatchError(
                "invalid_output_role",
                "The dispatch result does not map to a subtitle stage.",
                422,
            )
        document_language = self._normalize_language(
            document.language if document else None,
        )
        requested_source_language = self._normalize_language(source_language)
        if kind == "correction" and source.role == "translation":
            if not document_language:
                raise DispatchError(
                    "source_language_missing",
                    "The translation source has no materialized language metadata.",
                    422,
                )
            if (
                requested_source_language
                and requested_source_language.casefold() != document_language.casefold()
            ):
                raise DispatchError(
                    "source_language_mismatch",
                    "Correction must preserve the translation source language.",
                    422,
                )
            selected_source_language = document_language
        else:
            selected_source_language = (
                requested_source_language
                or document_language
                or self._normalize_language(record.source_language)
                or "auto"
            )
        selected_target_language = (
            self._normalize_language(
                target_language,
                fallback=str(record.target_language or ""),
            )
            if kind == "translation"
            else ""
        )
        if kind == "translation" and not selected_target_language:
            raise DispatchError(
                "target_language_required",
                "Translation dispatch requires a nonblank target language.",
                422,
            )
        from pandrator.logic.dubbing.source_passage_settings import (
            SOURCE_PASSAGE_POLICY_VERSION,
            normalize_source_passage_settings,
            source_passage_settings_hash,
            to_runtime_keys,
        )

        # Strict resolve: invalid session configuration fails the run instead
        # of secretly altering segmentation with fallback defaults.
        _passage_snapshot = WorkspaceSettingsService(
            self.database
        ).get_in_session(session, session_id, "source_passages")
        _passage_effective = normalize_source_passage_settings(
            _passage_snapshot["effective"]
        )
        _passage_revision = int(_passage_snapshot.get("revision") or 0)
        _passage_hash = source_passage_settings_hash(_passage_effective)
        _requested_effective = dict(_passage_effective)
        _requested_hash = _passage_hash
        _pre_packet = (source.metadata_json or {}).get("logical_passages")
        _had_packet = isinstance(_pre_packet, dict) and bool(
            _pre_packet.get("items")
        )
        pin_raw_source_passages(
            session,
            source,
            effective=_passage_effective,
            settings_revision=_passage_revision,
            segments=segments,
        )
        # Provenance is the actually pinned construction, not the live request:
        # when an older ledger already binds this source, the run records that
        # ledger rather than the newer live settings. A legacy ledger that
        # predates settings provenance is marked legacy/unknown instead of
        # asserting newly-built provenance; the live request is recorded
        # separately and the reused rows stay untouched.
        _bound_packet = (source.metadata_json or {}).get("logical_passages") or {}
        _provenance_settings = _bound_packet.get("source_passage_settings")
        _passage_known = True
        if isinstance(_provenance_settings, dict):
            _passage_effective = normalize_source_passage_settings(
                _provenance_settings
            )
            _passage_hash = str(
                _bound_packet.get("source_passage_settings_hash")
                or source_passage_settings_hash(_passage_effective)
            )
            _bound_revision = _bound_packet.get("source_passage_settings_revision")
            if isinstance(_bound_revision, bool):
                pass
            elif isinstance(_bound_revision, int):
                _passage_revision = _bound_revision
            elif (
                isinstance(_bound_revision, str)
                and _bound_revision.lstrip("-").isdigit()
            ):
                _passage_revision = int(_bound_revision)
            _passage_policy = str(
                _bound_packet.get("policy_version") or SOURCE_PASSAGE_POLICY_VERSION
            )
        elif _had_packet:
            _passage_policy = "legacy_unknown"
            _passage_known = False
            _passage_hash = ""
        else:
            _passage_policy = SOURCE_PASSAGE_POLICY_VERSION
        passages = source_passages(session, source, segments=segments)
        source_srt = passage_srt(passages)
        speakers = {
            index + 1: str(row.get("speaker") or "")
            for index, row in enumerate(passages)
            if row.get("speaker")
        }
        blocks = create_translation_blocks(
            source_srt,
            char_limit,
            selected_source_language,
            max_subtitles_per_block=max_segments_per_batch,
            speaker_by_subtitle=speakers,
            substantial_gap_ms=int(substantial_gap_ms),
            # Materialized subtitles already have authoritative speaker fields.
            # Import heuristics can mistake ordinary "Heading: text" for a name.
            infer_speakers=False,
        )
        if kind in {"translation", "correction"}:
            review_metadata = {
                index + 1: self._review_metadata(row)
                for index, row in enumerate(passages)
            }
            blocks = [
                [
                    {
                        **item,
                        **review_metadata.get(
                            int(item["index"]), self._review_metadata(None)
                        ),
                        "_passage": passages[int(item["index"]) - 1],
                        "evidence_cue_ids": passages[int(item["index"]) - 1].get(
                            "evidence_cue_ids", []
                        ),
                    }
                    for item in block
                ]
                for block in blocks
            ]
        if not blocks:
            raise DispatchError(
                "source_segments_invalid",
                "No dispatchable subtitle blocks were found.",
                422,
            )
        normalized_glossary = merge_glossaries(glossary)
        execution_settings = {
            "execution_mode": str(execution_mode or "serial").strip().lower(),
            "max_parallel_batches": int(max_parallel_batches),
        }
        # The route and MCP schema validate this packet before it reaches the
        # service; normalize again at the persistence boundary so settings
        # remain safe for older/direct callers too.
        execution_mode, max_parallel_batches = execution_policy(execution_settings)
        normalized_capsule = normalize_context_capsule(context_capsule)
        subtitle_settings = WorkspaceSettingsService(self.database).get_in_session(
            session, session_id, "subtitles"
        )["effective"]
        settings = {
            "_logical_passages_version": 1,
            "subtitle_finalization": adapt_runtime_settings(
                "subtitles", subtitle_settings
            ),
            "source_passages": (
                dict(_passage_effective) if _passage_known else None
            ),
            **(
                to_runtime_keys(_passage_effective) if _passage_known else {}
            ),
            "source_passage_policy_version": _passage_policy,
            "source_passage_settings_hash": _passage_hash or None,
            "source_passage_settings_revision": (
                _passage_revision if _passage_known else None
            ),
            "requested_source_passages": dict(_requested_effective),
            "requested_source_passage_settings_hash": _requested_hash,
            "instructions": str(instructions or ""),
            "char_limit": int(char_limit),
            "max_segments_per_batch": int(max_segments_per_batch),
            "no_remove_subtitles": bool(no_remove_subtitles),
            "correction_style": normalize_correction_style(correction_style),
            "context_before": int(context_before),
            "context_after": int(context_after),
            "timing_context_mode": normalize_timing_context_mode(
                timing_context_mode,
            ),
            "substantial_gap_ms": int(substantial_gap_ms),
            "glossary": normalized_glossary,
            "known_speakers": sorted(set(speakers.values()), key=str.casefold),
            "execution_mode": execution_mode,
            "max_parallel_batches": max_parallel_batches,
            "context_capsule": normalized_capsule,
            "context_deltas": {},
            "glossary_deltas": {},
        }
        selection_snapshot = self._selection_snapshot(
            session,
            session_id,
            {ROLE_TO_STAGE[source.role], ROLE_TO_STAGE[output_role]},
        )
        semantic_input = {
            "kind": kind,
            "output_role": output_role,
            "session_id": session_id,
            "source_artifact_id": source.id,
            "source_revision_id": revision.id,
            "source_content_hash": source.content_hash,
            "source_language": selected_source_language,
            "target_language": selected_target_language or None,
            "settings": settings,
            "selection_snapshot": selection_snapshot,
            "blocks": blocks,
        }
        output_head = session.scalar(
            select(Artifact)
            .where(
                Artifact.session_id == session_id,
                Artifact.role == output_role,
                Artifact.state == "current",
            )
            .order_by(Artifact.created_at.desc(), Artifact.id.desc())
        )
        run = DispatchRun(
            session_id=session_id,
            kind=kind,
            output_role=output_role,
            source_artifact_id=source.id,
            source_revision_id=revision.id,
            source_state=source.state,
            source_content_hash=str(source.content_hash),
            source_language=selected_source_language,
            target_language=selected_target_language or None,
            settings_json=settings,
            selection_snapshot_json=selection_snapshot,
            input_hash=_canonical_hash(semantic_input),
            output_head_artifact_id=output_head.id if output_head else None,
            glossary_json=normalized_glossary,
            status="ready",
            batch_count=len(blocks),
            completed_batch_count=0,
        )
        session.add(run)
        session.flush()
        for ordinal, block in enumerate(blocks):
            session.add(
                DispatchBatch(
                    dispatch_run_id=run.id,
                    ordinal=ordinal,
                    input_json=block,
                    input_hash=_canonical_hash(block),
                    status="ready",
                )
            )
        session.flush()
        payload = self._run_payload(run)
        payload["warnings"] = warnings
        return payload

    @staticmethod
    def _known_speakers(run: DispatchRun) -> set[str]:
        values = (
            run.settings_json.get("known_speakers")
            if isinstance(run.settings_json, dict)
            else None
        )
        return {str(value).strip() for value in (values or []) if str(value).strip()}

    @staticmethod
    def _selection_snapshot(
        session: Session,
        session_id: str,
        stage_keys: set[str],
    ) -> dict[str, dict[str, Any]]:
        snapshot: dict[str, dict[str, Any]] = {}
        for stage_key in sorted(stage_keys):
            row = session.get(SessionStageSelection, (session_id, stage_key))
            snapshot[stage_key] = {
                "exists": row is not None,
                "artifact_id": row.artifact_id if row is not None else None,
                "revision": int(row.revision) if row is not None else 0,
            }
        return snapshot

    @staticmethod
    def _glossary_for_wave(
        run: DispatchRun,
        settings: dict[str, Any],
        *,
        wave_start: int,
    ) -> dict[str, str]:
        """Return the glossary snapshot shared by one deterministic wave."""

        # Runs created before deterministic glossary deltas were introduced
        # only have the already-merged run column. Preserve their behavior.
        raw_deltas = settings.get("glossary_deltas")
        if not isinstance(raw_deltas, dict):
            return dict(run.glossary_json or {})
        deltas: list[tuple[int, Any]] = []
        for raw_ordinal, value in raw_deltas.items():
            try:
                ordinal = int(raw_ordinal)
            except (TypeError, ValueError):
                continue
            if ordinal < wave_start:
                deltas.append((ordinal, value))
        return merge_glossaries(
            settings.get("glossary"),
            *(value for _ordinal, value in sorted(deltas, key=lambda item: item[0])),
            settings.get("glossary"),
        )

    @classmethod
    def _rebuild_glossary(cls, settings: dict[str, Any]) -> dict[str, str]:
        """Merge accepted glossary updates in ordinal order, never completion order."""

        raw_deltas = settings.get("glossary_deltas")
        if not isinstance(raw_deltas, dict):
            return merge_glossaries(settings.get("glossary"))
        deltas: list[tuple[int, Any]] = []
        for raw_ordinal, value in raw_deltas.items():
            try:
                ordinal = int(raw_ordinal)
            except (TypeError, ValueError):
                continue
            deltas.append((ordinal, value))
        return merge_glossaries(
            settings.get("glossary"),
            *(value for _ordinal, value in sorted(deltas, key=lambda item: item[0])),
            settings.get("glossary"),
        )

    @staticmethod
    def _audio_witness_models(
        session: Session, *, session_id: str
    ) -> list[dict[str, Any]]:
        namespace = provider_namespace(session, session_id=session_id)
        rows = session.execute(
            select(ProviderModel, Provider)
            .join(Provider, Provider.id == ProviderModel.provider_id)
            .where(
                Provider.workspace_id == namespace.workspace_id,
                Provider.kind == "llm",
                Provider.enabled.is_(True),
            )
            .order_by(Provider.label, ProviderModel.model_id)
            .execution_options(populate_existing=True)
        ).all()
        return [
            {
                "id": model.id,
                "model_id": model.model_id,
                "provider": provider.label,
                "input_modality_status": "declared",
                "timing_kind": "bounded_clip",
            }
            for model, provider in rows
            if (model.is_active or model.is_default)
            and "audio" in (model.input_modalities_json or ["text"])
        ]

    def _claim_response(
        self,
        session: Session,
        run: DispatchRun,
        batch: DispatchBatch,
        batches: list[DispatchBatch],
    ) -> dict[str, Any]:
        settings = dict(run.settings_json or {})
        execution_mode, max_parallel_batches = execution_policy(settings)
        wave_index, wave_start, wave_end = wave_bounds(batch.ordinal, settings)
        wave_batch_count = max(
            0,
            min(
                max_parallel_batches,
                sum(1 for item in batches if wave_start <= item.ordinal < wave_end),
            ),
        )
        known = self._known_speakers(run)
        timing_context_mode = normalize_timing_context_mode(
            settings.get("timing_context_mode"),
            legacy_enabled=settings.get("include_timing_context"),
        )
        substantial_gap_raw = settings.get("substantial_gap_ms")
        substantial_gap_ms = int(
            2000 if substantial_gap_raw is None else substantial_gap_raw
        )
        context_before = self._context_count(settings, "context_before", 8)
        context_after = self._context_count(settings, "context_after", 2)
        glossary_snapshot = self._glossary_for_wave(
            run,
            settings,
            wave_start=wave_start,
        )
        block = list(batch.input_json or [])
        audio_witness_models: list[dict[str, Any]] = []
        if run.kind == "correction":
            audio_witness_models = self._audio_witness_models(
                session, session_id=run.session_id
            )
            instructions = build_correction_task_instructions(
                subtitle_count=len(block),
                correction_instructions=str(settings.get("instructions") or ""),
                no_remove_subtitles=bool(settings.get("no_remove_subtitles")),
                timing_context_mode=timing_context_mode,
                substantial_gap_ms=substantial_gap_ms,
                correction_style=str(settings.get("correction_style") or "publishable"),
                known_speakers=known,
                dispatch_result=True,
                structured_context=True,
                logical_passages=settings.get("_logical_passages_version") == 1,
            )
            result_contract: dict[str, Any] = {
                "kind": "correction",
                "operations": {
                    "actions": ["edit", "merge", "split"]
                    + ([] if settings.get("no_remove_subtitles") else ["delete"]),
                    "identity_field": "cue_ids",
                },
                "uncertainties": {
                    "identity_field": "cue_id",
                    "description": (
                        "Use only after a bounded audio recheck remains conflicting or "
                        "unavailable; include a concrete reason and evidence request IDs."
                    ),
                },
                "context_delta": {
                    "placement": "outer",
                    "description": (
                        "Optional newly learned supported metadata; do not put "
                        "context fields in result items."
                    ),
                },
            }
        else:
            instructions = build_translation_task_instructions(
                subtitle_count=len(block),
                source_language=run.source_language,
                target_language=str(run.target_language or ""),
                translation_instructions=str(settings.get("instructions") or ""),
                glossary=glossary_snapshot,
                no_remove_subtitles=bool(settings.get("no_remove_subtitles")),
                timing_context_mode=timing_context_mode,
                substantial_gap_ms=substantial_gap_ms,
                known_speakers=known,
                dispatch_result=True,
                structured_context=True,
                logical_passages=settings.get("_logical_passages_version") == 1,
            )
            result_contract = {
                "kind": "translation",
                "items": {
                    "identity_field": "cue_id",
                    "required_count": len(block),
                },
                "glossary_updates_field": "glossary_updates",
                "context_delta": {
                    "placement": "outer",
                    "description": (
                        "Optional newly learned supported metadata; do not put "
                        "context fields in result items."
                    ),
                },
            }
        logical_mode = settings.get("_logical_passages_version") == 1
        if logical_mode:
            if run.kind == "correction":
                result_contract["operations"]["actions"] = ["edit", "merge", "split"] + (
                    [] if settings.get("no_remove_subtitles") else ["delete"]
                )
                result_contract["operations"]["split_evidence_tool"] = "pandrator_inspect_dispatch_split_boundaries"
                result_contract["operations"]["split_boundary_field"] = "split_boundary_ids"
                result_contract["operations"]["turn_boundary_field"] = "starts_new_turn"
                result_contract["operations"]["split_turn_field"] = "new_turn_boundary_ids"
            else:
                result_contract["items"] = {
                    "identity_field": "cue_id or cue_ids",
                    "coverage": "Every actionable passage ID exactly once, in order.",
                    "merge": "One translated passage with the combined source window.",
                }
            result_contract["id_namespace"] = "logical_passage"
            instructions += (
                "\n\nPassage evidence policy: `cue_id` identifies an actionable logical "
                "passage, not a display subtitle. For audio evidence requests, use one "
                "of that passage's `evidence_cue_ids` with task.source_artifact_id. "
                "Keep the logical passage cue_id in correction operations and uncertainties."
            )
        instructions += (
            "\n\nBoundary context policy:\n"
            "- `batch.context.previous_output` and "
            "`batch.context.previous_source` and "
            "`batch.context.following_source` are read-only continuity evidence "
            "only. "
            "Never return operations or translations for those entries; submit "
            "results only for `batch.cues`."
            "\n\nDelegation context policy:\n"
            "- Use the immutable `delegation.context_capsule` snapshot for "
            "consistency across this wave.\n"
            "- Submit only newly learned supported metadata in the outer "
            "`context_delta`; do not include secrets or arbitrary fields."
        )
        cues = [
            {
                **subtitle_task_cue(
                    item,
                    timing_context_mode=timing_context_mode,
                ),
                **(
                    {
                        "evidence_cue_ids": list(item.get("evidence_cue_ids") or []),
                        "turn_id": (item.get("_passage") or {}).get("turn_id"),
                        "timing_basis": (item.get("_passage") or {}).get(
                            "timing_basis"
                        ),
                    }
                    if logical_mode
                    else {}
                ),
            }
            for item in block
        ]
        previous_output: list[dict[str, Any]] = []
        previous_source: list[dict[str, Any]] = []
        if context_before and batch.ordinal > 0:
            previous_batch = batches[batch.ordinal - 1]
            _previous_wave, previous_wave_start, previous_wave_end = wave_bounds(
                previous_batch.ordinal,
                settings,
            )
            same_parallel_wave = (
                execution_mode == "parallel"
                and wave_start == previous_wave_start
                and previous_batch.ordinal < previous_wave_end
            )
            if same_parallel_wave:
                previous_source = [
                    cue
                    for item in list(previous_batch.input_json or [])[-context_before:]
                    if (cue := subtitle_boundary_cue(item)) is not None
                ]
            elif previous_batch.status == "completed":
                previous_items = list(previous_batch.normalized_output_json or [])[
                    -context_before:
                ]
                previous_output = [
                    cue
                    for item in previous_items
                    if str(item.get("text") or "").strip()
                    and str(item.get("text") or "").strip().upper() != "[REMOVE]"
                    and (cue := subtitle_boundary_cue(item)) is not None
                ]
        following_source: list[dict[str, Any]] = []
        if context_after and batch.ordinal + 1 < len(batches):
            following_source = [
                cue
                for item in list(batches[batch.ordinal + 1].input_json or [])[
                    :context_after
                ]
                if (cue := subtitle_boundary_cue(item)) is not None
            ]
        return {
            "schema_version": "1",
            "run_id": run.id,
            "batch_id": batch.id,
            "batch_ordinal": batch.ordinal + 1,
            "status": batch.status,
            "run_status": run.status,
            "batch_status": batch.status,
            "task": {
                "session_id": run.session_id,
                "kind": run.kind,
                "output_role": run.output_role,
                "source_artifact_id": run.source_artifact_id,
                "source_content_hash": run.source_content_hash,
                "source_language": run.source_language,
                "target_language": run.target_language,
                "instructions": instructions,
                "result_contract": result_contract,
                "no_remove_subtitles": bool(settings.get("no_remove_subtitles")),
                "correction_style": normalize_correction_style(
                    settings.get("correction_style")
                ),
                "known_speakers": sorted(known, key=str.casefold),
                "glossary": (glossary_snapshot if run.kind == "translation" else {}),
                "timing_context_mode": timing_context_mode,
                "substantial_gap_ms": (
                    substantial_gap_ms if timing_context_mode == "full" else None
                ),
                "quality_policy": (
                    {
                        "semantic_coherence_required": True,
                        "deletion_allowed": not bool(
                            settings.get("no_remove_subtitles")
                        ),
                        "evidence_tool": "pandrator_request_subtitle_evidence",
                        "evidence_status_tool": "pandrator_get_subtitle_evidence",
                        "available_routes": evidence_stt_routes()
                        + (["audio_llm"] if audio_witness_models else []),
                        "route_catalog": evidence_route_catalog(session, run.source_language, database=self.database, paths=self.artifacts.paths, session_id=run.session_id),
                        "audio_witness_models": audio_witness_models,
                        "audio_witness_policy": (
                            "Each configured model supplies an untimed bounded-clip "
                            "transcript. Pass its id in audio_model_ids; do not use it "
                            "as a timing authority."
                        ),
                        "fallback": "mark_uncertain",
                    }
                    if run.kind == "correction"
                    else None
                ),
            },
            "batch": {
                "id_namespace": "logical_passage"
                if logical_mode
                else "source_revision_cue",
                "source_revision_id": run.source_revision_id,
                "cue_count": len(cues),
                "valid_cue_ids": [cue["cue_id"] for cue in cues],
                "cues": cues,
                "context": {
                    "previous_output": previous_output,
                    "previous_source": previous_source,
                    "following_source": following_source,
                },
            },
            "delegation": {
                "execution_mode": execution_mode,
                "max_parallel_batches": max_parallel_batches,
                "wave_number": wave_index + 1,
                "wave_batch_count": wave_batch_count,
                "context_capsule": context_capsule_for_wave(
                    settings,
                    wave_start=wave_start,
                ),
            },
            "lease_token": batch.lease_token,
            "lease_expires_at": _iso(batch.lease_expires_at),
        }

    def claim_in_session(
        self,
        session: Session,
        *,
        run_id: str,
        claim_key: str,
        lease_seconds: int,
    ) -> dict[str, Any]:
        run = session.get(DispatchRun, run_id)
        if run is None:
            raise DispatchError("not_found", "Dispatch run not found.", 404)
        now = utcnow()
        batches = list(
            session.scalars(
                select(DispatchBatch)
                .where(DispatchBatch.dispatch_run_id == run.id)
                .order_by(DispatchBatch.ordinal)
            ).all()
        )
        replayed = next(
            (item for item in batches if item.claim_key == claim_key),
            None,
        )
        if replayed is not None and (
            replayed.status == "completed"
            or (
                replayed.status == "leased"
                and _lease_is_active(replayed.lease_expires_at, now)
            )
        ):
            return self._claim_response(session, run, replayed, batches)
        if run.status in TERMINAL_DISPATCH_RUN_STATUSES:
            raise DispatchError(
                "run_not_claimable", "Dispatch run is no longer claimable.", 409
            )
        for item in batches:
            if item.status == "leased" and _lease_is_expired(
                item.lease_expires_at, now
            ):
                item.status = "ready"
                item.lease_token = None
                item.claim_key = None
                item.lease_expires_at = None
                item.updated_at = now
        incomplete = next(
            (item for item in batches if item.status != "completed"),
            None,
        )
        if incomplete is None:
            raise DispatchError(
                "run_not_claimable", "No ready dispatch batch remains.", 409
            )
        _wave_index, wave_start, wave_end = wave_bounds(
            incomplete.ordinal,
            run.settings_json or {},
        )
        current_wave = batches[wave_start:wave_end]
        ready = [item for item in current_wave if item.status == "ready"]
        active = [
            item
            for item in current_wave
            if item.status == "leased" and _lease_is_active(item.lease_expires_at, now)
        ]
        if not ready:
            if active:
                nearest = min(
                    active,
                    key=lambda item: _aware(item.lease_expires_at) or now,
                )
                nearest_expires_at = _aware(nearest.lease_expires_at)
                raise DispatchError(
                    "dispatch_busy",
                    "Dispatch batches in the current wave are currently leased.",
                    409,
                    retryable=True,
                    details={
                        "batch_id": nearest.id,
                        "retry_after_seconds": max(
                            1,
                            int(((nearest_expires_at or now) - now).total_seconds()),
                        ),
                    },
                )
            raise DispatchError(
                "run_not_claimable",
                "No ready dispatch batch remains in the current wave.",
                409,
                retryable=True,
            )
        next_batch = ready[0]
        next_batch.status = "leased"
        next_batch.claim_key = claim_key
        next_batch.lease_token = secrets.token_urlsafe(32)
        next_batch.lease_expires_at = now + timedelta(seconds=lease_seconds)
        next_batch.updated_at = now
        run.status = "running"
        run.updated_at = now
        session.flush()
        return self._claim_response(session, run, next_batch, batches)

    def renew_in_session(
        self,
        session: Session,
        *,
        batch_id: str,
        lease_token: str,
        lease_seconds: int,
    ) -> dict[str, Any]:
        batch = session.get(DispatchBatch, batch_id)
        if batch is None:
            raise DispatchError("not_found", "Dispatch batch not found.", 404)
        now = utcnow()
        if batch.status != "leased" or batch.lease_token != lease_token:
            raise DispatchError(
                "lease_conflict", "The lease token is not current.", 409
            )
        lease_expires_at = _aware(batch.lease_expires_at)
        if lease_expires_at is None or lease_expires_at <= now:
            raise DispatchError(
                "lease_expired", "The dispatch lease has expired.", 409, retryable=True
            )
        batch.lease_expires_at = now + timedelta(seconds=lease_seconds)
        batch.updated_at = now
        session.flush()
        return {
            "batch_id": batch.id,
            "status": batch.status,
            "lease_expires_at": _iso(batch.lease_expires_at),
        }

    def release_in_session(
        self,
        session: Session,
        *,
        batch_id: str,
        lease_token: str,
    ) -> dict[str, Any]:
        batch = session.get(DispatchBatch, batch_id)
        if batch is None:
            raise DispatchError("not_found", "Dispatch batch not found.", 404)
        if batch.lease_token != lease_token:
            raise DispatchError(
                "lease_conflict", "The lease token is not current.", 409
            )
        if batch.status == "completed":
            raise DispatchError(
                "batch_completed", "The dispatch batch is already completed.", 409
            )
        if batch.status == "ready" and batch.lease_expires_at is None:
            return {
                "batch_id": batch.id,
                "status": batch.status,
                "lease_expires_at": None,
            }
        batch.status = "ready"
        batch.lease_expires_at = None
        batch.updated_at = utcnow()
        session.flush()
        return {"batch_id": batch.id, "status": batch.status, "lease_expires_at": None}

    @staticmethod
    def _normalize_timing(item: dict[str, Any]) -> tuple[int, int]:
        try:
            raw_start_ms = item.get("start_ms")
            raw_end_ms = item.get("end_ms")
            start_ms = int(
                raw_start_ms
                if raw_start_ms is not None
                else round(float(item["start"]) * 1000)
            )
            end_ms = int(
                raw_end_ms
                if raw_end_ms is not None
                else round(float(item["end"]) * 1000)
            )
        except (KeyError, TypeError, ValueError) as error:
            raise DispatchError(
                "invalid_model_response",
                "The model returned invalid subtitle timing.",
                422,
            ) from error
        if start_ms < 0 or end_ms <= start_ms:
            raise DispatchError(
                "invalid_model_response",
                "The model returned invalid subtitle timing.",
                422,
            )
        return start_ms, end_ms

    def _normalize_response(
        self,
        session: Session,
        run: DispatchRun,
        batch: DispatchBatch,
        *,
        result: dict[str, Any] | None = None,
        response_text: str | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, str]]:
        block = list(batch.input_json or [])
        settings = dict(run.settings_json or {})
        logical_mode = settings.get("_logical_passages_version") == 1
        known = self._known_speakers(run)
        if result is not None:
            kind = str(result.get("kind") or "").strip().lower()
            if kind != run.kind:
                raise DispatchError(
                    "result_kind_mismatch",
                    f"This batch requires a {run.kind} result, not "
                    f"{kind or 'an untyped'} result.",
                    422,
                )
        if run.kind == "correction":
            try:
                operations = (
                    list(result.get("operations") or [])
                    if result is not None
                    else parse_correction_operations(str(response_text or ""))
                )
                split_ids = {int(cue_id) for operation in operations if operation.get("action") == "split" for cue_id in operation.get("cue_ids", [])}
                if logical_mode and split_ids:
                    block = self._with_split_evidence(session, run, block, split_ids)
                validate_correction_operations(
                    block,
                    operations,
                    no_remove_subtitles=bool(settings.get("no_remove_subtitles")),
                    known_speakers=known,
                    logical_passages=logical_mode,
                )
                output = apply_correction_operations(
                    block,
                    operations,
                    no_remove_subtitles=bool(settings.get("no_remove_subtitles")),
                    known_speakers=known,
                    logical_passages=logical_mode,
                )
                uncertainties = self._normalize_uncertainties(
                    session,
                    run,
                    block,
                    operations,
                    list(result.get("uncertainties") or [])
                    if result is not None
                    else [],
                )
            except (TypeError, ValueError) as error:
                raise DispatchError(
                    "invalid_model_response",
                    str(error),
                    422,
                    details={
                        "id_namespace": "logical_passage"
                        if logical_mode
                        else "source_revision_cue",
                        "valid_cue_ids": [int(item["index"]) for item in block],
                    },
                ) from error
            glossary: dict[str, str] = {}
            values: list[dict[str, Any]] = []
            for item in output:
                start_ms, end_ms = self._normalize_timing(item)
                text = " ".join(str(item.get("text") or "").split()).strip()
                if not text:
                    raise DispatchError(
                        "invalid_model_response",
                        "The model returned an empty subtitle.",
                        422,
                    )
                if text.upper() == "[REMOVE]" and bool(
                    settings.get("no_remove_subtitles")
                ):
                    raise DispatchError(
                        "invalid_model_response",
                        "Subtitle removal is disabled for this run.",
                        422,
                    )
                matched = []
                if logical_mode:
                    matched = [
                        cue_id
                        for cue_id in item["source_cue_ids"]
                        if cue_id in uncertainties
                    ]
                else:
                    source_id = item.get("index")
                    if source_id is not None and int(source_id) in uncertainties:
                        matched.append(int(source_id))
                    if not matched:
                        for cue_id, uncertainty in uncertainties.items():
                            if min(end_ms, int(uncertainty["end_ms"])) > max(
                                start_ms, int(uncertainty["start_ms"])
                            ):
                                matched.append(cue_id)
                evidence_ids = list(
                    dict.fromkeys(
                        evidence_id
                        for cue_id in matched
                        for evidence_id in uncertainties[cue_id]["evidence_ids"]
                    )
                )
                review_notes = [uncertainties[cue_id]["reason"] for cue_id in matched]
                values.append(
                    {
                        "start_ms": start_ms,
                        "end_ms": end_ms,
                        "text": text,
                        "speaker": str(item.get("speaker") or "").strip() or None,
                        **{key: item[key] for key in ("split_boundary_ids", "split_part_index", "split_part_count", "starts_new_turn") if key in item},
                        **(
                            {"source_cue_ids": list(item["source_cue_ids"])}
                            if logical_mode
                            else {}
                        ),
                        **self._review_metadata(item),
                        **(
                            {
                                "review_state": "uncertain",
                                "review_note": " ".join(review_notes),
                                "evidence_ids": evidence_ids,
                                "uncertain_source_cue_ids": matched,
                            }
                            if matched
                            else {}
                        ),
                    }
                )
            return values, glossary
        expected_numbers = [int(item["index"]) for item in block]
        source_groups = [[index] for index in expected_numbers]
        returned_speakers: Sequence[str | None]
        try:
            if logical_mode and result is not None:
                translations, glossary, returned_speakers, source_groups = (
                    parse_translation_passage_items_details(
                        list(result.get("translations") or []),
                        block=block,
                        known_speakers=known,
                        glossary=dict(result.get("glossary_updates") or {}),
                    )
                )
            elif logical_mode:
                translations, glossary, returned_speakers, source_groups = (
                    parse_translation_passage_response_details(
                        str(response_text or ""),
                        block=block,
                        known_speakers=known,
                    )
                )
            elif result is not None:
                translations, glossary, returned_speakers = (
                    parse_translation_items_details(
                        list(result.get("translations") or []),
                        expected_numbers=expected_numbers,
                        known_speakers=known,
                        glossary=dict(result.get("glossary_updates") or {}),
                    )
                )
            else:
                translations, glossary, returned_speakers = (
                    parse_translation_response_details(
                        str(response_text or ""),
                        expected_numbers=expected_numbers,
                        known_speakers=known,
                    )
                )
        except (TypeError, ValueError) as error:
            raise DispatchError(
                "invalid_model_response",
                str(error),
                422,
                details={
                    "id_namespace": "logical_passage"
                    if logical_mode
                    else "source_revision_cue",
                    "valid_cue_ids": expected_numbers,
                },
            ) from error
        values = []
        by_index = {int(item["index"]): item for item in block}
        for group, text, returned_speaker in zip(
            source_groups, translations, returned_speakers, strict=True
        ):
            inputs = [by_index[index] for index in group]
            item = inputs[0]
            windows = [self._normalize_timing(value) for value in inputs]
            start_ms = min(window[0] for window in windows)
            end_ms = max(window[1] for window in windows)
            normalized_text = " ".join(str(text or "").split()).strip()
            if not normalized_text:
                raise DispatchError(
                    "invalid_model_response",
                    "The model returned an empty translation.",
                    422,
                )
            if normalized_text.upper() == "[REMOVE]" and bool(
                settings.get("no_remove_subtitles")
            ):
                raise DispatchError(
                    "invalid_model_response",
                    "Subtitle removal is disabled for this run.",
                    422,
                )
            values.append(
                {
                    "start_ms": start_ms,
                    "end_ms": end_ms,
                    "text": normalized_text,
                    "speaker": str(
                        returned_speaker or item.get("speaker") or ""
                    ).strip()
                    or None,
                    **self._group_review_metadata(inputs),
                    **({"source_cue_ids": list(group)} if logical_mode else {}),
                }
            )
        return values, merge_glossaries(glossary)

    @classmethod
    def _group_review_metadata(cls, items: list[dict[str, Any]]) -> dict[str, Any]:
        values = [cls._review_metadata(item) for item in items]
        if len(values) == 1:
            return values[0]
        return {
            "review_state": "uncertain"
            if any(value["review_state"] == "uncertain" for value in values)
            else "clear",
            "review_note": " ".join(
                dict.fromkeys(
                    value["review_note"] for value in values if value["review_note"]
                )
            ),
            **{
                key: list(
                    dict.fromkeys(item for value in values for item in value[key])
                )
                for key in ("evidence_ids", "uncertain_source_cue_ids")
            },
        }

    @staticmethod
    def _normalize_uncertainties(
        session: Session,
        run: DispatchRun,
        block: list[dict[str, Any]],
        operations: list[dict[str, Any]],
        raw_uncertainties: list[dict[str, Any]],
    ) -> dict[int, dict[str, Any]]:
        if not isinstance(raw_uncertainties, list):
            raise TypeError("Correction uncertainties must be a list.")
        valid = {int(item["index"]): item for item in block}
        deleted_ids = {
            int(cue_id)
            for operation in operations
            if str(operation.get("action") or "").strip().lower() == "delete"
            for cue_id in operation.get("cue_ids") or operation.get("ids") or []
        }
        normalized: dict[int, dict[str, Any]] = {}
        for position, item in enumerate(raw_uncertainties, start=1):
            if not isinstance(item, dict):
                raise TypeError(
                    f"Correction uncertainty {position} must be an object."
                )
            cue_id = item.get("cue_id")
            if cue_id is None:
                raise ValueError(
                    f"Correction uncertainty {position} has an invalid cue ID."
                )
            if isinstance(cue_id, bool):
                raise TypeError(
                    f"Correction uncertainty {position} has an invalid cue ID."
                )
            try:
                cue_id = int(cue_id)
            except (TypeError, ValueError) as error:
                raise ValueError(
                    f"Correction uncertainty {position} has an invalid cue ID."
                ) from error
            if cue_id not in valid:
                raise ValueError(
                    f"Correction uncertainty {position} references a cue outside this block."
                )
            if cue_id in normalized:
                raise ValueError(f"Correction uncertainty repeats cue ID {cue_id}.")
            if cue_id in deleted_ids:
                raise ValueError(
                    f"Deleted cue {cue_id} cannot also be marked uncertain."
                )
            reason = " ".join(str(item.get("reason") or "").split()).strip()
            if not reason or len(reason) > 4_000:
                raise ValueError(
                    f"Correction uncertainty {position} needs a 1-4,000 character reason."
                )
            raw_evidence_ids = item.get("evidence_ids") or []
            if not isinstance(raw_evidence_ids, list) or len(raw_evidence_ids) > 20:
                raise ValueError(
                    f"Correction uncertainty {position} has invalid evidence IDs."
                )
            evidence_ids = list(
                dict.fromkeys(
                    str(value).strip()
                    for value in raw_evidence_ids
                    if str(value).strip()
                )
            )
            if any(len(value) > 120 for value in evidence_ids):
                raise ValueError(
                    f"Correction uncertainty {position} has an invalid evidence ID."
                )
            for evidence_id in evidence_ids:
                evidence = session.get(SubtitleEvidence, evidence_id)
                evidence_cue_ids = (
                    valid[cue_id].get("evidence_cue_ids") or []
                    if (run.settings_json or {}).get("_logical_passages_version") == 1
                    else [cue_id]
                )
                if (
                    evidence is None
                    or evidence.session_id != run.session_id
                    or evidence.source_artifact_id != run.source_artifact_id
                    or evidence.cue_id not in evidence_cue_ids
                ):
                    raise ValueError(
                        f"Correction uncertainty {position} references evidence "
                        "from another session, subtitle revision, or cue."
                    )
                if evidence.status in {"queued", "running"}:
                    raise DispatchError(
                        "evidence_pending",
                        (
                            f"Correction uncertainty {position} references evidence that "
                            "is still running. Wait for it with "
                            "pandrator_get_subtitle_evidence, or submit the uncertainty "
                            "without evidence_ids."
                        ),
                        409,
                    )
            start_ms, end_ms = DispatchRunService._normalize_timing(valid[cue_id])
            normalized[cue_id] = {
                "reason": reason,
                "evidence_ids": evidence_ids,
                "start_ms": start_ms,
                "end_ms": end_ms,
            }
        return normalized

    @staticmethod
    def _submit_payload(run: DispatchRun, batch: DispatchBatch) -> dict[str, Any]:
        return {
            "run_id": run.id,
            "batch_id": batch.id,
            "output_role": run.output_role,
            "status": run.status,
            "run_status": run.status,
            "batch_status": batch.status,
            "accepted": batch.status == "completed",
            "completed_batch_count": run.completed_batch_count,
            "completed_batches": run.completed_batch_count,
            "batch_count": run.batch_count,
            "total_batches": run.batch_count,
            "remaining_batches": max(0, run.batch_count - run.completed_batch_count),
            "result_artifact_id": run.result_artifact_id,
            "final_artifact_id": run.result_artifact_id,
            "finalized": run.status == "completed",
            "result_revision_id": run.result_revision_id,
            "error_code": run.error_code,
            "error_message": run.error_message,
        }

    @staticmethod
    def _contains_materialized_subtitle(
        outputs: list[list[dict[str, Any]]],
    ) -> bool:
        return any(
            text and text.upper() != "[REMOVE]"
            for output in outputs
            for item in output
            if (text := str(item.get("text") or "").strip())
        )

    @staticmethod
    def _require_response_size(result: dict[str, Any] | None, response_text: str | None) -> None:
        submission = (
            json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            if result is not None
            else str(response_text or "")
        )
        if len(submission.encode("utf-8")) > 512 * 1024:
            raise DispatchError(
                "response_too_large", "Model response exceeds the 512 KiB limit.", 413
            )

    def check_submission(
        self,
        *,
        batch_id: str,
        lease_token: str,
        result: dict[str, Any] | None = None,
        response_text: str | None = None,
        context_delta: dict[str, Any] | None = None,
    ) -> None:
        """Refuse text that the last step could not use while its batch is open.

        It lays the batch out as subtitles, which takes up to a second, so it
        reads a snapshot and never runs inside the write transaction. Anything
        else that is wrong is left to :meth:`submit_in_session` to report.
        """
        del context_delta
        with self.database.snapshot_session() as session:
            batch = session.get(DispatchBatch, batch_id)
            run = session.get(DispatchRun, batch.dispatch_run_id) if batch else None
            if (
                batch is None
                or run is None
                or batch.status != "leased"
                or batch.lease_token != lease_token
            ):
                return
            self._require_run_access(session, run)
            settings = (run.settings_json or {}).get("subtitle_finalization")
            if not isinstance(settings, dict):
                return
            try:
                self._require_response_size(result, response_text)
                values, _glossary = self._normalize_response(
                    session, run, batch, result=result, response_text=response_text
                )
            except DispatchError:
                return
            language = run.target_language if run.kind == "translation" else run.source_language
            block = deepcopy(list(batch.input_json or []))
        values = [item for item in values if item["text"].upper() != "[REMOVE]"]
        if not values:
            return
        try:
            _finalize_dispatch_values(
                _with_turns(values, block), {**settings, "subtitle_language": language}
            )
        except _TextRefused as error:
            named = _name_rows(values, error.rows)
            raise DispatchError(
                "invalid_model_response",
                f"{error} Change {named} and submit the batch again." if named else str(error),
                422,
                details={
                    "reason": error.code,
                    "cue_ids": sorted(
                        {
                            int(cue_id)
                            for row in error.rows
                            for cue_id in values[row].get("source_cue_ids") or []
                        }
                    ),
                    "batch_accepted": False,
                },
            ) from error

    def submit_in_session(
        self,
        session: Session,
        *,
        batch_id: str,
        lease_token: str,
        submission_key: str,
        result: dict[str, Any] | None,
        response_text: str | None,
        context_delta: dict[str, Any] | None = None,
        defer_finalization: bool = False,
    ) -> tuple[dict[str, Any], int]:
        batch = session.get(DispatchBatch, batch_id)
        if batch is None:
            raise DispatchError("not_found", "Dispatch batch not found.", 404)
        run = session.get(DispatchRun, batch.dispatch_run_id)
        if run is None:
            raise DispatchError("not_found", "Dispatch run not found.", 404)
        require_no_live_review_holds(session, run.session_id)
        submission: Any = result if result is not None else str(response_text or "")
        try:
            normalized_context_delta = normalize_context_delta(context_delta)
        except (TypeError, ValueError) as error:
            raise DispatchError(
                "invalid_context_delta",
                str(error),
                422,
            ) from error
        has_context_delta = any(
            bool(value) for value in normalized_context_delta.values()
        )
        raw_hash = _response_hash(submission)
        if has_context_delta:
            raw_hash = _canonical_hash(
                {
                    "result": submission,
                    "context_delta": normalized_context_delta,
                }
            )
        if batch.status == "completed":
            if batch.submission_key == submission_key and batch.output_hash == raw_hash:
                if run.status == "finalizing" and not defer_finalization:
                    self._retry_finalize(session, run)
                return (
                    self._with_filler_check(
                        session, run, self._submit_payload(run, batch)
                    ),
                    200 if run.status == "completed" else 202,
                )
            raise DispatchError(
                "batch_completed",
                "The dispatch batch already has a different accepted submission.",
                409,
            )
        if run.status in TERMINAL_DISPATCH_RUN_STATUSES:
            raise DispatchError(
                "run_not_submitable",
                "Dispatch run no longer accepts submissions.",
                409,
            )
        now = utcnow()
        if batch.status != "leased" or batch.lease_token != lease_token:
            raise DispatchError(
                "lease_conflict", "The lease token is not current.", 409
            )
        lease_expires_at = _aware(batch.lease_expires_at)
        if lease_expires_at is None or lease_expires_at <= now:
            raise DispatchError(
                "lease_expired", "The dispatch lease has expired.", 409, retryable=True
            )
        self._require_response_size(result, response_text)
        normalized, glossary = self._normalize_response(
            session,
            run,
            batch,
            result=result,
            response_text=response_text,
        )
        completed_outputs = list(
            session.scalars(
                select(DispatchBatch.normalized_output_json).where(
                    DispatchBatch.dispatch_run_id == run.id,
                    DispatchBatch.status == "completed",
                )
            ).all()
        )
        if len(
            completed_outputs
        ) + 1 >= run.batch_count and not self._contains_materialized_subtitle(
            [list(output or []) for output in completed_outputs] + [normalized]
        ):
            raise DispatchError(
                "invalid_model_response",
                "A dispatch run cannot remove every subtitle.",
                422,
            )
        try:
            settings = store_context_delta(
                dict(run.settings_json or {}),
                ordinal=batch.ordinal,
                delta=normalized_context_delta,
            )
            context_capsule_for_wave(settings, wave_start=run.batch_count)
        except ValueError as error:
            raise DispatchError(
                "invalid_context_delta",
                str(error),
                422,
            ) from error
        batch.status = "completed"
        batch.normalized_output_json = normalized
        batch.output_hash = raw_hash
        batch.submission_key = submission_key
        batch.accepted_at = now
        batch.lease_expires_at = None
        batch.updated_at = now
        if run.kind == "translation":
            glossary_deltas = settings.get("glossary_deltas")
            legacy_glossary_state = "glossary_deltas" not in settings
            normalized_glossary_deltas = (
                dict(glossary_deltas) if isinstance(glossary_deltas, dict) else {}
            )
            if legacy_glossary_state and run.glossary_json:
                # Preserve accepted model additions from a pre-wave run; no
                # migration is needed, and the synthetic ordinal sorts first.
                normalized_glossary_deltas["-1"] = dict(run.glossary_json)
            normalized_glossary_deltas[str(batch.ordinal)] = glossary
            settings["glossary_deltas"] = normalized_glossary_deltas
        run.settings_json = settings
        run.completed_batch_count = int(
            session.scalar(
                select(func.count(DispatchBatch.id)).where(
                    DispatchBatch.dispatch_run_id == run.id,
                    DispatchBatch.status == "completed",
                )
            )
            or 0
        )
        if run.kind == "translation":
            # User-supplied mappings are authoritative. Model additions may
            # extend the working glossary, but cannot silently replace them.
            # Rebuild from ordinal deltas so completion order is irrelevant.
            run.glossary_json = self._rebuild_glossary(settings)
        if run.completed_batch_count >= run.batch_count:
            run.status = "finalizing"
            run.error_code = None
            run.error_message = None
            if not defer_finalization:
                self._retry_finalize(session, run)
            status = 200 if run.status == "completed" else 202
        else:
            run.status = "running"
            run.updated_at = now
            status = 200
        session.flush()
        return self._with_filler_check(
            session, run, self._submit_payload(run, batch)
        ), status

    @staticmethod
    def _reopen_batches(session: Session, run: DispatchRun, error: _BatchReopened) -> None:
        """Let refused batches be claimed and submitted again; the others stay accepted.

        Another request may have finished the same step before this one, and the
        batch may have been submitted again since: then the refusal is out of date.
        """
        batches = [session.get(DispatchBatch, batch_id) for batch_id in error.outputs]
        refused = [
            batch
            for batch in batches
            if batch is not None
            and batch.status == "completed"
            and batch.output_hash == error.outputs[batch.id]
        ]
        if len(refused) != len(batches):
            return
        now = utcnow()
        for batch in refused:
            batch.status = "ready"
            batch.normalized_output_json = None
            batch.output_hash = None
            batch.submission_key = None
            batch.accepted_at = None
            batch.updated_at = now
        session.flush()
        run.completed_batch_count = int(
            session.scalar(
                select(func.count(DispatchBatch.id)).where(
                    DispatchBatch.dispatch_run_id == run.id,
                    DispatchBatch.status == "completed",
                )
            )
            or 0
        )
        run.status = "running"
        run.error_code = error.code
        run.error_message = str(error)[:2000]
        run.updated_at = now
        session.flush()

    def _retry_finalize(self, session: Session, run: DispatchRun) -> None:
        if run.status in TERMINAL_DISPATCH_RUN_STATUSES:
            return
        try:
            with session.begin_nested():
                self._materialize(session, run)
        except _BatchReopened as error:
            self._reopen_batches(session, run, error)
        except DispatchError as error:
            run.status = "failed"
            run.error_code = error.code
            run.error_message = str(error)[:2000]
            run.updated_at = utcnow()
            details = dict(error.details) if isinstance(error.details, dict) else {}
            details.update({"batch_accepted": True, "run_id": run.id})
            error.details = details
            session.flush()
            raise
        except (OSError, RuntimeError, SQLAlchemyError, TypeError, ValueError) as error:
            run.status = "finalizing"
            run.error_code = "materialization_failed"
            run.error_message = str(error)[:2000]
            run.updated_at = utcnow()
            session.flush()

    @staticmethod
    def _receipt_batch(session: Session, run: DispatchRun, batch_id: str | None) -> DispatchBatch:
        """The batch a receipt is about: the one submitted, or else the run's last."""
        statement = select(DispatchBatch).where(DispatchBatch.dispatch_run_id == run.id)
        if batch_id is not None:
            statement = statement.where(DispatchBatch.id == batch_id)
        batch = session.scalar(statement.order_by(DispatchBatch.ordinal.desc()))
        if batch is None:
            raise DispatchError("not_found", "Dispatch batch not found.", 404)
        return batch

    def retry_finalization_in_session(
        self,
        session: Session,
        *,
        run_id: str,
        batch_id: str | None = None,
        defer_finalization: bool = False,
    ) -> tuple[dict[str, Any], int]:
        run = session.get(DispatchRun, run_id)
        if run is None:
            raise DispatchError("not_found", "Dispatch run not found.", 404)
        require_no_live_review_holds(session, run.session_id)
        if run.status == "finalizing" and not defer_finalization:
            self._retry_finalize(session, run)
        batch = self._receipt_batch(session, run, batch_id)
        return (
            self._with_filler_check(session, run, self._submit_payload(run, batch)),
            200 if run.status == "completed" else 202,
        )

    @staticmethod
    def _timing_reference(
        session: Session, source: Artifact,
    ) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
        words, reference = load_timing_reference(session, source)
        return [
            {key: word[key] for key in ("text", "start_ms", "end_ms", "speaker")}
            for word in words
        ], reference

    @staticmethod
    def _same_timing_language(left: str | None, right: str | None) -> bool:
        return same_timing_language(left, right)

    @staticmethod
    def _require_run_access(session: Session, run: DispatchRun) -> None:
        require_current_session_access(session, run.session_id, ProjectAction.RUN)

    def _check_materialization(self, session: Session, run: DispatchRun) -> tuple[Artifact, DocumentRevision, list[DispatchBatch]]:
        if run.status in TERMINAL_DISPATCH_RUN_STATUSES and run.status != "completed":
            raise DispatchError(
                "run_terminal",
                "A terminal dispatch run cannot be finalized.",
                409,
            )
        expected_selections = dict(run.selection_snapshot_json or {})
        current_selections = self._selection_snapshot(
            session,
            run.session_id,
            set(expected_selections),
        )
        if current_selections != expected_selections:
            changed_stages = sorted(
                stage_key
                for stage_key in expected_selections
                if current_selections.get(stage_key) != expected_selections.get(stage_key)
            )
            raise DispatchError(
                "finalization_conflict",
                "A subtitle stage selection changed while this run was active.",
                409,
                details={"changed_stage_keys": changed_stages},
            )
        source = session.get(Artifact, run.source_artifact_id)
        revision = session.get(DocumentRevision, run.source_revision_id)
        if source is None or revision is None or source.state == "deleted":
            raise DispatchError("source_changed", "The pinned source is no longer available.", 409)
        if source.state != run.source_state:
            raise DispatchError(
                "source_changed",
                "The pinned source state changed while this run was active.",
                409,
            )
        metadata_revision = str((source.metadata_json or {}).get("revision_id") or "")
        if (
            metadata_revision != run.source_revision_id
            or source.content_hash != run.source_content_hash
        ):
            raise DispatchError(
                "source_changed", "The pinned source revision or hash changed.", 409
            )
        current_head = session.scalar(
            select(Artifact)
            .where(
                Artifact.session_id == run.session_id,
                Artifact.role == run.output_role,
                Artifact.state == "current",
            )
            .order_by(Artifact.created_at.desc(), Artifact.id.desc())
        )
        if (current_head.id if current_head else None) != run.output_head_artifact_id:
            raise DispatchError(
                "finalization_conflict",
                "A newer subtitle result already exists for this session.",
                409,
                details={
                    "current_output_head_artifact_id": current_head.id if current_head else None
                },
            )
        batches = list(
            session.scalars(
                select(DispatchBatch)
                .where(DispatchBatch.dispatch_run_id == run.id)
                .order_by(DispatchBatch.ordinal)
            ).all()
        )
        if len(batches) != run.batch_count or any(batch.status != "completed" for batch in batches):
            raise DispatchError(
                "finalization_incomplete",
                "Not all dispatch batches are accepted.",
                409,
                retryable=True,
            )
        return source, revision, batches

    @staticmethod
    def _materialization_witness(
        run: DispatchRun, source: Artifact, revision: DocumentRevision, batches: list[DispatchBatch]
    ) -> dict[str, Any]:
        return deepcopy(
            {
                "run": {
                    key: getattr(run, key)
                    for key in (
                        "session_id",
                        "kind",
                        "source_artifact_id",
                        "source_revision_id",
                        "source_content_hash",
                        "source_state",
                        "source_language",
                        "target_language",
                        "output_role",
                        "output_head_artifact_id",
                        "selection_snapshot_json",
                        "settings_json",
                        "glossary_json",
                        "input_hash",
                        "batch_count",
                        "completed_batch_count",
                    )
                },
                "revision": {
                    key: getattr(revision, key)
                    for key in (
                        "id",
                        "document_id",
                        "content_hash",
                        "revision_number",
                    )
                },
                "source": {
                    key: getattr(source, key)
                    for key in ("id", "relative_path", "content_hash", "state")
                },
                "batches": [
                    (batch.id, batch.ordinal, batch.status, batch.output_hash, batch.submission_key)
                    for batch in batches
                ],
            }
        )

    def _capture_materialization(
        self, session: Session, run: DispatchRun
    ) -> _MaterializationSnapshot:
        self._require_run_access(session, run)
        source, revision, batches = self._check_materialization(session, run)
        timing_words, timing_reference = self._timing_reference(session, source)
        split_words, _ = (
            load_timing_reference(session, source)
            if any(
                item.get("split_boundary_ids")
                for batch in batches
                for item in (batch.normalized_output_json or [])
            )
            else ([], None)
        )
        segments = list(
            session.scalars(
                select(Segment)
                .where(
                    Segment.revision_id == revision.id,
                )
                .order_by(Segment.ordinal)
            ).all()
        )
        return _MaterializationSnapshot(
            _plain_row(run),
            _plain_row(source),
            _plain_row(revision),
            [_plain_row(batch) for batch in batches],
            [_plain_row(segment) for segment in segments],
            deepcopy(timing_words),
            deepcopy(split_words),
            deepcopy(timing_reference),
            self._materialization_witness(run, source, revision, batches),
        )

    def _prepare_materialization(
        self, snapshot: _MaterializationSnapshot
    ) -> _PreparedMaterialization:
        run, source = snapshot.run, snapshot.source
        batches = snapshot.batches
        values = [
            item
            for batch in batches
            for item in (batch.normalized_output_json or [])
            if str(item.get("text") or "").strip().upper() != "[REMOVE]"
        ]
        if not values:
            raise DispatchError(
                "invalid_model_response",
                "A dispatch run cannot remove every subtitle.",
                422,
            )
        # The rows below stay one for one with these.
        owners = [
            batch
            for batch in batches
            for item in (batch.normalized_output_json or [])
            if str(item.get("text") or "").strip().upper() != "[REMOVE]"
        ]
        accepted_values = values
        logical_values = None
        if (run.settings_json or {}).get("_logical_passages_version") == 1:
            split_ids = {
                int(cue_id)
                for item in values
                if item.get("split_boundary_ids")
                for cue_id in item["source_cue_ids"]
            }
            all_inputs = [item for batch in batches for item in (batch.input_json or [])]
            if split_ids:
                words = snapshot.split_words
                if not same_timing_language(
                    run.source_language, (snapshot.timing_reference or {}).get("language")
                ):
                    words = []
                all_inputs = [
                    {
                        **item,
                        "_passage": {
                            **item["_passage"],
                            "split_boundaries": split_boundaries(
                                item["_passage"],
                                words,
                                str(
                                    (snapshot.timing_reference or {}).get("revision_id")
                                    or run.source_revision_id
                                ),
                            ),
                        },
                    }
                    if int(item["index"]) in split_ids and item.get("_passage")
                    else item
                    for item in all_inputs
                ]
            input_passages = [item["_passage"] for item in all_inputs]
            logical_values = map_output_passages(values, input_passages)
            values = logical_values
        finalization_settings = (run.settings_json or {}).get("subtitle_finalization")
        accepted_srt = passage_srt(values)
        integrity = subtitle_text_integrity(accepted_srt, _values_srt(values))
        output_language = run.target_language if run.kind == "translation" else run.source_language
        timing_reference: dict[str, Any] | None = None
        # Existing durable runs keep their original publication contract.
        if isinstance(finalization_settings, dict):
            timing_words, timing_reference = snapshot.timing_words, snapshot.timing_reference
            output_language = (
                run.target_language if run.kind == "translation" else run.source_language
            )
            match_words = self._same_timing_language(
                output_language,
                (timing_reference or {}).get("language"),
            )
            try:
                values, integrity = _finalize_dispatch_values(
                    values,
                    {**finalization_settings, "subtitle_language": output_language},
                    timing_words=timing_words,
                    match_source_words=match_words,
                )
            except _TextRefused as error:
                refused = {owners[row].ordinal + 1: owners[row] for row in error.rows}
                if not refused:
                    raise RuntimeError(str(error)) from error
                raise _BatchReopened(
                    error.code,
                    f"{error} Change {_name_rows(accepted_values, error.rows)}: batch "
                    f"{', '.join(str(number) for number in refused)} is open again.",
                    list(refused.values()),
                ) from error
            if timing_reference:
                timing_reference = {**timing_reference, "word_matching_enabled": match_words}
        srt = _values_srt(values)
        try:
            source_path = self.artifacts.paths.managed_path(source.relative_path)
            source_stat = _stat_witness(source_path)
            if (
                sha256_file(source_path) != run.source_content_hash
                or _stat_witness(source_path) != source_stat
            ):
                raise DispatchError("source_changed", "The pinned source content changed.", 409)
        except (OSError, ValueError) as error:
            raise DispatchError(
                "source_changed", "The pinned source content is no longer available.", 409
            ) from error
        destination = self.session_dir_resolver(run.session_id) / (
            f"dispatch-{run.id}-{secrets.token_hex(16)}-{run.output_role}.srt"
        )
        destination.parent.mkdir(parents=True, exist_ok=True)
        created = False
        try:
            with destination.open("x", encoding="utf-8") as stream:
                created = True
                stream.write(srt)
            registration = self.artifacts.prepare_registration(destination)
            parents = overlap_indexes(
                [
                    (parent.start_ms, parent.end_ms)
                    if parent.start_ms is not None and parent.end_ms is not None
                    else (0, 0)
                    for parent in snapshot.source_segments
                ],
                [(int(item["start_ms"]), int(item["end_ms"])) for item in values],
            )
            logical_metadata = {}
            if logical_values is not None:
                # Reuse canonical packet construction before taking the writer.
                transient = Artifact(
                    content_hash=registration.content_hash, metadata_json={"revision_id": "pending"}
                )
                attach_passages(transient, logical_values, source=source)
                logical_metadata = {"logical_passages": transient.metadata_json["logical_passages"]}
            return _PreparedMaterialization(
                snapshot,
                destination,
                registration,
                values,
                logical_values,
                _segment_hash(values),
                parents,
                {
                    **logical_metadata,
                    "subtitle_finalization": finalization_settings,
                    "subtitle_diagnostics": {
                        **subtitle_export_diagnostics(
                            accepted_srt,
                            srt,
                            finalization_settings or {},
                            None,
                            language=output_language or "",
                            language_origin="dispatch_language",
                        ),
                        "text_integrity": integrity,
                    },
                    "subtitle_text_integrity": integrity,
                    "subtitle_boundary_timing_reference": timing_reference,
                    "uncertain_segment_count": sum(
                        str(item.get("review_state") or "") == "uncertain" for item in values
                    ),
                },
                source_stat,
            )
        except BaseException:
            if created:
                destination.unlink(missing_ok=True)
            raise

    def _publish_materialization(
        self, session: Session, run: DispatchRun, prepared: _PreparedMaterialization
    ) -> None:
        self._require_run_access(session, run)
        require_no_live_review_holds(session, run.session_id)
        if run.status == "completed":
            return
        source, revision, batches = self._check_materialization(session, run)
        if (
            run.status != "finalizing"
            or self._materialization_witness(run, source, revision, batches)
            != prepared.snapshot.witness
        ):
            raise DispatchError(
                "finalization_conflict",
                "The accepted dispatch inputs changed during finalization.",
                409,
            )
        values = prepared.values
        reuse_source_document = (
            run.kind == "correction"
            and source.role == "translation"
            and run.output_role == "translation"
        )
        if reuse_source_document:
            document = session.get(Document, revision.document_id)
            if (
                document is None
                or document.session_id != run.session_id
                or document.stage != run.output_role
                or revision.document_id != document.id
            ):
                raise DispatchError(
                    "source_revision_mismatch",
                    "The translation source document is no longer consistent.",
                    409,
                )
            next_revision_number = (
                int(
                    session.scalar(
                        select(func.max(DocumentRevision.revision_number)).where(
                            DocumentRevision.document_id == document.id
                        )
                    )
                    or 0
                )
                + 1
            )
            parent_revision_id = revision.id
        else:
            document = Document(
                session_id=run.session_id,
                stage=run.output_role,
                language=run.target_language if run.kind == "translation" else run.source_language,
            )
            session.add(document)
            session.flush()
            next_revision_number = 1
            parent_revision_id = None
        output_revision = DocumentRevision(
            document_id=document.id,
            parent_revision_id=parent_revision_id,
            revision_number=next_revision_number,
            content_hash=prepared.content_hash,
        )
        session.add(output_revision)
        session.flush()
        output_segments: list[Segment] = []
        for ordinal, item in enumerate(values):
            segment = Segment(
                revision_id=output_revision.id,
                ordinal=ordinal,
                start_ms=int(item["start_ms"]),
                end_ms=int(item["end_ms"]),
                text=str(item["text"]),
                speaker=str(item.get("speaker") or "").strip() or None,
                metadata_json={
                    "review_state": str(item.get("review_state") or "clear"),
                    "review_note": str(item.get("review_note") or ""),
                    "evidence_ids": list(item.get("evidence_ids") or []),
                    "uncertain_source_cue_ids": list(item.get("uncertain_source_cue_ids") or []),
                },
            )
            session.add(segment)
            output_segments.append(segment)
        session.flush()
        document.active_revision_id = output_revision.id
        session.add_all(
            [
                SegmentLineage(
                    parent_segment_id=prepared.snapshot.source_segments[parent_index].id,
                    child_segment_id=child.id,
                    relation="temporal_overlap",
                    sequence=sequence,
                )
                for child, indexes in zip(output_segments, prepared.parent_indexes, strict=True)
                for sequence, parent_index in enumerate(indexes)
            ]
        )
        # Passage outputs are patched by logical passage, so name those; the
        # display cues in ``values`` carry no patchable passage ID.
        filler = filler_check(
            prepared.logical_values if prepared.logical_values is not None else values,
            kind=run.kind,
            document_language=str(document.language or ""),
            settings=run.settings_json,
            logical=prepared.logical_values is not None,
        )
        artifact = self.artifacts.register_in_session(
            session,
            prepared.destination,
            _prepared=prepared.registration,
            kind="srt",
            role=run.output_role,
            session_id=run.session_id,
            parent_ids=[source.id],
            metadata={
                "dispatch_run_id": run.id,
                "source_artifact_id": source.id,
                "source_revision_id": revision.id,
                "document_id": document.id,
                "revision_id": output_revision.id,
                "stage": run.output_role,
                "dispatch_kind": run.kind,
                **(
                    {
                        "settings_fingerprint": dispatch_settings_fingerprint(
                            run.kind,
                            run.target_language
                            if run.kind == "translation"
                            else document.language,
                            output_role=run.output_role,
                        )
                    }
                    if run.kind in {"correction", "translation"}
                    else {}
                ),
                "language": document.language,
                **prepared.metadata,
                **({"filler_check": filler} if filler is not None else {}),
                **(
                    {
                        "logical_passages": {
                            **prepared.metadata["logical_passages"],
                            "display_revision_id": output_revision.id,
                        }
                    }
                    if "logical_passages" in prepared.metadata
                    else {}
                ),
            },
        )
        run.result_artifact_id = artifact.id
        run.result_revision_id = output_revision.id
        run.status = "completed"
        run.error_code = None
        run.error_message = None
        run.updated_at = utcnow()

    def _materialize(self, session: Session, run: DispatchRun) -> None:
        # Compatibility for internal callers that own their transaction.
        require_no_live_review_holds(session, run.session_id)
        prepared = self._prepare_materialization(self._capture_materialization(session, run))
        try:
            self._publish_materialization(session, run, prepared)
        except BaseException:
            prepared.destination.unlink(missing_ok=True)
            raise

    def _pending_receipt(
        self, session: Session, run: DispatchRun, batch_id: str | None
    ) -> tuple[dict[str, Any], int]:
        self._require_run_access(session, run)
        batch = self._receipt_batch(session, run, batch_id)
        return (
            self._with_filler_check(session, run, self._submit_payload(run, batch)),
            200 if run.status == "completed" else 202,
        )

    def finalize_pending(
        self,
        run_id: str,
        *,
        batch_id: str | None = None,
        complete: Callable[[Session, dict[str, Any], int], None] | None = None,
        error_payload: Callable[[DispatchError], dict[str, Any]] | None = None,
    ) -> tuple[dict[str, Any], int]:
        """Prepare without a writer, then publish one immutable winning result."""
        prepared: _PreparedMaterialization | None = None
        try:
            with self.database.snapshot_session() as session:
                run = session.get(DispatchRun, run_id)
                if run is None:
                    raise DispatchError("not_found", "Dispatch run not found.", 404)
                require_no_live_review_holds(session, run.session_id)
                receipt = self._pending_receipt(session, run, batch_id)
                snapshot = (
                    self._capture_materialization(session, run)
                    if run.status == "finalizing"
                    else None
                )
            if snapshot is None:
                if complete is None:
                    return receipt

                def finish(session: Session) -> tuple[dict[str, Any], int]:
                    run = session.get(DispatchRun, run_id)
                    if run is None:
                        raise DispatchError("not_found", "Dispatch run not found.", 404)
                    result, status = self._pending_receipt(session, run, batch_id)
                    complete(session, result, status)
                    return result, status

                return self.database.run_immediate(finish)
            prepared = self._prepare_materialization(snapshot)
            source_path = self.artifacts.paths.managed_path(snapshot.source.relative_path)
            if _stat_witness(source_path) != prepared.source_stat:
                raise DispatchError("source_changed", "The pinned source content changed.", 409)

            def publish(session: Session) -> tuple[dict[str, Any], int]:
                run = session.get(DispatchRun, run_id)
                if run is None:
                    raise DispatchError("not_found", "Dispatch run not found.", 404)
                require_no_live_review_holds(session, run.session_id)
                self._publish_materialization(session, run, prepared)
                result, status = self._pending_receipt(session, run, batch_id)
                if complete is not None:
                    complete(session, result, status)
                return result, status

            return self.database.run_immediate(publish)
        except (
            DispatchError,
            OSError,
            RuntimeError,
            SQLAlchemyError,
            TypeError,
            ValueError,
        ) as error:
            if is_sqlite_busy(error):
                with self.database.snapshot_session() as session:
                    run = session.get(DispatchRun, run_id)
                    if run is None:
                        raise DispatchError("not_found", "Dispatch run not found.", 404) from error
                    return self._pending_receipt(session, run, batch_id)

            failure_error = error
            failure_payload = None
            if isinstance(failure_error, DispatchError):
                details = (
                    dict(failure_error.details) if isinstance(failure_error.details, dict) else {}
                )
                details.update({"batch_accepted": True, "run_id": run_id})
                failure_error.details = details
                if error_payload is not None:
                    failure_payload = error_payload(failure_error)

            def fail(session: Session) -> tuple[dict[str, Any], int]:
                run = session.get(DispatchRun, run_id)
                if run is None:
                    raise DispatchError("not_found", "Dispatch run not found.", 404)
                self._require_run_access(session, run)
                if run.status != "finalizing":
                    result, status = self._pending_receipt(session, run, batch_id)
                    if complete is not None:
                        complete(session, result, status)
                    return result, status
                if isinstance(failure_error, _BatchReopened):
                    self._reopen_batches(session, run, failure_error)
                    result, status = self._pending_receipt(session, run, batch_id)
                    if complete is not None:
                        complete(session, result, status)
                    return result, status
                run.status = "failed" if isinstance(failure_error, DispatchError) else "finalizing"
                run.error_code = (
                    failure_error.code
                    if isinstance(failure_error, DispatchError)
                    else "materialization_failed"
                )
                run.error_message = str(failure_error)[:2000]
                run.updated_at = utcnow()
                result, status = self._pending_receipt(session, run, batch_id)
                if complete is not None:
                    if isinstance(failure_error, DispatchError):
                        if failure_payload is not None:
                            complete(session, failure_payload, failure_error.status)
                    else:
                        complete(session, result, status)
                return result, status

            try:
                result = self.database.run_immediate(fail)
            except SQLAlchemyError as failure:
                if not is_sqlite_busy(failure):
                    raise
                with self.database.snapshot_session() as session:
                    run = session.get(DispatchRun, run_id)
                    if run is None:
                        raise DispatchError(
                            "not_found", "Dispatch run not found.", 404
                        ) from failure
                    return self._pending_receipt(session, run, batch_id)
            if isinstance(error, DispatchError) and result[0]["status"] == "failed":
                raise
            return result
        finally:
            if prepared is not None:
                # The unique attempt path can never name another attempt's output.
                # A committed registration wins even if response construction fails.
                try:
                    with self.database.snapshot_session() as session:
                        registered = session.scalar(
                            select(Artifact.id).where(
                                Artifact.relative_path == prepared.registration.relative_path,
                            )
                        )
                    if registered is None:
                        prepared.destination.unlink(missing_ok=True)
                except (OSError, SQLAlchemyError):
                    pass
