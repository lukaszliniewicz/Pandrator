"""Changes of passages: their words, pauses, voice and order, and the chosen recording."""

from __future__ import annotations

import hashlib
import xml.etree.ElementTree as ET
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..access.generation_resource_policy import (
    require_generation_content_write,
)
from ..access.voice_policy import require_current_voice_library_read
from ..artifacts.output_assembly_lifecycle import mark_output_assemblies_stale
from ..cast import plan_blocks
from ..cast.project_segment_settings import PreparedSegmentSpeechWrite
from ..cast.project_segment_speech import retained_voice_projection
from ..cast.project_speech_references import (
    clear_project_speech_reference,
    get_project_speech_reference,
    normalize_speech_reference_slot,
)
from ..db.block_content import BLOCK_END_PLAN_KEYS, PAUSE_BEFORE_OVERRIDE_KEY
from ..db.database import Database
from ..db.models import (
    Artifact,
    AudioTake,
    GenerationPlan,
    GenerationPlanRevision,
    GenerationSegment,
    GenerationSegmentRevision,
    SessionRecord,
    Voice,
    utcnow,
)
from ..jobs.jobs import JobQueue
from ..plans import block_successors
from ..plans.generation_topology import GenerationTopologyService, TopologyBatch
from ..plans.performance_plans import adopted_plan_fits, follow_block_edits
from ..plans.speech_boundaries import record_pause_metadata
from ..plans.speech_plan_audio_reuse import take_words_match
from ..plans.speech_plan_workspace import (
    HISTORICAL_PLAN_MESSAGE,
    SEGMENT_CHANGED_MESSAGE,
    SEGMENTS_CHANGED_MESSAGE,
)
from ..projects.identity import session_project
from ..settings.settings_policy import (
    RevisionConflict,
)
from ..settings.workspace_settings import WorkspaceSettingsService
from ..sounds.sound_project_revisions import unplace_edited_words
from .generation_segment_reads import updated_segment_payload

# What a segment edit writes in place on the active revision's block: the manual
# pause, applied at assembly.
_IN_PLACE_KEYS = frozenset({"silence_after_ms"})


# Segment changes that alter what an assembly renders, so its stored output no
# longer matches the plan.
_ASSEMBLY_CHANGE_KEYS = frozenset(
    {
        "text",
        "optimized_text",
        "speech_plan",
        "node_kind",
        "paragraph_break_after",
        "voice_id",
        "voice",
        "language",
        "silence_after_ms",
        "removed",
    }
)


