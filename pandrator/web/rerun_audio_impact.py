"""The blocks a new Segment narration run would leave without their audio.

The count takes the run's own steps without storing anything: the stage is
resolved as a run resolves it, the text is cut by the job's own function, and
the rows are matched with the active revision by the store's matcher. A block
the matcher keeps keeps its take. Any other block with audio is counted,
though it may still take its recording over once the run has stored the plan,
so the count is what a run loses at most.

Cutting a long book takes a while. Counts that overlap and would cut the same
text the same way share one cut; a finished one is not kept.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
from collections import Counter
from collections.abc import Callable
from concurrent.futures import Future
from copy import deepcopy
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from pandrator.runtime.paths import PathBoundaryError

from .access.contracts import AccessDenied
from .models import (
    Artifact,
    AudioTake,
    GenerationPlan,
    generation_blocks_table,
    generation_revision_blocks_table,
)

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from .workflow_handlers import WorkflowHandlers
    from .workflows import WorkflowService

logger = logging.getLogger(__name__)

# The stage whose run cuts the text into blocks again.
AUDIO_IMPACT_STAGE = "prepare_text"

_cuts: dict[str, Future[list[dict[str, Any]]]] = {}
_cuts_lock = threading.Lock()


def _shared_cut(
    inputs: dict[str, Any], cut: Callable[[], list[dict[str, Any]]]
) -> list[dict[str, Any]]:
    """The records ``cut`` makes, or those of the same cut already running."""
    key = hashlib.sha256(
        json.dumps(inputs, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()
    with _cuts_lock:
        running = _cuts.get(key)
        future = _cuts[key] = running or Future()
    if running is None:
        try:
            future.set_result(cut())
        except BaseException as error:
            future.set_exception(error)
        finally:
            with _cuts_lock:
                del _cuts[key]
    return deepcopy(future.result())


def _spoken_blocks_with_audio(
    session: Session, session_id: str
) -> tuple[str | None, dict[str, tuple[str, str]]]:
    """The active revision, and the words and kind of take of its blocks with audio."""
    active_id = session.scalar(
        select(GenerationPlan.active_revision_id).where(GenerationPlan.session_id == session_id)
    )
    if not active_id:
        return None, {}
    listing = generation_revision_blocks_table
    blocks = generation_blocks_table
    rows = session.execute(
        select(blocks.c.id, blocks.c.optimized_text, blocks.c.text, AudioTake.kind)
        .join(listing, listing.c.block_id == blocks.c.id)
        .join(AudioTake, AudioTake.generation_segment_id == blocks.c.id)
        .join(Artifact, Artifact.id == AudioTake.artifact_id)
        .where(
            listing.c.revision_id == active_id,
            listing.c.removed.is_(False),
            AudioTake.is_active.is_(True),
            AudioTake.status == "completed",
            Artifact.state != "deleted",
        )
    )
    return str(active_id), {row.id: (row.optimized_text or row.text, row.kind) for row in rows}


def _counted(with_audio: int, losing: int, same_words: int) -> dict[str, Any]:
    return {
        "available": True,
        "blocks_with_audio": with_audio,
        "blocks_losing_audio": losing,
        "blocks_same_words": same_words,
    }


def _reason(error: Exception) -> str:
    """Why there is no count, in words for the dialog, without a path."""
    if isinstance(error, (OSError, UnicodeError, PathBoundaryError)):
        return "The cleaned text file could not be read."
    if isinstance(error, KeyError):
        return "The cleaned text was not found."
    if isinstance(error, ValueError) and str(error):
        # The app's own refusals.
        return str(error)
    return "The text could not be segmented."


def stage_audio_impact(
    workflows: WorkflowService,
    handlers: WorkflowHandlers,
    session_id: str,
    stage_key: str,
) -> dict[str, Any] | None:
    """Count the blocks a run of ``stage_key`` would leave without their audio.

    ``None`` for a stage that cuts no blocks. ``blocks_losing_audio`` of the
    ``blocks_with_audio`` would be written again; ``blocks_same_words`` of those
    would be written again with the same words, one block for one, and may keep
    their recording. Voice-converted audio is never taken over, so its blocks are
    not among those. Without audio to lose the text is not segmented. When the
    count cannot be made, ``available`` is false and ``reason`` says why: that
    must not stop the run it describes.

    Call it within the caller's ``execution_actor_scope``: the source is read
    with their access, as the job reads it.
    """
    if stage_key != AUDIO_IMPACT_STAGE:
        return None
    try:
        return _count(workflows, handlers, session_id)
    except AccessDenied:
        raise
    except Exception as error:
        logger.info("The Segment narration audio count is unavailable.", exc_info=True)
        return {"available": False, "reason": _reason(error)}


def _count(
    workflows: WorkflowService, handlers: WorkflowHandlers, session_id: str
) -> dict[str, Any]:
    from pandrator.logic.audiobook_chunking import audiobook_chunk_budget

    from .generation_controls import get_generation_controls
    from .generation_plan_store import _kept_rows_and_lineage, prepare_generation_plan_rows
    from .workflow_source import (
        _check_text_preparation_access,
        _load_text_preparation_source,
        narration_speech_settings,
        segment_narration,
    )

    database = handlers.database
    with database.snapshot_session() as session:
        if not _spoken_blocks_with_audio(session, session_id)[1]:
            return _counted(0, 0, 0)
        characters = get_generation_controls(session, session_id)["characters"]
    payload = workflows.resolve_stage(session_id, AUDIO_IMPACT_STAGE).payload
    context = handlers._source_workflow_context()
    source_id, source_path, source_metadata = _load_text_preparation_source(
        context,
        session_id,
        str(payload.get("source_artifact_id") or ""),
    )
    if source_path.suffix.lower() not in {".txt", ".md"}:
        raise ValueError("Prepare narration requires a cleaned text artifact.")
    settings = dict(payload.get("settings") or {})
    captured_tts = narration_speech_settings(payload, settings)
    record = handlers._session_record(session_id)
    source_language = str(record.source_language or "auto")
    budget = audiobook_chunk_budget(settings, captured_tts, source_language)
    inputs: dict[str, Any] = {
        "text": source_path.read_text(encoding="utf-8-sig"),
        "source_path": source_path,
        "settings": settings,
        "captured_tts": captured_tts,
        "budget": budget,
        "source_language": source_language,
        "workflow_kind": record.workflow_kind,
        "supplied_markup": source_metadata.get("speech_markup") or {},
        "characters": characters,
        "text_pipeline_cache_path": handlers.paths.text_pipeline_cache,
    }
    records = _shared_cut(inputs, lambda: segment_narration(**inputs))
    # The caller may have lost access while the text was cut.
    _check_text_preparation_access(
        context,
        session_id,
        source_id,
        require_metadata=bool(inputs["supplied_markup"]),
    )
    with database.snapshot_session() as session:
        # Compared with the plan as it is now: cutting a book takes a while.
        active_id, voiced = _spoken_blocks_with_audio(session, session_id)
        if active_id is None or not voiced:
            return _counted(0, 0, 0)
        characters = get_generation_controls(session, session_id)["characters"]
        # The matcher writes the edits it carries into the rows it is given.
        rows = deepcopy(
            prepare_generation_plan_rows(
                handlers._generation_plan_store_context(),
                records,
                settings={**settings, "_audiobook_chunk_budget": budget},
                characters=characters,
            ).rows
        )
        kept, lineage, _, _, _ = _kept_rows_and_lineage(
            session, active_id, rows, characters
        )
    kept_ids = set(kept.values())
    words = {row["id"]: row["optimized_text"] or row["text"] for row in rows}
    parents = Counter(child for children in lineage.values() for child in children)
    losing = [block_id for block_id in voiced if block_id not in kept_ids]
    same_words = sum(
        1
        for block_id in losing
        if len(lineage[block_id]) == 1
        and parents[lineage[block_id][0]] == 1
        # Only a plain TTS take is taken over; voice-converted audio is not.
        and voiced[block_id] == (words.get(lineage[block_id][0]), "tts")
    )
    return _counted(len(voiced), len(losing), same_words)
