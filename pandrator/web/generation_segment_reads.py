"""Generation-segment inspection reads and pure response projections."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from sqlalchemy import func, literal_column, select
from sqlalchemy import text as sql_text
from sqlalchemy.orm import defer, load_only
from sqlalchemy.sql.elements import ColumnElement, TextClause

from pandrator.logic.scene_breaks import SCENE_MARK_KEYS

from .access.contracts import ProjectAction
from .access.current_session_policy import require_current_session_access
from .database import Database
from .frozen_scope import frozen_block_scope, settings_beyond_scope
from .generation_run_selection import resolve_generation_run_take_ids
from .generation_run_summary import (
    run_audio_settings,
    run_uses_segment_speech_references,
)
from .models import (
    Artifact,
    AudioTake,
    GenerationPlan,
    GenerationPlanRevision,
    GenerationRun,
    GenerationSegment,
    SessionRecord,
    generation_blocks_table,
    generation_revision_blocks_table,
)
from .workspace_settings import WorkspaceSettingsService


def _take_payload(
    take: AudioTake,
    artifact: Artifact | None,
    *,
    audio_settings: Mapping[str, Any] | None = None,
    allow_assembly_silences: bool = True,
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
            rendered_voices.append({"voice": key[0], "speaker_ids": list(key[1]), "speaker_labels": list(part.get("speaker_labels") or []), "source": key[2]})
    insertions = ()
    if allow_assembly_silences and isinstance(metadata, Mapping):
        try:
            from .assembly_silences import render_part_silences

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
        "created_at": take.created_at.isoformat(),
        "source_text": metadata.get("source_text"),
        "synthesized_text": metadata.get("synthesized_text"),
        "llm_optimized": bool(metadata.get("llm_optimized")),
        "llm_model": metadata.get("llm_model"),
        "audio_verification": metadata.get("audio_verification"),
        "rendered_voices": rendered_voices,
        "assembly_silences": assembly_silences,
        "is_reused": bool(metadata.get("generation_run_id") and metadata["generation_run_id"] != take.generation_run_id),
    }


class GenerationSegmentReader:
    """Inspect segment pages using request-scoped database and settings inputs."""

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
    ) -> dict[str, Any]:
        from .generation_review import project_segments, source_reference_values
        from .generation_search import literal_matches, sql_prefilter_clauses

        if take_history not in {"selected", "full"}:
            raise ValueError("take_history must be 'selected' or 'full'.")
        if operation not in {"summary", "full"}:
            raise ValueError("operation must be 'summary' or 'full'.")
        project_segments({"items": []}, view=view, fields=fields)
        if segment_ids is not None:
            if not 1 <= len(segment_ids) <= 100 or len(set(segment_ids)) != len(segment_ids):
                raise ValueError("segment_ids must contain 1–100 unique identifiers.")
            if around_ordinal is not None or source_cue_id is not None:
                raise ValueError("Choose explicit segment IDs or contextual inspection.")
        requested_plan_revision_id = plan_revision_id
        audio_snapshot, _ = self.settings.resolve(session_id, sections=["tts", "audio"])
        project_assembly_pause = (
            (fields is None and view == "full")
            or (fields is not None and "assembly_silence_after_ms" in fields)
        )
        if radius < 0 or radius > 25:
            raise ValueError("Inspection radius must be between 0 and 25 blocks.")
        if around_ordinal is not None and source_cue_id is not None:
            raise ValueError("Choose either a block ordinal or a source cue for contextual inspection.")
        limit = max(1, min(int(limit), 250))
        if verification not in {None, "issues"}:
            raise ValueError("verification must be 'issues' when supplied.")
        if q is not None and len(q) > 4000:
            raise ValueError("Search query must be at most 4000 characters.")
        if text_field not in {"text", "spoken"}:
            raise ValueError("text_field must be 'text' or 'spoken'.")
        with self.database.session() as session:
            require_current_session_access(session, session_id, ProjectAction.READ)
            session_record = session.get(SessionRecord, session_id)
            if session_record is None:
                raise KeyError(session_id)
            selected_run = None
            if generation_run_id:
                selected_run = session.get(
                    GenerationRun,
                    generation_run_id,
                    options=[
                        defer(GenerationRun.settings_snapshot_json),
                        defer(GenerationRun.audio_version_json),
                    ],
                )
                if selected_run is None or selected_run.session_id != session_id:
                    raise KeyError(generation_run_id)
            from .generation_audio_versions import (
                audio_version_take_ids,
                ensure_recast_audio_version,
            )

            if audio_version_side not in {"before", "after"}:
                raise ValueError("Audio version side must be before or after.")
            is_recast = ensure_recast_audio_version(selected_run)
            if audio_version_side == "before" and not is_recast:
                raise ValueError("A before view requires a recast audio version.")
            pinned: dict[str, str] | None = None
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
            plan_revision_id = requested_plan_revision_id or plan.active_revision_id
            if selected_run is not None:
                if requested_plan_revision_id and selected_run.plan_revision_id != requested_plan_revision_id:
                    raise ValueError("The selected run does not use the requested speech-plan revision.")
                plan_revision_id = selected_run.plan_revision_id
            plan_revision = session.get(GenerationPlanRevision, plan_revision_id)
            if plan_revision is None or plan_revision.plan_id != plan.id:
                raise KeyError(plan_revision_id)
            revision_settings = (
                dict(plan_revision.settings_json or {})
                if plan_revision is not None
                else {}
            )
            speech_block_settings = {
                key: value
                for key, value in revision_settings.items()
                if str(key).startswith("speech_block_")
            }
            filters: list[ColumnElement[bool] | TextClause] = [
                GenerationSegment.plan_revision_id == plan_revision_id
            ]
            if segment_ids is not None:
                found_ids = set(session.scalars(select(GenerationSegment.id).where(
                    GenerationSegment.plan_revision_id == plan_revision_id,
                    GenerationSegment.id.in_(segment_ids),
                )))
                if found_ids != set(segment_ids):
                    raise ValueError("Some segment IDs do not belong to the selected speech revision.")
                filters.append(GenerationSegment.id.in_(segment_ids))
            if status:
                filters.append(GenerationSegment.status == status)
            if marked is not None:
                filters.append(GenerationSegment.marked.is_(marked))
            flagged_block_predicate = (
                func.json_type(
                    generation_blocks_table.c.speech_block_provenance_json,
                    literal_column("'$.risk_flags'"),
                )
                == literal_column("'array'"),
                func.json_array_length(
                    generation_blocks_table.c.speech_block_provenance_json,
                    literal_column("'$.risk_flags'"),
                )
                > literal_column("0"),
            )
            if boundary_flags is not None:
                filters.append(GenerationSegment.removed.is_(False))
                if boundary_flags:
                    filters.append(generation_blocks_table.c.plan_id == plan.id)
                    filters.extend(flagged_block_predicate)
                else:
                    flagged_ids_subquery = (
                        select(generation_blocks_table.c.id)
                        .where(
                            generation_blocks_table.c.plan_id == plan.id,
                            *flagged_block_predicate,
                        )
                        .correlate(None)
                    )
                    filters.append(GenerationSegment.id.not_in(flagged_ids_subquery))
            if verification == "issues":
                verification_status = Artifact.metadata_json["audio_verification"][
                    "status"
                ].as_string()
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
            search_matches_by_id: dict[str, list[dict[str, int]]] = {}
            search_empty = False
            if q:
                if text_field == "spoken":
                    search_target_expr: Any = func.coalesce(
                        func.nullif(GenerationSegment.optimized_text, ""),
                        GenerationSegment.text,
                    )
                else:
                    search_target_expr = GenerationSegment.text
                prefilter_clauses = sql_prefilter_clauses(
                    search_target_expr, q, match_case=match_case
                )
                # Materialize candidates before Python matching so no SQLite
                # statement stays open across literal_matches().
                searchable_rows = session.execute(
                    select(
                        GenerationSegment.id,
                        search_target_expr.label("search_text"),
                    ).where(*filters, *prefilter_clauses)
                ).all()
                matched_ids: list[str] = []
                for row in searchable_rows:
                    matches = literal_matches(
                        row.search_text or "",
                        q,
                        match_case=match_case,
                        whole_word=whole_word,
                    )
                    if matches:
                        matched_ids.append(row.id)
                        search_matches_by_id[row.id] = matches
                if not matched_ids:
                    search_empty = True
                else:
                    filters.append(
                        sql_text(
                            "generation_segments.id IN "
                            "(SELECT value FROM json_each(:matched_ids_json))"
                        ).bindparams(matched_ids_json=json.dumps(matched_ids))
                    )
            if around_ordinal is not None:
                if around_ordinal < 0:
                    raise ValueError("Block ordinals cannot be negative.")
                cursor = max(0, around_ordinal - radius)
                end_ordinal = around_ordinal + radius
            if source_cue_id is not None:
                evidence_rows = session.execute(select(
                    GenerationSegment.ordinal, GenerationSegment.source_segment_ids_json,
                    GenerationSegment.speech_block_provenance_json,
                ).where(GenerationSegment.plan_revision_id == plan_revision_id))
                matching = [
                    ordinal
                    for ordinal, source_ids, provenance in evidence_rows
                    if str(source_cue_id) in source_reference_values(provenance, source_ids)
                ]
                if not matching:
                    raise ValueError("No speech blocks reference the requested source cue in this revision.")
                cursor = max(0, min(matching) - radius)
                end_ordinal = max(matching) + radius
            page_filters = [*filters, GenerationSegment.ordinal >= max(0, cursor)]
            if end_ordinal is not None:
                if end_ordinal < max(0, cursor):
                    raise ValueError("The end ordinal must not precede the requested start.")
                # A visible/context window limits rows, not the matching plan
                # count. Otherwise refreshing eight rows shrinks the header
                # from the full plan size to eight.
                page_filters.append(GenerationSegment.ordinal <= end_ordinal)
            if search_empty:
                rows = []
                has_more = False
                lookahead_row = None
            else:
                fetched_rows = list(
                    session.scalars(
                        select(GenerationSegment)
                        .where(*page_filters)
                        .order_by(GenerationSegment.ordinal)
                        .limit(limit + 1)
                    ).all()
                )
                has_more = len(fetched_rows) > limit
                lookahead_row = fetched_rows[limit] if has_more else None
                rows = fetched_rows[:limit]
            assembly_pauses: dict[str, int] = {}
            take_audio_settings = (
                run_audio_settings(selected_run)
                if selected_run is not None
                else audio_snapshot.get("audio")
            )
            if not isinstance(take_audio_settings, Mapping):
                take_audio_settings = None
            if project_assembly_pause:
                if session_record.workflow_kind != "audiobook":
                    assembly_pauses = {row.id: 0 for row in rows}
                elif rows:
                    boundary_rows = [row for row in rows if not row.removed]
                    audio_settings_now = audio_snapshot.get("audio") or {}
                    voice_gap = max(
                        0, int(audio_settings_now.get("voice_change_silence_ms") or 0)
                    )
                    if boundary_rows and voice_gap > 0:
                        is_unfiltered_page = (
                            segment_ids is None
                            and not q
                            and not status
                            and marked is None
                            and boundary_flags is None
                            and verification is None
                        )
                        successors: list[GenerationSegment] = []
                        if is_unfiltered_page:
                            if lookahead_row is not None and not lookahead_row.removed:
                                successors = [lookahead_row]
                            elif lookahead_row is not None or end_ordinal is not None:
                                tail_successor = session.scalars(
                                    select(GenerationSegment)
                                    .where(
                                        GenerationSegment.plan_revision_id == plan_revision_id,
                                        GenerationSegment.removed.is_(False),
                                        GenerationSegment.ordinal > boundary_rows[-1].ordinal,
                                    )
                                    .order_by(GenerationSegment.ordinal)
                                    .limit(1)
                                ).first()
                                if tail_successor is not None:
                                    successors = [tail_successor]
                        else:
                            gap_ordinals = [
                                row.ordinal
                                for idx, row in enumerate(boundary_rows)
                                if idx == len(boundary_rows) - 1
                                or boundary_rows[idx + 1].ordinal > row.ordinal + 1
                            ]
                            if len(gap_ordinals) == 1:
                                tail_successor = session.scalars(
                                    select(GenerationSegment)
                                    .where(
                                        GenerationSegment.plan_revision_id == plan_revision_id,
                                        GenerationSegment.removed.is_(False),
                                        GenerationSegment.ordinal > gap_ordinals[0],
                                    )
                                    .order_by(GenerationSegment.ordinal)
                                    .limit(1)
                                ).first()
                                if tail_successor is not None:
                                    successors = [tail_successor]
                            elif gap_ordinals:
                                rb = generation_revision_blocks_table
                                max_gap = max(gap_ordinals)
                                next_after_max = session.scalar(
                                    select(rb.c.ordinal)
                                    .where(
                                        rb.c.revision_id == plan_revision_id,
                                        rb.c.removed.is_(False),
                                        rb.c.ordinal > max_gap,
                                    )
                                    .order_by(rb.c.ordinal)
                                    .limit(1)
                                )
                                upper_ordinal = (
                                    int(next_after_max)
                                    if next_after_max is not None
                                    else max_gap
                                )
                                active_next = (
                                    select(
                                        rb.c.ordinal.label("ordinal"),
                                        func.lead(rb.c.ordinal)
                                        .over(order_by=rb.c.ordinal)
                                        .label("next_ordinal"),
                                    )
                                    .where(
                                        rb.c.revision_id == plan_revision_id,
                                        rb.c.removed.is_(False),
                                        rb.c.ordinal >= min(gap_ordinals),
                                        rb.c.ordinal <= upper_ordinal,
                                    )
                                    .cte("active_next_ordinals")
                                )
                                next_ordinals = list(
                                    session.scalars(
                                        select(active_next.c.next_ordinal).where(
                                            active_next.c.ordinal.in_(gap_ordinals),
                                            active_next.c.next_ordinal.is_not(None),
                                        )
                                    ).all()
                                )
                                present_ordinals = {row.ordinal for row in boundary_rows}
                                missing_ordinals = sorted(
                                    {
                                        int(value)
                                        for value in next_ordinals
                                        if value is not None
                                        and int(value) not in present_ordinals
                                    }
                                )
                                if missing_ordinals:
                                    successors = list(
                                        session.scalars(
                                            select(GenerationSegment)
                                            .where(
                                                GenerationSegment.plan_revision_id
                                                == plan_revision_id,
                                                GenerationSegment.removed.is_(False),
                                                GenerationSegment.ordinal.in_(missing_ordinals),
                                            )
                                            .order_by(GenerationSegment.ordinal)
                                            .limit(len(missing_ordinals))
                                        ).all()
                                    )
                        if successors:
                            boundary_rows = sorted(
                                {row.id: row for row in (*boundary_rows, *successors)}.values(),
                                key=lambda row: row.ordinal,
                            )
                    from .speech_boundaries import (
                        assembly_pause,
                        freeze_current_boundaries,
                        resolve_run_boundaries,
                    )

                    if not boundary_rows:
                        boundaries: dict[str, dict[str, Any]] = {}
                    elif selected_run is not None:
                        run_settings_snapshot = (
                            selected_run.settings_snapshot_json
                            if isinstance(selected_run.settings_snapshot_json, Mapping)
                            else {}
                        )
                        # The run's boundary facts with the current pause
                        # settings: what assembling this run now gives.
                        boundaries = resolve_run_boundaries(
                            session,
                            plan_revision_id,
                            run_settings_snapshot,
                            audio_settings_now,
                            segments=boundary_rows,
                            run_id=selected_run.id,
                        )
                    else:
                        # Use the same resolved provider/project settings as
                        # the audio identity below, without a second read.
                        boundaries = freeze_current_boundaries(
                            session,
                            plan_revision_id,
                            audio_settings_now,
                            audio_snapshot.get("tts") or {},
                            segments=boundary_rows,
                            cast_refusal="warn",
                        )
                    boundary_snapshot = {"speech_boundaries": boundaries}
                    assembly_pauses = {
                        row.id: (
                            0
                            if row.node_kind == "subtitle_cue"
                            else assembly_pause(row, boundary_snapshot)
                        )
                        for row in rows
                    }
            takes_by_segment: dict[str, list[AudioTake]] = {}
            artifacts_by_id: dict[str, Artifact] = {}
            take_stats_by_segment: dict[str, dict[str, Any]] = {}
            if rows and selected_run is not None:
                if is_recast:
                    pinned = audio_version_take_ids(
                        selected_run,
                        audio_version_side,
                        session=session,
                        segment_ids=[row.id for row in rows],
                    )
                else:
                    # Match assembly's chronological cutoff, not whichever newer
                    # take happens to be active while reviewing an earlier run.
                    pinned = resolve_generation_run_take_ids(
                        session,
                        selected_run,
                        segment_ids=[row.id for row in rows],
                    )
            if rows:
                page_segment_ids = [item.id for item in rows]
                if take_history == "full":
                    takes = list(
                        session.scalars(
                            select(AudioTake)
                            .where(
                                AudioTake.generation_segment_id.in_(page_segment_ids)
                            )
                            .order_by(AudioTake.created_at.desc())
                        ).all()
                    )
                    for take in takes:
                        takes_by_segment.setdefault(
                            take.generation_segment_id, []
                        ).append(take)
                    artifact_ids = [
                        take.artifact_id for take in takes if take.artifact_id
                    ]
                else:
                    take_metadata_by_segment: dict[str, list[Any]] = {}
                    metadata_rows = session.execute(
                        select(
                            AudioTake.id,
                            AudioTake.generation_segment_id,
                            AudioTake.is_active,
                            AudioTake.status,
                            AudioTake.artifact_id,
                        )
                        .where(AudioTake.generation_segment_id.in_(page_segment_ids))
                        .order_by(AudioTake.created_at.desc())
                    )
                    for metadata in metadata_rows:
                        take_metadata_by_segment.setdefault(
                            metadata.generation_segment_id, []
                        ).append(metadata)

                    selected_take_ids: set[str] = set()
                    for row in rows:
                        metadata = take_metadata_by_segment.get(row.id, [])
                        selected_take_id = (
                            pinned.get(row.id)
                            if pinned is not None
                            else next(
                                (
                                    take.id
                                    for take in metadata
                                    if take.is_active
                                ),
                                None,
                            )
                        )
                        if selected_take_id is not None and any(
                            take.id == selected_take_id for take in metadata
                        ):
                            selected_take_ids.add(selected_take_id)

                        active_usable = next(
                            (
                                take
                                for take in metadata
                                if take.is_active
                                and take.status == "completed"
                                and take.artifact_id
                            ),
                            None,
                        )
                        take_stats_by_segment[row.id] = {
                            "take_count": len(metadata),
                            "take_history_loaded": len(metadata) == 0,
                            "active_take_id": active_usable.id
                            if active_usable is not None
                            else None,
                            "has_usable_take": bool(
                                active_usable is not None and row.status == "completed"
                            ),
                        }

                    if selected_take_ids:
                        takes = list(
                            session.scalars(
                                select(AudioTake).where(
                                    AudioTake.id.in_(selected_take_ids)
                                )
                            ).all()
                        )
                        for take in takes:
                            takes_by_segment.setdefault(
                                take.generation_segment_id, []
                            ).append(take)
                        for row in rows:
                            stats = take_stats_by_segment[row.id]
                            stats["take_history_loaded"] = (
                                len(takes_by_segment.get(row.id, []))
                                == stats["take_count"]
                            )
                    artifact_ids = [
                        take.artifact_id
                        for takes in takes_by_segment.values()
                        for take in takes
                        if take.artifact_id
                    ]
                if artifact_ids:
                    artifact_query = select(Artifact).where(
                        Artifact.id.in_(artifact_ids)
                    )
                    if take_history == "selected":
                        artifact_query = artifact_query.options(
                            load_only(
                                Artifact.id,
                                Artifact.state,
                                Artifact.metadata_json,
                                Artifact.content_hash,
                            )
                        )
                    artifacts_by_id = {
                        artifact.id: artifact
                        for artifact in session.scalars(
                            artifact_query
                        ).all()
                    }
            from .passage_markers import describe_passages
            from .speech_annotation_view import annotation_view_by_segment

            annotation_view = annotation_view_by_segment(
                session, plan_revision_id, rows, selected_run
            ) if view == "full" and fields is None else {}

            from .generation_audio_identity import reuse_identity_basis
            from .generation_performance_snapshot import performance_runtime_settings
            from .project_segment_speech import (
                SegmentSpeechReferenceIndex,
                retained_voice_projection,
                uses_segment_speech_references,
            )

            # One basis helper keeps these rows and the revision review counters
            # comparing against the same settings for the same request.
            segment_reference_index = SegmentSpeechReferenceIndex(session)
            project_saved_voice = (view == "full" and fields is None) or (
                fields is not None and "retained_voice" in fields
            )
            saved_voices: dict[str, Any] = {}
            if project_saved_voice and rows:
                uses_saved_refs = (
                    run_uses_segment_speech_references(selected_run)
                    if selected_run is not None
                    else uses_segment_speech_references(
                        performance_runtime_settings(audio_snapshot)
                    )
                )
                if uses_saved_refs:
                    saved_voices = segment_reference_index.for_segments(
                        session_id, [row.id for row in rows]
                    )

            items = [
                {
                    "id": item.id,
                    "ordinal": item.ordinal,
                    "node_kind": item.node_kind,
                    "paragraph_break_after": item.paragraph_break_after,
                    "speaker": item.speaker,
                    "text": item.text,
                    "source_segment_ids": list(item.source_segment_ids_json or []),
                    "speech_block_provenance": dict(
                        item.speech_block_provenance_json or {}
                    ),
                    **({"passage_structure": describe_passages(item)}
                       if (view == "full" and fields is None) or (fields and "passage_structure" in fields) else {}),
                    "alignment_group": item.alignment_group,
                    "optimized_text": item.optimized_text,
                    "speech_plan": dict(item.speech_plan_json or {}),
                    **annotation_view.get(item.id, {}),
                    "optimization_status": item.optimization_status,
                    "optimization_reviewed": item.optimization_reviewed,
                    "optimization_model": item.optimization_model,
                    "voice_id": item.voice_id,
                    "voice": item.voice,
                    **({"retained_voice": retained_voice_projection(saved_voices[f"segment:{item.id}"])}
                       if f"segment:{item.id}" in saved_voices else {}),
                    "language": item.language,
                    "silence_after_ms": item.silence_after_ms,
                    **(
                        {"assembly_silence_after_ms": assembly_pauses.get(item.id, 0)}
                        if project_assembly_pause
                        else {}
                    ),
                    **scene_marks(item.speech_plan_json),
                    "marked": item.marked,
                    "removed": item.removed,
                    "status": item.status,
                    "revision": item.revision,
                    **({"history_take_id": pinned.get(item.id)} if pinned is not None else {}),
                    "takes": [
                        _take_payload(
                            take,
                            artifacts_by_id.get(take.artifact_id)
                            if take.artifact_id else None,
                            audio_settings=take_audio_settings,
                            allow_assembly_silences=(
                                session_record.workflow_kind == "audiobook"
                                and item.node_kind != "subtitle_cue"
                            ),
                        )
                        for take in takes_by_segment.get(item.id, [])
                    ],
                    **take_stats_by_segment.get(item.id, {}),
                }
                for item in rows
            ]
            if q is not None:
                for item in items:
                    item["search_matches"] = search_matches_by_id.get(item["id"], [])
            from .generation_audio_identity import (
                AudioIdentityContext,
                frozen_by_run,
                take_reuse_reason,
            )

            # Only a response that carries a reuse field pays for the identity
            # pass; project_segments drops the fields otherwise. The pass freezes
            # the cast for this page's segments, not the whole plan.
            needs_reuse = (
                fields is None and view in {"full", "compact"}
            ) or (
                fields is not None
                and bool({"audio_reuse_reason", "has_reusable_take"} & set(fields))
            )

            # A run speaks for the blocks it froze. A block it did not freeze
            # is judged under the run's settings with the cast and the speaker
            # plan as they are now, by a context of its own, as a stale-only
            # start from the run's saved settings judges it.
            audio_identity = None
            live_identity = None
            outside_ids: set[str] = set()
            if needs_reuse and rows:
                identity_snapshot, _reuse_basis = reuse_identity_basis(
                    selected_run, audio_snapshot
                )
                run_scope = (
                    frozen_block_scope(identity_snapshot)
                    if selected_run is not None
                    else None
                )
                inside: list[str] = []
                outside: list[str] = []
                for row in rows:
                    if frozen_by_run(identity_snapshot, run_scope, row):
                        inside.append(row.id)
                    else:
                        outside.append(row.id)
                audio_identity = (
                    AudioIdentityContext(
                        session,
                        identity_snapshot,
                        _segment_references=segment_reference_index,
                        _cast_segment_ids=inside,
                    )
                    if inside
                    else None
                )
                live_identity = (
                    AudioIdentityContext(
                        session,
                        settings_beyond_scope(identity_snapshot),
                        _segment_references=segment_reference_index,
                        _cast_segment_ids=outside,
                    )
                    if outside
                    else None
                )
                outside_ids = set(outside)

            reuse_inputs: list[tuple[GenerationSegment, dict[str, Any], Any, Any]] = []
            for row, item in zip(rows, items, strict=True):
                active_take = next((take for take in takes_by_segment.get(row.id, [])
                                    if take.id == pinned.get(row.id)), None) if pinned is not None else next(
                    (take for take in takes_by_segment.get(row.id, []) if take.is_active), None
                )
                artifact = artifacts_by_id.get(active_take.artifact_id) if active_take and active_take.artifact_id else None
                item["effective_take"] = (
                    {
                        "id": active_take.id,
                        "generation_run_id": active_take.generation_run_id,
                        "artifact_id": active_take.artifact_id,
                        "content_hash": artifact.content_hash,
                        "duration_ms": active_take.duration_ms,
                        "status": active_take.status,
                    }
                    if active_take and artifact and artifact.state != "deleted"
                    and active_take.status in {"completed", "stale"}
                    else None
                )
                reuse_inputs.append((row, item, active_take, artifact))
            if audio_identity is not None or live_identity is not None:
                # A removed row has no frozen cast entry, so its identity fails;
                # the context keeps a failure after the freeze with its own row.
                # Removed rows are worked out last all the same.
                for row, item, active_take, artifact in sorted(
                    reuse_inputs, key=lambda inputs: bool(inputs[0].removed),
                ):
                    context = (
                        live_identity
                        if live_identity is not None and row.id in outside_ids
                        else audio_identity
                    )
                    assert context is not None
                    reason = take_reuse_reason(row, active_take, artifact, context.for_segment(row))
                    item["audio_reuse_reason"] = reason
                    item["has_reusable_take"] = reason == "reusable"
            total = (
                0
                if search_empty
                else int(
                    session.scalar(
                        select(func.count())
                        .select_from(GenerationSegment)
                        .where(*filters)
                    )
                    or 0
                )
            )
            boundary_flag_count = int(
                session.scalar(
                    select(func.count())
                    .select_from(
                        generation_blocks_table.join(
                            generation_revision_blocks_table,
                            generation_revision_blocks_table.c.block_id
                            == generation_blocks_table.c.id,
                        )
                    )
                    .where(
                        generation_blocks_table.c.plan_id == plan.id,
                        *flagged_block_predicate,
                        generation_revision_blocks_table.c.revision_id == plan_revision_id,
                        generation_revision_blocks_table.c.removed.is_(False),
                    )
                )
                or 0
            )
            operation_json, operation_json_omitted = summarize_operation(
                plan_revision.operation_json if plan_revision is not None else None,
                full=operation == "full",
            )
            return project_segments({
                "items": items,
                "next_cursor": rows[-1].ordinal + 1 if rows and has_more else None,
                "total": total,
                "boundary_flag_count": boundary_flag_count,
                "plan_revision_id": plan_revision_id,
                "active_plan_revision_id": plan.active_revision_id,
                "is_active_revision": plan_revision_id == plan.active_revision_id,
                "plan_revision_number": (
                    plan_revision.revision_number if plan_revision is not None else None
                ),
                "parent_revision_id": (
                    plan_revision.parent_revision_id
                    if plan_revision is not None
                    else None
                ),
                "operation_json": operation_json,
                "operation_json_omitted": operation_json_omitted,
                "speech_block_settings": speech_block_settings,
            }, view=view, fields=fields)


OPERATION_SUMMARY_VALUE_BYTES = 4096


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
    from .passage_markers import describe_passages

    return {
        "passage_structure": describe_passages(segment),
        "id": segment.id,
        "plan_revision_id": segment.plan_revision_id,
        "ordinal": segment.ordinal,
        "node_kind": segment.node_kind,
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
        **scene_marks(segment.speech_plan_json),
        "marked": segment.marked,
        "removed": segment.removed,
        "status": segment.status,
        "revision": segment.revision,
    }


def scene_marks(speech_plan: Mapping[str, Any] | None) -> dict[str, bool]:
    """A block's two scene marks as its reads show them; an absent mark is false."""

    plan = speech_plan or {}
    return {key: plan.get(key) is True for key in SCENE_MARK_KEYS}