class GenerationSegmentEdits:
    """The part of ``GenerationService`` that changes the passages of a plan."""

    database: Database
    jobs: JobQueue
    settings: WorkspaceSettingsService

    @staticmethod
    def _updated_segment_payload(segment: GenerationSegment) -> dict[str, Any]:
        return updated_segment_payload(segment)

    @staticmethod
    def _changes_block_content(changes: dict[str, Any]) -> bool:
        """Whether an edit writes a block's content, not only its run state.

        ``marked`` is run state and ``removed`` a column of the revision's list
        row, so neither makes the write a copy-on-write one.
        """

        return not set(changes) <= {"marked", "removed"}

    @staticmethod
    def _pause_only(changes: dict[str, Any]) -> bool:
        """Whether an edit sets or clears a block's manual pause and nothing else.

        ``marked`` may come with it. The pause is applied at assembly, so such
        an edit writes the active revision's block in place:
        no edit copy and no successor, the same block ID, and its takes and
        take reuse as they are. Only re-assembly follows.
        """

        keys = set(changes)
        return bool(keys & _IN_PLACE_KEYS) and keys <= _IN_PLACE_KEYS | {"marked"}

    @staticmethod
    def _require_active_listing(session: Session, segments: list[GenerationSegment]) -> None:
        """Refuse a pause edit of a block as a revision other than the active one lists it."""

        for segment in segments:
            plan = session.get(GenerationPlan, segment.plan_id)
            if plan is None or plan.active_revision_id != segment.plan_revision_id:
                raise RevisionConflict(HISTORICAL_PLAN_MESSAGE)

    @staticmethod
    def _pause_edit_fits(
        session: Session, block_ids: list[str], active_revision_id: str
    ) -> dict[str, tuple[list[str], bool]]:
        """The revisions whose adopted plan follows a pause edit of these blocks.

        Read before the write. Every revision that lists a block sees the new
        pause, so each whose adopted plan fitted keeps fitting; the active
        revision's plan also follows when it did not fit, as after any edit of
        it, which judges it whole.
        """

        followed: dict[str, tuple[list[str], bool]] = {}
        for revision_id, listed in plan_blocks.revisions_listing(session, block_ids).items():
            fitted = adopted_plan_fits(session, revision_id)
            if fitted is None or (not fitted and revision_id != active_revision_id):
                continue
            followed[revision_id] = (listed, fitted)
        return followed

    @staticmethod
    def _follow_pause_edits(
        session: Session,
        active_revision_id: str,
        followed: dict[str, tuple[list[str], bool]],
    ) -> None:
        """Bring each followed revision's adopted plan onto the blocks' new pause."""

        if not followed:
            return
        session.flush()
        written = {block_id for listed, _fitted in followed.values() for block_id in listed}
        # A block another revision lists was written through the active
        # revision's row object; that revision's object, if loaded, is reread.
        for value in list(session.identity_map.values()):
            if (
                isinstance(value, GenerationSegment)
                and value.id in written
                and value.plan_revision_id != active_revision_id
            ):
                session.expire(value)
        for revision_id, (listed, fitted) in followed.items():
            follow_block_edits(session, revision_id, listed, fitted_before=fitted)

    def _cleared_pause(
        self,
        session: Session,
        segment: GenerationSegment,
        before: Any,
        pause_kind: Any,
    ) -> int:
        """The stored pause a block keeps once its manual pause is cleared.

        The pause it had before its first manual pause, when that was kept;
        else, for a block with a pause kind, that kind's current setting, as
        assembly reads it, so reads and the speech preview stop showing the
        manual pause; else the stored pause as it is.
        """

        if before is not None:
            return max(0, int(before))
        if pause_kind not in {"clause", "sentence", "paragraph"}:
            return segment.silence_after_ms
        revision = session.get(GenerationPlanRevision, segment.plan_revision_id)
        plan = session.get(GenerationPlan, revision.plan_id) if revision is not None else None
        if plan is None:
            return segment.silence_after_ms
        audio = self.settings.get_in_session(session, plan.session_id, "audio")["effective"]
        return max(0, int(audio.get(f"{pause_kind}_silence_ms", segment.silence_after_ms)))

    def _apply_segment_changes(
        self,
        session,
        segment: GenerationSegment,
        changes: dict[str, Any],
        *,
        completed_takes: list[AudioTake] | None = None,
        mark_assemblies: bool = True,
        _speech_reference_managed: bool = False,
    ) -> dict[str, Any]:
        allowed = {
            "text",
            "optimized_text",
            "node_kind",
            "paragraph_break_after",
            "voice_id",
            "voice",
            "language",
            "silence_after_ms",
            "marked",
            "removed",
        }
        if {"voice_id", "voice"}.intersection(changes) and not _speech_reference_managed:
            session_id = require_generation_content_write(session, "segment", segment.id)
            if changes.get("voice_id"):
                workspace_id = session_project(session, session_id).workspace_id
                require_current_voice_library_read(session, workspace_id)
                with session.no_autoflush:
                    available = session.scalar(
                        select(Voice.id).where(
                            Voice.id == changes["voice_id"],
                            Voice.workspace_id == workspace_id,
                        )
                    )
                if available is None:
                    raise ValueError("Managed voice is unavailable in this project.")
            try:
                slot = normalize_speech_reference_slot("segment:" + segment.id)
            except ValueError:
                slot = None
            if slot is not None:

                def guard(unit: Session) -> None:
                    require_generation_content_write(unit, "session", session_id)

                saved = get_project_speech_reference(
                    session, session_id, slot, authorization_guard=guard
                )
                if saved is not None:
                    clear_project_speech_reference(
                        session,
                        session_id,
                        slot,
                        expected_revision=saved.revision,
                        authorization_guard=guard,
                    )
        session.add(
            GenerationSegmentRevision(
                generation_segment_id=segment.id,
                revision=segment.revision,
                ordinal=segment.ordinal,
                source_segment_ids_json=list(segment.source_segment_ids_json or []),
                speech_block_provenance_json=dict(segment.speech_block_provenance_json or {}),
                alignment_group=segment.alignment_group,
                node_kind=segment.node_kind,
                paragraph_break_after=segment.paragraph_break_after,
                speaker=segment.speaker,
                text=segment.text,
                optimized_text=segment.optimized_text,
                speech_plan_json=dict(segment.speech_plan_json or {}),
                optimization_status=segment.optimization_status,
                optimization_reviewed=segment.optimization_reviewed,
                marked=segment.marked,
                removed=segment.removed,
                voice_id=segment.voice_id,
                voice=segment.voice,
                language=segment.language,
                silence_after_ms=segment.silence_after_ms,
            )
        )
        pause_metadata = {
            key: value
            for key, value in (segment.speech_plan_json or {}).items()
            if key in BLOCK_END_PLAN_KEYS
        }
        # Keys a cleared manual pause takes out of the block's speech plan.
        dropped_pause_keys: set[str] = set()
        if "silence_after_ms" in changes:
            if changes["silence_after_ms"] is None:
                # The manual pause is cleared: the rules apply again, and the
                # stored pause is the one the block had before its first
                # manual pause, when that was recorded.
                before = pause_metadata.pop(PAUSE_BEFORE_OVERRIDE_KEY, None)
                pause_metadata.pop("silence_override_ms", None)
                if (
                    before is None
                    and "pause_kind" not in pause_metadata
                    and segment.node_kind != "subtitle_cue"
                ):
                    # A pause supplied at segmentation (or set before the
                    # earlier pause was kept) left the block no pause kind:
                    # give it the one segmentation gives a block without one.
                    pause_metadata.update(
                        record_pause_metadata(
                            {
                                "text": segment.text,
                                "paragraph_break_after": segment.paragraph_break_after,
                            }
                        )
                    )
                dropped_pause_keys |= {"silence_override_ms", PAUSE_BEFORE_OVERRIDE_KEY}
                changes = {
                    **changes,
                    "silence_after_ms": self._cleared_pause(
                        session, segment, before, pause_metadata.get("pause_kind")
                    ),
                }
            else:
                # Noted on the first edit, also over a supplied pause: the note is
                # what tells this pause from a supplied one later. A manual pause
                # from before the note existed gives its kind's setting.
                if PAUSE_BEFORE_OVERRIDE_KEY not in pause_metadata:
                    pause_metadata[PAUSE_BEFORE_OVERRIDE_KEY] = (
                        self._cleared_pause(
                            session, segment, None, pause_metadata.get("pause_kind")
                        )
                        if "silence_override_ms" in pause_metadata
                        else segment.silence_after_ms
                    )
                pause_metadata["silence_override_ms"] = max(0, int(changes["silence_after_ms"]))
        old_optimized_text = segment.optimized_text
        old_effective_speech = segment.optimized_text or segment.text
        old_speech_xml = (segment.speech_plan_json or {}).get("speech_xml")
        explicit_optimized = "optimized_text" in changes
        text_changed = "text" in changes and str(changes["text"]).strip() != segment.text
        optimized_changed = (
            "optimized_text" in changes
            and (str(changes["optimized_text"] or "").strip() or None) != segment.optimized_text
        )
        for key, value in changes.items():
            if key not in allowed:
                continue
            if key == "text":
                value = str(value).strip()
                if not value:
                    raise ValueError("Generation text cannot be blank; remove the segment instead.")
            elif key == "optimized_text":
                value = str(value or "").strip() or None
            elif key == "silence_after_ms":
                # The manual pause itself is written with the pause metadata below.
                value = max(0, int(value))
            elif key == "node_kind" and value not in {
                "paragraph",
                "heading",
                "chapter_marker",
                "subtitle_cue",
            }:
                raise ValueError("Unsupported generation segment type.")
            setattr(segment, key, value)
        if explicit_optimized:
            # A combined PATCH honors its explicit optimized_text instead of
            # the legacy text-change clear. Voiceover cue-only replacement
            # sends {text: newCue, optimized_text: existingSpoken} to keep a
            # TTS override while editing display text.
            if text_changed or optimized_changed:
                if text_changed:
                    segment.optimization_model = None
                segment.optimization_status = "reviewed" if segment.optimized_text else "pending"
                segment.optimization_source_hash = hashlib.sha256(
                    segment.text.encode("utf-8")
                ).hexdigest()
                segment.optimization_reviewed = bool(segment.optimized_text)
                speech_plan = dict(segment.speech_plan_json or {})
                if segment.optimized_text:
                    segment.speech_plan_json = {
                        **speech_plan,
                        "version": int(speech_plan.get("version") or 1),
                        "status": "manual_override",
                        "compiled_text": segment.optimized_text,
                        "reviewed": True,
                    }
                else:
                    segment.speech_plan_json = {}
        elif text_changed:
            segment.optimized_text = None
            segment.speech_plan_json = {}
            segment.optimization_status = "stale"
            segment.optimization_source_hash = None
            segment.optimization_reviewed = False
            segment.optimization_model = None
        elif optimized_changed:
            segment.optimization_status = "reviewed" if segment.optimized_text else "pending"
            segment.optimization_source_hash = hashlib.sha256(
                segment.text.encode("utf-8")
            ).hexdigest()
            segment.optimization_reviewed = bool(segment.optimized_text)
            speech_plan = dict(segment.speech_plan_json or {})
            if segment.optimized_text:
                segment.speech_plan_json = {
                    **speech_plan,
                    "version": int(speech_plan.get("version") or 1),
                    "status": "manual_override",
                    "compiled_text": segment.optimized_text,
                    "reviewed": True,
                }
            else:
                segment.speech_plan_json = {}
        if pause_metadata or dropped_pause_keys:
            segment.speech_plan_json = {
                **{
                    key: value
                    for key, value in (segment.speech_plan_json or {}).items()
                    if key not in dropped_pause_keys
                },
                **pause_metadata,
            }
        new_effective_speech = segment.optimized_text or segment.text
        if (
            new_effective_speech != old_effective_speech
            and isinstance(old_speech_xml, str)
            and not (explicit_optimized and segment.optimized_text is None)
        ):
            from pandrator.logic.speech_markup import (
                parse_speech_markup,
                plain_speech_markup,
            )

            from ..cast.generation_controls import get_generation_controls

            plan_revision = session.get(GenerationPlanRevision, segment.plan_revision_id)
            plan = session.get(GenerationPlan, plan_revision.plan_id) if plan_revision else None
            characters = (
                get_generation_controls(session, plan.session_id).get("characters") or []
                if plan is not None
                else []
            )
            parsed_markup = parse_speech_markup(
                old_speech_xml,
                expected_segment_id=segment.id,
                expected_text=old_effective_speech,
                characters=characters,
            )
            old_root = ET.fromstring(parsed_markup.xml)
            if list(old_root):
                raise ValueError(
                    "Speech text with speaker, delivery, or event markup cannot be "
                    "changed by a plain text edit. Clear and reapply the annotations explicitly first."
                )
            elif segment.optimized_text:
                new_root = ET.fromstring(plain_speech_markup(segment.id, new_effective_speech))
                for attribute in ("version", "boundary_after"):
                    if attribute in old_root.attrib:
                        new_root.set(attribute, old_root.attrib[attribute])
                speech_plan = dict(segment.speech_plan_json or {})
                speech_plan["speech_xml"] = parse_speech_markup(
                    ET.tostring(new_root, encoding="unicode"),
                    expected_segment_id=segment.id,
                    expected_text=new_effective_speech,
                    characters=characters,
                ).xml
                segment.speech_plan_json = speech_plan
        text_changed_from_effective = new_effective_speech != old_effective_speech
        spoken_still_current = not text_changed_from_effective
        if text_changed_from_effective:
            # One passage edited alone brings no takes with it, as a batch does.
            if completed_takes is None:
                completed_takes = list(
                    session.scalars(
                        select(AudioTake).where(
                            AudioTake.generation_segment_id == segment.id,
                            AudioTake.status == "completed",
                        )
                    ).all()
                )
            active_take = next((take for take in completed_takes if take.is_active), None)
            artifact = (
                session.get(Artifact, active_take.artifact_id)
                if active_take is not None and active_take.artifact_id
                else None
            )
            metadata = (artifact.metadata_json or {}) if artifact is not None else {}
            # Without a record of its words, an edited passage counts as changed. So does
            # one whose spoken form was edited, unless the recording speaks just that.
            spoken_still_current = metadata.get("synthesized_text") == new_effective_speech or (
                segment.optimized_text == old_optimized_text
                and take_words_match(metadata, segment) is True
            )
        audio_stale = (text_changed_from_effective and not spoken_still_current) or any(
            key in changes for key in ("voice_id", "voice", "language")
        )
        if audio_stale:
            segment.status = "stale"
            takes = completed_takes
            if takes is None:
                takes = list(
                    session.scalars(
                        select(AudioTake).where(
                            AudioTake.generation_segment_id == segment.id,
                            AudioTake.status == "completed",
                        )
                    ).all()
                )
            for take in takes:
                take.status = "stale"
        elif text_changed_from_effective and spoken_still_current:
            segment.status = "completed"
        assembly_changed = not _ASSEMBLY_CHANGE_KEYS.isdisjoint(changes)
        if mark_assemblies and assembly_changed:
            plan_revision = session.get(GenerationPlanRevision, segment.plan_revision_id)
            plan = session.get(GenerationPlan, plan_revision.plan_id) if plan_revision else None
            if plan is not None:
                mark_output_assemblies_stale(session, plan.session_id)
        segment.revision += 1
        segment.updated_at = utcnow()
        session.flush()
        return self._updated_segment_payload(segment)

    def update_segment(
        self,
        segment_id: str,
        expected_revision: int,
        changes: dict[str, Any],
        *,
        viewed_revision_id: str | None = None,
    ) -> dict[str, Any]:
        with self.database.immediate_session() as session:
            return self.update_segment_in_session(
                session,
                segment_id,
                expected_revision,
                changes,
                viewed_revision_id=viewed_revision_id,
            )

    def update_segment_in_session(
        self,
        session: Session,
        segment_id: str,
        expected_revision: int,
        changes: dict[str, Any],
        *,
        viewed_revision_id: str | None = None,
        _speech_write: PreparedSegmentSpeechWrite | None = None,
    ) -> dict[str, Any]:
        """Update one segment without committing a caller-owned transaction.

        ``viewed_revision_id`` is the plan revision the caller is looking at.
        The block is then the one that revision lists, whichever revision a
        bare ID would resolve to, so the rules for an older plan apply to an
        edit made from a view of one. A block that revision no longer lists
        was replaced there since the caller read it.
        """
        session_id = require_generation_content_write(session, "segment", segment_id)
        segment = plan_blocks.block_by_id(session, segment_id)
        if segment is None:
            raise KeyError(segment_id)
        if viewed_revision_id is not None and segment.plan_revision_id != viewed_revision_id:
            segment = plan_blocks.block_in_revision(session, viewed_revision_id, segment_id)
            if segment is None:
                raise RevisionConflict(SEGMENT_CHANGED_MESSAGE)
        if segment.revision != expected_revision:
            raise RevisionConflict(SEGMENT_CHANGED_MESSAGE)
        from ..plans.speech_plan_workspace import prepare_segment_edit_targets

        original_id = segment.id
        listed_by = segment.plan_revision_id
        if _speech_write is not None:
            _speech_write.validate_updates(
                session, [{"id": original_id, "revision": expected_revision, "changes": changes}]
            )
        pause_only = self._pause_only(changes)
        if pause_only:
            # Written in place on the active revision's block; see _pause_only.
            self._require_active_listing(session, [segment])
            targets = {original_id: segment}
        else:
            targets = prepare_segment_edit_targets(
                self, session, {original_id: segment}, [{"id": original_id, "changes": changes}]
            )
        writes_content = not pause_only and self._changes_block_content(changes)
        if writes_content:
            # Another revision may list this block; its content is written on a
            # successor this revision alone lists.
            targets = {
                key: block_successors.own_block(session, value) for key, value in targets.items()
            }
        # Whether the plan fitted is read before the write: the edit changes
        # the revision's signature, and only a plan that fitted just before the
        # edit follows the blocks it changed.
        fitted_before = (
            adopted_plan_fits(session, targets[original_id].plan_revision_id)
            if writes_content
            else None
        )
        pause_followed = (
            self._pause_edit_fits(session, [original_id], listed_by) if pause_only else {}
        )
        references = (
            _speech_write.publish_for_targets(session, targets) if _speech_write is not None else {}
        )
        result = self._apply_segment_changes(
            session,
            targets[original_id],
            changes,
            _speech_reference_managed=_speech_write is not None
            and original_id in _speech_write.handled_ids,
        )
        retained = references.get(original_id)
        if retained is not None:
            result["retained_voice"] = retained_voice_projection(retained)
        if writes_content:
            session.flush()
            if fitted_before is not None:
                follow_block_edits(
                    session,
                    targets[original_id].plan_revision_id,
                    [targets[original_id].id],
                    fitted_before=fitted_before,
                )
            # A sound measured at a word of this block may no longer be where
            # it was heard; the sounds of every other passage stay as they are.
            unplace_edited_words(
                session,
                session_id,
                targets[original_id].plan_revision_id,
                [targets[original_id].id],
            )
        self._follow_pause_edits(session, listed_by, pause_followed)
        if result["id"] != original_id:
            # A new ID in the same revision is a successor in place; in another
            # revision it is the block's copy in an edit copy of the plan.
            result["previous_segment_id"] = original_id
            result["previous_plan_revision_id"] = listed_by
        return result

    def update_segments(
        self,
        session_id: str,
        updates: list[dict[str, Any]],
        *,
        viewed_revision_id: str | None = None,
    ) -> dict[str, Any]:
        with self.database.immediate_session() as session:
            return self.update_segments_in_session(
                session, session_id, updates, viewed_revision_id=viewed_revision_id
            )

    def update_segments_in_session(
        self,
        session: Session,
        session_id: str,
        updates: list[dict[str, Any]],
        *,
        viewed_revision_id: str | None = None,
        _speech_write: PreparedSegmentSpeechWrite | None = None,
    ) -> dict[str, Any]:
        require_generation_content_write(session, "session", session_id)
        if not updates:
            raise ValueError("At least one generation segment update is required.")
        segment_ids = [str(item.get("id") or "").strip() for item in updates]
        if any(not segment_id for segment_id in segment_ids):
            raise ValueError("Every generation segment update requires an ID.")
        if len(set(segment_ids)) != len(segment_ids):
            raise ValueError("A generation segment can only be updated once per request.")
        if any(not dict(item.get("changes") or {}) for item in updates):
            raise ValueError("Every generation segment update requires at least one change.")

        if session.get(SessionRecord, session_id) is None:
            raise KeyError(session_id)
        segments = plan_blocks.blocks_by_id(session, segment_ids)
        if len(segments) != len(segment_ids):
            missing = next(segment_id for segment_id in segment_ids if segment_id not in segments)
            raise KeyError(missing)

        revision_ids = {segment.plan_revision_id for segment in segments.values()}
        plan_revisions = {
            revision.id: revision
            for revision in session.scalars(
                select(GenerationPlanRevision).where(GenerationPlanRevision.id.in_(revision_ids))
            ).all()
        }
        plan_ids = {revision.plan_id for revision in plan_revisions.values()}
        plans = {
            plan.id: plan
            for plan in session.scalars(
                select(GenerationPlan).where(GenerationPlan.id.in_(plan_ids))
            ).all()
        }
        for segment_id in segment_ids:
            segment = segments[segment_id]
            revision = plan_revisions.get(segment.plan_revision_id)
            plan = plans.get(revision.plan_id) if revision is not None else None
            if plan is None or plan.session_id != session_id:
                raise KeyError(segment_id)
        if viewed_revision_id is not None and any(
            segment.plan_revision_id != viewed_revision_id for segment in segments.values()
        ):
            # The blocks are the ones the viewed revision lists. One it no
            # longer lists was replaced there, so nothing of the batch is
            # written.
            segments = plan_blocks.blocks_in_revision(session, viewed_revision_id, segment_ids)
            if len(segments) != len(segment_ids):
                raise RevisionConflict(SEGMENTS_CHANGED_MESSAGE)

        for item in updates:
            segment = segments[str(item["id"])]
            if segment.revision != int(item["revision"]):
                raise RevisionConflict(SEGMENTS_CHANGED_MESSAGE)

        from ..plans.speech_plan_workspace import prepare_segment_edit_targets

        listed_by = {key: segment.plan_revision_id for key, segment in segments.items()}
        if _speech_write is not None:
            _speech_write.validate_updates(session, updates)
        # A pause-only item (a manual pause) is written in place on
        # the active revision's block (see _pause_only), so it alone never makes
        # an edit copy. An edit copy another item makes still moves every block
        # of the batch, as before.
        pause_only = {
            str(item["id"]) for item in updates if self._pause_only(dict(item["changes"]))
        }
        if pause_only:
            self._require_active_listing(
                session, [segments[block_id] for block_id in sorted(pause_only)]
            )
        segments = prepare_segment_edit_targets(
            self,
            session,
            segments,
            [item for item in updates if str(item["id"]) not in pause_only],
        )
        if any(segment.plan_revision_id != listed_by[key] for key, segment in segments.items()):
            pause_only = set()
        # Another revision may list these blocks; their content is written on
        # successors this revision alone lists, one batch per revision.
        replaced = [
            str(item["id"])
            for item in updates
            if str(item["id"]) not in pause_only
            and self._changes_block_content(dict(item["changes"]))
        ]
        by_revision: dict[str, list[str]] = {}
        for block_id in replaced:
            by_revision.setdefault(segments[block_id].plan_revision_id, []).append(block_id)
        for revision_id, block_ids in by_revision.items():
            succeeded = block_successors.own_blocks(session, revision_id, block_ids)
            if not succeeded:
                continue
            successors = plan_blocks.blocks_in_revision(session, revision_id, succeeded.values())
            for old_id, successor_id in succeeded.items():
                segments[old_id] = successors[successor_id]
        # Whether each revision's plan fitted is read before the write: the
        # edit changes that revision's signature, and only a plan that fitted
        # just before the edit follows the blocks it changed.
        fitted_before = {
            revision_id: adopted_plan_fits(session, revision_id) for revision_id in by_revision
        }
        active_revision_id = next(
            (segments[block_id].plan_revision_id for block_id in sorted(pause_only)), None
        )
        pause_followed = (
            self._pause_edit_fits(session, sorted(pause_only), active_revision_id)
            if active_revision_id is not None
            else {}
        )
        references = (
            _speech_write.publish_for_targets(session, segments)
            if _speech_write is not None
            else {}
        )
        segment_ids = [segment.id for segment in segments.values()]
        completed_takes_by_segment: dict[str, list[AudioTake]] = {}
        for take in session.scalars(
            select(AudioTake).where(
                AudioTake.generation_segment_id.in_(segment_ids),
                AudioTake.status == "completed",
            )
        ).all():
            completed_takes_by_segment.setdefault(take.generation_segment_id, []).append(take)

        assembly_changed = False
        results = []
        for item in updates:
            segment = segments[str(item["id"])]
            changes = dict(item["changes"])
            assembly_changed = assembly_changed or bool(_ASSEMBLY_CHANGE_KEYS.intersection(changes))
            results.append(
                self._apply_segment_changes(
                    session,
                    segment,
                    changes,
                    completed_takes=completed_takes_by_segment.get(segment.id, []),
                    mark_assemblies=False,
                    _speech_reference_managed=_speech_write is not None
                    and str(item["id"]) in _speech_write.handled_ids,
                )
            )
        for request_item, result in zip(updates, results, strict=True):
            retained = references.get(str(request_item["id"]))
            if retained is not None:
                result["retained_voice"] = retained_voice_projection(retained)
            if result["id"] != str(request_item["id"]):
                result["previous_segment_id"] = str(request_item["id"])
                result["previous_plan_revision_id"] = listed_by[str(request_item["id"])]
        edited_by_revision: dict[str, list[str]] = {}
        for block_id in replaced:
            segment = segments[block_id]
            edited_by_revision.setdefault(segment.plan_revision_id, []).append(segment.id)
        # Only these blocks have new words; a pause edit moves no sound.
        reworded = {revision: tuple(ids) for revision, ids in edited_by_revision.items()}
        if edited_by_revision:
            session.flush()
        # The active revision's plan follows the pause edits with its other
        # edits, in one judgement read before either was written.
        if active_revision_id in edited_by_revision:
            listed, _fitted = pause_followed.pop(active_revision_id, ([], False))
            edited_by_revision[active_revision_id].extend(listed)
        for revision_id, block_ids in edited_by_revision.items():
            follow_block_edits(
                session,
                revision_id,
                block_ids,
                fitted_before=fitted_before[revision_id],
            )
            unplace_edited_words(session, session_id, revision_id, reworded[revision_id])
        if active_revision_id is not None:
            self._follow_pause_edits(session, active_revision_id, pause_followed)
        if assembly_changed:
            mark_output_assemblies_stale(session, session_id)
        session.flush()
        return {"items": results}

    def create_plan(
        self,
        session_id: str,
        *,
        source_revision_id: str | None,
        segments: list[dict[str, Any]],
        settings: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return GenerationTopologyService(self.database, self.jobs).create_plan(
            session_id, source_revision_id=source_revision_id, segments=segments, settings=settings
        )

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

    def topology_batch(
        self,
        session: Session,
        session_id: str,
        plan: GenerationPlan,
        current: GenerationPlanRevision,
    ) -> TopologyBatch:
        return GenerationTopologyService(self.database, self.jobs).topology_batch(
            session, session_id, plan, current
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
        return GenerationTopologyService(self.database, self.jobs).revise_topology_in_session(
            session, session_id, expected_revision_id, operation, activate=activate
        )

    def select_take(self, segment_id: str, take_id: str, expected_revision: int) -> dict[str, Any]:
        with self.database.immediate_session() as session:
            return self.select_take_in_session(session, segment_id, take_id, expected_revision)

    def select_take_in_session(
        self, session: Session, segment_id: str, take_id: str | None, expected_revision: int
    ) -> dict[str, Any]:
        """Select a take without committing a caller-owned transaction."""
        require_generation_content_write(session, "segment", segment_id)
        segment = plan_blocks.block_by_id(session, segment_id)
        take = session.get(AudioTake, take_id) if take_id else None
        if segment is None or (
            take_id is not None and (take is None or take.generation_segment_id != segment_id)
        ):
            raise KeyError(take_id)
        if segment.revision != expected_revision:
            raise RevisionConflict("The generation segment changed in another client.")
        if take is not None and (take.status not in {"completed", "stale"} or not take.artifact_id):
            raise ValueError("Only an available audio take can be selected.")
        session.add(
            GenerationSegmentRevision(
                generation_segment_id=segment.id,
                revision=segment.revision,
                ordinal=segment.ordinal,
                source_segment_ids_json=list(segment.source_segment_ids_json or []),
                speech_block_provenance_json=dict(segment.speech_block_provenance_json or {}),
                alignment_group=segment.alignment_group,
                node_kind=segment.node_kind,
                paragraph_break_after=segment.paragraph_break_after,
                speaker=segment.speaker,
                text=segment.text,
                optimized_text=segment.optimized_text,
                speech_plan_json=dict(segment.speech_plan_json or {}),
                optimization_status=segment.optimization_status,
                optimization_reviewed=segment.optimization_reviewed,
                marked=segment.marked,
                removed=segment.removed,
                voice_id=segment.voice_id,
                voice=segment.voice,
                language=segment.language,
                silence_after_ms=segment.silence_after_ms,
            )
        )
        for item in session.scalars(
            select(AudioTake).where(AudioTake.generation_segment_id == segment_id)
        ).all():
            item.is_active = item.id == take_id
            item.revision += 1
        segment.revision += 1
        plan_revision = session.get(GenerationPlanRevision, segment.plan_revision_id)
        plan = session.get(GenerationPlan, plan_revision.plan_id) if plan_revision else None
        if take is None:
            segment.status = "ready"
        else:
            artifact = session.get(Artifact, take.artifact_id) if take.artifact_id else None
            metadata = (artifact.metadata_json or {}) if artifact is not None else {}
            segment.status = (
                "stale" if take_words_match(metadata, segment) is False else "completed"
            )
        segment.updated_at = utcnow()
        if plan is not None:
            mark_output_assemblies_stale(session, plan.session_id)
        return {
            "id": segment.id,
            "active_take_id": take.id if take else None,
            "revision": segment.revision,
        }
