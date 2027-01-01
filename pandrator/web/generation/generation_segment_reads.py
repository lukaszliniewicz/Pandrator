"""Generation-segment inspection reads and pure response projections."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select
from sqlalchemy import text as sql_text
from sqlalchemy.orm import Session, load_only
from sqlalchemy.sql.elements import ColumnElement, TextClause

from ..access.contracts import ProjectAction
from ..access.current_session_policy import require_current_session_access
from ..cast.plan_blocks import HEADING_MERGE_REASON, HEADING_NODE_KINDS
from ..db.database import Database
from ..db.frozen_scope import frozen_block_scope, settings_beyond_scope
from ..db.model_base import as_utc
from ..db.models import (
    Artifact,
    AudioTake,
    GenerationPlan,
    GenerationPlanRevision,
    GenerationRun,
    GenerationSegment,
    SessionRecord,
)
from ..settings.workspace_settings import WorkspaceSettingsService
from .generation_review_list import REVIEW_PAGE_LIMIT, review_blocks
from .generation_run_selection import resolve_generation_run_take_ids

if TYPE_CHECKING:
    from ..cast.project_segment_speech import SegmentSpeechReferenceIndex


def _speaks_current_words(artifact: Any, block: Any, *, stale: bool) -> bool:
    """Whether a take says what its passage says now.

    The recorded words decide, so a passage that is stale for another voice alone
    keeps a current take. An old take without that record follows the passage.
    """

    from ..plans.speech_plan_audio_reuse import take_words_match

    match = take_words_match(artifact.metadata_json if artifact is not None else {}, block)
    return not stale if match is None else match


def _take_payload(
    take: AudioTake,
    artifact: Artifact | None,
    *,
    audio_settings: Mapping[str, Any] | None = None,
    allow_assembly_silences: bool = True,
    is_current: bool = True,
) -> dict[str, Any]:
    raw_metadata = (artifact.metadata_json or {}) if artifact is not None else {}
    metadata = raw_metadata if isinstance(raw_metadata, Mapping) else {}
    rendered_voices = []
    seen = set()
    render_parts = metadata.get("render_parts")
    for part in render_parts if isinstance(render_parts, list) else []:
        if not isinstance(part, Mapping):
            continue
        key = (part.get("voice"), tuple(part.get("speaker_ids") or []), part.get("source"))
        if key not in seen:
            seen.add(key)
            rendered_voices.append(
                {
                    "voice": key[0],
                    "speaker_ids": list(key[1]),
                    "speaker_labels": list(part.get("speaker_labels") or []),
                    "source": key[2],
                }
            )
    insertions = ()
    if allow_assembly_silences and isinstance(metadata, Mapping):
        try:
            from ..cast.assembly_silences import render_part_silences

            insertions = render_part_silences(metadata, audio_settings)
        except (AttributeError, TypeError, ValueError):
            # Old or malformed metadata does not authorize adding audio to a take.
            insertions = ()
    assembly_silences = [
        {
            "at_ms": insertion.offset_frames * 1000 / insertion.sample_rate_hz,
            "duration_ms": insertion.duration_ms,
        }
        for insertion in insertions
    ]
    return {
        "id": take.id,
        "generation_run_id": take.generation_run_id,
        "generation_task_run_id": metadata.get("generation_task_run_id"),
        "artifact_id": take.artifact_id,
        "parent_take_id": take.parent_take_id,
        "kind": take.kind,
        "status": take.status,
        "duration_ms": take.duration_ms,
        "is_active": take.is_active,
        "revision": take.revision,
        "created_at": as_utc(take.created_at).isoformat(),
        "source_text": metadata.get("source_text"),
        "synthesized_text": metadata.get("synthesized_text"),
        "llm_optimized": bool(metadata.get("llm_optimized")),
        "llm_model": metadata.get("llm_model"),
        "audio_verification": metadata.get("audio_verification"),
        "rendered_voices": rendered_voices,
        "assembly_silences": assembly_silences,
        "is_reused": bool(
            metadata.get("generation_run_id")
            and metadata["generation_run_id"] != take.generation_run_id
        ),
        "is_current": is_current,
    }


@dataclass(slots=True)
class _PageTakes:
    """The recordings of the passages on one page."""

    # The recording that each passage plays in the chosen run, None for the project as it is.
    pinned: Mapping[str, str] | None = None
    by_segment: dict[str, list[AudioTake]] = field(default_factory=dict)
    artifacts: dict[str, Artifact] = field(default_factory=dict)
    # What is said of recordings that were counted, not loaded.
    stats: dict[str, dict[str, Any]] = field(default_factory=dict)

    def of(self, segment_id: str) -> list[AudioTake]:
        return self.by_segment.get(segment_id, [])

    def played(self, segment_id: str) -> tuple[AudioTake | None, Artifact | None]:
        for take in self.of(segment_id):
            if take.is_active if self.pinned is None else take.id == self.pinned.get(segment_id):
                return take, self.artifacts.get(take.artifact_id) if take.artifact_id else None
        return None, None


# The fields that are worked out from the recordings. An answer without them reads none.
_TAKE_FIELDS = (
    "takes",
    "effective_take",
    "history_take_id",
    "active_take_id",
    "take_count",
    "take_history_loaded",
    "has_usable_take",
    "audio_reuse_reason",
    "has_reusable_take",
)
# What a search asks for to show where its words are. A page of only these is
# small, so it may hold more matches than a page of whole rows.
_MATCH_FIELDS = frozenset({"id", "ordinal", "revision", "text", "optimized_text", "search_matches"})
SEARCH_PAGE_LIMIT = 2000

# Marks of a doubtful boundary, set when the text was divided into passages.
_RISK_FLAG_COUNT = func.coalesce(
    func.json_array_length(
        func.json_extract(GenerationSegment.speech_block_provenance_json, "$.risk_flags")
    ),
    0,
)


class GenerationSegmentReader:
    """Read generation segments and retain validated run-specific take semantics."""

    def __init__(self, database: Database, settings: WorkspaceSettingsService):
        self.database = database
        self.settings = settings

    def list_segments(
        self,
        session_id: str,
        *,
        cursor: int = 0,
        limit: int = 100,
        status: str | None = None,
        marked: bool | None = None,
        verification: str | None = None,
        generation_run_id: str | None = None,
        audio_version_side: str = "after",
        take_history: str = "full",
        plan_revision_id: str | None = None,
        view: str = "full",
        fields: list[str] | None = None,
        segment_ids: list[str] | None = None,
        end_ordinal: int | None = None,
        around_ordinal: int | None = None,
        source_cue_id: str | None = None,
        radius: int = 2,
        q: str | None = None,
        match_case: bool = False,
        whole_word: bool = False,
        text_field: str = "text",
        boundary_flags: bool | None = None,
        operation: str = "summary",
        doubtful_only: bool = False,
    ) -> dict[str, Any]:
        from .generation_audio_versions import audio_version_take_ids
        from .generation_review import project_segments

        for allowed, value, message in (
            ({"selected", "full"}, take_history, "take_history must be 'selected' or 'full'."),
            ({"summary", "full"}, operation, "operation must be 'summary' or 'full'."),
            ({None, "issues"}, verification, "verification must be 'issues' when supplied."),
            ({"text", "spoken"}, text_field, "text_field must be 'text' or 'spoken'."),
            (
                {"before", "after"},
                audio_version_side,
                "Audio version side must be before or after.",
            ),
        ):
            if value not in allowed:
                raise ValueError(message)
        project_segments({"items": []}, view=view, fields=fields)
        if doubtful_only and view != "review":
            raise ValueError("doubtful_only needs view=review.")
        if segment_ids is not None:
            if not 1 <= len(segment_ids) <= 100 or len(set(segment_ids)) != len(segment_ids):
                raise ValueError("segment_ids must contain 1–100 unique identifiers.")
            if around_ordinal is not None or source_cue_id is not None:
                raise ValueError("Choose explicit segment IDs or contextual inspection.")
        if radius < 0 or radius > 25:
            raise ValueError("Inspection radius must be between 0 and 25 blocks.")
        if around_ordinal is not None and source_cue_id is not None:
            raise ValueError(
                "Choose either a block ordinal or a source cue for contextual inspection."
            )
        if around_ordinal is not None and around_ordinal < 0:
            raise ValueError("Block ordinals cannot be negative.")
        if q is not None and len(q) > 4000:
            raise ValueError("Search query must be at most 4000 characters.")
        asked = set(fields or ())
        most = REVIEW_PAGE_LIMIT if view == "review" else 250
        if q and fields is not None and asked <= _MATCH_FIELDS:
            most = SEARCH_PAGE_LIMIT
        limit = max(1, min(int(limit), most))

        def wants(*names: str, views: tuple[str, ...] = ("full",)) -> bool:
            """Whether the answer carries one of these fields; the others are not worked out."""
            return view in views if fields is None else not asked.isdisjoint(names)

        audio_snapshot, _ = self.settings.resolve(session_id, sections=["tts", "audio", "text"])
        # The words depend on these too, the audio identity does not.
        text_settings = audio_snapshot.pop("text", {})
        with self.database.session() as session:
            require_current_session_access(session, session_id, ProjectAction.READ)
            session_record = session.get(SessionRecord, session_id)
            if session_record is None:
                raise KeyError(session_id)
            selected_run = None
            pinned = None
            if generation_run_id:
                selected_run = session.get(GenerationRun, generation_run_id)
                if selected_run is None or selected_run.session_id != session_id:
                    raise KeyError(generation_run_id)
                pinned = audio_version_take_ids(selected_run, audio_version_side)
            if audio_version_side == "before" and pinned is None:
                raise ValueError("A before view requires a recast audio version.")
            plan = session.scalar(
                select(GenerationPlan).where(GenerationPlan.session_id == session_id)
            )
            if plan is None or not plan.active_revision_id:
                return {
                    "items": [],
                    "next_cursor": None,
                    "total": 0,
                    "boundary_flag_count": 0,
                    "plan_revision_id": None,
                    "plan_revision_number": None,
                    "parent_revision_id": None,
                    "operation_json": {},
                    "operation_json_omitted": [],
                    "speech_block_settings": {},
                }
            if selected_run is None:
                plan_revision_id = plan_revision_id or plan.active_revision_id
            elif plan_revision_id and selected_run.plan_revision_id != plan_revision_id:
                raise ValueError(
                    "The selected run does not use the requested speech-plan revision."
                )
            else:
                plan_revision_id = selected_run.plan_revision_id
            plan_revision = session.get(GenerationPlanRevision, plan_revision_id)
            if plan_revision is None or plan_revision.plan_id != plan.id:
                raise KeyError(plan_revision_id)
            speech_block_settings = {
                key: value
                for key, value in dict(plan_revision.settings_json or {}).items()
                if str(key).startswith("speech_block_")
            }

            # Which passages match, and which of them are asked for.
            found = (
                _search(
                    session,
                    plan_revision_id,
                    q,
                    spoken=text_field == "spoken",
                    match_case=match_case,
                    whole_word=whole_word,
                )
                if q
                else None
            )
            filters = _conditions(
                session,
                plan_revision_id,
                segment_ids=segment_ids,
                found=found,
                status=status,
                marked=marked,
                boundary_flags=boundary_flags,
                with_issues=verification == "issues",
            )
            if around_ordinal is not None:
                cursor, end_ordinal = max(0, around_ordinal - radius), around_ordinal + radius
            if source_cue_id is not None:
                first, last = _span_of_cue(session, plan_revision_id, source_cue_id)
                cursor, end_ordinal = max(0, first - radius), last + radius
            page_filters = [*filters, GenerationSegment.ordinal >= max(0, cursor)]
            if end_ordinal is not None:
                if end_ordinal < max(0, cursor):
                    raise ValueError("The end ordinal must not precede the requested start.")
                # A visible/context window limits rows, not the matching plan
                # count. Otherwise refreshing eight rows shrinks the header
                # from the full plan size to eight.
                page_filters.append(GenerationSegment.ordinal <= end_ordinal)
            if view == "review":
                return self._review_page(
                    session,
                    plan,
                    plan_revision,
                    speech_block_settings,
                    filters=filters,
                    page_filters=page_filters,
                    limit=limit,
                    doubtful_only=doubtful_only,
                    operation=operation,
                )
            rows = list(
                session.scalars(
                    select(GenerationSegment)
                    .where(*page_filters)
                    .order_by(GenerationSegment.ordinal)
                    .limit(limit + 1)
                ).all()
            )
            has_more = len(rows) > limit
            rows = rows[:limit]

            # What the page says about each of them.
            is_audiobook = session_record.workflow_kind == "audiobook"
            run_settings: Mapping[str, Any] = {}
            if selected_run is not None:
                if isinstance(selected_run.settings_snapshot_json, Mapping):
                    run_settings = selected_run.settings_snapshot_json
                if rows and pinned is None:
                    # Match assembly's chronological cutoff, not whichever newer
                    # take happens to be active while reviewing an earlier run.
                    pinned = resolve_generation_run_take_ids(
                        session, selected_run, segment_ids=[row.id for row in rows]
                    )
            needs_pauses = wants("assembly_silence_after_ms") and is_audiobook
            needs_reasons = bool(rows) and wants(
                "audio_reuse_reason", "has_reusable_take", views=("full", "compact")
            )
            from ..plans.generation_performance_snapshot import performance_runtime_settings
            from ..plans.speech_plan_context import plan_signature

            # Both the boundary pause freeze and the audio identity freeze check
            # an adopted speaker plan against the revision's signature. They
            # run in one transaction, so one read gives both the same value.
            shared_signature = (
                plan_signature(session, plan_revision_id)
                if (needs_pauses or needs_reasons)
                and any(
                    spoken.get("performance_enabled") or spoken.get("casting_enabled")
                    for spoken in map(performance_runtime_settings, (run_settings, audio_snapshot))
                )
                else None
            )
            pauses = None
            if wants("assembly_silence_after_ms"):
                pauses = (
                    _assembly_pauses(
                        session,
                        plan_revision_id,
                        rows,
                        selected_run,
                        run_settings,
                        audio_snapshot,
                        base_signature=shared_signature,
                    )
                    if is_audiobook
                    else {}
                )
            takes = (
                _page_takes(session, rows, pinned, every_take=take_history == "full")
                if fields is None or not asked.isdisjoint(_TAKE_FIELDS)
                else _PageTakes(pinned=pinned)
            )

            from ..cast.project_segment_speech import SegmentSpeechReferenceIndex
            from ..plans.generation_audio_identity import reuse_identity_basis
            from ..plans.speech_annotation_view import annotation_view_by_segment
            from .generation_failure_reads import standing_failures_for_segments

            # One basis helper keeps these rows and the revision review counters
            # comparing against the same settings for the same request.
            identity_snapshot, _basis = reuse_identity_basis(selected_run, audio_snapshot)
            references = SegmentSpeechReferenceIndex(session)
            describe = _PassageView(
                takes=takes,
                pauses=pauses,
                annotations=(
                    annotation_view_by_segment(session, plan_revision_id, rows, selected_run)
                    if view == "full" and fields is None
                    else {}
                ),
                voices=(
                    _saved_voices(
                        session, session_id, plan_revision_id, rows, references, identity_snapshot
                    )
                    if wants("retained_voice")
                    else {}
                ),
                failures=standing_failures_for_segments(
                    session,
                    session_id,
                    [row.id for row in rows],
                    plan_revision_id=plan_revision_id,
                ),
                with_structure=wants("passage_structure"),
                is_audiobook=is_audiobook,
                audio_settings=(run_settings if selected_run is not None else audio_snapshot).get(
                    "audio"
                ),
            )
            items = [describe(row) for row in rows]
            if q is not None:
                for item in items:
                    item["search_matches"] = (found or {}).get(item["id"], [])
            if needs_reasons:
                reasons = _reuse_reasons(
                    session,
                    plan_revision_id,
                    rows,
                    takes,
                    references,
                    identity_snapshot,
                    text_settings,
                    of_run=selected_run is not None,
                    plan_signature=shared_signature,
                )
                for item in items:
                    item["audio_reuse_reason"] = reasons[item["id"]]
                    item["has_reusable_take"] = reasons[item["id"]] == "reusable"
            total = int(
                session.scalar(select(func.count()).select_from(GenerationSegment).where(*filters))
                or 0
            )
            boundary_flag_count = int(
                session.scalar(
                    select(func.count())
                    .select_from(GenerationSegment)
                    .where(
                        GenerationSegment.plan_revision_id == plan_revision_id,
                        GenerationSegment.removed.is_(False),
                        _RISK_FLAG_COUNT > 0,
                    )
                )
                or 0
            )
            operation_json, operation_json_omitted = summarize_operation(
                plan_revision.operation_json, full=operation == "full"
            )
            return project_segments(
                {
                    "items": items,
                    "next_cursor": rows[-1].ordinal + 1 if rows and has_more else None,
                    "total": total,
                    "boundary_flag_count": boundary_flag_count,
                    "plan_revision_id": plan_revision_id,
                    "active_plan_revision_id": plan.active_revision_id,
                    "is_active_revision": plan_revision_id == plan.active_revision_id,
                    "plan_revision_number": plan_revision.revision_number,
                    "parent_revision_id": plan_revision.parent_revision_id,
                    "operation_json": operation_json,
                    "operation_json_omitted": operation_json_omitted,
                    "speech_block_settings": speech_block_settings,
                },
                view=view,
                fields=fields,
            )

    @staticmethod
    def _review_page(
        session,
        plan: GenerationPlan,
        plan_revision: GenerationPlanRevision,
        speech_block_settings: dict[str, Any],
        *,
        filters: list[ColumnElement[bool] | TextClause],
        page_filters: list[ColumnElement[bool] | TextClause],
        limit: int,
        doubtful_only: bool,
        operation: str,
    ) -> dict[str, Any]:
        """The short review list: no takes, voices or audio identity."""
        # Pauses and doubts need each block's neighbours, so read them all.
        everything = session.scalars(
            select(GenerationSegment)
            .options(
                load_only(
                    GenerationSegment.ordinal,
                    GenerationSegment.revision,
                    GenerationSegment.text,
                    GenerationSegment.speaker,
                    GenerationSegment.speech_block_provenance_json,
                )
            )
            .where(
                GenerationSegment.plan_revision_id == plan_revision.id,
                GenerationSegment.removed.is_(False),
            )
            .order_by(GenerationSegment.ordinal)
        ).all()
        blocks = {
            block["id"]: block
            for block in review_blocks(everything)
            if not doubtful_only or block["doubts"]
        }

        def matching(conditions) -> list[dict[str, Any]]:
            ids = session.scalars(
                select(GenerationSegment.id).where(*conditions).order_by(GenerationSegment.ordinal)
            )
            return [blocks[item] for item in ids if item in blocks]

        items = matching(page_filters)
        page = items[:limit]
        operation_json, operation_json_omitted = summarize_operation(
            plan_revision.operation_json, full=operation == "full"
        )
        return {
            "items": page,
            "view": "review",
            "next_cursor": page[-1]["ordinal"] + 1 if len(items) > limit else None,
            "total": len(matching(filters)),
            "plan_revision_id": plan_revision.id,
            "active_plan_revision_id": plan.active_revision_id,
            "is_active_revision": plan_revision.id == plan.active_revision_id,
            "plan_revision_number": plan_revision.revision_number,
            "parent_revision_id": plan_revision.parent_revision_id,
            "operation_json": operation_json,
            "operation_json_omitted": operation_json_omitted,
            "speech_block_settings": speech_block_settings,
        }


OPERATION_SUMMARY_VALUE_BYTES = 4096


def _search(
    session: Session,
    plan_revision_id: str,
    q: str,
    *,
    spoken: bool,
    match_case: bool,
    whole_word: bool,
) -> dict[str, list[dict[str, int]]]:
    """Where the words occur, for each passage that has them."""

    from .generation_search import literal_matches

    found: dict[str, list[dict[str, int]]] = {}
    for row in session.execute(
        select(
            GenerationSegment.id, GenerationSegment.text, GenerationSegment.optimized_text
        ).where(GenerationSegment.plan_revision_id == plan_revision_id)
    ).all():
        text = (row.optimized_text if spoken and row.optimized_text else row.text) or ""
        matches = literal_matches(text, q, match_case=match_case, whole_word=whole_word)
        if matches:
            found[row.id] = matches
    return found


def _conditions(
    session: Session,
    plan_revision_id: str,
    *,
    segment_ids: list[str] | None,
    found: dict[str, list[dict[str, int]]] | None,
    status: str | None,
    marked: bool | None,
    boundary_flags: bool | None,
    with_issues: bool,
) -> list[ColumnElement[bool] | TextClause]:
    """Which passages of the plan match what was asked."""

    filters: list[ColumnElement[bool] | TextClause] = [
        GenerationSegment.plan_revision_id == plan_revision_id
    ]
    if segment_ids is not None:
        known = set(
            session.scalars(
                select(GenerationSegment.id).where(
                    GenerationSegment.plan_revision_id == plan_revision_id,
                    GenerationSegment.id.in_(segment_ids),
                )
            )
        )
        if known != set(segment_ids):
            raise ValueError("Some segment IDs do not belong to the selected speech revision.")
        filters.append(GenerationSegment.id.in_(segment_ids))
    if found is not None:
        filters.append(
            sql_text(
                "generation_segments.id IN (SELECT value FROM json_each(:matched_ids_json))"
            ).bindparams(matched_ids_json=json.dumps(list(found)))
        )
    if status:
        filters.append(GenerationSegment.status == status)
    if marked is not None:
        filters.append(GenerationSegment.marked.is_(marked))
    if boundary_flags is not None:
        filters.append(GenerationSegment.removed.is_(False))
        filters.append(_RISK_FLAG_COUNT > 0 if boundary_flags else _RISK_FLAG_COUNT == 0)
    if with_issues:
        verification_status = Artifact.metadata_json["audio_verification"]["status"].as_string()
        filters.append(
            select(AudioTake.id)
            .join(Artifact, Artifact.id == AudioTake.artifact_id)
            .where(
                AudioTake.generation_segment_id == GenerationSegment.id,
                AudioTake.is_active.is_(True),
                verification_status.in_(("warning", "failed")),
            )
            .exists()
        )
    return filters


def _span_of_cue(session: Session, plan_revision_id: str, source_cue_id: str) -> tuple[int, int]:
    """The first and the last passage that a cue of the source went into."""

    from .generation_review import source_reference_values

    ordinals = [
        ordinal
        for ordinal, source_ids, provenance in session.execute(
            select(
                GenerationSegment.ordinal,
                GenerationSegment.source_segment_ids_json,
                GenerationSegment.speech_block_provenance_json,
            ).where(GenerationSegment.plan_revision_id == plan_revision_id)
        )
        if str(source_cue_id) in source_reference_values(provenance, source_ids)
    ]
    if not ordinals:
        raise ValueError("No speech blocks reference the requested source cue in this revision.")
    return min(ordinals), max(ordinals)


def _assembly_pauses(
    session: Session,
    plan_revision_id: str,
    rows: list[GenerationSegment],
    selected_run: GenerationRun | None,
    run_settings: Mapping[str, Any],
    audio_snapshot: dict[str, Any],
    *,
    base_signature: str | None = None,
) -> dict[str, int]:
    """The pause after each passage in the finished audiobook."""

    from ..plans.speech_boundaries import (
        assembly_pause,
        freeze_current_boundaries,
        resolve_run_boundaries,
    )

    audio_settings = audio_snapshot.get("audio") or {}
    spoken = [row for row in rows if not row.removed]
    if spoken and int(audio_settings.get("voice_change_silence_ms") or 0) > 0:
        # The voice-change minimum needs each row's next block.
        in_plan = (
            GenerationSegment.plan_revision_id == plan_revision_id,
            GenerationSegment.removed.is_(False),
        )
        next_ordinals = [
            select(func.min(GenerationSegment.ordinal))
            .where(*in_plan, GenerationSegment.ordinal > row.ordinal)
            .scalar_subquery()
            for row in spoken
        ]
        successors = session.scalars(
            select(GenerationSegment)
            .where(*in_plan, GenerationSegment.ordinal.in_(next_ordinals))
            .order_by(GenerationSegment.ordinal)
            .limit(len(spoken))
        ).all()
        spoken = sorted(
            {row.id: row for row in (*spoken, *successors)}.values(), key=lambda row: row.ordinal
        )
    boundaries: dict[str, dict[str, Any]] = {}
    if spoken and selected_run is not None:
        # The run's boundary facts with the current pause settings: what
        # assembling this run now gives.
        boundaries = resolve_run_boundaries(
            session,
            plan_revision_id,
            run_settings,
            audio_settings,
            segments=spoken,
            run_id=selected_run.id,
        )
    elif spoken:
        # Use the same resolved provider/project settings as the audio
        # identity, without a second read.
        boundaries = freeze_current_boundaries(
            session,
            plan_revision_id,
            audio_settings,
            audio_snapshot.get("tts") or {},
            segments=spoken,
            cast_refusal="warn",
            base_signature=base_signature,
        )
    snapshot = {"speech_boundaries": boundaries}
    return {
        row.id: 0 if row.node_kind == "subtitle_cue" else assembly_pause(row, snapshot)
        for row in rows
    }


def _page_takes(
    session: Session,
    rows: list[GenerationSegment],
    pinned: Mapping[str, str] | None,
    *,
    every_take: bool,
) -> _PageTakes:
    """The recordings of a page: all of them, or the played ones with a count."""

    page = _PageTakes(pinned=pinned)
    if not rows:
        return page
    of_page = AudioTake.generation_segment_id.in_([row.id for row in rows])
    if every_take:
        wanted = select(AudioTake).where(of_page).order_by(AudioTake.created_at.desc())
    else:
        known: dict[str, list[Any]] = {}
        for take in session.execute(
            select(
                AudioTake.id,
                AudioTake.generation_segment_id,
                AudioTake.is_active,
                AudioTake.status,
                AudioTake.artifact_id,
            )
            .where(of_page)
            .order_by(AudioTake.created_at.desc())
        ):
            known.setdefault(take.generation_segment_id, []).append(take)
        played: set[str] = set()
        for row in rows:
            takes = known.get(row.id, [])
            active = [take for take in takes if take.is_active]
            chosen = pinned.get(row.id) if pinned is not None else active[0].id if active else None
            loaded = chosen is not None and any(take.id == chosen for take in takes)
            if chosen is not None and loaded:
                played.add(chosen)
            usable = next(
                (take for take in active if take.status == "completed" and take.artifact_id), None
            )
            page.stats[row.id] = {
                "take_count": len(takes),
                "take_history_loaded": len(takes) == int(loaded),
                "active_take_id": usable.id if usable is not None else None,
                "has_usable_take": usable is not None and row.status == "completed",
            }
        if not played:
            return page
        wanted = select(AudioTake).where(AudioTake.id.in_(played))
    artifact_ids = []
    for take in session.scalars(wanted):
        page.by_segment.setdefault(take.generation_segment_id, []).append(take)
        if take.artifact_id:
            artifact_ids.append(take.artifact_id)
    if artifact_ids:
        artifacts = select(Artifact).where(Artifact.id.in_(artifact_ids))
        if not every_take:
            artifacts = artifacts.options(
                load_only(
                    Artifact.id, Artifact.state, Artifact.metadata_json, Artifact.content_hash
                )
            )
        page.artifacts = {artifact.id: artifact for artifact in session.scalars(artifacts)}
    return page


def _saved_voices(
    session: Session,
    session_id: str,
    plan_revision_id: str,
    rows: list[GenerationSegment],
    references: SegmentSpeechReferenceIndex,
    identity_snapshot: dict[str, Any],
) -> dict[str, Any]:
    """The voices kept for single passages, by their slot."""

    from ..cast.generation_rendering import _canonical_segment_slot
    from ..cast.project_segment_speech import uses_segment_speech_references
    from ..cast.project_speech_references import list_project_speech_references
    from ..plans.generation_performance_snapshot import performance_runtime_settings

    if not uses_segment_speech_references(performance_runtime_settings(identity_snapshot)):
        return {}
    # Added to what the index remembers: the check for reuse reads the same index, and
    # a removed passage is judged with its own voice too.
    voices = references.for_revision(session_id, plan_revision_id)
    removed = [
        slot
        for row in rows
        if row.removed and (slot := _canonical_segment_slot(row.id)) is not None
    ]
    if any(row.removed for row in rows):
        for value in list_project_speech_references(
            session,
            session_id,
            slot_keys=removed,
            authorization_guard=lambda current: require_current_session_access(current, session_id),
        ):
            voices[value.slot_key] = value
    return voices


@dataclass(frozen=True, slots=True)
class _PassageView:
    """What the page says about a passage, from what was read for all of them."""

    takes: _PageTakes
    # None where the answer has no pauses.
    pauses: dict[str, int] | None
    annotations: dict[str, dict[str, Any]]
    voices: dict[str, Any]
    failures: dict[str, Any]
    with_structure: bool
    is_audiobook: bool
    audio_settings: Any

    def __call__(self, row: GenerationSegment) -> dict[str, Any]:
        from ..cast.project_segment_speech import retained_voice_projection
        from ..subtitles.passage_markers import describe_passages

        item: dict[str, Any] = {
            "id": row.id,
            "ordinal": row.ordinal,
            "node_kind": row.node_kind,
            "merge_blocked_reason": (
                HEADING_MERGE_REASON if row.node_kind in HEADING_NODE_KINDS else None
            ),
            "paragraph_break_after": row.paragraph_break_after,
            "speaker": row.speaker,
            "text": row.text,
            "source_segment_ids": list(row.source_segment_ids_json or []),
            "speech_block_provenance": dict(row.speech_block_provenance_json or {}),
            "alignment_group": row.alignment_group,
            "optimized_text": row.optimized_text,
            "speech_plan": dict(row.speech_plan_json or {}),
            **self.annotations.get(row.id, {}),
            "optimization_status": row.optimization_status,
            "optimization_reviewed": row.optimization_reviewed,
            "optimization_model": row.optimization_model,
            "voice_id": row.voice_id,
            "voice": row.voice,
            "language": row.language,
            "silence_after_ms": row.silence_after_ms,
            "marked": row.marked,
            "removed": row.removed,
            "status": row.status,
            "failure": self.failures.get(row.id),
            "revision": row.revision,
            "takes": [self._take(row, take) for take in self.takes.of(row.id)],
            **self.takes.stats.get(row.id, {}),
            "effective_take": self._effective_take(row.id),
        }
        if self.with_structure:
            item["passage_structure"] = describe_passages(row)
        if self.pauses is not None:
            item["assembly_silence_after_ms"] = self.pauses.get(row.id, 0)
        if f"segment:{row.id}" in self.voices:
            item["retained_voice"] = retained_voice_projection(self.voices[f"segment:{row.id}"])
        if self.takes.pinned is not None:
            item["history_take_id"] = self.takes.pinned.get(row.id)
        return item

    def _take(self, row: GenerationSegment, take: AudioTake) -> dict[str, Any]:
        artifact = self.takes.artifacts.get(str(take.artifact_id or ""))
        return _take_payload(
            take,
            artifact,
            audio_settings=self.audio_settings
            if isinstance(self.audio_settings, Mapping)
            else None,
            allow_assembly_silences=self.is_audiobook and row.node_kind != "subtitle_cue",
            is_current=_speaks_current_words(
                artifact, row, stale=take.is_active and row.status == "stale"
            ),
        )

    def _effective_take(self, segment_id: str) -> dict[str, Any] | None:
        """The recording that plays, where there is one to play."""

        take, artifact = self.takes.played(segment_id)
        if (
            take is None
            or artifact is None
            or artifact.state == "deleted"
            or take.status not in {"completed", "stale"}
        ):
            return None
        return {
            "id": take.id,
            "generation_run_id": take.generation_run_id,
            "artifact_id": take.artifact_id,
            "content_hash": artifact.content_hash,
            "duration_ms": take.duration_ms,
            "status": take.status,
        }


def _reuse_reasons(
    session: Session,
    plan_revision_id: str,
    rows: list[GenerationSegment],
    takes: _PageTakes,
    references: SegmentSpeechReferenceIndex,
    identity_snapshot: dict[str, Any],
    text_settings: dict[str, Any],
    *,
    of_run: bool,
    plan_signature: str | None = None,
) -> dict[str, str]:
    """Why each passage needs a new recording, or "reusable".

    The pass freezes the cast for these passages, not for the whole plan. A run speaks
    for the blocks it froze. A block it did not freeze is judged under the run's settings
    with the cast and the speaker plan as they are now, by a context of its own, as a
    stale-only start from the run's saved settings judges it.
    """

    from ..plans.generation_audio_identity import (
        AudioIdentityContext,
        frozen_by_run,
        take_reuse_reason,
    )
    from ..plans.pronunciation_marks import PronunciationMarks

    scope = frozen_block_scope(identity_snapshot) if of_run else None
    groups: dict[bool, list[GenerationSegment]] = {}
    # A removed row has no frozen cast entry, so its identity fails; the context keeps a
    # failure after the freeze with its own row. Removed rows are worked out last all the same.
    for row in sorted(rows, key=lambda row: bool(row.removed)):
        groups.setdefault(frozen_by_run(identity_snapshot, scope, row), []).append(row)
    reasons: dict[str, str] = {}
    for frozen, group in groups.items():
        snapshot = identity_snapshot if frozen else settings_beyond_scope(identity_snapshot)
        identities = AudioIdentityContext(
            session,
            snapshot,
            _segment_references=references,
            _cast_segment_ids=[row.id for row in group],
            _plan_signature=plan_signature,
        )
        marks = PronunciationMarks(
            session,
            plan_revision_id,
            snapshot if of_run else {**identity_snapshot, "text": text_settings},
        )
        for row in group:
            take, artifact = takes.played(row.id)
            reasons[row.id] = take_reuse_reason(
                row, take, artifact, identities.for_segment(row), marks
            )
    return reasons


def summarize_operation(operation: Any, *, full: bool) -> tuple[dict[str, Any], list[str]]:
    """A revision's ``operation_json`` for a listing page, and the keys left out.

    A summary keeps each top-level value whose compact JSON is at most 4 KB
    (``action``, ``reason``, ``batch``, the revision ids) and leaves out larger
    ones, such as a restore's per-segment ``mapping`` and ``lineage``, which can
    run to hundreds of kilobytes on a long book. ``full`` returns it whole.
    """
    value = dict(operation or {})
    if full:
        return value, []
    kept: dict[str, Any] = {}
    omitted: list[str] = []
    for key, item in value.items():
        encoded = json.dumps(item, ensure_ascii=False, separators=(",", ":"), default=str)
        if len(encoded.encode("utf-8")) > OPERATION_SUMMARY_VALUE_BYTES:
            omitted.append(key)
        else:
            kept[key] = item
    return kept, sorted(omitted)


def updated_segment_payload(segment: GenerationSegment) -> dict[str, Any]:
    from ..subtitles.passage_markers import describe_passages

    return {
        "passage_structure": describe_passages(segment),
        "id": segment.id,
        "plan_revision_id": segment.plan_revision_id,
        "ordinal": segment.ordinal,
        "node_kind": segment.node_kind,
        "merge_blocked_reason": (
            HEADING_MERGE_REASON if segment.node_kind in HEADING_NODE_KINDS else None
        ),
        "paragraph_break_after": segment.paragraph_break_after,
        "speaker": segment.speaker,
        "alignment_group": segment.alignment_group,
        "text": segment.text,
        "source_segment_ids": list(segment.source_segment_ids_json or []),
        "speech_block_provenance": dict(segment.speech_block_provenance_json or {}),
        "optimized_text": segment.optimized_text,
        "speech_plan": dict(segment.speech_plan_json or {}),
        "optimization_status": segment.optimization_status,
        "optimization_reviewed": segment.optimization_reviewed,
        "optimization_model": segment.optimization_model,
        "voice_id": segment.voice_id,
        "voice": segment.voice,
        "language": segment.language,
        "silence_after_ms": segment.silence_after_ms,
        "marked": segment.marked,
        "removed": segment.removed,
        "status": segment.status,
        "revision": segment.revision,
    }
