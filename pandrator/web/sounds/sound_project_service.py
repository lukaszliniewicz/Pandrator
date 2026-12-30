"""Session sound-plan facade; callers own IMMEDIATE write transactions."""

from __future__ import annotations

from copy import deepcopy
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..access.contracts import ProjectAction
from ..access.current_session_policy import require_current_session_access
from ..artifacts.artifacts import ArtifactService
from ..db.database import Database
from ..db.models import GenerationSegment
from .sound_project_commands import (
    assert_revision,
    latest_cues,
    lower_music,
    new_cue,
    normalize_placement,
    require_variant,
    write_version,
)
from .sound_project_models import ProjectSoundPlan
from .sound_project_queries import cue_rows, cue_summary, current_header, plan_header
from .sound_project_revisions import placed_cues
from .sound_project_schemas import (
    WORD_ANCHORS,
    SoundCueCreate,
    SoundCueUpdate,
    SoundPlanRestore,
)


class ProjectSoundService:
    def __init__(self, database: Database, artifacts: ArtifactService):
        self.database = database
        self.artifacts = artifacts

    def get_plan(
        self,
        session_id: str,
        cursor: str | None = None,
        limit: int = 40,
        segment_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("limit must be an integer from 1 to 100.")
        if cursor is not None:
            try:
                if not isinstance(cursor, str) or str(UUID(cursor)) != cursor:
                    raise ValueError
            except ValueError as error:
                raise ValueError("Invalid sound-plan cursor.") from error
        if segment_ids is not None and (
            not isinstance(segment_ids, list)
            or len(segment_ids) > 100
            or any(
                not isinstance(value, str) or not value or len(value) > 36 for value in segment_ids
            )
        ):
            raise ValueError("segment_ids must contain at most 100 segment IDs.")
        with self.database.snapshot_session() as session:
            require_current_session_access(session, session_id, ProjectAction.READ)
            _record, plan, active = current_header(session, session_id)
            header = plan_header(session_id, plan, active)
            if plan is None:
                return {**header, "cues": {"items": [], "next_cursor": None}}
            rows = cue_rows(
                session, plan.id, cursor=cursor, limit=limit + 1, segment_ids=segment_ids
            )
            visible = rows[:limit]
            return {
                **header,
                "cues": {
                    "items": [cue_summary(row) for row in visible],
                    "next_cursor": visible[-1][0].logical_id if len(rows) > limit else None,
                },
            }

    def _editable(self, session: Session, session_id: str, expected_revision: int):
        require_current_session_access(session, session_id, ProjectAction.EDIT)
        record, plan, active = current_header(session, session_id)
        assert_revision(plan, expected_revision)
        # A plan left on another speech revision is edited as it stands in the
        # active one: the version this edit writes is one of that revision.
        return record, plan, active, placed_cues(session, plan, active)

    def add_in_session(
        self, session: Session, session_id: str, payload: SoundCueCreate | dict[str, Any]
    ) -> dict[str, Any]:
        request = SoundCueCreate.model_validate(payload)
        record, old, active, cues = self._editable(session, session_id, request.expected_revision)
        variant = require_variant(session, request.variant_id, session_id=session_id)
        anchor, playback, status = normalize_placement(
            session, request.anchor, request.playback, record.workflow_kind, active
        )
        if "gain_db" not in request.playback.model_fields_set:
            lower_music(variant, playback)
        cue = new_cue(request.variant_id, anchor, playback, request.included, status)
        cues.append(cue)
        plan = write_version(session, session_id, old, active, cues)
        return {
            **plan_header(session_id, plan, active),
            "cue": self._summary_in_session(session, plan.id, cue["logical_id"]),
        }

    def update_in_session(
        self,
        session: Session,
        session_id: str,
        logical_cue_id: str,
        payload: SoundCueUpdate | dict[str, Any],
    ) -> dict[str, Any]:
        request = SoundCueUpdate.model_validate(payload)
        record, old, active, cues = self._editable(session, session_id, request.expected_revision)
        cue = next((item for item in cues if item["logical_id"] == logical_cue_id), None)
        if cue is None:
            raise KeyError(logical_cue_id)
        if request.variant_id is not None:
            require_variant(session, request.variant_id, session_id=session_id)
            cue["variant_id"] = request.variant_id
        if request.anchor is not None or request.playback is not None:
            original_anchor = deepcopy(cue["anchor_json"])
            original_status = cue["placement_status"]
            stored_anchor = self._public_anchor(cue["anchor_json"])
            anchor_input = request.anchor or stored_anchor
            playback_input = request.playback or self._playback(cue["playback_json"])
            same_place = anchor_input == stored_anchor
            included = cue["included"] if request.included is None else request.included
            anchor, playback, status = normalize_placement(
                session,
                anchor_input,
                playback_input,
                record.workflow_kind,
                active,
                included=not same_place or included,
            )
            # An assistant may send the place with every change, also when only the gain differs.
            if same_place:
                retain_resolution = playback["mode"] == cue["playback_json"].get("mode")
                anchor.update(
                    {
                        key: value
                        for key, value in original_anchor.items()
                        if key.startswith("origin_") or (key == "resolution" and retain_resolution)
                    }
                )
                # A place found for a word stays; saving another kind of place
                # on purpose makes it ready again.
                if retain_resolution and (
                    request.anchor is None or anchor_input.kind in WORD_ANCHORS
                ):
                    status = original_status
            cue.update(anchor_json=anchor, playback_json=playback, placement_status=status)
        if request.included is not None:
            cue["included"] = request.included
        plan = write_version(session, session_id, old, active, cues)
        return {
            **plan_header(session_id, plan, active),
            "cue": self._summary_in_session(session, plan.id, logical_cue_id),
        }

    def remove_in_session(
        self, session: Session, session_id: str, logical_cue_id: str, expected_revision: int
    ) -> dict[str, Any]:
        _record, old, active, cues = self._editable(session, session_id, expected_revision)
        kept = [item for item in cues if item["logical_id"] != logical_cue_id]
        if len(kept) == len(cues):
            raise KeyError(logical_cue_id)
        plan = write_version(session, session_id, old, active, kept)
        return {**plan_header(session_id, plan, active), "removed_logical_id": logical_cue_id}

    def restore_in_session(
        self, session: Session, session_id: str, payload: SoundPlanRestore | dict[str, Any]
    ) -> dict[str, Any]:
        request = SoundPlanRestore.model_validate(payload)
        _record, old, active = current_header(session, session_id)
        assert_revision(old, request.expected_revision)
        source = session.get(ProjectSoundPlan, request.source_plan_id)
        if source is None or source.session_id != session_id:
            raise KeyError(request.source_plan_id)
        cues = latest_cues(session, source)
        if source.speech_plan_revision_id != active:
            anchored_ids = {
                cue["anchor_json"]["segment_id"]
                for cue in cues
                if cue["anchor_json"].get("segment_id")
            }
            active_ids = set(
                session.scalars(
                    select(GenerationSegment.id).where(
                        GenerationSegment.plan_revision_id == active,
                        GenerationSegment.id.in_(anchored_ids),
                    )
                )
            )
            for cue in cues:
                anchor = cue["anchor_json"]
                if anchor["kind"] in {"after_word", "next_pause"} or (
                    anchor["kind"] != "source_time" and anchor.get("segment_id") not in active_ids
                ):
                    cue["placement_status"] = "needs_placement"
        for cue in cues:
            if cue["anchor_json"]["kind"] in {"after_word", "next_pause"}:
                cue["placement_status"] = "needs_placement"
                cue["anchor_json"].pop("resolution", None)
        plan = write_version(session, session_id, old, active, cues)
        return {**plan_header(session_id, plan, active), "restored_from_plan_id": source.id}

    @staticmethod
    def _public_anchor(value: dict[str, Any]):
        from .sound_project_schemas import SoundAnchor

        return SoundAnchor.model_validate(
            {
                key: item
                for key, item in value.items()
                if not key.startswith("origin_") and key != "resolution"
            }
        )

    @staticmethod
    def _playback(value: dict[str, Any]):
        from .sound_project_schemas import SoundPlayback

        return SoundPlayback.model_validate(value)

    @staticmethod
    def _summary_in_session(session: Session, plan_id: str, logical_id: str) -> dict[str, Any]:
        rows = cue_rows(session, plan_id, logical_id=logical_id, limit=1)
        if not rows:
            raise KeyError(logical_id)
        return cue_summary(rows[0])
