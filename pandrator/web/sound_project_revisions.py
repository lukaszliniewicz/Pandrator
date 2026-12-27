"""Transaction-local sound-plan revision hooks for topology changes and forks."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import plan_blocks
from .models import AudioTake, GenerationPlan, GenerationPlanRevision, utcnow
from .sound_project_commands import latest_cues, write_version
from .sound_project_models import ProjectSoundPlan
from .sound_project_queries import current_header, plan_header
from .sound_resolution_freshness import active_rows, current_ready

WORD_KINDS = {"after_word", "next_pause"}


def activate_speech_revision(
    session: Session,
    plan: GenerationPlan,
    revision_id: str,
    boundary_mapping: dict[tuple[str, str], str | None] | None = None,
) -> None:
    """Make this the plan's active revision and take the project's sounds along.

    Every place that selects a speech plan revision goes through here: a sound
    plan left on another revision can be neither edited nor mixed.
    ``boundary_mapping`` is the caller's exact map of the old blocks' edges;
    without one the recorded origins of the blocks decide.
    """

    if boundary_mapping is not None:
        # The map starts from the revision that is active now. A sound plan
        # an earlier version left behind has to get there first.
        _follow_active_revision(session, plan.session_id)
    plan.active_revision_id = revision_id
    plan.updated_at = utcnow()
    session.flush()
    if boundary_mapping is None:
        _follow_active_revision(session, plan.session_id)
    else:
        rebase_sound_plan(session, plan.session_id, revision_id, boundary_mapping)


def _follow_active_revision(session: Session, session_id: str) -> None:
    _record, sounds, active = current_header(session, session_id)
    if sounds is None or active is None or sounds.speech_plan_revision_id == active:
        return
    write_version(session, session_id, sounds, active, placed_cues(session, sounds, active))


def placed_cues(
    session: Session, sounds: ProjectSoundPlan | None, active_revision_id: str | None
) -> list[dict[str, Any]]:
    """The sound plan's cues as they stand in the active speech revision.

    A plan of that revision holds them as they are. The cues of one left on
    another revision are placed on the blocks that took their blocks' place;
    the caller's next version of the sound plan stores that.
    """

    cues = latest_cues(session, sounds)
    if (
        sounds is None
        or active_revision_id is None
        or sounds.speech_plan_revision_id == active_revision_id
    ):
        return cues
    mapping = _related_edges(session, cues, sounds.speech_plan_revision_id, active_revision_id)
    _place_cues(cues, mapping)
    _unplace_lost_words(session, sounds.session_id, active_revision_id, cues)
    _return_words(session, sounds, active_revision_id, cues)
    return cues


def _return_words(
    session: Session,
    sounds: ProjectSoundPlan,
    revision_id: str,
    cues: list[dict[str, Any]],
) -> None:
    """Give sounds at a word the place they last had in this speech revision.

    That place was measured in a recording. It holds as long as the block still
    has the recording and the words, and the sound is still at the same word.
    """

    waiting = {
        cue["logical_id"]: cue
        for cue in cues
        if cue["anchor_json"]["kind"] in WORD_KINDS
        and cue["placement_status"] == "needs_placement"
    }
    if not waiting:
        return
    last_here = session.scalar(
        select(ProjectSoundPlan)
        .where(
            ProjectSoundPlan.session_id == sounds.session_id,
            ProjectSoundPlan.speech_plan_revision_id == revision_id,
        )
        .order_by(ProjectSoundPlan.revision.desc())
        .limit(1)
    )
    known = [
        cue
        for cue in latest_cues(session, last_here)
        if cue["placement_status"] == "ready"
        and cue["logical_id"] in waiting
        and _same_word(cue, waiting[cue["logical_id"]])
    ]
    if not known:
        return
    rows = active_rows(session, {cue["anchor_json"]["segment_id"] for cue in known}, revision_id)
    for cue in known:
        if current_ready(cue, rows, revision_id, sounds.session_id):
            waiting[cue["logical_id"]]["anchor_json"] = cue["anchor_json"]
            waiting[cue["logical_id"]]["placement_status"] = "ready"


def _same_word(one: dict[str, Any], other: dict[str, Any]) -> bool:
    return one["playback_json"].get("mode") == other["playback_json"].get("mode") and all(
        one["anchor_json"].get(key) == other["anchor_json"].get(key)
        for key in ("kind", "segment_id", "quote", "occurrence")
    )


def _related_edges(
    session: Session,
    cues: list[dict[str, Any]],
    source_revision_id: str | None,
    target_revision_id: str,
) -> dict[tuple[str, str], str | None]:
    """Where the edges of the cues' blocks are in another speech revision.

    A block both revisions list keeps its edges. Otherwise a block's start is
    known only when no other block shares the start of what took its place,
    and its end likewise.
    """

    anchored = list(
        dict.fromkeys(
            str(cue["anchor_json"]["segment_id"])
            for cue in cues
            if cue["anchor_json"].get("segment_id")
        )
    )
    listed = {
        block_id
        for block_id, block in plan_blocks.blocks_in_revision(
            session, target_revision_id, anchored
        ).items()
        if not block.removed
    }
    mapping: dict[tuple[str, str], str | None] = {}
    for block_id in anchored:
        if block_id in listed:
            start = end = block_id
        else:
            # A passage taken out of the plan still had one of the edges, here
            # and there, so what is left beside it does not begin or end the block.
            there = plan_blocks.related_blocks(
                session, block_id, target_revision_id, include_removed=True
            )
            left = plan_blocks.related_blocks(session, block_id, target_revision_id)
            if not left or source_revision_id is None:
                continue
            opening = plan_blocks.related_blocks(
                session, there[0], source_revision_id, include_removed=True
            )
            closing = plan_blocks.related_blocks(
                session, there[-1], source_revision_id, include_removed=True
            )
            start = there[0] if there[0] in left and opening[:1] == [block_id] else None
            end = there[-1] if there[-1] in left and closing[-1:] == [block_id] else None
        mapping[(block_id, "before_segment")] = start
        mapping[(block_id, "after_segment")] = end
    return mapping


def _place_cues(
    cues: list[dict[str, Any]], boundary_mapping: Mapping[tuple[str, str], str | None]
) -> None:
    """Move the cues' anchors in place; one without a place waits for a new one."""

    for cue in cues:
        anchor = cue["anchor_json"]
        kind = anchor["kind"]
        if kind == "source_time":
            continue
        old_segment = anchor.get("segment_id")
        if kind in WORD_KINDS:
            start = boundary_mapping.get((old_segment, "before_segment"))
            whole = start and start == boundary_mapping.get((old_segment, "after_segment"))
            if whole and start == old_segment:
                # The same block, with the same words and recording.
                continue
            _unplace_word(cue)
            if whole:
                # The word can be looked for again in the block that has it now.
                anchor["segment_id"] = start
            continue
        mapped = (
            None
            if old_segment is None
            else boundary_mapping.get((old_segment, kind))
        )
        if mapped is None:
            cue["placement_status"] = "needs_placement"
            continue
        anchor["segment_id"] = mapped
        cue["placement_status"] = "ready"


