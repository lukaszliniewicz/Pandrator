"""Bounded inspection and atomic edits of immutable generation-plan revisions."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import load_only

from pandrator.logic.dubbing.repair_markers import EARLY_REPAIR_REASON, UNDO_REPAIR_REASON
from pandrator.logic.sentence_ends import AFTER_SENTENCE_RE

from ..access.contracts import ProjectAction
from ..access.current_session_policy import require_current_session_access
from ..access.generation_resource_policy import require_generation_content_write
from ..cast import plan_blocks
from ..db.frozen_scope import frozen_block_scope, settings_beyond_scope
from ..db.models import (
    Artifact,
    AudioTake,
    GenerationPlan,
    GenerationPlanRevision,
    GenerationRun,
    GenerationSegment,
    SessionRecord,
)
from ..plans.plan_revision_operations import PREPARE_ACTION, not_carried_counts

COMPACT_SEGMENT_FIELDS = (
    "id",
    "ordinal",
    "revision",
    "text",
    "source_segment_ids",
    "status",
    "removed",
    "optimization_status",
    "take_count",
    "active_take_id",
    "has_usable_take",
    "audio_reuse_reason",
    "has_reusable_take",
    "history_take_id",
    "effective_take",
)
PROJECTABLE_SEGMENT_FIELDS = set(COMPACT_SEGMENT_FIELDS) | {
    "node_kind",
    "paragraph_break_after",
    "speaker",
    "speech_block_provenance",
    "alignment_group",
    "optimized_text",
    "speech_plan",
    "optimization_reviewed",
    "optimization_model",
    "voice_id",
    "voice",
    "retained_voice",
    "language",
    "silence_after_ms",
    "marked",
    "takes",
    "search_matches",
    "passage_structure",
    "assembly_silence_after_ms",
    "take_history_loaded",
    "effective_take",
}


class GenerationProjectionError(ValueError):
    """Expose the public field contract when a projection is invalid."""

    def __init__(self, fields: list[str]):
        super().__init__("Segment projection contains an unsupported field.")
        self.details = {
            "invalid_fields": sorted(set(fields) - PROJECTABLE_SEGMENT_FIELDS),
            "allowed_fields": sorted(PROJECTABLE_SEGMENT_FIELDS),
        }


def parse_summary_flag(raw: str | None) -> bool:
    """Strict opt-in summary parsing for history/status query strings.

    Absent means legacy full. Malformed values raise ValueError so routes
    answer 422 instead of silently guessing full or summary.
    """
    if raw is None:
        return False
    normalized = raw.strip().lower()
    if normalized in {"true", "1", "yes"}:
        return True
    if normalized in {"false", "0", "no"}:
        return False
    raise ValueError("summary must be true or false.")


def project_segments(
    payload: dict[str, Any], *, view: str = "full", fields: list[str] | None = None
) -> dict[str, Any]:
    if view not in {"full", "compact", "provenance", "review"}:
        raise ValueError("Segment view must be full, compact, provenance, or review.")
    if view == "review" and fields is not None:
        raise ValueError("The review view has its own fields; leave out fields.")
    if fields is not None and (not fields or set(fields) - PROJECTABLE_SEGMENT_FIELDS):
        raise GenerationProjectionError(fields)
    selected = fields or (
        list(COMPACT_SEGMENT_FIELDS)
        if view == "compact"
        else ["id", "ordinal", "revision", "source_segment_ids", "speech_block_provenance"]
        if view == "provenance"
        else None
    )
    if (
        selected is not None
        and fields is None
        and view == "compact"
        and any("take_history_loaded" in item for item in payload["items"])
    ):
        selected = [*selected, "take_history_loaded"]
    if selected is None:
        return payload
    selected = list(dict.fromkeys(["id", "ordinal", "revision", *selected]))
    rows = []
    for original in payload["items"]:
        item = dict(original)
        takes = item.get("takes") or []
        active = next(
            (
                take
                for take in takes
                if take.get("is_active")
                and take.get("status") == "completed"
                and take.get("artifact_id")
            ),
            None,
        )
        item.setdefault("take_count", len(takes))
        item.setdefault("active_take_id", active.get("id") if active else None)
        item.setdefault("has_usable_take", bool(active and item.get("status") == "completed"))
        rows.append({key: item.get(key) for key in selected})
    return {**payload, "items": rows, "view": view, "fields": selected}


def _reuse_counts() -> dict[str, int]:
    """One revision's reuse tally, one bucket per block."""
    return {
        "total": 0,
        "active": 0,
        "reusable": 0,
        "generation_settings_changed": 0,
        "voice_reference_changed": 0,
        "performance_changed": 0,
        "pronunciation_changed": 0,
        "not_generated": 0,
        "identity_unknown": 0,
    }


