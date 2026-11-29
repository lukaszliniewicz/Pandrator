"""Successors of plan blocks that more than one revision lists.

A block's content belongs to its plan and is shared by every revision that
lists it. A revision that writes that content therefore writes a successor
block it alone lists, and the old block and everything attached to it stay as
they were for the revisions that still list it. The successor names its
predecessor in ``generation_block_parents``.
"""

from __future__ import annotations

from collections.abc import Iterable
from copy import deepcopy
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session
from sqlalchemy.orm.util import identity_key

from . import plan_blocks
from .generation_cast_runtime import remap_markup
from .generation_controls import get_generation_controls
from .generation_topology import (
    GenerationTopologyService,
    _propagate_segment_speech_references,
)
from .model_base import new_id as new_block_id
from .models import GenerationPlan, GenerationPlanRevision, GenerationSegment
from .performance_plans import rename_blocks
from .sound_project_revisions import follow_blocks


def own_block(session: Session, segment: GenerationSegment) -> GenerationSegment:
    """Return a block this revision may write: the block itself when no other
    revision lists it, otherwise a successor that replaces it in this revision."""

    revision_id = segment.plan_revision_id
    succeeded = own_blocks(session, revision_id, [segment.id])
    if not succeeded:
        return segment
    successor = plan_blocks.block_in_revision(session, revision_id, succeeded[segment.id])
    if successor is None:
        raise KeyError(succeeded[segment.id])
    return successor


def own_blocks(
    session: Session, revision_id: str, block_ids: Iterable[str]
) -> dict[str, str]:
    """Give this revision successors of those blocks that other revisions also
    list; return old ID to new ID for the blocks that were succeeded."""

    ids = list(dict.fromkeys(str(value) for value in block_ids if str(value)))
    if not ids:
        return {}
    shared = plan_blocks.shared_blocks(session, ids)
    if not shared:
        return {}
    session.flush()
    rows = plan_blocks.content_rows(session, [value for value in ids if value in shared])
    session_id = _revision_session(session, revision_id)
    successors: list[dict[str, Any]] = []
    parents: dict[str, str] = {}
    spoken: dict[str, str] = {}
    worth_markup: list[dict[str, Any]] = []
    for row in rows:
        successor = dict(row)
        successor["id"] = new_block_id()
        parents[successor["id"]] = str(row["id"])
        spoken[successor["id"]] = row.get("optimized_text") or row.get("text") or ""
        successors.append(successor)
        speech_plan = successor.get("speech_plan_json") or {}
        if isinstance(speech_plan.get("speech_xml"), str) and speech_plan["speech_xml"]:
            worth_markup.append(successor)
    if worth_markup:
        characters = get_generation_controls(session, session_id).get("characters") or []
        for successor in worth_markup:
            speech_plan = deepcopy(successor.get("speech_plan_json") or {})
            speech_plan["speech_xml"] = remap_markup(
                speech_plan["speech_xml"],
                successor["id"],
                successor.get("optimized_text") or successor.get("text") or "",
                characters,
            )
            successor["speech_plan_json"] = speech_plan
    plan_blocks.list_successors(session, revision_id, successors, parents)
    for old_id in parents.values():
        held = session.identity_map.get(
            identity_key(GenerationSegment, (revision_id, old_id))
        )
        if held is not None:
            session.expunge(held)
    succeeded = {old_id: new_id for new_id, old_id in parents.items()}
    GenerationTopologyService._clone_available_takes_batch(
        session, list(succeeded.items())
    )
    _propagate_segment_speech_references(
        session, session_id, {old_id: [new_id] for old_id, new_id in succeeded.items()}
    )
    rename_blocks(session, revision_id, succeeded, spoken)
    follow_blocks(session, session_id, revision_id, succeeded)
    return succeeded


def _revision_session(session: Session, revision_id: str) -> str:
    """Return the project session whose plan holds this revision."""

    session_id = session.scalar(
        select(GenerationPlan.session_id)
        .join(GenerationPlanRevision, GenerationPlanRevision.plan_id == GenerationPlan.id)
        .where(GenerationPlanRevision.id == revision_id)
    )
    if session_id is None:
        raise KeyError(revision_id)
    return session_id