def _unplace_word(cue: dict[str, Any]) -> None:
    cue["anchor_json"].pop("start", None)
    cue["anchor_json"].pop("end", None)
    cue["placement_status"] = "needs_placement"


def unplace_edited_words(
    session: Session, session_id: str, speech_revision_id: str, block_ids: Iterable[str]
) -> None:
    """Ask for a new place for sounds at a word of these blocks, just edited.

    A place found in the block's current recording stays. Every other sound of
    the project keeps its place.
    """

    session.flush()
    _record, sounds, active = current_header(session, session_id)
    if sounds is None:
        return
    if speech_revision_id == active and sounds.speech_plan_revision_id != active:
        # An earlier version left the sounds on another revision. The edit
        # stays in this one, so nothing else takes them along.
        _follow_active_revision(session, session_id)
        return
    if sounds.speech_plan_revision_id != speech_revision_id:
        return
    cues = latest_cues(session, sounds)
    if _unplace_lost_words(session, session_id, speech_revision_id, cues, set(block_ids)):
        write_version(session, session_id, sounds, speech_revision_id, cues)


def _unplace_lost_words(
    session: Session,
    session_id: str,
    revision_id: str,
    cues: list[dict[str, Any]],
    block_ids: set[str] | None = None,
) -> bool:
    """Ask for a new place for words that were measured in another recording.

    Returns whether there were any. ``block_ids`` limits this to some blocks.
    """

    placed = [
        cue
        for cue in cues
        if cue["anchor_json"]["kind"] in WORD_KINDS
        and cue["placement_status"] == "ready"
        and (block_ids is None or cue["anchor_json"].get("segment_id") in block_ids)
    ]
    if not placed:
        return False
    rows = active_rows(session, {cue["anchor_json"]["segment_id"] for cue in placed}, revision_id)
    lost = [cue for cue in placed if not current_ready(cue, rows, revision_id, session_id)]
    for cue in lost:
        _unplace_word(cue)
    return bool(lost)


