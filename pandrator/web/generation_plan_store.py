"""Generation plan persistence with explicit dependencies and transaction ownership."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass
from typing import Any, Protocol

from sqlalchemy import Connection, event, func, select
from sqlalchemy.orm import Session

from . import plan_blocks
from .credentials import redact_inline_secrets
from .database import Database
from .model_base import new_id
from .models import (
    Artifact,
    GenerationPlan,
    GenerationPlanRevision,
    GenerationSegment,
    GenerationSegmentRevision,
    generation_block_parents_table,
    generation_blocks_table,
    generation_revision_blocks_table,
    utcnow,
)
from .plan_revision_operations import PREPARE_ACTION, PREPARED_FROM_KEY
from .sound_project_revisions import activate_speech_revision
from .speech_boundaries import PAUSE_BEFORE_OVERRIDE_KEY

# On a prepared revision: the source node_kind of each block whose own
# node_kind is a hand edit, and how many edits of the previous revision could
# not be carried to the blocks prepared again.
PREPARED_NODE_KINDS_KEY = "prepared_node_kinds"
NOT_CARRIED_KEY = "not_carried"


class DefaultSilenceProtocol(Protocol):
    def __call__(
        self, record: dict[str, Any], settings: dict[str, Any], *, is_subtitle: bool = False
    ) -> int: ...


@dataclass(frozen=True, slots=True)
class GenerationPlanStoreContext:
    database: Database
    _is_subtitle_generation_record: Callable[[dict[str, Any]], bool]
    _usable_language: Callable[[Any], str]
    _optimization_text_hash: Callable[[str], str]
    _generation_segmentation_settings: Callable[[dict[str, Any]], dict[str, Any]]
    _secret_free_tts_settings: Callable[[dict[str, Any]], dict[str, Any]]
    _default_silence_after_ms: DefaultSilenceProtocol


def _clean_records(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        item
        for item in records
        if str(item.get("text") or item.get("original_sentence") or "").strip()
    ]


def _characters_key(characters: Any) -> str:
    return json.dumps(characters, ensure_ascii=False, sort_keys=True, default=str)


def _records_key(clean: list[dict[str, Any]], settings: dict[str, Any]) -> str:
    """A fingerprint of the cleaned records and the settings rows are built from."""
    return hashlib.sha256(
        json.dumps(
            {"records": clean, "settings": settings},
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        ).encode("utf-8")
    ).hexdigest()


@dataclass(slots=True)
class PreparedGenerationPlanRows:
    """A plan's segment rows, built before a write transaction opens.

    ``rows`` hold every column but the revision id, under pre-assigned segment
    ids, with the final ``speech_plan_json``. They are valid only for records and
    settings whose fingerprint is ``records_key`` and for the cast characters
    whose canonical JSON is ``characters_key``. Once a store that inserted them
    commits, ``consumed`` is set: their segment ids exist, so they are not
    inserted again.
    """

    records_key: str
    characters_key: str
    rows: list[dict[str, Any]]
    consumed: bool = False


def prepare_generation_plan_rows(
    context: GenerationPlanStoreContext,
    records: list[dict[str, Any]],
    *,
    settings: dict[str, Any],
    characters: Any,
) -> PreparedGenerationPlanRows:
    """Normalize records, check and remap their markup, and build segment rows.

    Pure work over the records, the settings and the cast characters, so a caller
    can run it before ``immediate_session`` and keep it out of the writer.
    """
    from pandrator.logic.speech_markup import parse_speech_markup

    from .generation_cast_runtime import remap_markup
    from .speech_boundaries import effective_speech_boundary, record_pause_metadata

    rows: list[dict[str, Any]] = []
    clean = _clean_records(records)
    for ordinal, record in enumerate(clean):
        record = dict(record)
        source_markup = record.get("speech_xml") or (record.get("speech_plan") or {}).get(
            "speech_xml"
        )
        if source_markup:
            spoken = str(
                record.get("tts_optimized_sentence")
                or record.get("text")
                or record.get("original_sentence")
                or ""
            ).strip()
            normalized = remap_markup(source_markup, str(ordinal + 1), spoken, characters)
            structure = parse_speech_markup(
                normalized,
                expected_segment_id=str(ordinal + 1),
                expected_text=spoken,
                characters=characters,
            )
            boundary = effective_speech_boundary(structure)
            if boundary is not None:
                record["speech_boundary_after"] = boundary
            if record.get("speech_boundary_after") in {"continuation", "dialogue_turn"}:
                record["paragraph_break_after"] = False
                record["paragraph"] = False
        is_subtitle = context._is_subtitle_generation_record(record)
        explicit_language = context._usable_language(record.get("language")) or None
        explicit_voice = str(record.get("voice") or "").strip() or None
        segment_id = new_id()
        text = str(record.get("text") or record.get("original_sentence") or "").strip()
        optimized_text = str(record.get("tts_optimized_sentence") or "").strip() or None
        speech_plan = {
            **dict(record.get("speech_plan") or {}),
            **record_pause_metadata(record, is_subtitle=is_subtitle),
        }
        if source_markup:
            speech_plan = {
                **speech_plan,
                "speech_xml": remap_markup(
                    source_markup, segment_id, optimized_text or text, characters,
                ),
            }
        rows.append({
            "id": segment_id,
            "ordinal": ordinal,
            "source_segment_ids_json": list(
                record.get("source_segment_ids") or record.get("subtitles") or []
            ),
            "speech_block_provenance_json": dict(
                record.get("speech_block_provenance") or record.get("provenance") or {}
            ),
            "alignment_group": str(record.get("alignment_group") or "").strip() or None,
            "node_kind": str(
                record.get("node_kind")
                or (
                    "subtitle_cue"
                    if is_subtitle
                    else "chapter_marker"
                    if str(record.get("chapter") or "").lower() == "yes"
                    else "paragraph"
                )
            ),
            "paragraph_break_after": False
            if is_subtitle
            else bool(
                record.get(
                    "paragraph_break_after",
                    str(record.get("paragraph") or "").lower() == "yes",
                )
            ),
            "speaker": str(record.get("speaker") or "").strip() or None,
            "text": text,
            "optimized_text": optimized_text,
            "speech_plan_json": speech_plan,
            "optimization_status": "optimized" if optimized_text else "not_requested",
            "optimization_source_hash": (
                context._optimization_text_hash(text) if optimized_text else None
            ),
            "optimization_reviewed": False,
            "optimization_model": (
                str((record.get("speech_plan") or {}).get("model") or "").strip() or None
            ),
            "voice_id": record.get("voice_id"),
            "voice": explicit_voice,
            # A missing value is meaningful: it follows the session TTS
            # language and remains responsive to later settings changes.
            "language": explicit_language,
            "silence_after_ms": context._default_silence_after_ms(
                record, settings, is_subtitle=is_subtitle
            ),
            "marked": bool(record.get("marked", False)),
            "removed": False,
            "status": "ready",
            "revision": 1,
        })
    return PreparedGenerationPlanRows(
        records_key=_records_key(clean, settings),
        characters_key=_characters_key(characters),
        rows=rows,
    )


def _consume_on_commit(session: Session, prepared: PreparedGenerationPlanRows) -> None:
    """Mark ``prepared`` consumed when this transaction commits, not when it rolls back.

    The caller may own the transaction (``db_session``), so its end is not known
    here. It is watched on the session's connection, because
    ``Database.immediate_session`` commits the connection rather than the
    session. Only the first end counts, a commit or a rollback; the listeners
    belong to this connection object and go with it.
    """
    connection = session.connection()
    ended = False

    def committed(_connection: Connection) -> None:
        nonlocal ended
        if not ended:
            ended = True
            prepared.consumed = True

    def rolled_back(_connection: Connection) -> None:
        nonlocal ended
        ended = True

    event.listen(connection, "commit", committed)
    event.listen(connection, "rollback", rolled_back)


def store_generation_plan(
    context: GenerationPlanStoreContext,
    session_id: str,
    records: list[dict[str, Any]],
    *,
    settings: dict[str, Any],
    source_revision_id: str | None = None,
    source_artifact_id: str | None = None,
    db_session: Session | None = None,
    force_new: bool = False,
    prepared_rows: PreparedGenerationPlanRows | None = None,
) -> tuple[str, list[str]]:
    """Store ``records`` as the session's active plan revision.

    ``prepared_rows``, from ``prepare_generation_plan_rows``, keeps the per-record
    work out of the write transaction. They are rebuilt here when the records or
    settings no longer match their fingerprint (another list, or the same list
    changed since), when the cast characters changed, or when an earlier store
    already committed them. The segments are inserted in one bulk statement.

    A revision written over an active one keeps the blocks that did not change:
    a record whose block is the same is listed under the old block's own ID,
    with everything attached to it, and only changed and new blocks are
    written. Reviewed spoken forms and hand-edited text stay on blocks whose
    source text did not change. The revision's operation records where each
    block came from, so per-block voice selections and the speaker plan follow
    as they follow an edit.
    """
    clean = _clean_records(records)
    if prepared_rows is not None and (
        prepared_rows.consumed or prepared_rows.records_key != _records_key(clean, settings)
    ):
        prepared_rows = None
    digest = hashlib.sha256(
        json.dumps(
            {
                "records": clean,
                "settings": context._generation_segmentation_settings(settings),
                "source_revision_id": source_revision_id,
                "source_artifact_id": source_artifact_id,
            },
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        ).encode("utf-8")
    ).hexdigest()
    with (
        nullcontext(db_session) if db_session is not None else context.database.immediate_session()
    ) as session:
        plan = session.scalar(select(GenerationPlan).where(GenerationPlan.session_id == session_id))
        if plan is not None and plan.active_revision_id:
            active = session.get(GenerationPlanRevision, plan.active_revision_id)
            if not force_new and active is not None and active.content_hash == digest:
                # Identical source content and segmentation settings: keep
                # the existing segments so takes, edits, and run history
                # stay attached instead of being orphaned by a new revision.
                # Legacy plans may contain transient hydrated provider keys.
                active.settings_json = redact_inline_secrets(active.settings_json or {})
                segment_ids = list(
                    session.scalars(
                        select(GenerationSegment.id)
                        .where(GenerationSegment.plan_revision_id == active.id)
                        .order_by(GenerationSegment.ordinal)
                    ).all()
                )
                return active.id, [str(segment_id) for segment_id in segment_ids]
        if plan is None:
            plan = GenerationPlan(session_id=session_id)
            session.add(plan)
            session.flush()
        maximum = (
            session.scalar(
                select(func.max(GenerationPlanRevision.revision_number)).where(
                    GenerationPlanRevision.plan_id == plan.id
                )
            )
            or 0
        )
        stored_settings = redact_inline_secrets(context._secret_free_tts_settings(settings))
        if source_artifact_id:
            stored_settings["_source_artifact_id"] = source_artifact_id
            # Text and timing signatures keep a plan usable across a timing-only
            # edit; narration sources have none and fall back to the exact match.
            from .speech_plan_source import source_plan_settings

            stored_settings.update(
                source_plan_settings(session, session.get(Artifact, source_artifact_id))
            )
        revision = GenerationPlanRevision(
            plan_id=plan.id,
            parent_revision_id=plan.active_revision_id,
            source_revision_id=source_revision_id,
            revision_number=int(maximum) + 1,
            settings_json=stored_settings,
            content_hash=digest,
        )
        session.add(revision)
        session.flush()
        from .generation_controls import get_generation_controls

        characters = get_generation_controls(session, session_id)["characters"]
        if prepared_rows is None or prepared_rows.characters_key != _characters_key(characters):
            prepared_rows = prepare_generation_plan_rows(
                context, records, settings=settings, characters=characters,
            )
        now = utcnow()
        rows = [
            {**row, "plan_revision_id": revision.id, "created_at": now, "updated_at": now}
            for row in prepared_rows.rows
        ]
        previous_id = plan.active_revision_id
        kept: dict[int, str] = {}
        lineage: dict[str, list[str]] = {}
        prepared_from: dict[str, str] = {}
        prepared_kinds: dict[str, str] = {}
        not_carried: dict[str, int] = {}
        if previous_id is not None and rows:
            kept, lineage, prepared_from, prepared_kinds, not_carried = _kept_rows_and_lineage(
                session, previous_id, rows, characters
            )
        fresh = [row for index, row in enumerate(rows) if index not in kept]
        if fresh:
            plan_blocks.insert_block_rows(session, fresh)
        if kept:
            plan_blocks.list_blocks(
                session,
                revision.id,
                [
                    (
                        kept[index],
                        row["ordinal"],
                        row["alignment_group"],
                        bool(row.get("removed", False)),
                    )
                    for index, row in enumerate(rows)
                    if index in kept
                ],
            )
        if rows:
            _consume_on_commit(session, prepared_rows)
        if previous_id is not None and rows:
            from .generation_topology import _propagate_segment_speech_references
            from .performance_plans import SPEAKER_PLAN_WAIVER_KEY, carry_adopted_plan

            revision.operation_json = {
                "action": PREPARE_ACTION,
                "lineage": lineage,
                **({PREPARED_FROM_KEY: prepared_from} if prepared_from else {}),
                **({PREPARED_NODE_KINDS_KEY: prepared_kinds} if prepared_kinds else {}),
                **({NOT_CARRIED_KEY: not_carried} if not_carried else {}),
            }
            previous = session.get(GenerationPlanRevision, previous_id)
            waiver = (
                (previous.settings_json or {}).get(SPEAKER_PLAN_WAIVER_KEY)
                if previous is not None
                else None
            )
            # The acknowledgement of going without a speaker plan was given
            # for this text: it follows while something of the old plan lives
            # on, and a plan of wholly new text is asked again.
            if waiver is not None and any(lineage.values()):
                revision.settings_json = {
                    **(revision.settings_json or {}),
                    SPEAKER_PLAN_WAIVER_KEY: waiver,
                }
            plan_blocks.add_parents(
                session,
                [
                    (child, source)
                    for source, children in lineage.items()
                    for child in children
                ],
            )
            session.flush()
            # A block made from several old blocks takes no selection: the edit
            # path refuses a merge whose selections differ, but a preparation
            # cannot refuse, and this function has one rule.
            parents_of: dict[str, list[str]] = {}
            for source, children in lineage.items():
                for child in children:
                    parents_of.setdefault(child, []).append(source)
            _propagate_segment_speech_references(
                session,
                session_id,
                {
                    source: [child for child in children if len(parents_of[child]) == 1]
                    for source, children in lineage.items()
                },
            )
            sourced = {child for children in lineage.values() for child in children}
            carry_adopted_plan(
                session,
                previous_id,
                revision.id,
                lineage,
                created_without_source=[
                    row["id"] for row in fresh if row["id"] not in sourced
                ],
                own_markup_decides=True,
            )
        activate_speech_revision(session, plan, revision.id)
        return revision.id, [
            str(kept.get(index, row["id"])) for index, row in enumerate(rows)
        ]


_EDIT_READ_CHUNK = 500
_SPOKEN_FORM_FIELDS = (
    "optimized_text",
    "optimization_status",
    "optimization_source_hash",
    "optimization_reviewed",
    "optimization_model",
)
# What a block's speech plan holds beside its spoken form.
_NOT_SPOKEN_FORM_KEYS = frozenset(
    {"pause_kind", "silence_override_ms", PAUSE_BEFORE_OVERRIDE_KEY, "speech_xml"}
)
# What it says about the blocks it was cut from or joined out of. A new block
# made in its place was not made from those.
_EARLIER_BLOCK_KEYS = frozenset(
    {
        "parent_segment_id",
        "parent_segment_ids",
        "parent_revision_ids",
        "parent_speech_plan_ids",
        "removed_boundary_before",
    }
)


def plan_not_carried(session: Session, revision_id: str) -> dict[str, int]:
    """How many edits of the previous plan this preparation could not carry."""
    operation = session.scalar(
        select(GenerationPlanRevision.operation_json).where(
            GenerationPlanRevision.id == revision_id
        )
    )
    counts = operation.get(NOT_CARRIED_KEY) if isinstance(operation, dict) else None
    if not isinstance(counts, dict):
        return {}
    return {
        str(key): int(value)
        for key, value in counts.items()
        if isinstance(value, int) and not isinstance(value, bool) and value > 0
    }


def _last_preparation(session: Session, revision_id: str) -> dict[str, Any]:
    """The operation of the preparation the revision's blocks come from.

    Edits of the plan write revisions of their own in between, and a restore
    goes on from the revision it restored. Empty when the plan was prepared
    only once.
    """

    revisions = GenerationPlanRevision
    seen: set[str] = set()
    following: str | None = revision_id
    while following is not None and following not in seen:
        seen.add(following)
        # An edit's operation can be large on a long book, so only the parts
        # that lead on are read.
        found = session.execute(
            select(
                revisions.parent_revision_id,
                revisions.operation_json["action"].as_string(),
                revisions.operation_json["target_revision_id"].as_string(),
            ).where(revisions.id == following)
        ).one_or_none()
        if found is None or not found[1]:
            break
        parent_id, action, target_id = found
        if action == PREPARE_ACTION:
            operation = session.scalar(
                select(revisions.operation_json).where(revisions.id == following)
            )
            return dict(operation or {})
        following = target_id if action == "restore" else parent_id
    return {}


def _prepared_node_kinds(
    session: Session,
    block_ids: list[str],
    preparation: dict[str, Any],
) -> dict[str, str]:
    """The node_kind each block was prepared with, where it differs now.

    The last preparation records the source kind beside a hand-edited kind.
    A block prepared by an older version has its first edit record instead.
    """

    noted = preparation.get(PREPARED_NODE_KINDS_KEY) or {}
    known = {
        block_id: str(noted[block_id])
        for block_id in block_ids
        if isinstance(noted, dict) and isinstance(noted.get(block_id), str)
    }
    missing = [block_id for block_id in block_ids if block_id not in known]
    history = GenerationSegmentRevision
    for start in range(0, len(missing), _EDIT_READ_CHUNK):
        chunk = missing[start : start + _EDIT_READ_CHUNK]
        if not chunk:
            continue
        lowest = (
            select(func.min(history.id))
            .where(history.generation_segment_id.in_(chunk))
            .group_by(history.generation_segment_id)
        )
        for block_id, kind in session.execute(
            select(history.generation_segment_id, history.node_kind).where(
                history.id.in_(lowest)
            )
        ):
            known.setdefault(block_id, str(kind or "paragraph"))
    return known


def _texts_before_edits(
    session: Session,
    revision_id: str,
    texts: dict[str, str],
    preparation: dict[str, Any] | None = None,
) -> dict[str, str]:
    """The source text of each hand-edited block of the revision, by block ID.

    ``texts`` holds the current text of the revision's blocks; a block whose
    text was not edited is not in the result.

    The last preparation noted the source text of every block it left with an
    edit. Any other block it listed had the source's text then, also one whose
    edit the source had taken over, so only edits made since count. A block's
    history starts at its first edit, and a block written in the place of
    another one starts with that block's text, so its single parent is asked in
    turn while the texts agree, back to the blocks the preparation listed.
    """

    if preparation is None:
        preparation = _last_preparation(session, revision_id)
    noted: dict[str, str] = preparation.get(PREPARED_FROM_KEY) or {}
    lineage: dict[str, list[str]] = preparation.get("lineage") or {}
    # The preparation kept these as they were and wrote those.
    kept = {block_id for block_id, children in lineage.items() if block_id in children}
    written = {child for children in lineage.values() for child in children} - kept
    history = GenerationSegmentRevision
    parents = generation_block_parents_table
    blocks = generation_blocks_table
    first = dict(texts)
    # The block to ask next about each block still followed.
    pending = {block_id: block_id for block_id in texts}
    while pending:
        first.update(
            {block_id: noted[at] for block_id, at in pending.items() if at in noted}
        )
        pending = {
            block_id: at
            for block_id, at in pending.items()
            if at not in noted and at not in kept
        }
        asked = list(dict.fromkeys(pending.values()))
        made_with: dict[str, str] = {}
        parent_of: dict[str, tuple[str, str]] = {}
        for start in range(0, len(asked), _EDIT_READ_CHUNK):
            chunk = asked[start : start + _EDIT_READ_CHUNK]
            lowest = (
                select(func.min(history.id))
                .where(history.generation_segment_id.in_(chunk))
                .group_by(history.generation_segment_id)
            )
            for block_id, text in session.execute(
                select(history.generation_segment_id, history.text).where(
                    history.id.in_(lowest)
                )
            ):
                made_with[block_id] = text
            for block_id, count, parent_id, text in session.execute(
                select(parents.c.block_id, func.count(), blocks.c.id, blocks.c.text)
                .join(blocks, blocks.c.id == parents.c.parent_id)
                .where(parents.c.block_id.in_(chunk))
                .group_by(parents.c.block_id)
            ):
                if count == 1:
                    parent_of[block_id] = (parent_id, text)
        following: dict[str, str] = {}
        for block_id, at in pending.items():
            first[block_id] = made_with.get(at, first[block_id])
            parent = parent_of.get(at)
            if at not in written and parent is not None and parent[1] == first[block_id]:
                following[block_id] = parent[0]
        pending = following
    return {
        block_id: text for block_id, text in first.items() if text != texts[block_id]
    }


def _with_carried_edits(
    row: dict[str, Any],
    block: Any,
    *,
    text_edited: bool,
    removed: bool = False,
    hand_edited_node_kind: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The prepared ``row`` with the edits of the block it stands for.

    The source has not changed the block's text since it was prepared.
    Returns the row to compare with the block, and the row to write when it is
    another block after all. What the row brings itself wins over the edits:

    - an edited text goes onto a row without a spoken form or markup, which
      were made for the text before the edit;
    - a reviewed spoken form goes onto a row without either when it was made
      for the text the row now has. One in markup belongs to the speaker plan.

    A removal and a node_kind set by hand follow the exact source text and
    are not carried onto a row that supplies its own spoken form or markup.

    A pause set by hand goes onto a row without a supplied pause. Only the
    segment edit notes the pause the block had before it, which is what tells a
    manual pause from one the source supplied. A row written as another block
    notes its own prepared pause there, so clearing the manual pause gives that
    one back.
    """

    speech_plan = dict(row["speech_plan_json"] or {})
    carried: dict[str, Any] = {}
    earlier_plan = block.speech_plan_json or {}
    if not row["optimized_text"] and not speech_plan.get("speech_xml"):
        text = block.text if text_edited else row["text"]
        carried["text"] = text
        if hand_edited_node_kind:
            carried["node_kind"] = block.node_kind
        if removed:
            carried["removed"] = True
        if (
            block.optimized_text
            and block.optimization_status == "reviewed"
            and block.optimization_source_hash == hashlib.sha256(text.encode("utf-8")).hexdigest()
            and not earlier_plan.get("speech_xml")
        ):
            carried.update({field: getattr(block, field) for field in _SPOKEN_FORM_FIELDS})
            speech_plan.update(
                {
                    key: value
                    for key, value in earlier_plan.items()
                    if key not in _NOT_SPOKEN_FORM_KEYS
                }
            )
    new_plan = {
        key: value for key, value in speech_plan.items() if key not in _EARLIER_BLOCK_KEYS
    }
    if (
        "silence_override_ms" in earlier_plan
        and PAUSE_BEFORE_OVERRIDE_KEY in earlier_plan
        and "silence_override_ms" not in speech_plan
    ):
        manual = earlier_plan["silence_override_ms"]
        carried["silence_after_ms"] = block.silence_after_ms
        speech_plan["silence_override_ms"] = new_plan["silence_override_ms"] = manual
        speech_plan[PAUSE_BEFORE_OVERRIDE_KEY] = earlier_plan[PAUSE_BEFORE_OVERRIDE_KEY]
        new_plan[PAUSE_BEFORE_OVERRIDE_KEY] = row["silence_after_ms"]
    if not carried:
        return row, row
    return (
        {**row, **carried, "speech_plan_json": speech_plan},
        {**row, **carried, "speech_plan_json": new_plan},
    )