# take_reuse_reason values -> the bucket a block is counted in. Anything else is
# reported as unproven rather than as a settings change.
_REUSE_BUCKET_BY_REASON = {
    "reusable": "reusable",
    "generation_settings_changed": "generation_settings_changed",
    "voice_reference_changed": "voice_reference_changed",
    "performance_changed": "performance_changed",
    "pronunciation_changed": "pronunciation_changed",
    "not_completed": "not_generated",
    "audio_unavailable": "not_generated",
    "audio_identity_unknown": "identity_unknown",
}


def revision_history(
    database,
    session_id: str,
    *,
    limit: int = 50,
    before_revision_number: int | None = None,
    revision_ids: list[str] | None = None,
    include_audio_reuse: bool = True,
    generation_run_id: str | None = None,
) -> dict[str, Any]:
    """List speech-plan revisions with their reuse tally.

    Pass ``generation_run_id`` to count against the snapshot that run froze, the
    same basis its segment rows use; otherwise the session's current settings are
    the basis. ``reuse_basis`` says which one was used.

    ``stale_segment_count`` means "not reusable for any reason": it counts every
    active block that is not reusable, and the four buckets beside it
    (settings changed, not generated, identity unknown, and reusable) add up to
    the active block count. A block that was never generated is *not* a settings
    change; a corrected pronunciation is counted as one.
    """
    from ..settings.workspace_settings import WorkspaceSettingsService

    limit = max(1, min(int(limit), 100))
    snapshot: dict[str, Any] = {}
    if include_audio_reuse:
        from ..plans.generation_audio_identity import AudioIdentityContext, take_reuse_reason

        snapshot, _ = WorkspaceSettingsService(database).resolve(session_id)
    with database.session() as session:
        require_current_session_access(session, session_id, ProjectAction.READ)
        if session.get(SessionRecord, session_id) is None:
            raise KeyError(session_id)
        selected_run = None
        if generation_run_id:
            selected_run = session.get(GenerationRun, generation_run_id)
            if selected_run is None or selected_run.session_id != session_id:
                raise KeyError(generation_run_id)
        from ..plans.generation_audio_identity import reuse_identity_basis

        _identity_snapshot, reuse_basis = reuse_identity_basis(selected_run, snapshot)
        plan = session.scalar(select(GenerationPlan).where(GenerationPlan.session_id == session_id))
        if plan is None:
            return {
                "items": [],
                "active_revision_id": None,
                "total": 0,
                "next_before_revision_number": None,
                "reuse_basis": reuse_basis,
            }
        query = select(GenerationPlanRevision).where(GenerationPlanRevision.plan_id == plan.id)
        # Internal grouped-history callers request only visible checkpoints;
        # expensive block/audio identity inspection must not visit hidden attempts.
        if revision_ids is not None:
            query = query.where(GenerationPlanRevision.id.in_(revision_ids))
        if before_revision_number is not None:
            query = query.where(GenerationPlanRevision.revision_number < before_revision_number)
        revisions = list(
            session.scalars(
                query.order_by(GenerationPlanRevision.revision_number.desc()).limit(limit + 1)
            )
        )
        has_more = len(revisions) > limit
        revisions = revisions[:limit]
        ids = [item.id for item in revisions]
        counts: dict[str, dict[str, int]] = {}
        if ids:
            for revision_id, (total, active) in plan_blocks.revision_block_counts(
                session, ids
            ).items():
                values = counts.setdefault(revision_id, _reuse_counts())
                values["total"] += total
                values["active"] += active
            if include_audio_reuse:
                from ..plans.generation_audio_identity import (
                    AudioIdentityContext,
                    frozen_by_run,
                    take_reuse_reason,
                )
                from ..plans.pronunciation_marks import PronunciationMarks

                audio_identity = AudioIdentityContext(session, _identity_snapshot)
                pronunciations: dict[tuple[str, bool], PronunciationMarks] = {}
                # A run speaks for the blocks it froze; the rest are counted
                # under the run's settings with the cast and the speaker plan
                # as they are now, as the block list judges them.
                run_scope = (
                    frozen_block_scope(_identity_snapshot) if selected_run is not None else None
                )
                current_identity = None
                # Drive from the visible revision IDs: the three-table join lets
                # SQLite lead with audio_takes via its status index and scan takes
                # cross-session before filtering to these revisions. Segment-first
                # IN queries stay on the plan_revision index and the take/artifact
                # primary keys however the planner orders them, with no schema
                # change. The iterated row set is identical to the inner join.
                # Identity inspection reads only speech-affecting columns; the
                # large provenance/speech-plan payloads stay deferred. Keep this
                # column set in sync with AudioIdentityContext.for_segment and
                # take_reuse_reason, or deferred access will regress into N+1.
                segments = list(
                    session.scalars(
                        select(GenerationSegment)
                        .options(
                            load_only(
                                GenerationSegment.id,
                                GenerationSegment.plan_revision_id,
                                GenerationSegment.status,
                                GenerationSegment.language,
                                GenerationSegment.voice,
                                GenerationSegment.voice_id,
                                GenerationSegment.text,
                                GenerationSegment.optimized_text,
                                GenerationSegment.optimization_status,
                                GenerationSegment.optimization_source_hash,
                            ),
                        )
                        .where(
                            GenerationSegment.plan_revision_id.in_(ids),
                            GenerationSegment.removed.is_(False),
                        )
                    ).all()
                )
                segment_ids = [segment.id for segment in segments]
                takes: list[AudioTake] = []
                for offset in range(0, len(segment_ids), 500):
                    takes.extend(
                        session.scalars(
                            select(AudioTake).where(
                                AudioTake.generation_segment_id.in_(
                                    segment_ids[offset : offset + 500]
                                ),
                                AudioTake.is_active.is_(True),
                            )
                        ).all()
                    )
                artifact_ids = list({take.artifact_id for take in takes if take.artifact_id})
                artifacts_by_id: dict[str, Artifact] = {}
                for offset in range(0, len(artifact_ids), 500):
                    for artifact in session.scalars(
                        select(Artifact).where(
                            Artifact.id.in_(artifact_ids[offset : offset + 500]),
                            Artifact.state != "deleted",
                        )
                    ).all():
                        artifacts_by_id[artifact.id] = artifact
                active_take_by_segment = {take.generation_segment_id: take for take in takes}
                for segment in segments:
                    take = active_take_by_segment.get(segment.id)
                    artifact = (
                        artifacts_by_id.get(take.artifact_id)
                        if take is not None and take.artifact_id
                        else None
                    )
                    # The identity is only needed where it can change the answer;
                    # an unfinished block is "not generated" whatever its settings.
                    complete = (
                        segment.status == "completed"
                        and take is not None
                        and take.status == "completed"
                        and artifact is not None
                    )
                    # A block the run did not freeze is judged as a new start would
                    # find it, pronunciations included.
                    inside = frozen_by_run(_identity_snapshot, run_scope, segment)
                    if not complete:
                        expected: dict[str, Any] = {}
                    elif inside:
                        expected = audio_identity.for_segment(segment)
                    else:
                        if current_identity is None:
                            current_identity = AudioIdentityContext(
                                session, settings_beyond_scope(_identity_snapshot)
                            )
                        expected = current_identity.for_segment(segment)
                    marks_key = (segment.plan_revision_id, inside)
                    if complete and marks_key not in pronunciations:
                        pronunciations[marks_key] = PronunciationMarks(
                            session,
                            segment.plan_revision_id,
                            _identity_snapshot
                            if inside
                            else settings_beyond_scope(_identity_snapshot),
                        )
                    reason = take_reuse_reason(
                        segment,
                        take,
                        artifact,
                        expected,
                        pronunciations.get(marks_key),
                    )
                    values = counts[segment.plan_revision_id]
                    bucket = _REUSE_BUCKET_BY_REASON.get(reason, "identity_unknown")
                    values[bucket] = values.get(bucket, 0) + 1
        items = []
        for revision in revisions:
            operation = dict(revision.operation_json or {})
            action = str(operation.get("action") or "automatic")
            batch = operation.get("batch") or {}
            summary = {
                "automatic": "Automatic speech plan",
                "split": "Split speech block",
                "merge": "Merge adjacent speech blocks",
                "restore": "Restore earlier speech plan",
                PREPARE_ACTION: "Prepare speech plan again",
            }.get(action, action.replace("_", " ").capitalize())
            if action == "batch":
                count = len(operation.get("operations") or [])
                summary = f"Batch of {count} speech-block edit{'' if count == 1 else 's'}"
            if operation.get("reason") == EARLY_REPAIR_REASON:
                summary = "Repair speech running ahead of its cues"
            if operation.get("reason") == UNDO_REPAIR_REASON:
                summary = "Undo automatic timing repairs"
            if operation.get("reason") == "edit_copy":
                summary = "Editable copy of reviewed or historical speech plan"
            if batch:
                summary += f" (batch {batch.get('index')}/{batch.get('count')})"
            values = counts.get(revision.id, _reuse_counts())
            not_carried = not_carried_counts(operation)
            if include_audio_reuse:
                settings_changed = (
                    values["generation_settings_changed"]
                    + values["voice_reference_changed"]
                    + values["performance_changed"]
                    + values["pronunciation_changed"]
                )
                reuse_fields: dict[str, Any] = {
                    "reusable_segment_count": values["reusable"],
                    # Not reusable for any reason. It counts no block twice and
                    # never counts a block that was never generated as changed.
                    "stale_segment_count": values["active"] - values["reusable"],
                    "settings_changed_segment_count": settings_changed,
                    "generation_settings_changed_segment_count": values[
                        "generation_settings_changed"
                    ],
                    "voice_reference_changed_segment_count": values["voice_reference_changed"],
                    "performance_changed_segment_count": values["performance_changed"],
                    "pronunciation_changed_segment_count": values["pronunciation_changed"],
                    "not_generated_segment_count": values["not_generated"],
                    "identity_unknown_segment_count": values["identity_unknown"],
                    # Alias of settings_changed_segment_count, kept for clients
                    # that still read the older, ambiguous name.
                    "audio_settings_stale_segment_count": settings_changed,
                    "audio_identity_unknown_segment_count": values["identity_unknown"],
                    "audio_reuse_checked": True,
                    "reuse_basis": reuse_basis,
                }
            else:
                # Summary mode: reuse was not inspected. Emit nulls (never 0)
                # so callers cannot mistake unchecked audio for fully stale.
                reuse_fields = {
                    "reusable_segment_count": None,
                    "stale_segment_count": None,
                    "settings_changed_segment_count": None,
                    "generation_settings_changed_segment_count": None,
                    "voice_reference_changed_segment_count": None,
                    "performance_changed_segment_count": None,
                    "pronunciation_changed_segment_count": None,
                    "not_generated_segment_count": None,
                    "identity_unknown_segment_count": None,
                    "audio_settings_stale_segment_count": None,
                    "audio_identity_unknown_segment_count": None,
                    "audio_reuse_checked": False,
                    "reuse_basis": reuse_basis,
                }
            items.append(
                {
                    "id": revision.id,
                    "revision_number": revision.revision_number,
                    "parent_revision_id": revision.parent_revision_id,
                    "source_revision_id": revision.source_revision_id,
                    "source_artifact_id": (revision.settings_json or {}).get("_source_artifact_id"),
                    "is_active": revision.id == plan.active_revision_id,
                    "origin": "automatic"
                    if action in {"automatic", PREPARE_ACTION}
                    or operation.get("reason") == EARLY_REPAIR_REASON
                    else "manual",
                    "action": action,
                    "summary": summary,
                    "reason": operation.get("reason"),
                    "repair_status": operation.get("repair_status", "unknown")
                    if operation.get("reason") == EARLY_REPAIR_REASON
                    else None,
                    "repair_reason": operation.get("repair_reason"),
                    "source_generation_run_id": operation.get("source_generation_run_id"),
                    "source_block_ordinal": operation.get("source_block_ordinal"),
                    "restored_from_revision_id": operation.get("target_revision_id"),
                    "segment_count": values["total"],
                    "active_segment_count": values["active"],
                    **reuse_fields,
                    **({"not_carried": not_carried} if not_carried else {}),
                    "created_at": revision.created_at.isoformat(),
                    "speech_block_settings": {
                        key: value
                        for key, value in (revision.settings_json or {}).items()
                        if key.startswith("speech_block_")
                    },
                }
            )
        return {
            "items": items,
            "active_revision_id": plan.active_revision_id,
            "total": int(
                session.scalar(
                    select(func.count())
                    .select_from(GenerationPlanRevision)
                    .where(GenerationPlanRevision.plan_id == plan.id)
                )
                or 0
            ),
            "next_before_revision_number": revisions[-1].revision_number
            if revisions and has_more
            else None,
            "audio_reuse_checked": include_audio_reuse,
            "reuse_basis": reuse_basis,
        }