def rebase_sound_plan(
    session: Session,
    session_id: str,
    new_speech_revision_id: str,
    boundary_mapping: dict[tuple[str, str], str | None],
) -> dict[str, Any] | None:
    """Create a sound-plan version aligned to an activated speech revision."""

    _record, old, active = current_header(session, session_id)
    if old is None:
        return None
    if not isinstance(boundary_mapping, dict):
        raise ValueError("boundary_mapping must be a mapping.")
    if new_speech_revision_id != active:
        raise ValueError("Rebase target must be the active speech plan revision.")
    if (
        session.scalar(
            select(GenerationPlanRevision.id)
            .join(GenerationPlan, GenerationPlan.id == GenerationPlanRevision.plan_id)
            .where(
                GenerationPlanRevision.id == new_speech_revision_id,
                GenerationPlan.session_id == session_id,
            )
        )
        is None
    ):
        raise ValueError("Speech revision does not belong to this project.")
    cues = latest_cues(session, old)
    if not cues and old.speech_plan_revision_id == new_speech_revision_id:
        return None
    _place_cues(cues, boundary_mapping)
    session.flush()
    _unplace_lost_words(session, session_id, new_speech_revision_id, cues)
    placed = {
        cue["anchor_json"]["segment_id"]
        for cue in cues
        if cue["placement_status"] == "ready" and cue["anchor_json"].get("segment_id")
    }
    if len(plan_blocks.blocks_in_revision(session, new_speech_revision_id, placed)) != len(placed):
        raise ValueError("Mapped segment does not belong to the new speech revision.")
    plan = write_version(session, session_id, old, new_speech_revision_id, cues)
    return {
        **plan_header(session_id, plan, new_speech_revision_id),
        "cue_count": len(cues),
    }


def follow_blocks(
    session: Session,
    session_id: str,
    speech_revision_id: str,
    renamed: Mapping[str, str],
) -> None:
    """Anchor this sound plan's cues to the successors of their speech blocks.

    A content edit of a block other revisions also list writes a successor with
    the same content and copies of its takes, so a cue anchored to the block
    stays placed on the same words. Only the anchors' block IDs and the takes
    their places were measured in change, in one new version of the plan however
    many blocks moved; every other field of every cue, ``placement_status``
    included, stays as it was.
    """

    if not renamed:
        return
    _record, current, _active = current_header(session, session_id)
    if current is None or current.speech_plan_revision_id != speech_revision_id:
        return
    cues = latest_cues(session, current)
    moved = []
    for cue in cues:
        anchor = cue["anchor_json"]
        new_id = renamed.get(str(anchor.get("segment_id") or ""))
        if new_id is not None:
            anchor["segment_id"] = new_id
            moved.append(anchor)
    if not moved:
        return
    measured = [
        anchor for anchor in moved
        if isinstance(anchor.get("resolution"), dict) and anchor["resolution"].get("take_id")
    ]
    if measured:
        copies = {
            (segment_id, copied): take_id
            for take_id, segment_id, copied in session.execute(
                select(
                    AudioTake.id, AudioTake.generation_segment_id, AudioTake.parent_take_id
                ).where(
                    AudioTake.generation_segment_id.in_(
                        {anchor["segment_id"] for anchor in measured}
                    ),
                    AudioTake.parent_take_id.is_not(None),
                )
            )
        }
        for anchor in measured:
            resolution = anchor["resolution"]
            resolution["take_id"] = copies.get(
                (anchor["segment_id"], resolution["take_id"]), resolution["take_id"]
            )
    write_version(session, session_id, current, speech_revision_id, cues)


def clone_sound_plan(
    session: Session,
    source_id: str,
    target_id: str,
    source_segment_map: dict[str, str],
    carry_media_assets: bool = True,
) -> dict[str, Any]:
    """Copy authored sound cues into a fork without copying sound assets."""

    _source_record, source, _source_active = current_header(session, source_id)
    _target_record, target, target_active = current_header(session, target_id)
    if source_id == target_id or target is not None:
        raise ValueError("Target project must have no sound plan.")
    if not isinstance(source_segment_map, dict) or type(carry_media_assets) is not bool:
        raise ValueError("Invalid clone options.")
    if source is None:
        return {**plan_header(target_id, None, target_active), "cue_count": 0}
    cues = latest_cues(session, source)
    for cue in cues:
        anchor = cue["anchor_json"]
        # The fork map covers document segments; generation plans are not forked.
        anchor["origin_session_id"] = anchor.get("origin_session_id", source_id)
        if anchor["kind"] != "source_time" or not carry_media_assets:
            cue["placement_status"] = "needs_placement"
    plan = write_version(session, target_id, None, target_active, cues)
    return {**plan_header(target_id, plan, target_active), "cue_count": len(cues)}
