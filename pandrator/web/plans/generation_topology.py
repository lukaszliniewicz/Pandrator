"""Immutable generation-plan creation and topology revisions."""

from __future__ import annotations

import hashlib
from copy import deepcopy
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable, Sequence, cast

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from pandrator.logic.dubbing.repair_markers import EARLY_REPAIR_REASON
from pandrator.logic.dubbing.text_units import fragment_separator

from ..access.generation_resource_policy import require_generation_content_write
from ..artifacts.output_assembly_lifecycle import mark_output_assemblies_stale
from ..cast import plan_blocks
from ..cast.plan_blocks import KeptBlock, NewBlock, RevisionItem
from ..cast.project_speech_references import (
    clone_segment_speech_references,
    list_project_speech_references,
    normalize_speech_reference_slot,
    segment_speech_reference_identity,
)
from ..db.block_content import BLOCK_END_PLAN_KEYS
from ..db.database import Database
from ..db.model_base import new_id
from ..db.models import (
    AudioTake,
    Document,
    DocumentRevision,
    GenerationPlan,
    GenerationPlanRevision,
    GenerationSegment,
    SessionRecord,
)
from ..jobs.jobs import JobQueue
from ..projects.speech_reference_models import ProjectSpeechReference
from ..settings.guest_choices import require_guest_voices
from ..settings.settings_policy import RevisionConflict, stable_hash

if TYPE_CHECKING:
    from .performance_plans import CarriedPlan

# A revision's signature and the per-block shares of it, as
# ``plan_signature_parts`` returns them, with the revision they describe: an
# edit reads them once and hands the same values to the markup projection and
# to the carry.
SourceParts = tuple[str, tuple[str, dict[str, str]]]


class TopologyMergeRefused(ValueError):
    """Two blocks the editor does not join, such as those of two speakers."""


def _propagate_segment_speech_references(
    session: Session,
    session_id: str,
    lineage: dict[str, list[str]],
) -> None:
    """Copy only saved segment selections along validated topology lineage."""

    slots_by_source: dict[str, str] = {}
    for source_id, target_ids in lineage.items():
        if not target_ids:
            continue
        if len(target_ids) == 1 and target_ids[0] == source_id:
            # A block the new revision keeps already has its own selection.
            continue
        try:
            slots_by_source[source_id] = normalize_speech_reference_slot("segment:" + source_id)
        except ValueError:
            # Old non-UUID generation IDs never had a valid saved segment slot.
            continue
    if not slots_by_source:
        return

    source_slots = list(slots_by_source.values())
    existing_slots: set[str] = set()
    with session.no_autoflush:
        for start in range(0, len(source_slots), 500):
            existing_slots.update(
                session.scalars(
                    select(ProjectSpeechReference.slot_key).where(
                        ProjectSpeechReference.session_id == session_id,
                        ProjectSpeechReference.slot_key.in_(source_slots[start : start + 500]),
                    )
                )
            )
    if not existing_slots:
        return

    def required_current_generation_content_write(
        guarded_session: Session,
    ) -> None:
        require_generation_content_write(guarded_session, "session", session_id)

    references = list_project_speech_references(
        session,
        session_id,
        authorization_guard=required_current_generation_content_write,
        slot_keys=source_slots,
    )
    references_by_source = {
        reference.slot_key[len("segment:") :]: reference for reference in references
    }

    sources_by_target: dict[str, list[str]] = {}
    for source_id, target_ids in lineage.items():
        for target_id in target_ids:
            sources_by_target.setdefault(target_id, []).append(source_id)
    for source_ids in sources_by_target.values():
        identities = {
            segment_speech_reference_identity(references_by_source.get(source_id))
            for source_id in dict.fromkeys(source_ids)
        }
        if len(identities) > 1:
            raise TopologyMergeRefused(
                "These segments use different saved voice selections. Keep their boundary or choose one voice before merging."
            )

    clone_segment_speech_references(
        session,
        session_id,
        {source_id: lineage[source_id] for source_id in slots_by_source},
        authorization_guard=required_current_generation_content_write,
    )


@dataclass(frozen=True)
class WrittenRevision:
    """A newly written revision and the block rows it holds."""

    revision: GenerationPlanRevision
    # In ordinal order. A revision that lists blocks from its source holds that
    # source's list rows for them, and only the rows it writes are blocks: a
    # reader needs `.id` of either, and the merge comparison reads a written
    # row, which is always a ``GenerationSegment``.
    segments: list[GenerationSegment | plan_blocks.ListedRow]
    values: list[dict[str, Any]]
    markup_characters: list[dict[str, Any]] | None
    # Each kept source block's ID and the ID of its row in the new revision.
    kept: dict[str, str]