def revision_detail(database, session_id: str, revision_id: str) -> dict[str, Any]:
    """Always-full single-revision inspection for on-demand detail views.

    List endpoints may run in summary mode; this is the authoritative per-
    revision read (audio reuse fully computed). Raises KeyError when the
    revision does not belong to this session's plan.
    """
    result = revision_history(database, session_id, revision_ids=[revision_id])
    for item in result["items"]:
        if item["id"] == revision_id:
            return {"revision": item, "active_revision_id": result["active_revision_id"]}
    raise KeyError(revision_id)


def source_reference_values(
    provenance: Mapping[str, Any] | None,
    source_segment_ids: Sequence[str | int] | None,
) -> set[str]:
    cues = (provenance or {}).get("source_cues") or []
    refs = {
        str(cue["reference"])
        for cue in cues
        if isinstance(cue, dict) and cue.get("reference") is not None
    }
    return refs or {str(value) for value in source_segment_ids or []}


def source_references(segment: GenerationSegment) -> set[str]:
    return source_reference_values(
        segment.speech_block_provenance_json, segment.source_segment_ids_json
    )


def resolve_segment_selector(
    rows: list[GenerationSegment],
    selector: dict[str, Any],
    lineage: dict[str, list[str]],
    aliases: dict[str, list[str]],
) -> GenerationSegment:
    values = {key: value for key, value in selector.items() if value is not None and value != []}
    if len(values) != 1:
        raise ValueError(
            "A segment selector must name exactly one ID, cue set, ordinal, or batch-result reference."
        )
    if "segment_id" in values:
        requested = str(values["segment_id"])
        possible = lineage.get(requested, [requested])
        matches = [row for row in rows if row.id in possible]
    elif "source_cue_ids" in values:
        expected = {str(value) for value in values["source_cue_ids"]}
        matches = [row for row in rows if expected.issubset(source_references(row))]
    elif "ordinal" in values:
        matches = [row for row in rows if row.ordinal == values["ordinal"]]
    elif "result_ref" in values:
        possible = aliases.get(str(values["result_ref"]), [])
        matches = [row for row in rows if row.id in possible]
    else:
        raise ValueError("Unsupported segment selector.")
    if len(matches) != 1:
        raise ValueError(
            f"Segment selector matched {len(matches)} active blocks; use a narrower cue set or an explicit batch-result reference."
        )
    return matches[0]