def _kept_rows_and_lineage(
    session: Session,
    previous_revision_id: str,
    rows: list[dict[str, Any]],
    characters: Any,
) -> tuple[
    dict[int, str],
    dict[str, list[str]],
    dict[str, str],
    dict[str, str],
    dict[str, int],
]:
    """Which prepared rows are blocks of the previous revision, and the lineage.

    One read of the previous revision's blocks, removed ones included, in its
    ordinal order. A row is the old block when its text matches the block
    unchanged and its whole content, with the root of its markup moved onto the
    old block's ID, its voice and its mark agree; such a row is not written and
    the new revision lists the old block under its own ID.

    A hand-edited block whose text the source does not have is matched by the
    text it was prepared with. A row matched unchanged takes the block's edits
    before the comparison (see ``_with_carried_edits``) and, when it is written
    after all, keeps them: ``rows`` is updated in place.

    The lineage maps every old block to the blocks of the new revision that it
    became, in this revision's order: a kept block to itself; a changed block,
    or one whose content differs in more than its text, to the block that holds
    its place; a block cut or joined into another to that block; a block
    nothing came from to none.

    Also returns the source text of every block of the new revision that holds
    an edited one. The next preparation starts from it.
    """
    from pandrator.logic.speech_block_match import SAME, match_blocks

    from .block_content import block_content_hash
    from .generation_cast_runtime import moved_markup

    listing = generation_revision_blocks_table
    blocks = generation_blocks_table
    old = session.execute(
        select(
            blocks.c.id,
            blocks.c.text,
            blocks.c.content_hash,
            blocks.c.voice,
            blocks.c.voice_id,
            blocks.c.marked,
            blocks.c.silence_after_ms,
            blocks.c.speech_plan_json,
            blocks.c.node_kind,
            listing.c.removed,
            *(blocks.c[field] for field in _SPOKEN_FORM_FIELDS),
        )
        .select_from(listing.join(blocks, blocks.c.id == listing.c.block_id))
        .where(listing.c.revision_id == previous_revision_id)
        .order_by(listing.c.ordinal)
    ).all()
    # A block written before the content hash column existed carries none; it
    # is hashed from its content row, as a block without one is read.
    hashes = {row.id: row.content_hash for row in old}
    missing = [block_id for block_id, value in hashes.items() if not value]
    if missing:
        for content in plan_blocks.content_rows(session, missing):
            hashes[content["id"]] = block_content_hash(content)
    kept: dict[int, str] = {}
    lineage: dict[str, list[str]] = {row.id: [] for row in old}
    prepared_from: dict[str, str] = {}
    prepared_kinds: dict[str, str] = {}
    removed_not_carried: set[str] = set()
    node_kinds_not_carried: set[str] = set()
    texts: dict[str, str] = {row.id: row.text for row in old}
    new_texts = [row["text"] for row in rows]
    preparation = _last_preparation(session, previous_revision_id)
    known_kinds = _prepared_node_kinds(
        session, [row.id for row in old], preparation
    )
    prepared_with: dict[str, str] = {}
    matches = match_blocks(list(texts.values()), new_texts)
    unchanged = sum(match.kind == SAME for match in matches)
    if unchanged < max(len(rows), len(old)):
        before = _texts_before_edits(
            session, previous_revision_id, texts, preparation
        )
        in_source = Counter(new_texts)
        prepared = Counter((texts | before).values())
        in_place = {old[match.parents[0]].id for match in matches if match.kind == SAME}
        # The source has taken over as many edits to one text as it has more
        # lines with it than blocks were prepared with it: first those whose
        # own line is gone, then those found by their edit. Any other edited
        # block is looked for by the text it was prepared with, so one edited to
        # read as its neighbour does not take the neighbour's place.
        taken_over = in_source - prepared
        by_first_text: dict[str, str] = {}
        for block_id in sorted(
            before,
            key=lambda block_id: (
                in_source[before[block_id]] >= prepared[before[block_id]],
                block_id not in in_place,
            ),
        ):
            if taken_over[texts[block_id]] > 0:
                taken_over[texts[block_id]] -= 1
            else:
                by_first_text[block_id] = before[block_id]
        if by_first_text:
            found = match_blocks(list((texts | by_first_text).values()), new_texts)
            if sum(match.kind == SAME for match in found) >= unchanged:
                matches, prepared_with = found, by_first_text
    for match in matches:
        row = rows[match.new]
        hand_kind_source: str | None = None
        if match.kind == SAME:
            block = old[match.parents[0]]
            source_kind = row["node_kind"]
            hand_kind = block.node_kind != known_kinds.get(block.id, block.node_kind)
            carry_allowed = not (
                row["optimized_text"]
                or (row["speech_plan_json"] or {}).get("speech_xml")
            )
            if hand_kind and not carry_allowed:
                node_kinds_not_carried.add(block.id)
            if block.removed and not carry_allowed:
                removed_not_carried.add(block.id)
            row, rows[match.new] = _with_carried_edits(
                row,
                block,
                text_edited=block.id in prepared_with,
                removed=bool(block.removed),
                hand_edited_node_kind=hand_kind,
            )
            if hand_kind and carry_allowed:
                hand_kind_source = source_kind
            speech_plan = row["speech_plan_json"]
            xml = speech_plan.get("speech_xml")
            if isinstance(xml, str) and xml:
                # The row's markup was written for the row's new ID; canonical
                # markup differs in that prefix alone.
                speech_plan = {
                    **speech_plan,
                    "speech_xml": moved_markup(
                        xml,
                        row["id"],
                        block.id,
                        row["optimized_text"] or row["text"],
                        characters,
                    ),
                }
            if (
                block_content_hash({**row, "speech_plan_json": speech_plan})
                == hashes[block.id]
                and row["voice"] in (None, block.voice)
                and row["voice_id"] in (None, block.voice_id)
                and (not row["marked"] or block.marked)
            ):
                kept[match.new] = block.id
                lineage[block.id] = [block.id]
            if hand_kind_source is not None:
                holder = kept[match.new] if match.new in kept else row["id"]
                prepared_kinds[holder] = hand_kind_source
            if row["text"] != new_texts[match.new]:
                holder = kept[match.new] if match.new in kept else row["id"]
                prepared_from[holder] = new_texts[match.new]
            if match.new in kept:
                continue
        for parent in match.parents:
            old_block = old[parent]
            if match.kind != SAME:
                if old_block.removed:
                    removed_not_carried.add(old_block.id)
                if old_block.node_kind != known_kinds.get(
                    old_block.id, old_block.node_kind
                ):
                    node_kinds_not_carried.add(old_block.id)
            lineage[old_block.id].append(row["id"])
    assert len(set(kept.values())) == len(kept), "An old block is kept twice."
    not_carried = {
        **(
            {"removed_blocks": len(removed_not_carried)}
            if removed_not_carried
            else {}
        ),
        **(
            {"node_kinds": len(node_kinds_not_carried)}
            if node_kinds_not_carried
            else {}
        ),
    }
    return kept, lineage, prepared_from, prepared_kinds, not_carried