class GenerationTopologyService:
    """Create plans and topology revisions using independent transaction inputs."""

    def __init__(self, database: Database, jobs: JobQueue):
        self.database = database
        self.jobs = jobs

    def create_plan(
        self,
        session_id: str,
        *,
        source_revision_id: str | None,
        segments: list[dict[str, Any]],
        settings: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        clean_segments = [item for item in segments if str(item.get("text") or "").strip()]
        if not clean_segments:
            raise ValueError("At least one generation segment is required.")
        content = {
            "source_revision_id": source_revision_id,
            "segments": clean_segments,
            "settings": settings or {},
        }
        with self.database.immediate_session() as session:
            require_generation_content_write(session, "session", session_id)
            if session.get(SessionRecord, session_id) is None:
                raise KeyError(session_id)
            require_guest_voices(self.database, session, session_id, clean_segments)
            if source_revision_id:
                source_revision = session.get(DocumentRevision, source_revision_id)
                source_document = (
                    session.get(Document, source_revision.document_id)
                    if source_revision is not None
                    else None
                )
                if source_document is None or source_document.session_id != session_id:
                    raise KeyError(source_revision_id)
            plan = session.scalar(
                select(GenerationPlan).where(GenerationPlan.session_id == session_id)
            )
            if plan is None:
                plan = GenerationPlan(session_id=session_id)
                session.add(plan)
                session.flush()
            revision_number = (
                int(
                    session.scalar(
                        select(func.max(GenerationPlanRevision.revision_number)).where(
                            GenerationPlanRevision.plan_id == plan.id
                        )
                    )
                    or 0
                )
                + 1
            )
            revision = GenerationPlanRevision(
                plan_id=plan.id,
                source_revision_id=source_revision_id,
                revision_number=revision_number,
                settings_json=settings or {},
                content_hash=stable_hash(content),
            )
            session.add(revision)
            session.flush()
            from .speech_boundaries import default_record_pause, record_pause_metadata

            for index, item in enumerate(clean_segments):
                provenance = dict(
                    item.get("speech_block_provenance") or item.get("provenance") or {}
                )
                turn_id = item.get("turn_id")
                if turn_id is None:
                    for key in ("_passage", "logical_passage"):
                        passage = item.get(key)
                        if isinstance(passage, dict) and passage.get("turn_id") is not None:
                            turn_id = passage.get("turn_id")
                            break
                if turn_id is not None:
                    if not isinstance(turn_id, str):
                        raise ValueError("Speech-plan turn_id must be a string.")
                    turn_id = turn_id.strip()
                    if turn_id:
                        existing_turn_id = provenance.get("turn_id")
                        if existing_turn_id and str(existing_turn_id).strip() != turn_id:
                            raise ValueError(
                                "Speech-plan turn_id conflicts with its block provenance."
                            )
                        provenance["turn_id"] = turn_id
                session.add(
                    GenerationSegment(
                        plan_id=revision.plan_id,
                        plan_revision_id=revision.id,
                        ordinal=index,
                        source_segment_ids_json=list(item.get("source_segment_ids") or []),
                        speech_block_provenance_json=provenance,
                        alignment_group=str(item.get("alignment_group") or "").strip() or None,
                        node_kind=str(
                            item.get("node_kind")
                            or (
                                "chapter_marker"
                                if str(item.get("chapter") or "").lower() == "yes"
                                else "paragraph"
                            )
                        ),
                        paragraph_break_after=bool(
                            item.get(
                                "paragraph_break_after",
                                str(item.get("paragraph") or "").lower() == "yes",
                            )
                        ),
                        speaker=str(item.get("speaker") or "").strip() or None,
                        text=str(item.get("text") or "").strip(),
                        optimized_text=(
                            str(
                                item.get("tts_optimized_sentence")
                                or item.get("optimized_text")
                                or ""
                            ).strip()
                            or None
                        ),
                        speech_plan_json={
                            **dict(item.get("speech_plan") or {}),
                            **record_pause_metadata(
                                item,
                                is_subtitle=item.get("node_kind") == "subtitle_cue",
                            ),
                        },
                        optimization_status=(
                            "optimized"
                            if str(
                                item.get("tts_optimized_sentence")
                                or item.get("optimized_text")
                                or ""
                            ).strip()
                            else "not_requested"
                        ),
                        optimization_source_hash=(
                            hashlib.sha256(
                                str(item.get("text") or "").strip().encode("utf-8")
                            ).hexdigest()
                            if str(
                                item.get("tts_optimized_sentence")
                                or item.get("optimized_text")
                                or ""
                            ).strip()
                            else None
                        ),
                        optimization_model=(
                            str((item.get("speech_plan") or {}).get("model") or "").strip() or None
                        ),
                        voice_id=item.get("voice_id"),
                        voice=item.get("voice"),
                        language=item.get("language"),
                        silence_after_ms=default_record_pause(
                            item,
                            settings or {},
                            is_subtitle=item.get("node_kind") == "subtitle_cue",
                        ),
                    )
                )
            from ..sounds.sound_project_revisions import activate_speech_revision

            # Preparing a fresh speech plan has no generation-segment lineage.
            # Retain sound pins and leave its generation anchors reviewable.
            activate_speech_revision(session, plan, revision.id, {})
            return {
                "id": plan.id,
                "active_revision_id": revision.id,
                "revision_number": revision_number,
                "segment_count": len(clean_segments),
            }

    @staticmethod
    def _segment_copy_values(segment: GenerationSegment) -> dict[str, Any]:
        """Return the persisted, user-visible fields for a new plan segment."""

        return plan_blocks.block_values(segment)

    @staticmethod
    def _provenance_source_refs(provenance: dict[str, Any]) -> list[Any]:
        refs: list[Any] = []
        for cue in provenance.get("source_cues") or []:
            if not isinstance(cue, dict):
                continue
            reference = cue.get("reference")
            if isinstance(reference, bool) or not isinstance(reference, (int, str)):
                continue
            if isinstance(reference, str) and not reference.strip():
                continue
            if reference not in refs:
                refs.append(reference)
        return refs

    @staticmethod
    def _clip_local_ranges(
        ranges: object,
        start: int,
        end: int,
        *,
        trim_start: int = 0,
        trim_end: int | None = None,
    ) -> list[list[int]]:
        """Clip local provenance ranges and rebase them to one child string."""

        if trim_end is None:
            trim_end = end
        output: list[list[int]] = []
        for value in ranges if isinstance(ranges, list) else []:
            if not isinstance(value, (list, tuple)) or len(value) != 2:
                continue
            try:
                span_start, span_end = int(value[0]), int(value[1])
            except (TypeError, ValueError):
                continue
            clipped_start = max(span_start, start, trim_start)
            clipped_end = min(span_end, end, trim_end)
            if clipped_end <= clipped_start:
                continue
            output.append([clipped_start - trim_start, clipped_end - trim_start])
        return output

    @classmethod
    def _split_provenance(
        cls,
        provenance: dict[str, Any],
        *,
        display_cursor: int,
        speech_cursor: int,
        display_length: int,
        speech_length: int,
        display_value: str,
        speech_value: str,
        operation_event: dict[str, Any],
        parent_segment_id: str,
        parent_speech_plan_ids: list[str],
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Partition persisted provenance without manufacturing whole-cue spans."""

        base = deepcopy(provenance or {})
        source_cues = base.get("source_cues")
        if not isinstance(source_cues, list):
            source_cues = []
        children: list[list[dict[str, Any]]] = [[], []]
        refs: list[list[Any]] = [[], []]
        for raw_cue in source_cues:
            if not isinstance(raw_cue, dict):
                continue
            reference = raw_cue.get("reference")
            if isinstance(reference, bool) or not isinstance(reference, (int, str)):
                continue
            if isinstance(reference, str) and not reference.strip():
                continue
            display_spans = raw_cue.get("display_spans") or []
            speech_spans = raw_cue.get("speech_spans") or []
            for index, (start, end) in enumerate(
                (
                    (0, display_cursor),
                    (display_cursor, display_length),
                )
            ):
                child = deepcopy(raw_cue)
                display_raw = display_value[start:end]
                display_trim_start = start + len(display_raw) - len(display_raw.lstrip())
                display_trim_end = start + len(display_raw.rstrip())
                child["display_spans"] = cls._clip_local_ranges(
                    display_spans,
                    start,
                    end,
                    trim_start=display_trim_start,
                    trim_end=display_trim_end,
                )
                speech_start, speech_end = (
                    (0, speech_cursor) if index == 0 else (speech_cursor, speech_length)
                )
                speech_raw = speech_value[speech_start:speech_end]
                speech_trim_start = speech_start + len(speech_raw) - len(speech_raw.lstrip())
                speech_trim_end = speech_start + len(speech_raw.rstrip())
                child["speech_spans"] = cls._clip_local_ranges(
                    speech_spans,
                    speech_start,
                    speech_end,
                    trim_start=speech_trim_start,
                    trim_end=speech_trim_end,
                )
                if child["display_spans"] or child["speech_spans"]:
                    children[index].append(child)
                    refs[index].append(reference)
        fallback_refs = cls._provenance_source_refs(base)
        if not fallback_refs:
            fallback_refs = [
                value
                for value in operation_event.get("source_references") or []
                if not isinstance(value, bool)
                and isinstance(value, (int, str))
                and (not isinstance(value, str) or value.strip())
            ]
        source_reference_namespace = base.get("source_reference_namespace")
        if not source_reference_namespace:
            source_reference_namespace = (
                "subtitle_ordinal"
                if fallback_refs and all(isinstance(value, int) for value in fallback_refs)
                else "generation_source_reference"
            )
        for index in range(2):
            if not children[index] and fallback_refs:
                # Legacy rows have no spans.  Keep their source references on
                # both children rather than pretending an exact range exists.
                children[index] = [
                    {
                        "reference": reference,
                        "start_ms": None,
                        "end_ms": None,
                        "display_text": None,
                        "speech_text": None,
                        "display_spans": [],
                        "speech_spans": [],
                    }
                    for reference in fallback_refs
                ]
                refs[index] = list(fallback_refs)

        outputs: list[dict[str, Any]] = []
        for index in range(2):
            child = {
                "schema_version": int(base.get("schema_version") or 1),
                "origin": base.get("origin") or "manual",
                "source_reference_namespace": source_reference_namespace,
                "source_cues": children[index],
                "formation_events": [
                    *[
                        deepcopy(value)
                        for value in base.get("formation_events") or []
                        if isinstance(value, dict)
                    ],
                    deepcopy(operation_event),
                ],
                "boundary_before": deepcopy(
                    base.get("boundary_before")
                    or {
                        "action": "keep_boundary",
                        "reason_code": "manual_topology",
                        "summary": "Manual topology revision boundary.",
                        "measurements": {},
                        "source_references": fallback_refs,
                    }
                ),
                "risk_flags": sorted(
                    {str(value) for value in base.get("risk_flags") or [] if value}
                ),
            }
            # Section identifiers also define semantic-context boundaries.
            # A split does not cross an authored section boundary, so both
            # children must retain the parent's section identity.
            section_id = base.get("section_id")
            if (
                isinstance(section_id, (str, int))
                and not isinstance(section_id, bool)
                and str(section_id).strip()
            ):
                child["section_id"] = str(section_id)
            if index == 1:
                child["boundary_before"] = {
                    "action": "keep_boundary",
                    "reason_code": "manual_split",
                    "summary": "Manual split boundary retained.",
                    "measurements": {
                        "display_offset": display_cursor,
                        "speech_offset": speech_cursor,
                    },
                    "source_references": list(refs[index]),
                }
            child["manual_topology"] = {
                "operation": "split",
                "parent_segment_id": parent_segment_id,
                "parent_speech_plan_ids": list(parent_speech_plan_ids),
            }
            outputs.append(child)
        return outputs[0], outputs[1]

    @staticmethod
    def _speech_plan_ids(value: object) -> list[str]:
        if not isinstance(value, dict):
            return []
        ids: list[str] = []
        for key in ("id", "plan_id", "speech_plan_id"):
            item = str(value.get(key) or "").strip()
            if item and item not in ids:
                ids.append(item)
        return ids

    @staticmethod
    def _companion_offset(
        selected_text: str,
        companion_text: str,
        selected_offset: int,
        *,
        selected_layer: str,
        provenance: dict[str, Any],
    ) -> tuple[int, str]:
        if not companion_text:
            return 0, "empty_companion"
        if companion_text == selected_text:
            return min(max(selected_offset, 1), len(companion_text) - 1), "identity"
        selected_key = "display_spans" if selected_layer == "display" else "speech_spans"
        companion_key = "speech_spans" if selected_layer == "display" else "display_spans"
        mapped: list[int] = []
        for cue in provenance.get("source_cues") or []:
            if not isinstance(cue, dict):
                continue
            for selected_span, companion_span in zip(
                cue.get(selected_key) or [],
                cue.get(companion_key) or [],
                strict=False,
            ):
                if not (
                    isinstance(selected_span, (list, tuple))
                    and len(selected_span) == 2
                    and isinstance(companion_span, (list, tuple))
                    and len(companion_span) == 2
                ):
                    continue
                try:
                    selected_start, selected_end = map(int, selected_span)
                    companion_start, companion_end = map(int, companion_span)
                except (TypeError, ValueError):
                    continue
                if selected_start <= selected_offset <= selected_end:
                    ratio = (selected_offset - selected_start) / max(
                        selected_end - selected_start, 1
                    )
                    mapped.append(
                        round(companion_start + ratio * (companion_end - companion_start))
                    )
        if mapped:
            target = min(max(mapped[0], 1), len(companion_text) - 1)
            return target, "source_span"
        ratio = selected_offset / max(len(selected_text), 1)
        target = round(ratio * len(companion_text))
        target = min(max(target, 1), len(companion_text) - 1)
        candidates = [
            index
            for index in range(1, len(companion_text))
            if companion_text[index - 1].isspace()
            or companion_text[index].isspace()
            or companion_text[index - 1] in ".!?;,:\u2014\u2013"
        ]
        if candidates:
            target = min(candidates, key=lambda index: (abs(index - target), index))
            return target, "proportional_boundary"
        return target, "proportional"

    @classmethod
    def _merge_provenance(
        cls,
        left: dict[str, Any],
        right: dict[str, Any],
        *,
        display_offset: int,
        speech_offset: int,
        event: dict[str, Any],
    ) -> dict[str, Any]:
        result = deepcopy(left or {})
        result.setdefault("schema_version", 1)
        result.setdefault("origin", "manual")
        source_references = [
            value
            for value in event.get("source_references") or []
            if not isinstance(value, bool) and isinstance(value, (int, str))
        ]
        namespace = (left or {}).get("source_reference_namespace") or (right or {}).get(
            "source_reference_namespace"
        )
        if not namespace:
            namespace = (
                "subtitle_ordinal"
                if source_references and all(isinstance(value, int) for value in source_references)
                else "generation_source_reference"
            )
        result["source_reference_namespace"] = namespace
        by_reference: dict[tuple[str, str], dict[str, Any]] = {}
        order: list[tuple[str, str]] = []
        for source, display_shift, speech_shift in (
            (left or {}, 0, 0),
            (right or {}, display_offset, speech_offset),
        ):
            for raw_cue in source.get("source_cues") or []:
                if not isinstance(raw_cue, dict):
                    continue
                reference = raw_cue.get("reference")
                if isinstance(reference, bool) or not isinstance(reference, (int, str)):
                    continue
                if isinstance(reference, str) and not reference.strip():
                    continue
                reference_key = (type(reference).__name__, str(reference))
                cue = by_reference.setdefault(
                    reference_key,
                    {
                        "reference": reference,
                        "start_ms": raw_cue.get("start_ms"),
                        "end_ms": raw_cue.get("end_ms"),
                        "display_text": raw_cue.get("display_text"),
                        "speech_text": raw_cue.get("speech_text"),
                        "display_spans": [],
                        "speech_spans": [],
                    },
                )
                if reference_key not in order:
                    order.append(reference_key)
                for key, shift in (
                    ("display_spans", display_shift),
                    ("speech_spans", speech_shift),
                ):
                    for span in raw_cue.get(key) or []:
                        if not isinstance(span, (list, tuple)) or len(span) != 2:
                            continue
                        try:
                            start, end = int(span[0]) + shift, int(span[1]) + shift
                        except (TypeError, ValueError):
                            continue
                        if end > start and [start, end] not in cue[key]:
                            cue[key].append([start, end])
                for timing_key in ("start_ms", "end_ms"):
                    if cue.get(timing_key) is None:
                        cue[timing_key] = raw_cue.get(timing_key)
                cue["display_text"] = cue.get("display_text") or raw_cue.get("display_text")
                cue["speech_text"] = cue.get("speech_text") or raw_cue.get("speech_text")
        result["source_cues"] = [by_reference[reference] for reference in order]
        result["formation_events"] = [
            *[
                deepcopy(value)
                for source in (left or {}, right or {})
                for value in source.get("formation_events") or []
                if isinstance(value, dict)
            ],
            deepcopy(event),
        ]
        result["risk_flags"] = sorted(
            {
                str(value)
                for source in (left or {}, right or {})
                for value in source.get("risk_flags") or []
                if value
            }
        )
        return result

    @staticmethod
    def _clone_available_takes_batch(session: Session, pairs: list[tuple[str, str]]) -> None:
        """Preserve unchanged audio without one SELECT/flush per segment.

        This runs inside the immutable topology transaction. Keeping its write
        lock brief matters: the generation worker renews its lease through the
        same SQLite database while an early-timing repair is staged.
        """
        # A block a new revision keeps keeps its takes; there is nothing to
        # clone onto it.
        pairs = [(source, target) for source, target in pairs if source != target]
        if not pairs:
            return
        target_by_source = dict(pairs)
        source_ids = list(target_by_source)
        with session.no_autoflush:
            for offset in range(0, len(source_ids), 400):
                sources = session.scalars(
                    select(AudioTake)
                    .where(
                        AudioTake.generation_segment_id.in_(source_ids[offset : offset + 400]),
                        AudioTake.status.in_(("completed", "stale")),
                        AudioTake.artifact_id.is_not(None),
                    )
                    .order_by(AudioTake.created_at, AudioTake.id)
                ).all()
                session.add_all(
                    [
                        AudioTake(
                            generation_segment_id=target_by_source[source.generation_segment_id],
                            generation_run_id=None,
                            artifact_id=source.artifact_id,
                            parent_take_id=source.id,
                            kind=source.kind,
                            status=source.status,
                            settings_hash=source.settings_hash,
                            duration_ms=source.duration_ms,
                            is_active=source.is_active,
                            revision=source.revision,
                        )
                        for source in sources
                    ]
                )
        session.flush()

    @staticmethod
    def _recompute_alignment_groups(segments: list[GenerationSegment]) -> None:
        previous_refs: set[str] = set()
        group_number = 0
        for segment in segments:
            refs = {str(value) for value in segment.source_segment_ids_json or []}
            if not refs:
                previous_refs = set()
                continue
            if not previous_refs.intersection(refs):
                group_number += 1
            segment.alignment_group = f"a{group_number:04d}"
            previous_refs = refs

    @staticmethod
    def _recompute_alignment_group_values(
        segments: list[dict[str, Any]],
    ) -> None:
        """Normalize alignment groups before immutable plan content is hashed."""

        previous_refs: set[str] = set()
        group_number = 0
        for segment in segments:
            refs = {str(value) for value in segment.get("source_segment_ids_json") or []}
            if not refs:
                previous_refs = set()
                continue
            if not previous_refs.intersection(refs):
                group_number += 1
            segment["alignment_group"] = f"a{group_number:04d}"
            previous_refs = refs

    def _split_values(
        self,
        session: Session,
        session_id: str,
        current: GenerationPlanRevision,
        segment: GenerationSegment,
        operation: dict[str, Any],
        known_parts: SourceParts | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, Any], SourceParts | None]:
        """Build the two halves of one split, without writing anything.

        Also returns the edited revision's signature parts, read once here for
        the projection and the carry, or taken from ``known_parts`` when a batch
        already read them for the same revision.
        """

        layer = str(operation.get("text_layer") or "display").strip().lower()
        if layer not in {"display", "speech"}:
            raise ValueError("text_layer must be display or speech.")
        cursor_value = operation.get("cursor")
        if cursor_value is None:
            raise ValueError("Split cursor must be an integer.")
        try:
            cursor = int(cursor_value)
        except (TypeError, ValueError) as error:
            raise ValueError("Split cursor must be an integer.") from error
        selected_text = (
            segment.text if layer == "display" else (segment.optimized_text or segment.text)
        )
        if cursor <= 0 or cursor >= len(selected_text):
            raise ValueError("Split cursor must be inside the selected text layer.")
        selected_left, selected_right = (
            selected_text[:cursor].strip(),
            selected_text[cursor:].strip(),
        )
        if not selected_left or not selected_right:
            raise ValueError("A split cannot produce an empty trimmed half.")
        provenance = dict(segment.speech_block_provenance_json or {})
        companion_text = (
            segment.optimized_text
            if layer == "display" and segment.optimized_text
            else segment.text
            if layer == "speech"
            else segment.optimized_text or segment.text
        )
        if operation.get("passage_boundary_id"):
            from ..subtitles.passage_markers import validate_passage_split

            verified_display, verified_speech = validate_passage_split(
                segment,
                operation["passage_boundary_id"],
                layer,
                cursor,
            )
            companion_cursor = verified_speech if layer == "display" else verified_display
            mapping_rule = "verified_passage_boundary"
        else:
            companion_cursor, mapping_rule = self._companion_offset(
                selected_text,
                companion_text,
                cursor,
                selected_layer=layer,
                provenance=provenance,
            )
        if layer == "display":
            display_cursor, speech_cursor = cursor, companion_cursor
        else:
            display_cursor, speech_cursor = companion_cursor, cursor
        effective_speech = segment.optimized_text or segment.text
        speech_plan_ids = self._speech_plan_ids(segment.speech_plan_json)
        source_references: list[Any] = self._provenance_source_refs(provenance)
        if not source_references:
            source_references = list(segment.source_segment_ids_json or [])
        event = {
            "action": "manual_split",
            "reason_code": "manual_topology_split",
            "summary": "Generation segment split at a requested text offset.",
            "measurements": {
                "text_layer": layer,
                "selected_offset": cursor,
                "companion_offset": companion_cursor,
                "display_offset": display_cursor,
                "speech_offset": speech_cursor,
                "mapping_rule": mapping_rule,
            },
            "source_references": source_references,
        }
        if operation.get("reason") == EARLY_REPAIR_REASON:
            event.update(
                action="automatic_split",
                reason_code=EARLY_REPAIR_REASON,
                summary="Short voiceover block split at a source cue boundary to reduce early speech.",
            )
        left_provenance, right_provenance = self._split_provenance(
            provenance,
            display_cursor=display_cursor,
            speech_cursor=speech_cursor,
            display_length=len(segment.text),
            speech_length=len(effective_speech),
            display_value=segment.text,
            speech_value=effective_speech,
            operation_event=event,
            parent_segment_id=segment.id,
            parent_speech_plan_ids=speech_plan_ids,
        )
        for provenance_value in (left_provenance, right_provenance):
            provenance_value["manual_topology"]["parent_revision_id"] = current.id
        display_left = segment.text[:display_cursor].strip()
        display_right = segment.text[display_cursor:].strip()
        speech_left = effective_speech[:speech_cursor].strip()
        speech_right = effective_speech[speech_cursor:].strip()
        if not display_left or not display_right or not speech_left or not speech_right:
            raise ValueError("A split cannot produce an empty trimmed half.")
        left_values = self._segment_copy_values(segment)
        right_values = self._segment_copy_values(segment)
        for values, text, speech, provenance_value in (
            (left_values, display_left, speech_left, left_provenance),
            (right_values, display_right, speech_right, right_provenance),
        ):
            values["text"] = text
            values["optimized_text"] = speech if segment.optimized_text else None
            values["speech_block_provenance_json"] = provenance_value
            values["source_segment_ids_json"] = self._provenance_source_refs(
                provenance_value
            ) or list(segment.source_segment_ids_json or [])
            values["speech_plan_json"] = {
                "version": 1,
                "status": "manual_topology",
                "parent_segment_id": segment.id,
                "parent_speech_plan_ids": speech_plan_ids,
            }
            values["status"] = "stale"
            values["optimization_status"] = "stale"
            values["optimization_source_hash"] = None
            values["optimization_reviewed"] = False
            values["optimization_model"] = None
        # Splitting a heading leaves the first half as the heading; the second
        # half is prose and must not be mistaken for another chapter start.
        if segment.node_kind in plan_blocks.HEADING_NODE_KINDS:
            right_values["node_kind"] = "paragraph"
        # The pause belongs to the block's end, so the right part keeps them.
        for pause_key in BLOCK_END_PLAN_KEYS:
            if pause_key in (segment.speech_plan_json or {}):
                right_values["speech_plan_json"][pause_key] = segment.speech_plan_json[pause_key]
        right_values["silence_after_ms"] = segment.silence_after_ms
        right_values["paragraph_break_after"] = segment.paragraph_break_after
        left_values["silence_after_ms"] = 0
        left_values["paragraph_break_after"] = False
        from .audiobook_resegmentation import project_split_markup
        from .performance_plans import adopted_plan_id
        from .speech_plan_context import plan_signature_parts

        # One read of the revision's signature for the whole edit, and only when
        # a speaker plan needs it: the markup projection judges the adopted plan
        # by it, and the carry that follows stamps the new plan from it.
        source_parts = (
            known_parts
            if known_parts is not None and known_parts[0] == current.id
            else (current.id, plan_signature_parts(session, current.id))
            if adopted_plan_id(session, current.id) is not None
            else None
        )
        project_split_markup(
            session,
            segment,
            [left_values, right_values],
            speech_cursor,
            session_id,
            signature=None if source_parts is None else source_parts[1][0],
        )
        return (
            [left_values, right_values],
            {
                "source_segment_id": segment.id,
                "new_segments": ["left", "right"],
                "text_layer": layer,
                "selected_offset": cursor,
                "display_offset": display_cursor,
                "speech_offset": speech_cursor,
                "mapping_rule": mapping_rule,
            },
            source_parts,
        )

    def _merge_values(
        self,
        session: Session,
        session_id: str,
        current: GenerationPlanRevision,
        left: GenerationSegment,
        right: GenerationSegment,
        active_ids: Sequence[str],
        known_parts: SourceParts | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any], SourceParts | None]:
        """Build one merged block from two adjacent ones, without writing.

        ``active_ids`` names the revision's blocks that are not removed, in
        order: a merge joins two blocks that are adjacent there.

        Also returns the edited revision's signature parts, read once here for
        the projection and the carry, or taken from ``known_parts`` when a batch
        already read them for the same revision.
        """

        if left.ordinal >= right.ordinal:
            raise ValueError("Merge segments must be supplied in left-to-right order.")
        active_positions = {block_id: index for index, block_id in enumerate(active_ids)}
        if active_positions.get(left.id, -1) + 1 != active_positions.get(right.id, -2):
            raise ValueError("Merge segments must be adjacent active-plan segments.")
        if (
            left.node_kind in plan_blocks.HEADING_NODE_KINDS
            or right.node_kind in plan_blocks.HEADING_NODE_KINDS
        ):
            heading = left if left.node_kind in plan_blocks.HEADING_NODE_KINDS else right
            raise TopologyMergeRefused(
                f"{plan_blocks.HEADING_MERGE_REASON} Heading at block {heading.ordinal + 1}."
            )
        if left.speaker and right.speaker and left.speaker != right.speaker:
            raise TopologyMergeRefused("Segments with different speakers cannot be merged.")
        # Keep the same section boundaries used by unspoken TTS context.
        # Merging labelled text across sections would make a later split
        # inherit an incorrect section identifier.
        left_section = str(
            (left.speech_block_provenance_json or {}).get("section_id") or ""
        ).strip()
        right_section = str(
            (right.speech_block_provenance_json or {}).get("section_id") or ""
        ).strip()
        if left_section != right_section:
            raise TopologyMergeRefused("Segments from different sections cannot be merged.")
        for field_name in ("voice_id", "voice", "language"):
            if getattr(left, field_name) != getattr(right, field_name):
                raise TopologyMergeRefused(f"Merge delivery override mismatch: {field_name}.")
        left_speech = left.optimized_text or left.text
        right_speech = right.optimized_text or right.text
        # Japanese and Chinese blocks join without a space.
        speech_separator = fragment_separator(left_speech, right_speech)
        text_separator = fragment_separator(left.text, right.text)
        merged_speech = f"{left_speech}{speech_separator}{right_speech}".strip()
        settings = dict(current.settings_json or {})
        max_chars = settings.get("speech_block_max_chars")
        if max_chars is not None:
            try:
                max_chars = int(max_chars)
            except (TypeError, ValueError) as error:
                raise ValueError("speech_block_max_chars must be an integer.") from error
            if len(merged_speech) > max_chars:
                raise TopologyMergeRefused("Merged speech text exceeds speech_block_max_chars.")
        left_source_references = self._provenance_source_refs(
            dict(left.speech_block_provenance_json or {})
        ) or list(left.source_segment_ids_json or [])
        right_source_references = self._provenance_source_refs(
            dict(right.speech_block_provenance_json or {})
        ) or list(right.source_segment_ids_json or [])
        event = {
            "action": "manual_merge",
            "reason_code": "manual_topology_merge",
            "summary": "Adjacent generation segments merged at a requested boundary.",
            "measurements": {
                "left_length": len(left.text),
                "right_length": len(right.text),
                "speech_length": len(merged_speech),
                "max_chars": max_chars,
                "left_segment_id": left.id,
                "right_segment_id": right.id,
                "left_revision_id": current.id,
                "right_revision_id": current.id,
            },
            "source_references": list(
                dict.fromkeys([*left_source_references, *right_source_references])
            ),
        }
        merged_provenance = self._merge_provenance(
            dict(left.speech_block_provenance_json or {}),
            dict(right.speech_block_provenance_json or {}),
            display_offset=len(left.text) + len(text_separator),
            speech_offset=len(left_speech) + len(speech_separator),
            event=event,
        )
        merged_provenance["manual_topology"] = {
            "operation": "merge",
            "parent_segment_ids": [left.id, right.id],
            "parent_revision_ids": [current.id, current.id],
            "parent_speech_plan_ids": [
                *self._speech_plan_ids(left.speech_plan_json),
                *self._speech_plan_ids(right.speech_plan_json),
            ],
        }
        merged_values = self._segment_copy_values(left)
        merged_values.update(
            {
                "text": f"{left.text}{text_separator}{right.text}".strip(),
                "optimized_text": (
                    merged_speech if left.optimized_text or right.optimized_text else None
                ),
                "source_segment_ids_json": list(
                    dict.fromkeys(
                        [
                            *left.source_segment_ids_json,
                            *right.source_segment_ids_json,
                        ]
                    )
                ),
                "speech_block_provenance_json": merged_provenance,
                "speech_plan_json": {
                    **{
                        key: value
                        for key, value in (right.speech_plan_json or {}).items()
                        if key in BLOCK_END_PLAN_KEYS
                    },
                    "version": 1,
                    "status": "manual_topology",
                    "parent_segment_ids": [left.id, right.id],
                    "parent_revision_ids": [current.id, current.id],
                    "removed_boundary_before": deepcopy(
                        (right.speech_block_provenance_json or {}).get("boundary_before")
                    ),
                },
                "speaker": left.speaker or right.speaker,
                "marked": left.marked or right.marked,
                "status": "stale",
                "optimization_status": "stale",
                "optimization_source_hash": None,
                "optimization_reviewed": False,
                "optimization_model": None,
                "silence_after_ms": right.silence_after_ms,
                "paragraph_break_after": right.paragraph_break_after,
            }
        )
        from .audiobook_resegmentation import project_merge_markup
        from .performance_plans import adopted_plan_id
        from .speech_plan_context import plan_signature_parts

        # As in ``_split_values``: one read of the revision's signature, for
        # the projection and for the carry, and only when a plan needs it.
        source_parts = (
            known_parts
            if known_parts is not None and known_parts[0] == current.id
            else (current.id, plan_signature_parts(session, current.id))
            if adopted_plan_id(session, current.id) is not None
            else None
        )
        project_merge_markup(
            session,
            left,
            right,
            merged_values,
            session_id,
            signature=None if source_parts is None else source_parts[1][0],
        )
        return (
            merged_values,
            {
                "source_segment_ids": [left.id, right.id],
                "new_segments": ["merged"],
            },
            source_parts,
        )

    def _write_revision(
        self,
        session: Session,
        session_id: str,
        plan: GenerationPlan,
        current: GenerationPlanRevision,
        revision_source: GenerationPlanRevision,
        operation_json: dict[str, Any],
        items: list[RevisionItem],
        *,
        recompute_alignment: bool,
        share_kept: bool,
    ) -> WrittenRevision:
        """Insert one revision and its segments.

        ``items`` names the blocks carried over from their source rows and the
        blocks this revision creates. Also returns the speech-markup characters
        when markup was remapped, which take reuse needs to compare markup the
        same way.

        With ``share_kept`` a carried block is listed, not copied: it is the
        same block in both revisions. Without it the revision gets a row of
        its own for every block, a copy under a new ID. That is for a staged
        revision whose run renders audio before the revision is accepted:
        what a run produces lands on the block, so a shared block would carry
        an unaccepted proposal's audio into the plan people are working on.
        """

        persisted_values: list[dict[str, Any]] = []
        # A batch passes the ids its new rows already carry; they are not
        # content, so they stay out of the hashed values.
        preset_ids: list[str | None] = []
        kept_source_ids: list[str | None] = []
        # Whether the block is listed from its source, not written as a row.
        listed: list[bool] = []
        # The source row of each listed block, for the segments this revision
        # holds of them when nothing is read back.
        listed_rows: list[plan_blocks.ListedRow | None] = []
        for ordinal, item in enumerate(items):
            preset_id: str | None
            source_id: str | None
            row: plan_blocks.ListedRow | None = None
            if isinstance(item, plan_blocks.ListedBlock):
                if not share_kept:
                    raise ValueError("A listed block cannot be written as a copy of itself.")
                # Only what an edit of a neighbour and its hash read of an
                # untouched block: the block row keeps everything else, since
                # nothing of this block is written.
                row = item.row
                persisted = {
                    "ordinal": ordinal,
                    "source_segment_ids_json": list(row.source_segment_ids),
                    "alignment_group": row.alignment_group,
                    "removed": row.removed,
                }
                preset_id = None
                source_id = row.id
            elif isinstance(item, KeptBlock):
                persisted = plan_blocks.block_values(item.source)
                preset_id = None
                source_id = item.source.id
            else:
                persisted = deepcopy(item.values)
                preset_id = persisted.pop("id", None)
                if item.block_id is not None:
                    preset_id = item.block_id
                source_id = None
            persisted["ordinal"] = ordinal
            if persisted.get("status") == "running":
                # A row this revision writes is stored as ready: the worker
                # owns the source row. A listed block keeps its real status,
                # since nothing is written for it; the hashed values say ready
                # either way, so the hash does not depend on how blocks are
                # stored.
                persisted["status"] = "ready"
            persisted_values.append(persisted)
            preset_ids.append(preset_id)
            kept_source_ids.append(source_id)
            listed.append(row is not None or (share_kept and source_id is not None))
            listed_rows.append(row)
        # True when any block is listed from its source row rather than
        # copied: the listed path of a split or merge, which writes the
        # revision's hash from what it writes.
        shares_rows = any(row is not None for row in listed_rows)
        if recompute_alignment:
            self._recompute_alignment_group_values(persisted_values)
        revision_number = (
            int(
                session.scalar(
                    select(func.max(GenerationPlanRevision.revision_number)).where(
                        GenerationPlanRevision.plan_id == plan.id
                    )
                )
                or 0
            )
            + 1
        )
        revision = GenerationPlanRevision(
            plan_id=plan.id,
            parent_revision_id=current.id,
            source_revision_id=revision_source.source_revision_id,
            revision_number=revision_number,
            settings_json=deepcopy(revision_source.settings_json or {}),
            operation_json=deepcopy(operation_json),
            # With listed blocks the hash is computed once the speech markup
            # has been remapped onto the new rows, below; it is stored before
            # anything reads the revision.
            content_hash=""
            if shares_rows
            else stable_hash(
                {
                    "parent_revision_id": current.id,
                    "operation": operation_json,
                    "segments": persisted_values,
                }
            ),
        )
        session.add(revision)
        session.flush()
        # A listed block gets a list entry in this revision and no row of its
        # own: the block is shared with every revision that lists it.
        written_segments = iter(
            plan_blocks.add_blocks(
                session,
                revision.id,
                [
                    (persisted, preset_id)
                    for persisted, preset_id, is_listed in zip(
                        persisted_values, preset_ids, listed, strict=True
                    )
                    if not is_listed
                ],
            )
        )
        plan_blocks.list_blocks(
            session,
            revision.id,
            [
                (
                    source_id,
                    int(persisted["ordinal"]),
                    persisted.get("alignment_group"),
                    bool(persisted.get("removed")),
                )
                for source_id, persisted, is_listed in zip(
                    kept_source_ids, persisted_values, listed, strict=True
                )
                if is_listed and source_id is not None
            ],
        )
        # One flush, not a growing-unit-of-work flush for every speech block.
        session.flush()
        # The revision's blocks in ordinal order. With listed blocks nothing
        # is read back: each listed block is the row the source list gave, and
        # each written block is the row this revision just made. Only a reader
        # of a written row needs more than ``.id``.
        segments: list[GenerationSegment | plan_blocks.ListedRow] = []
        if shares_rows:
            segments.extend(
                row if row is not None else next(written_segments) for row in listed_rows
            )
        else:
            read_back = list(
                session.scalars(
                    select(GenerationSegment)
                    .where(GenerationSegment.plan_revision_id == revision.id)
                    .order_by(GenerationSegment.ordinal)
                )
            )
            if recompute_alignment:
                # The groups are already in the values the list rows and the
                # written rows got, so a listed block needs no second pass.
                self._recompute_alignment_groups(read_back)
                session.flush()
            segments.extend(read_back)

        speech_markup_characters: list[dict[str, Any]] = []
        speech_markup_controls_loaded = False
        # Only a row this revision writes can carry markup to remap, and only
        # it takes a new ID, so only its markup names a new root. A listed
        # block keeps its markup.
        created = [
            (persisted, segment)
            for persisted, segment, is_listed in zip(
                persisted_values, segments, listed, strict=True
            )
            if not is_listed and isinstance(segment, GenerationSegment)
        ]
        if any(
            isinstance((segment.speech_plan_json or {}).get("speech_xml"), str)
            and (segment.speech_plan_json or {}).get("speech_xml")
            for _persisted, segment in created
        ):
            from ..cast.generation_cast_runtime import remap_markup
            from ..cast.generation_controls import get_generation_controls

            speech_markup_characters = (
                get_generation_controls(session, session_id).get("characters") or []
            )
            speech_markup_controls_loaded = True
            # Only a row this revision writes takes a new ID, so only its
            # markup names a new root. A listed block keeps its markup.
            for persisted, segment in created:
                speech_plan = deepcopy(segment.speech_plan_json or {})
                xml = speech_plan.get("speech_xml")
                if not isinstance(xml, str) or not xml:
                    continue
                speech_plan["speech_xml"] = remap_markup(
                    xml,
                    segment.id,
                    segment.optimized_text or segment.text,
                    speech_markup_characters,
                )
                segment.speech_plan_json = speech_plan
                persisted["speech_plan_json"] = deepcopy(speech_plan)
        if shares_rows:
            # The revision's content hash, computed once and stored: its parent,
            # the operation, and the values of the rows it writes, in order. The
            # parent's content and the operation determine every block the
            # revision lists but does not write, and the lineage map
            # ``_finish_revision`` adds is derived from both, so nothing that
            # describes the revision is left out. No reader recomputes it: the
            # readers compare stored values.
            revision.content_hash = stable_hash(
                {
                    "parent_revision_id": current.id,
                    "operation": operation_json,
                    "written": [
                        values
                        for values, is_listed in zip(persisted_values, listed, strict=True)
                        if not is_listed
                    ],
                }
            )
        kept = {
            source_id: segment.id
            for source_id, segment in zip(kept_source_ids, segments, strict=True)
            if source_id is not None
        }
        return WrittenRevision(
            revision=revision,
            segments=segments,
            values=persisted_values,
            markup_characters=(speech_markup_characters if speech_markup_controls_loaded else None),
            kept=kept,
        )

    def _finish_revision(
        self,
        session: Session,
        session_id: str,
        plan: GenerationPlan,
        current: GenerationPlanRevision,
        revision: GenerationPlanRevision,
        operation_json: dict[str, Any],
        persisted_values: list[dict[str, Any]],
        *,
        take_copy_pairs: list[tuple[str, str]],
        lineage: dict[str, list[str]],
        boundary_mapping: dict[tuple[str, str], str | None] | None,
        activate: bool,
        plan_source_id: str,
        source_parts: SourceParts | None = None,
        listed: bool = False,
    ) -> CarriedPlan | None:
        """Carry takes, references and the speaker plan forward, then activate the revision.

        ``source_parts`` is the source revision's signature and shares when the
        edit path already read them; the carry reads them itself when they are
        absent or describe another revision. ``listed`` says the revision
        lists its blocks from their source rather than copying them, which
        leaves the lineage map as the only thing this adds to what
        ``_write_revision`` stored: the hash it wrote already covers the parent
        and the operation.
        """

        self._clone_available_takes_batch(session, take_copy_pairs)
        operation_json["lineage"] = lineage
        # The lineage map records what R lists when it is written; a block R
        # creates names its source here for the readers that walk links.
        plan_blocks.add_parents(
            session,
            [(child, source) for source, children in lineage.items() for child in children],
        )
        if listed:
            # The caller built this map for this revision and nothing changes
            # it or ``operation_json`` afterwards, so no copy is made.
            revision.operation_json = {**operation_json, "lineage": lineage}
        else:
            revision.operation_json = deepcopy(operation_json)
            revision.content_hash = stable_hash(
                {
                    "parent_revision_id": current.id,
                    "operation": operation_json,
                    "segments": persisted_values,
                }
            )
        session.flush()
        _propagate_segment_speech_references(session, session_id, lineage)
        # After the references, which a block's signature hash covers.
        from .performance_plans import carry_adopted_plan

        carried = carry_adopted_plan(
            session,
            plan_source_id,
            revision.id,
            lineage,
            source_parts=(
                source_parts[1]
                if source_parts is not None and source_parts[0] == plan_source_id
                else None
            ),
        )
        if activate:
            from ..sounds.sound_project_revisions import activate_speech_revision

            mark_output_assemblies_stale(
                session,
                session_id,
                cancel_active=True,
                jobs=self.jobs,
            )
            activate_speech_revision(session, plan, revision.id, boundary_mapping)
        session.flush()
        return carried

    def topology_batch(
        self,
        session: Session,
        session_id: str,
        plan: GenerationPlan,
        current: GenerationPlanRevision,
    ) -> TopologyBatch:
        """An unsaved working copy of ``current`` for a batch of edits."""
        return TopologyBatch(self, session, session_id, plan, current)

    def stage_merge(
        self,
        session: Session,
        session_id: str,
        expected_revision_id: str,
        member_ids: Sequence[str],
        *,
        event: Callable[[int, list[Any]], dict[str, Any]],
        operation: dict[str, Any],
    ) -> tuple[str, str, dict[str, list[str]]]:
        """Write, without activating, one revision that joins adjacent blocks into one.

        The blocks are joined two at a time exactly as the editor joins them.
        ``event`` gives the formation event that records the join of the block
        at a position with those before it, and ``operation`` says what the
        revision is. Returns the revision, the joined block and the lineage.
        Raises ``TopologyMergeRefused`` where the editor would not join them.
        """

        require_generation_content_write(session, "session", session_id)
        plan = session.scalar(select(GenerationPlan).where(GenerationPlan.session_id == session_id))
        if plan is None or str(plan.active_revision_id) != expected_revision_id:
            raise RevisionConflict("The generation plan changed in another client.")
        current = session.get(GenerationPlanRevision, expected_revision_id)
        if current is None:
            raise KeyError(expected_revision_id)
        batch = self.topology_batch(session, session_id, plan, current)
        by_id = {row.id: row for row in batch.rows}
        members = [by_id[member_id] for member_id in member_ids]
        parent_plan_ids = [
            plan_id
            for member in members
            for plan_id in self._speech_plan_ids(member.speech_plan_json)
        ]
        joined = members[0]
        for position, member in enumerate(members[1:], start=1):
            references = list(
                dict.fromkeys(
                    [
                        *self._provenance_source_refs(joined.speech_block_provenance_json or {}),
                        *self._provenance_source_refs(member.speech_block_provenance_json or {}),
                    ]
                )
            )
            (merged_id,) = batch.merge(joined, member)[joined.id]
            joined = next(row for row in batch.rows if row.id == merged_id)
            provenance = dict(joined.speech_block_provenance_json or {})
            # The editor's event says a person joined them.
            provenance["formation_events"] = [
                *provenance["formation_events"][:-1],
                event(position, references),
            ]
            joined.speech_block_provenance_json = provenance
        # Name the blocks that were joined, not the steps in between.
        parents = {
            "parent_segment_ids": list(member_ids),
            "parent_revision_ids": [current.id] * len(members),
        }
        joined.speech_block_provenance_json = {
            **dict(joined.speech_block_provenance_json or {}),
            "manual_topology": {
                "operation": "merge",
                **parents,
                "parent_speech_plan_ids": parent_plan_ids,
            },
        }
        joined.speech_plan_json = {**dict(joined.speech_plan_json or {}), **parents}

        operation_json = {"action": "merge", "expected_revision_id": current.id, **operation}
        written = self._write_revision(
            session,
            session_id,
            plan,
            current,
            current,
            operation_json,
            [
                NewBlock(self._segment_copy_values(row), block_id=row.id)
                if row.id in batch.created
                else KeptBlock(row)
                for row in batch.rows
            ],
            recompute_alignment=True,
            # A staged revision is rendered by its own run before anyone accepts
            # it, so it does not share blocks with the active plan.
            share_kept=False,
        )
        saved = {
            row.id: segment.id for row, segment in zip(batch.rows, written.segments, strict=True)
        }
        lineage: dict[str, list[str]] = {original: [] for original in batch.original_ids}
        for row_id, saved_id in saved.items():
            for original in batch.origins[row_id]:
                lineage[original].append(saved_id)
        self._finish_revision(
            session,
            session_id,
            plan,
            current,
            written.revision,
            operation_json,
            written.values,
            take_copy_pairs=[
                (row.id, saved[row.id])
                for row in batch.rows
                if row.id not in batch.created and row.status != "running"
            ],
            lineage=lineage,
            boundary_mapping=None,
            activate=False,
            plan_source_id=current.id,
            source_parts=batch.source_parts,
        )
        return written.revision.id, saved[joined.id], lineage

    def revise_topology(
        self,
        session_id: str,
        expected_revision_id: str,
        operation: dict[str, Any],
    ) -> dict[str, Any]:
        with self.database.immediate_session() as session:
            return self.revise_topology_in_session(
                session, session_id, expected_revision_id, operation
            )

    def revise_topology_in_session(
        self,
        session: Session,
        session_id: str,
        expected_revision_id: str,
        operation: dict[str, Any],
        *,
        activate: bool = True,
    ) -> dict[str, Any]:
        """Create one immutable typed topology revision in a caller transaction."""

        require_generation_content_write(session, "session", session_id)
        expected_revision_id = str(expected_revision_id or "").strip()
        if not expected_revision_id:
            raise ValueError("An expected plan revision ID is required.")
        if not isinstance(operation, dict):
            raise TypeError("A topology operation object is required.")
        action = str(operation.get("action") or "").strip().lower()
        if action not in {"split", "merge", "restore", "resegment"}:
            raise ValueError("Topology action must be split, merge, restore, or resegment.")
        if action == "resegment":
            activate = False
        plan = session.scalar(select(GenerationPlan).where(GenerationPlan.session_id == session_id))
        if plan is None or not plan.active_revision_id:
            raise KeyError(session_id)
        if str(plan.active_revision_id) != expected_revision_id:
            raise RevisionConflict("The generation plan changed in another client.")
        current = session.get(GenerationPlanRevision, plan.active_revision_id)
        if current is None or current.plan_id != plan.id:
            raise KeyError(expected_revision_id)
        # A split or merge of the active revision reads the revision as the
        # rows its list holds and loads only the block it replaces: the other
        # blocks are neither changed nor written, so nothing more is read of
        # them than an edit of a neighbour needs. Every other edit, and a
        # staged one, keeps the rows it loads.
        listed_path = action in {"split", "merge"} and activate
        rows = plan_blocks.listed_rows(session, current.id) if listed_path else []
        current_segments: list[GenerationSegment] | list[plan_blocks.ListedRow] = (
            rows
            if listed_path
            else list(
                session.scalars(
                    select(GenerationSegment)
                    .where(GenerationSegment.plan_revision_id == current.id)
                    .order_by(GenerationSegment.ordinal)
                ).all()
            )
        )
        active_ids = [segment.id for segment in current_segments if not segment.removed]
        active_segments = (
            []
            if listed_path
            else [
                segment
                for segment in current_segments
                if not segment.removed and isinstance(segment, GenerationSegment)
            ]
        )
        source_by_id: dict[str, GenerationSegment] = (
            {}
            if listed_path
            else {
                segment.id: segment
                for segment in current_segments
                if isinstance(segment, GenerationSegment)
            }
        )
        mappings: list[dict[str, Any]] = []
        replacement_by_old: dict[str, list[dict[str, Any]]] = {}
        target_segments: list[GenerationSegment] = []
        revision_source = current
        merge_pair: tuple[GenerationSegment, GenerationSegment] | None = None
        # The edited revision's signature, read once by a split or a merge and
        # handed to the carry; no other edit reads it.
        source_parts: SourceParts | None = None
        if action == "split":
            segment_id = str(operation.get("segment_id") or "").strip()
            segment = (
                plan_blocks.block_in_revision(session, current.id, segment_id)
                if listed_path
                else source_by_id.get(segment_id)
            )
            if segment is None or segment.removed:
                raise KeyError(segment_id)
            source_by_id[segment.id] = segment
            halves, mapping, source_parts = self._split_values(
                session, session_id, current, segment, operation
            )
            replacement_by_old[segment.id] = halves
            mappings.append(mapping)
        elif action == "merge":
            left_id = str(operation.get("left_segment_id") or "").strip()
            right_id = str(operation.get("right_segment_id") or "").strip()
            left = (
                plan_blocks.block_in_revision(session, current.id, left_id)
                if listed_path
                else source_by_id.get(left_id)
            )
            right = (
                plan_blocks.block_in_revision(session, current.id, right_id)
                if listed_path
                else source_by_id.get(right_id)
            )
            if left is None or right is None or left.removed or right.removed:
                raise KeyError(left_id if left is None else right_id)
            source_by_id[left.id] = left
            source_by_id[right.id] = right
            merge_pair = (left, right)
            merged_values, mapping, source_parts = self._merge_values(
                session, session_id, current, left, right, active_ids
            )
            replacement_by_old[left.id] = [merged_values]
            replacement_by_old[right.id] = []
            mappings.append(mapping)
        elif action == "resegment":
            from .audiobook_resegmentation import prepare_resegmentation
            from .performance_plans import adopted_plan_id
            from .speech_plan_context import plan_signature

            replacement_by_old, mappings = prepare_resegmentation(
                self,
                session,
                session_id,
                current,
                active_segments,
                operation,
            )
            operation = {
                **operation,
                "draft": True,
                "base_signature": plan_signature(session, current.id),
                "base_adopted_plan_id": adopted_plan_id(session, current.id),
            }
        else:
            target_id = str(operation.get("target_revision_id") or "").strip()
            target = session.get(GenerationPlanRevision, target_id)
            if target is None or target.plan_id != plan.id:
                raise KeyError(target_id)
            revision_source = target
            if (target.operation_json or {}).get("draft"):
                from ..sources.source_management import assert_session_idle
                from .performance_plans import adopted_plan_id
                from .speech_plan_context import signature_matches

                assert_session_idle(session, session_id)
                if target.parent_revision_id != current.id or not signature_matches(
                    session,
                    current.id,
                    (target.operation_json or {}).get("base_signature"),
                ):
                    raise RevisionConflict(
                        "The audiobook changed after this draft was prepared. Create a fresh resegmentation draft."
                    )
                draft_operation = target.operation_json or {}
                # Drafts prepared before this key existed are not checked.
                if "base_adopted_plan_id" in draft_operation and draft_operation[
                    "base_adopted_plan_id"
                ] != adopted_plan_id(session, current.id):
                    raise RevisionConflict(
                        "The speaker plan changed after this draft was prepared. "
                        "Create a fresh resegmentation draft."
                    )
            target_segments = list(
                session.scalars(
                    select(GenerationSegment)
                    .where(GenerationSegment.plan_revision_id == target.id)
                    .order_by(GenerationSegment.ordinal)
                ).all()
            )
            if not target_segments:
                raise ValueError("The target plan revision has no segments.")
            for segment in target_segments:
                mappings.append({"source_segment_id": segment.id, "new_segments": ["restored"]})

        operation_json = {
            "action": action,
            "expected_revision_id": expected_revision_id,
            **{
                key: value
                for key, value in operation.items()
                if key not in {"expected_revision_id", "action"}
            },
            "mapping": mappings,
        }
        # How many blocks each source block becomes, and which source blocks
        # the revision replaces rather than carries over.
        replacement_counts: dict[str, int] = {}
        affected_source_ids: set[str] = set()
        items: list[RevisionItem] = []
        if action == "restore":
            # target_segments are already in ordinal order, unlike the mapping
            # dictionary's insertion order in malformed legacy rows.
            items = [KeptBlock(segment) for segment in target_segments]
            replacement_counts = {segment.id: 1 for segment in target_segments}
            # Every restored block is new content in this revision.
            affected_source_ids = set(replacement_counts)
        else:
            for segment in current_segments:
                replacements = replacement_by_old.get(segment.id)
                if replacements is None:
                    # A block the edit does not replace is listed as the
                    # source lists it, under its own ID.
                    items.append(
                        plan_blocks.ListedBlock(segment)
                        if isinstance(segment, plan_blocks.ListedRow)
                        else KeptBlock(segment)
                    )
                    replacement_counts[segment.id] = 1
                    continue
                replacement_counts[segment.id] = len(replacements)
                affected_source_ids.add(segment.id)
                items.extend(NewBlock(values) for values in replacements)
        written = self._write_revision(
            session,
            session_id,
            plan,
            current,
            revision_source,
            operation_json,
            items,
            recompute_alignment=action != "restore",
            # A staged revision is rendered by its own run before anyone
            # accepts it, so it does not share blocks with the active plan.
            share_kept=activate,
        )
        revision = written.revision
        new_segments = written.segments
        persisted_values = written.values
        markup_characters = written.markup_characters
        speech_markup_controls_loaded = markup_characters is not None
        speech_markup_characters = markup_characters or []

        # Reuse takes only for byte-for-byte unchanged segments and exact
        # restore copies.  Split/merge replacements intentionally have no
        # source take mapping.
        take_copy_pairs: list[tuple[str, str]] = []
        if action == "restore":
            take_copy_pairs.extend(
                (source.id, target_segment.id)
                for source, target_segment in zip(target_segments, new_segments, strict=True)
            )
        else:
            new_index = 0
            for source in current_segments:
                replacements = replacement_by_old.get(source.id)
                if replacements is None:
                    # A listed block keeps its takes: its pair is one ID
                    # twice, which the copier drops. A staged revision's copy
                    # gets the takes of its source, unless a run is still
                    # synthesising that one: the copy is saved as ready.
                    if source.status != "running":
                        take_copy_pairs.append((source.id, written.kept[source.id]))
                    new_index += 1
                    continue
                if len(replacements) != 1:
                    new_index += len(replacements)
                    continue
                # The block the edit replaces, as the source lists it: the one
                # row of this revision loaded in full.
                source_row = source_by_id[source.id]
                source_values = self._segment_copy_values(source_row)
                # A merge's one replacement is a row this revision writes, not
                # a listed block.
                target_values = self._segment_copy_values(
                    cast(GenerationSegment, new_segments[new_index])
                )
                source_plan = dict(source_values.get("speech_plan_json") or {})
                target_plan = dict(target_values.get("speech_plan_json") or {})
                source_xml = source_plan.get("speech_xml")
                target_xml = target_plan.get("speech_xml")
                if (
                    isinstance(source_xml, str)
                    and source_xml
                    and isinstance(target_xml, str)
                    and target_xml
                    and speech_markup_controls_loaded
                ):
                    from ..cast.generation_cast_runtime import remap_markup

                    source_plan["speech_xml"] = remap_markup(
                        source_xml,
                        new_segments[new_index].id,
                        source_row.optimized_text or source_row.text,
                        speech_markup_characters,
                    )
                    source_values["speech_plan_json"] = source_plan
                # Alignment groups are assembly bookkeeping, not TTS input.
                for ignored_key in ("ordinal", "revision", "alignment_group"):
                    source_values.pop(ignored_key, None)
                    target_values.pop(ignored_key, None)
                unchanged = source_values == target_values
                if unchanged:
                    take_copy_pairs.append((source.id, new_segments[new_index].id))
                new_index += 1
        lineage: dict[str, list[str]] = {}
        affected_ids: list[str] = []
        new_index = 0
        for source in target_segments if action == "restore" else current_segments:
            replacement_count = replacement_counts[source.id]
            children = [item.id for item in new_segments[new_index : new_index + replacement_count]]
            lineage[source.id] = children
            if source.id in affected_source_ids:
                affected_ids.extend(children)
            new_index += replacement_count
        if merge_pair is not None:
            left, right = merge_pair
            lineage[right.id] = list(lineage[left.id])
        if action == "resegment":
            for source_id in replacement_by_old:
                lineage[source_id] = [
                    item.id
                    for item in new_segments
                    if isinstance(item, GenerationSegment)
                    and any(
                        span["segment_id"] == source_id
                        for span in (item.speech_block_provenance_json or {})
                        .get("resegmentation", {})
                        .get("source_spans", [])
                    )
                ]
        boundary_mapping: dict[tuple[str, str], str | None] | None = None
        if activate:
            boundary_mapping = {}
            unchanged_resegment_sources = {source_id for source_id, _target_id in take_copy_pairs}
            split_segment_id = str(operation.get("segment_id") or "").strip()
            merge_segment_ids = (
                {merge_pair[0].id, merge_pair[1].id} if merge_pair is not None else set()
            )
            for source_id, children in lineage.items():
                if action == "restore" and operation.get("reason") != "edit_copy":
                    # Historical generation IDs are not identities in the new revision.
                    # The copy made for an edit holds the active plan's own passages.
                    continue
                if action == "split" and source_id == split_segment_id:
                    boundary_mapping[(source_id, "before_segment")] = (
                        children[0] if children else None
                    )
                    boundary_mapping[(source_id, "after_segment")] = (
                        children[-1] if children else None
                    )
                    continue
                if action == "merge" and merge_pair is not None and source_id in merge_segment_ids:
                    left, right = merge_pair
                    merged = lineage.get(left.id, [])
                    target_id = merged[0] if len(merged) == 1 else None
                    boundary_mapping[(left.id, "before_segment")] = target_id
                    boundary_mapping[(left.id, "after_segment")] = None
                    boundary_mapping[(right.id, "before_segment")] = None
                    boundary_mapping[(right.id, "after_segment")] = target_id
                    continue
                if (
                    action == "resegment"
                    and source_id in replacement_by_old
                    and source_id not in unchanged_resegment_sources
                ):
                    continue
                if len(children) == 1:
                    boundary_mapping[(source_id, "before_segment")] = children[0]
                    boundary_mapping[(source_id, "after_segment")] = children[0]
        carried = self._finish_revision(
            session,
            session_id,
            plan,
            current,
            revision,
            operation_json,
            persisted_values,
            take_copy_pairs=take_copy_pairs,
            lineage=lineage,
            boundary_mapping=boundary_mapping,
            activate=activate,
            plan_source_id=revision_source.id,
            source_parts=source_parts,
            listed=listed_path,
        )
        # The speaker plan follows the blocks through every edit. A review is
        # needed when nothing was carried or a carried block has no entry. The
        # carry hands over the signature it read, so the answer costs no
        # second read.
        from .performance_plans import has_review_blocks

        review_performance = carried is None or has_review_blocks(
            session, carried.plan, live=carried.signature
        )
        return {
            "id": plan.id,
            "lineage": lineage,
            "unchanged_segment_ids": [source for source, _target in take_copy_pairs],
            "plan_revision_id": revision.id,
            "revision_number": revision.revision_number,
            "parent_revision_id": revision.parent_revision_id,
            "operation_json": dict(revision.operation_json or {}),
            "segment_ids": [segment.id for segment in new_segments],
            "affected_segment_ids": affected_ids,
            "is_draft": not activate,
            "active_plan_revision_id": plan.active_revision_id,
            "preview": mappings[0] if action == "resegment" else None,
            "review_required": {
                "performance": review_performance,
                "changed_audio": len(affected_ids),
            },
            "carried_performance_plan_id": carried.plan.id if carried is not None else None,
        }


class TopologyBatch:
    """Split and merge edits applied to an unsaved copy of one plan revision.

    Rows are transient ``GenerationSegment`` objects that never join the
    database session. Untouched rows keep their original ids, so reviewed
    annotations and take reuse still find them; each row an edit creates gets
    a fresh id, which becomes its saved id if it survives the batch. Parent
    ids in provenance may therefore name rows that only existed inside the
    batch. ``commit`` writes one revision for the whole batch.
    """

    def __init__(
        self,
        service: GenerationTopologyService,
        session: Session,
        session_id: str,
        plan: GenerationPlan,
        current: GenerationPlanRevision,
    ) -> None:
        self.service = service
        self.session = session
        self.session_id = session_id
        self.plan = plan
        self.current = current
        originals = list(
            session.scalars(
                select(GenerationSegment)
                .where(GenerationSegment.plan_revision_id == current.id)
                .order_by(GenerationSegment.ordinal)
            ).all()
        )
        self.original_ids = [row.id for row in originals]
        self.rows = [
            self._transient(service._segment_copy_values(row), row.id) for row in originals
        ]
        self.created: set[str] = set()
        # Which original blocks each row descends from, and which original
        # block starts or ends exactly where the row does (sound-cue anchors).
        self.origins = {row.id: {row.id} for row in originals}
        self.starts = {row.id: {row.id} for row in originals}
        self.ends = {row.id: {row.id} for row in originals}
        self.mappings: list[dict[str, Any]] = []
        # The edited revision's signature, read by the last split or merge; the
        # batch edits one revision, so every read describes the same one.
        self.source_parts: SourceParts | None = None

    def _transient(self, values: dict[str, Any], row_id: str) -> GenerationSegment:
        values = {key: value for key, value in values.items() if key != "id"}
        return GenerationSegment(
            id=row_id,
            plan_id=self.current.plan_id,
            plan_revision_id=self.current.id,
            **values,
        )

    def active(self) -> list[GenerationSegment]:
        return [row for row in self.rows if not row.removed]

    def _replace(
        self, old: list[GenerationSegment], new_values: list[dict[str, Any]]
    ) -> list[GenerationSegment]:
        new_rows = [self._transient(values, new_id()) for values in new_values]
        index = self.rows.index(old[0])
        removed = {id(row) for row in old}
        self.rows = [
            *[row for row in self.rows[:index] if id(row) not in removed],
            *new_rows,
            *[row for row in self.rows[index:] if id(row) not in removed],
        ]
        for ordinal, row in enumerate(self.rows):
            row.ordinal = ordinal
        self.created.update(row.id for row in new_rows)
        return new_rows

    def split(self, segment: GenerationSegment, operation: dict[str, Any]) -> dict[str, list[str]]:
        # The batch writes its revision only at the end, so the first read of
        # its signature describes every edit in it.
        halves, mapping, self.source_parts = self.service._split_values(
            self.session,
            self.session_id,
            self.current,
            segment,
            operation,
            known_parts=self.source_parts,
        )
        left, right = self._replace([segment], halves)
        origins = self.origins[segment.id]
        self.origins[left.id] = set(origins)
        self.origins[right.id] = set(origins)
        self.starts[left.id], self.ends[left.id] = set(self.starts[segment.id]), set()
        self.starts[right.id], self.ends[right.id] = set(), set(self.ends[segment.id])
        self.mappings.append(mapping)
        return {segment.id: [left.id, right.id]}

    def merge(self, left: GenerationSegment, right: GenerationSegment) -> dict[str, list[str]]:
        merged_values, mapping, self.source_parts = self.service._merge_values(
            self.session,
            self.session_id,
            self.current,
            left,
            right,
            [row.id for row in self.active()],
            known_parts=self.source_parts,
        )
        (merged,) = self._replace([left, right], [merged_values])
        self.origins[merged.id] = self.origins[left.id] | self.origins[right.id]
        self.starts[merged.id] = set(self.starts[left.id])
        self.ends[merged.id] = set(self.ends[right.id])
        self.mappings.append(mapping)
        return {left.id: [merged.id], right.id: [merged.id]}

    def commit(self, operations: list[dict[str, Any]]) -> dict[str, Any]:
        """Write the batch as one revision and activate it."""

        service = self.service
        items: list[RevisionItem] = [
            NewBlock(service._segment_copy_values(row), block_id=row.id)
            if row.id in self.created
            # The batch's transient row carries the original block's ID and
            # values; only its ordinal has moved.
            else KeptBlock(row)
            for row in self.rows
        ]
        operation_json: dict[str, Any] = {
            "action": "batch",
            "expected_revision_id": self.current.id,
            "operations": operations,
            "mapping": self.mappings,
        }
        written = service._write_revision(
            self.session,
            self.session_id,
            self.plan,
            self.current,
            self.current,
            operation_json,
            items,
            recompute_alignment=True,
            share_kept=True,
        )
        revision = written.revision
        new_segments = written.segments
        persisted_values = written.values
        saved = {row.id: segment.id for row, segment in zip(self.rows, new_segments, strict=True)}
        # An untouched row is the same block in the new revision, takes and
        # all, and a row the batch created has no take to bring along.
        take_copy_pairs: list[tuple[str, str]] = []
        # One pass over the rows, not one for each original block: this runs
        # under the write lock, for a book of thousands of blocks.
        lineage: dict[str, list[str]] = {original: [] for original in self.original_ids}
        boundary_mapping: dict[tuple[str, str], str | None] = {}
        for row_id, saved_id in saved.items():
            for original in self.origins[row_id]:
                lineage[original].append(saved_id)
            for original in self.starts[row_id]:
                boundary_mapping[(original, "before_segment")] = saved_id
            for original in self.ends[row_id]:
                boundary_mapping[(original, "after_segment")] = saved_id
        carried = service._finish_revision(
            self.session,
            self.session_id,
            self.plan,
            self.current,
            revision,
            operation_json,
            persisted_values,
            take_copy_pairs=take_copy_pairs,
            lineage=lineage,
            boundary_mapping=boundary_mapping,
            activate=True,
            plan_source_id=self.current.id,
            source_parts=self.source_parts,
        )
        affected = [saved[row.id] for row in self.rows if row.id in self.created]
        # The speaker plan follows the blocks through a batch as it does
        # through a single edit. A review is needed when nothing was carried
        # or a carried block has no entry.
        from .performance_plans import has_review_blocks

        review_performance = carried is None or has_review_blocks(
            self.session, carried.plan, live=carried.signature
        )
        return {
            "id": self.plan.id,
            "plan_revision_id": revision.id,
            "revision_number": revision.revision_number,
            "parent_revision_id": revision.parent_revision_id,
            "active_plan_revision_id": self.plan.active_revision_id,
            "lineage": lineage,
            "unchanged_segment_ids": [source for source, _target in take_copy_pairs],
            "saved_ids": saved,
            "affected_segment_ids": affected,
            "segment_count": len(new_segments),
            "is_draft": False,
            "review_required": {"performance": review_performance, "changed_audio": len(affected)},
            "carried_performance_plan_id": (carried.plan.id if carried is not None else None),
        }


def compact_topology_receipt(result: dict[str, Any]) -> dict[str, Any]:
    """Keep only the entries a topology edit changed, with their counts.

    The revision row keeps its full lineage for the audio-reuse and repair paths.
    The HTTP answer and its idempotency receipt carry only the changed entries,
    leaving out the whole-book maps that clients outside the server never read.
    """

    lineage = result.get("lineage")
    unchanged = {str(value) for value in result.get("unchanged_segment_ids") or []}
    changed_entries: dict[str, list[str]] = {}
    unchanged_count = 0
    if isinstance(lineage, dict):
        for source, targets in lineage.items():
            normalized = [str(target) for target in targets or []]
            if normalized == [str(source)] or str(source) in unchanged:
                unchanged_count += 1
                continue
            changed_entries[str(source)] = normalized
    payload = {
        key: value
        for key, value in result.items()
        if key
        not in {"lineage", "unchanged_segment_ids", "segment_ids", "saved_ids", "operation_json"}
    }
    payload["changed_entries"] = changed_entries
    payload["changed_entry_count"] = len(changed_entries)
    payload["unchanged_count"] = unchanged_count
    if isinstance(result.get("segment_ids"), list):
        payload["segment_count"] = len(result["segment_ids"])
    if isinstance(result.get("saved_ids"), dict):
        payload["saved_id_count"] = len(result["saved_ids"])
    if isinstance(result.get("operation_json"), dict):
        payload["operation_json"] = {
            key: value
            for key, value in result["operation_json"].items()
            if key not in {"lineage", "mapping"}
        }
    return payload