def resolve_split_boundary(
    segment: GenerationSegment, boundary: dict[str, Any], *, text_layer: str
) -> int:
    values = {key: value for key, value in boundary.items() if value is not None}
    if len(values) != 1:
        raise ValueError(
            "A split boundary must specify exactly one cursor, text anchor, cue boundary, or sentence boundary."
        )
    text = segment.text if text_layer == "display" else segment.optimized_text or segment.text
    key, value = next(iter(values.items()))
    if key == "cursor":
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("A split cursor must be an integer Unicode code-point offset.")
        cursor = value
    elif key in {"before_text", "after_text"}:
        anchor = str(value)
        matches = list(re.finditer(f"(?={re.escape(anchor)})", text)) if anchor else []
        if len(matches) != 1:
            raise ValueError(
                f"The split text anchor matched {len(matches)} places; an unambiguous anchor is required."
            )
        cursor = matches[0].start() + (len(anchor) if key == "after_text" else 0)
    elif key in {"before_source_cue_id", "after_source_cue_id"}:
        cues = (segment.speech_block_provenance_json or {}).get("source_cues") or []
        matches = [
            cue for cue in cues if isinstance(cue, dict) and str(cue.get("reference")) == str(value)
        ]
        spans = [
            span
            for cue in matches
            for span in cue.get(f"{text_layer}_spans") or []
            if isinstance(span, (list, tuple)) and len(span) == 2
        ]
        if not spans:
            raise ValueError(
                "This source cue has no exact character-span evidence in the selected text layer. Use a unique text anchor instead."
            )
        cursor = (
            min(int(span[0]) for span in spans)
            if key == "before_source_cue_id"
            else max(int(span[1]) for span in spans)
        )
    elif key == "after_sentence":
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ValueError("The sentence number must be a positive integer.")
        endings = list(AFTER_SENTENCE_RE.finditer(text))
        if value > len(endings):
            raise ValueError("The selected sentence boundary does not exist.")
        cursor = endings[value - 1].end()
    else:
        raise ValueError("Unsupported split-boundary selector.")
    if cursor <= 0 or cursor >= len(text) or not text[:cursor].strip() or not text[cursor:].strip():
        raise ValueError("The selected boundary would create an empty speech block.")
    return cursor


def _follow(step_lineage: dict[str, list[str]], current_ids: list[str]) -> list[str]:
    """Rows the given rows became after one batch step; untouched rows stay."""
    return list(
        dict.fromkeys(
            child for parent in current_ids for child in step_lineage.get(parent, [parent])
        )
    )


def revise_topology_batch_in_session(
    service, session, session_id: str, expected_revision_id: str, operations: list[dict[str, Any]]
) -> dict[str, Any]:
    """Apply an ordered batch as ONE revision in one caller transaction.

    The edits run on an unsaved copy of the plan, so the whole batch becomes a
    single immutable, restorable revision; any failure rolls it all back.
    Original IDs are followed through lineage; labels such as 'opening.left'
    resolve earlier results in the same batch. Ambiguous descendants are never
    guessed.
    """
    require_generation_content_write(session, "session", session_id)
    from ..settings.settings_policy import RevisionConflict

    if not operations or len(operations) > 50:
        raise ValueError("Topology batches must contain between 1 and 50 operations.")
    plan = session.scalar(select(GenerationPlan).where(GenerationPlan.session_id == session_id))
    if plan is None or plan.active_revision_id != expected_revision_id:
        raise RevisionConflict("The speech plan changed before the batch could be applied.")
    current = session.get(GenerationPlanRevision, expected_revision_id)
    if current is None or current.plan_id != plan.id:
        raise KeyError(expected_revision_id)
    batch = service.topology_batch(session, session_id, plan, current)
    lineage = {row_id: [row_id] for row_id in batch.original_ids}
    aliases: dict[str, list[str]] = {}
    used_labels: set[str] = set()
    concrete_operations: list[dict[str, Any]] = []
    for index, operation in enumerate(operations, start=1):
        rows = batch.active()
        action = operation.get("action")
        label = str(operation.get("label") or "").strip()
        if label:
            if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,39}", label) or label in used_labels:
                raise ValueError(
                    "Batch labels must be unique identifiers of at most 40 characters."
                )
            used_labels.add(label)
        concrete: dict[str, Any] = {"action": action, "index": index, "label": label or None}
        if action == "split":
            selector = operation.get("segment") or {"segment_id": operation.get("segment_id")}
            segment = resolve_segment_selector(rows, selector, lineage, aliases)
            anchor_id = segment.id
            text_layer = str(operation.get("text_layer") or "display")
            if text_layer not in {"display", "speech"}:
                raise ValueError("Text layer must be display or speech.")
            boundary = operation.get("boundary") or {"cursor": operation.get("cursor")}
            cursor = resolve_split_boundary(segment, boundary, text_layer=text_layer)
            concrete.update(segment_id=segment.id, cursor=cursor, text_layer=text_layer)
            step_lineage = batch.split(segment, concrete)
        elif action == "merge":
            left = resolve_segment_selector(
                rows,
                operation.get("left") or {"segment_id": operation.get("left_segment_id")},
                lineage,
                aliases,
            )
            anchor_id = left.id
            right = resolve_segment_selector(
                rows,
                operation.get("right") or {"segment_id": operation.get("right_segment_id")},
                lineage,
                aliases,
            )
            concrete.update(left_segment_id=left.id, right_segment_id=right.id)
            step_lineage = batch.merge(left, right)
        else:
            raise ValueError("A topology batch supports split and merge operations only.")
        concrete_operations.append(concrete)
        lineage = {
            original: _follow(step_lineage, current_ids)
            for original, current_ids in lineage.items()
        }
        aliases = {
            name: _follow(step_lineage, current_ids) for name, current_ids in aliases.items()
        }
        if label:
            children = step_lineage[anchor_id]
            if action == "split":
                aliases[f"{label}.left"] = children[:1]
                aliases[f"{label}.right"] = children[1:]
            else:
                aliases[label] = children
    result = batch.commit(concrete_operations)
    saved = result.pop("saved_ids")
    return {
        **result,
        "base_revision_id": expected_revision_id,
        "operation_count": len(operations),
        "revision_ids": [result["plan_revision_id"]],
        "result_refs": {
            name: [saved[value] for value in values] for name, values in aliases.items()
        },
    }
