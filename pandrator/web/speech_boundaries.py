"""Resolve audiobook pauses from the accepted speech structure and the audio settings.

A run freezes each block's boundary facts when it starts; the pause lengths are
resolved again from those facts and the current settings when the run is assembled.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
from collections import OrderedDict
from collections.abc import Collection, Container, Iterable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Literal

from sqlalchemy import func, select

from pandrator.logic.speech_markup import ParsedSpeechMarkup
from pandrator.logic.speech_performance import content_hash

from . import models as m
from .access.contracts import AccessDenied, WorkspaceNotFound
from .generation_cast_runtime import remapped_markup
from .generation_controls import get_generation_controls
from .settings_policy import stable_hash

if TYPE_CHECKING:
    from .generation_rendering import ParsedMarkupMemo

logger = logging.getLogger(__name__)


# Raise when remapped_markup or effective_speech_boundary would give another
# boundary for the same markup, block, text and characters.
BOUNDARY_RULES_VERSION = 1

# A block's manual pause is ``silence_override_ms`` in its speech plan. When the
# first one is set, the block's stored pause before it is kept under this key,
# so clearing the manual pause gives the block back the pause it had.
PAUSE_BEFORE_OVERRIDE_KEY = "silence_before_override_ms"

# What a block's speech plan keeps about the block's end, whatever else rewrites the plan: its
# manual pause and the pause it had before one. A split, a merge, a segment edit and speech
# optimization all keep these keys.
BLOCK_END_PLAN_KEYS = (
    "silence_override_ms",
    "pause_kind",
    PAUSE_BEFORE_OVERRIDE_KEY,
)


def boundary_key(xml: str, block_id: str, text: str, characters_key: str) -> str:
    """What a block's markup boundary depends on, as a short hash."""
    payload = json.dumps(
        [BOUNDARY_RULES_VERSION, xml, block_id, text, characters_key],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def latest_run_boundaries(
    session, session_id: str
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """A session's latest run's key map and pause map, if it holds both.

    Both values are read with ``json_extract`` so that the run's snapshot is
    never loaded and decoded whole. The latest run of the session is the only
    one looked at, whatever its revision, operation or status: a block's key
    names the block and everything its boundary depends on, and blocks are
    shared between revisions. ``None`` when there is no run, either value is
    absent, or either is not a JSON object.
    """
    row = session.execute(
        select(
            func.json_extract(
                m.GenerationRun.settings_snapshot_json, "$.speech_boundary_keys"
            ),
            func.json_extract(
                m.GenerationRun.settings_snapshot_json, "$.speech_boundaries"
            ),
        )
        .where(m.GenerationRun.session_id == session_id)
        .order_by(m.GenerationRun.sequence_number.desc())
        .limit(1)
    ).first()
    if row is None or row[0] is None or row[1] is None:
        return None
    try:
        keys, boundaries = json.loads(row[0]), json.loads(row[1])
    except (TypeError, ValueError):
        return None
    if not isinstance(keys, dict) or not isinstance(boundaries, dict):
        return None
    return keys, boundaries


def effective_speech_boundary(parsed: ParsedSpeechMarkup) -> str | None:
    """Return the explicit boundary, or infer a dialogue turn from final speech."""
    if parsed.boundary_after is not None:
        return parsed.boundary_after
    if parsed.spans and parsed.spans[-1].dialogue:
        return "dialogue_turn"
    return None


def record_continues_sentence(record: dict) -> bool:
    value = record.get("sentence_continues_after")
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "clause"}
    if value is not None:
        return bool(value)
    if str(record.get("pause_kind") or "").strip().lower() == "clause":
        return True
    # Legacy split pieces lack the explicit continuation flag; only their
    # terminal punctuation distinguishes an internal clause from the last part.
    if record.get("split_part") is not None:
        text = str(record.get("text") or record.get("original_sentence") or "").rstrip()
        return re.search(r"[.!?…。！？…][\"'”’)\]}]*$", text) is None
    return False


def record_pause_metadata(record: dict, *, is_subtitle: bool = False) -> dict:
    """Keep supplied pauses distinct from defaults when a plan is materialized."""
    if record.get("silence_after_ms") is not None:
        return {"silence_override_ms": max(0, int(record["silence_after_ms"]))}
    if is_subtitle:
        return {}
    boundary = str(record.get("speech_boundary_after") or "").strip().lower()
    if boundary == "continuation":
        kind = "clause"
    elif boundary == "dialogue_turn":
        kind = "sentence"
    else:
        paragraph = (
            bool(record.get("paragraph_break_after"))
            or str(record.get("paragraph") or "").lower() == "yes"
            or boundary in {"paragraph", "scene", "chapter"}
        )
        kind = (
            "paragraph"
            if paragraph
            else ("clause" if record_continues_sentence(record) else "sentence")
        )
    return {"pause_kind": kind}


def default_record_pause(record: dict, settings: dict, *, is_subtitle: bool = False) -> int:
    """Resolve initial pauses with a compatibility fallback for old runtime dicts."""
    explicit = record.get("silence_after_ms")
    if explicit is not None:
        return max(0, int(explicit or 0))
    if is_subtitle:
        return 0

    sentence_silence = max(
        0,
        int(
            settings.get("sentence_silence_ms", settings.get("silence_between_sentences", 250)) or 0
        ),
    )
    is_paragraph = (
        bool(record.get("paragraph_break_after"))
        or str(record.get("paragraph") or "").lower() == "yes"
    )
    boundary = record.get("speech_boundary_after")
    if boundary == "continuation":
        return 0
    if boundary == "dialogue_turn":
        return sentence_silence
    if boundary in {"scene", "chapter", "paragraph"}:
        is_paragraph = True
    if is_paragraph:
        return max(
            0,
            int(
                settings.get("paragraph_silence_ms", settings.get("silence_for_paragraphs", 700))
                or 0
            ),
        )
    if record_continues_sentence(record):
        if "clause_silence_ms" in settings:
            return max(0, int(settings["clause_silence_ms"]))
        return max(0, round(sentence_silence / 3))
    return sentence_silence


# The setting a break boundary raises its paragraph pause to; the longer applies.
_BREAK_SETTINGS = {"chapter": "chapter_silence_ms"}


def _own_chapter_boundary(boundary: str | None, node_kind: str | None) -> bool:
    """A chapter marker ending on a chapter boundary: it gets the title pause, not the chapter's.

    The chapter pause already falls before the title, and the title pause follows it.
    """
    return boundary == "chapter" and node_kind == "chapter_marker"


def boundary_pause(
    boundary: str | None,
    stored_ms: int,
    audio: Mapping[str, Any],
    node_kind: str | None = None,
) -> int:
    """The pause a markup boundary gives; with no boundary, the block's stored pause.

    A chapter boundary takes the longer of the paragraph pause and the chapter
    pause, as ``apply_break_pauses`` does; a scene boundary is a paragraph one. A chapter marker's own chapter
    boundary counts as a paragraph one.
    """
    if _own_chapter_boundary(boundary, node_kind):
        boundary = "paragraph"
    if boundary == "continuation":
        return 0
    if boundary == "dialogue_turn":
        return max(0, int(audio.get("sentence_silence_ms", 250)))
    if boundary in {"paragraph", "scene", "chapter"}:
        paragraph = max(0, int(audio.get("paragraph_silence_ms", 700)))
        setting = _BREAK_SETTINGS.get(boundary)
        return paragraph if setting is None else max(paragraph, _setting_ms(audio, setting))
    return max(0, int(stored_ms or 0))


def _setting_ms(audio: Mapping[str, Any], key: str) -> int:
    """A pause setting in milliseconds; a snapshot without the key applies none."""
    return max(0, int(audio.get(key) or 0))


@dataclass(frozen=True, slots=True)
class BoundaryBlock:
    """What a block's pause is resolved from, read from a row or from its columns."""

    id: str
    ordinal: int
    node_kind: str
    text: str
    stored_ms: int
    voice: str | None
    language: str | None
    speech_xml: str | None
    pause_kind: Any
    override: Any

    @classmethod
    def from_row(cls, row: m.GenerationSegment) -> BoundaryBlock:
        plan = row.speech_plan_json or {}
        return cls(
            id=row.id,
            ordinal=row.ordinal,
            node_kind=row.node_kind,
            text=row.optimized_text or row.text,
            stored_ms=row.silence_after_ms,
            voice=row.voice,
            language=row.language,
            speech_xml=plan.get("speech_xml"),
            pause_kind=plan.get("pause_kind"),
            override=plan.get("silence_override_ms"),
        )


def _revision_blocks(session, revision_id: str) -> list[BoundaryBlock]:
    """The revision's non-removed blocks in order, reading only the columns a pause needs."""
    segment = m.GenerationSegment
    plan = segment.speech_plan_json
    rows = session.execute(
        select(
            segment.id,
            segment.ordinal,
            segment.node_kind,
            segment.text,
            segment.optimized_text,
            segment.silence_after_ms,
            segment.voice,
            segment.language,
            func.json_extract(plan, "$.speech_xml"),
            func.json_extract(plan, "$.pause_kind"),
            func.json_extract(plan, "$.silence_override_ms"),
        )
        .where(segment.plan_revision_id == revision_id, segment.removed.is_(False))
        .order_by(segment.ordinal)
    ).all()
    return [
        BoundaryBlock(
            id=block_id,
            ordinal=ordinal,
            node_kind=node_kind,
            text=optimized_text or text,
            stored_ms=stored_ms,
            voice=voice,
            language=language,
            speech_xml=speech_xml,
            pause_kind=pause_kind,
            override=override,
        )
        for (
            block_id,
            ordinal,
            node_kind,
            text,
            optimized_text,
            stored_ms,
            voice,
            language,
            speech_xml,
            pause_kind,
            override,
        ) in rows
    ]


def blocks_before_chapter_marker(
    session,
    revision_id: str,
    rows: Sequence[m.GenerationSegment] | Sequence[BoundaryBlock],
) -> set[str]:
    """Ids of non-removed blocks whose next non-removed block is a chapter marker.

    The next block is read from the revision, so the answer does not depend on which
    rows a caller freezes (a playlist page, a run limited to selected blocks). One
    query over the index range from the rows' first ordinal: at most ``last - first + 1``
    ordinals lie in the rows' span, plus the successor of the last row.
    """
    if not rows:
        return set()
    first = min(row.ordinal for row in rows)
    last = max(row.ordinal for row in rows)
    following = session.execute(
        select(m.GenerationSegment.id, m.GenerationSegment.node_kind)
        .where(
            m.GenerationSegment.plan_revision_id == revision_id,
            m.GenerationSegment.removed.is_(False),
            m.GenerationSegment.ordinal >= first,
        )
        .order_by(m.GenerationSegment.ordinal)
        .limit(last - first + 2)
    ).all()
    return {
        block_id
        for (block_id, _kind), (_next_id, next_kind) in zip(
            following, following[1:], strict=False
        )
        if next_kind == "chapter_marker"
    }


def apply_break_pauses(
    pause: int,
    *,
    boundary: str | None,
    node_kind: str,
    before_marker: bool,
    audio: Mapping[str, Any],
) -> int:
    """Raise a resolved pause to the chapter pauses that apply; the longest wins."""
    if node_kind == "subtitle_cue":
        return pause
    if boundary in _BREAK_SETTINGS and not _own_chapter_boundary(boundary, node_kind):
        pause = max(pause, _setting_ms(audio, _BREAK_SETTINGS[boundary]))
    if before_marker:
        pause = max(pause, _setting_ms(audio, _BREAK_SETTINGS["chapter"]))
    if node_kind == "chapter_marker":
        pause = max(pause, _setting_ms(audio, "chapter_title_silence_ms"))
    return pause


def block_pause(
    block: BoundaryBlock,
    boundary: str | None,
    *,
    before_marker: bool,
    audio: Mapping[str, Any],
) -> int:
    """One block's pause before the voice-change minimum.

    The base pause comes from the boundary, else the block's ``pause_kind`` setting,
    else its stored pause. A manual pause replaces it and stops there; otherwise the
    chapter rules raise it.
    """
    if block.override is not None:
        return max(0, int(block.override))
    pause = boundary_pause(boundary, block.stored_ms, audio, block.node_kind)
    if boundary is None and block.pause_kind in {"clause", "sentence", "paragraph"}:
        key = f"{block.pause_kind}_silence_ms"
        pause = max(0, int(audio.get(key, block.stored_ms)))
    # The longest applicable pause wins; a manual pause above is kept as set.
    return apply_break_pauses(
        pause,
        boundary=boundary,
        node_kind=block.node_kind,
        before_marker=before_marker,
        audio=audio,
    )


def _before_marker_ids(
    session, revision_id: str, blocks: Sequence[BoundaryBlock], audio: Mapping[str, Any]
) -> set[str]:
    """Blocks followed by a chapter marker, read only while the chapter pause is on."""
    if not _setting_ms(audio, "chapter_silence_ms"):
        return set()
    return blocks_before_chapter_marker(session, revision_id, blocks)


def _boundary_entry(
    block: BoundaryBlock,
    boundary: str | None,
    text_hash: str | None,
    *,
    before_marker: Container[str],
    audio: Mapping[str, Any],
) -> dict[str, Any]:
    """A block's ``speech_boundaries`` entry before the voice-change minimum."""
    return {
        "text_hash": text_hash,
        "boundary_after": boundary,
        "silence_after_ms": block_pause(
            block, boundary, before_marker=block.id in before_marker, audio=audio
        ),
    }


def _voice_id(voice_key: Any) -> str:
    """A short stable name for a rendered voice; equal voices get equal names."""
    return content_hash(voice_key)[:16]


@dataclass(slots=True)
class _RenderCaches:
    """What rendering one snapshot's blocks shares, built once for every block.

    One service catalogue, one parse memo for the blocks' markup, the controls
    already validated, and the semantic context windows, which are built on the
    first block that needs them.
    """

    service_config: dict = field(default_factory=dict)
    parsed_markup: dict = field(default_factory=dict)
    validated_controls: dict[str, tuple[object, Any]] = field(default_factory=dict)
    contexts: dict[str, dict[str, str]] | None = None


def _block_voices(
    snapshot: dict, block: BoundaryBlock, review_ids: Container[str], caches: _RenderCaches
) -> list[str]:
    """The voices a block starts and ends with, rendered from a run's frozen cast."""
    from .generation_cast_runtime import segment_render_parts
    from .generation_performance_snapshot import (
        frozen_semantic_contexts,
        performance_runtime_settings,
        segment_performance_settings,
    )

    settings = performance_runtime_settings(snapshot)
    if block.voice:
        settings["voice"] = settings["speaker"] = block.voice
    if block.language:
        settings["language"] = block.language
    if block.id in review_ids:
        # Its speaker plan entry no longer fits and is not frozen; only
        # its voices matter here, and those come from the cast freeze.
        settings["performance_enabled"] = False
    if caches.contexts is None and str(settings.get("tts_context_mode") or "off") != "off":
        # Every block would otherwise rebuild every block's windows.
        caches.contexts = frozen_semantic_contexts(snapshot)
    settings = segment_performance_settings(
        settings, snapshot, block.id, block.text,
        contexts=caches.contexts if caches.contexts is not None else {},
        _service_config_cache=caches.service_config,
    )
    parts = segment_render_parts(
        settings, snapshot, block.id, block.text,
        _service_config_cache=caches.service_config,
        # The snapshot is shared by every block and only read here, as in the
        # identity pass.
        _read_only_controls=True,
        _validated_controls=caches.validated_controls,
        _parsed_markup=caches.parsed_markup,
    )
    return [_voice_id(parts[0]["voice_key"]), _voice_id(parts[-1]["voice_key"])]


# End voices rendered for a run's blocks whose frozen entries hold none (runs frozen
# with the voice-change minimum at 0, or before voices were recorded). A run's frozen
# cast never changes, so the run id stands for it; the block's text, voice override,
# language and review status complete the key. None records a block that cannot be
# rendered, so it is not retried on every check. Bounded, least recently used first out.
_VOICE_CACHE_LIMIT = 50_000
_VoiceKey = tuple[str, str, str, str | None, str | None, bool]
_voice_cache: OrderedDict[_VoiceKey, tuple[str, str] | None] = OrderedDict()
_voice_cache_lock = threading.Lock()


def _cached_block_voices(
    run_id: str | None,
    snapshot: dict,
    block: BoundaryBlock,
    review_ids: Container[str],
    caches: _RenderCaches,
) -> list[str] | None:
    """A block's end voices for a run, rendered once per process; None when they cannot be."""
    if run_id is None:
        try:
            return _block_voices(snapshot, block, review_ids, caches)
        except ValueError:
            return None
    key: _VoiceKey = (
        run_id,
        block.id,
        content_hash(block.text),
        block.voice,
        block.language,
        block.id in review_ids,
    )
    with _voice_cache_lock:
        if key in _voice_cache:
            _voice_cache.move_to_end(key)
            cached = _voice_cache[key]
            return None if cached is None else list(cached)
    try:
        first, last = _block_voices(snapshot, block, review_ids, caches)
        value: tuple[str, str] | None = (first, last)
    except ValueError:
        value = None
    with _voice_cache_lock:
        _voice_cache[key] = value
        _voice_cache.move_to_end(key)
        while len(_voice_cache) > _VOICE_CACHE_LIMIT:
            _voice_cache.popitem(last=False)
    return None if value is None else list(value)


def _raise_voice_changes(
    result: dict[str, dict[str, Any]],
    blocks: Sequence[BoundaryBlock],
    voices: Mapping[str, Sequence[str]],
    gap: int,
) -> None:
    """Raise a pause to the voice-change minimum where the end voices differ.

    A block with a manual pause keeps it.
    """
    for left, right in zip(blocks, blocks[1:], strict=False):
        if left.override is not None:
            continue
        left_voices, right_voices = voices.get(left.id), voices.get(right.id)
        if (
            left_voices is not None
            and right_voices is not None
            and left_voices[1] != right_voices[0]
        ):
            result[left.id]["silence_after_ms"] = max(
                result[left.id]["silence_after_ms"], gap
            )


def _block_markup(block: BoundaryBlock, annotations: Mapping) -> str | None:
    entry = annotations.get(block.id) or {}
    return (entry.get("annotation") or {}).get("_speech_xml") or block.speech_xml


def _markup_boundary(
    block: BoundaryBlock,
    xml: str,
    characters: Any,
    memo: ParsedMarkupMemo | None = None,
) -> tuple[str | None, str]:
    """The boundary a block's speech markup ends on, and the text hash that guards it."""
    parsed = remapped_markup(xml, block.id, block.text, characters, _parsed_markup=memo)
    return effective_speech_boundary(parsed), content_hash(block.text)


def _unresolved_speaker(error: ValueError) -> bool:
    message = str(error).lower()
    return "unresolved speaker" in message or "ambiguous speaker" in message


def _audiobook_record(session, revision_id: str) -> m.SessionRecord | None:
    revision = session.get(m.GenerationPlanRevision, revision_id)
    plan = session.get(m.GenerationPlan, revision.plan_id) if revision else None
    record = session.get(m.SessionRecord, plan.session_id) if plan else None
    return record if record is not None and record.workflow_kind == "audiobook" else None


def freeze_boundaries(
    session,
    revision_id: str,
    snapshot: dict,
    *,
    segments: Iterable[m.GenerationSegment] | None = None,
    strict_ids: Collection[str] | None = None,
    _parsed_markup: ParsedMarkupMemo | None = None,
    store_keys: bool = False,
    _known: tuple[Mapping[str, Any], Mapping[str, Any]] | None = None,
) -> None:
    """Record each block's boundary, pause and (when resolved) end voices in ``snapshot``.

    ``strict_ids=None`` keeps every row strict, as a whole-book freeze needs.
    A collection makes every row outside it lenient: its unreadable markup is
    frozen as if it had no boundary and its unresolved voices are left out, so
    a block the run does not render cannot refuse the start.
    ``_parsed_markup`` reuses a caller's parse of a block's markup, only for
    the same XML, block, text and equal characters; without one the freeze
    keeps its own memo.

    ``store_keys`` writes ``snapshot["speech_boundary_keys"]`` beside the pause
    map: for every row whose markup was parsed without an error, or whose
    boundary was reused from an earlier map, its ID mapped to the
    ``boundary_key`` of what its boundary depends on. It is what lets a later
    start take the boundary a block already had instead of parsing its markup,
    and only a start reads it (``latest_run_boundaries``, then ``_known``
    below); an assembly takes the pause map alone. Without ``store_keys`` any
    key map is removed from the snapshot: no snapshot holds keys older than
    the pause map beside them, whichever caller wrote that map.

    ``_known`` is an earlier run's key map and pause map. A row is reused when
    it is lenient, the run has no voice-change pause, its current key equals
    the earlier key for its ID and the earlier map has an entry for it; then
    its boundary is the earlier entry's, and nothing about its markup is
    parsed. The pause is still computed for every row from this run's
    settings.
    """
    record = _audiobook_record(session, revision_id)
    if record is None:
        return
    frozen = snapshot.get("performance_snapshot") or {}
    characters = (
        frozen["character_dictionary"]
        if "character_dictionary" in frozen
        else get_generation_controls(session, record.id)["characters"]
    )
    annotations = frozen.get("annotations") or {}
    review_ids: set[str] = set(frozen.get("review_segment_ids") or ())
    # A review block has no frozen entry, so its own markup is read; like the
    # cast freeze, read it with the current characters, loaded once if needed.
    current_characters: list[dict] | None = None
    current_characters_key = ""
    characters_key = stable_hash(characters)
    result: dict[str, dict[str, Any]] = {}
    voices: dict[str, list[str]] = {}
    # One catalogue, parse memo and context build for this freeze; cast spans
    # would otherwise each rebuild them.
    caches = _RenderCaches(
        parsed_markup=_parsed_markup if _parsed_markup is not None else {}
    )
    audio = snapshot.get("audio") or {}
    voice_gap = _setting_ms(audio, "voice_change_silence_ms")
    strict_wanted = None if strict_ids is None else set(strict_ids)
    # The key map covers the rows this freeze parsed or reused, and an earlier
    # run's maps are only read when a caller hands them over.
    known_keys, known_boundaries = _known if _known is not None else ({}, {})
    keys: dict[str, str] = {}
    rows = (
        list(segments)
        if segments is not None
        else list(
            session.scalars(
                select(m.GenerationSegment)
                .where(
                    m.GenerationSegment.plan_revision_id == revision_id,
                    m.GenerationSegment.removed.is_(False),
                )
                .order_by(m.GenerationSegment.ordinal)
            )
        )
    )
    blocks = [BoundaryBlock.from_row(row) for row in rows]
    before_marker = _before_marker_ids(session, revision_id, blocks, audio)
    for block in blocks:
        strict = strict_wanted is None or block.id in strict_wanted
        xml = _block_markup(block, annotations)
        boundary = None
        text_hash = content_hash(block.text) if xml else None
        if xml:
            markup_characters = characters
            markup_key = characters_key
            if block.id in review_ids:
                if current_characters is None:
                    current_characters = list(
                        get_generation_controls(session, record.id)["characters"]
                    )
                    current_characters_key = stable_hash(current_characters)
                markup_characters = current_characters
                markup_key = current_characters_key
            key = boundary_key(xml, block.id, block.text, markup_key)
            earlier = None
            if (
                _known is not None
                and not strict
                and not voice_gap
                and known_keys.get(block.id) == key
            ):
                earlier = known_boundaries.get(block.id)
            if isinstance(earlier, Mapping):
                # The boundary this run would parse is the earlier run's: the
                # pause below is still this run's own.
                boundary = earlier.get("boundary_after")
                keys[block.id] = key
            else:
                try:
                    boundary, _text_hash = _markup_boundary(
                        block, xml, markup_characters, caches.parsed_markup
                    )
                except ValueError:
                    if strict:
                        raise
                    # Its own markup cannot be read: frozen as if it had none, so
                    # its pause kind or stored pause decides, never a refusal.
                    boundary = None
                else:
                    keys[block.id] = key
        entry = _boundary_entry(
            block, boundary, text_hash, before_marker=before_marker, audio=audio
        )
        if voice_gap and block.node_kind != "subtitle_cue":
            try:
                block_voices = _block_voices(snapshot, block, review_ids, caches)
            except ValueError:
                if strict:
                    raise
                # No voices entry, so no voice-change gap is judged on either
                # side of this block.
            else:
                voices[block.id] = entry["voices"] = block_voices
        result[block.id] = entry
    _raise_voice_changes(result, blocks, voices, voice_gap)
    snapshot["speech_boundaries"] = result
    if store_keys:
        snapshot["speech_boundary_keys"] = keys
    else:
        snapshot.pop("speech_boundary_keys", None)


def freeze_current_boundaries(
    session,
    revision_id: str,
    audio: Mapping[str, Any],
    tts: Mapping[str, Any],
    *,
    segments: Iterable[m.GenerationSegment] | None = None,
    cast_refusal: Literal["raise", "warn"] = "raise",
) -> dict[str, dict[str, Any]]:
    """``speech_boundaries`` for assembling, or playing, with no run chosen.

    Resolved from the current audio settings and, when casting or performance is on,
    the revision's adopted speaker plan, as a run start would freeze them. While
    casting is on and the voice-change minimum is above 0, the cast is frozen too
    (for the rows in ``segments`` when given), so a cast speaker change gets the
    minimum as it does in a run. With either off, no cast is frozen.

    A cast that cannot be resolved or rendered raises its refusal (``cast_refusal="raise"``,
    as a run start does), or with ``"warn"`` is logged and the pauses are those
    without the cast, so a listing still answers.
    """
    snapshot: dict[str, Any] = {"audio": deepcopy(dict(audio))}
    rows = list(segments) if segments is not None else None
    if tts.get("casting_enabled") or tts.get("performance_enabled"):
        adopted_plan = session.scalar(
            select(m.PerformancePlan.id).where(
                m.PerformancePlan.plan_revision_id == revision_id,
                m.PerformancePlan.status == "adopted",
            )
        )
        if adopted_plan:
            from .performance_plans import freeze_performance_snapshot

            # Only the given rows' entries are read, so only those are frozen.
            freeze_performance_snapshot(
                session,
                revision_id,
                snapshot,
                block_ids=None if rows is None else [row.id for row in rows],
            )
    if tts.get("casting_enabled") and _setting_ms(snapshot["audio"], "voice_change_silence_ms"):
        try:
            _freeze_with_current_cast(session, revision_id, snapshot, tts, rows)
            return snapshot.get("speech_boundaries", {})
        except _CAST_REFUSALS as error:
            if cast_refusal != "warn":
                raise
            logger.warning(
                "Speech plan revision %s: the cast could not be frozen or rendered, so "
                "voice changes get no minimum pause: %s",
                revision_id,
                error,
            )
            for key in ("tts", "generation_control_snapshot", "speech_boundaries"):
                snapshot.pop(key, None)
    freeze_boundaries(session, revision_id, snapshot, segments=rows)
    return snapshot.get("speech_boundaries", {})


def preview_block_pause(
    session,
    row: m.GenerationSegment,
    boundary: str | None,
    audio: Mapping[str, Any],
    tts: Mapping[str, Any],
    *,
    saved_markup: bool,
) -> int:
    """The pause the speech preview shows for ``row``, as the playlist resolves it.

    With the saved markup the pause is ``freeze_current_boundaries`` over the row and
    its successor, the call the no-run playlist makes, so a manual pause, the pause
    kind and the voice-change minimum all apply. With unsaved markup, or markup of a
    plan the playlist does not read, the stored markup cannot give the boundary, so
    ``block_pause`` takes the previewed ``boundary``; the voice-change minimum is then
    the stored cast's. A subtitle cue, or a block of a session that is not an audiobook,
    has no added pause, as in the playlist.
    """
    if row.node_kind == "subtitle_cue" or _audiobook_record(session, row.plan_revision_id) is None:
        # The playlist gives a cue and a non-audiobook session no added pause.
        return 0
    segment = m.GenerationSegment
    successor = session.scalars(
        select(segment)
        .where(
            segment.plan_revision_id == row.plan_revision_id,
            segment.removed.is_(False),
            segment.ordinal > row.ordinal,
        )
        .order_by(segment.ordinal)
        .limit(1)
    ).first()
    rows = [row] if successor is None else [row, successor]
    try:
        entries = freeze_current_boundaries(
            session, row.plan_revision_id, audio, tts, segments=rows, cast_refusal="warn"
        )
    except ValueError:
        # Stored markup of this block or its successor cannot be read; the previewed
        # boundary stands on its own, with no voice-change minimum.
        entries = {}
    entry = entries.get(row.id)
    if saved_markup and entry is not None:
        return max(0, int(entry["silence_after_ms"]))
    block = BoundaryBlock.from_row(row)
    pause = block_pause(
        block,
        boundary,
        before_marker=row.id in blocks_before_chapter_marker(session, row.plan_revision_id, [row]),
        audio=audio,
    )
    after = entries.get(successor.id) if successor is not None else None
    if entry is not None and after is not None and block.override is None:
        left, right = entry.get("voices"), after.get("voices")
        if left is not None and right is not None and left[1] != right[0]:
            pause = max(pause, _setting_ms(audio, "voice_change_silence_ms"))
    return pause


# What freezing or rendering the current cast refuses with; the cast freeze itself
# raises these for a block whose voice it cannot resolve.
_CAST_REFUSALS = (ValueError, AccessDenied, WorkspaceNotFound)


def _freeze_with_current_cast(
    session,
    revision_id: str,
    snapshot: dict[str, Any],
    tts: Mapping[str, Any],
    rows: Sequence[m.GenerationSegment] | None,
) -> None:
    """Freeze the cast into ``snapshot`` as a run start does, then the boundaries with it."""
    from .generation_cast_runtime import freeze_cast_snapshot
    from .generation_performance_snapshot import performance_runtime_settings

    snapshot["tts"] = deepcopy(dict(tts))
    freeze_cast_snapshot(
        session,
        revision_id,
        snapshot,
        performance_runtime_settings(snapshot),
        _freeze_segment_ids=None if rows is None else [row.id for row in rows],
    )
    freeze_boundaries(session, revision_id, snapshot, segments=rows)


def started_before_chapter_pauses(run_snapshot: Mapping[str, Any]) -> bool:
    """Whether a run is from before its pause lengths were resolved at assembly.

    Every run since has the chapter pauses among its audio settings, 0 included.
    """
    audio = run_snapshot.get("audio")
    return not (isinstance(audio, Mapping) and "chapter_silence_ms" in audio)


def boundaries_of_an_earlier_run(
    session, revision_id: str, run_snapshot: Mapping[str, Any]
) -> dict[str, dict[str, Any]] | None:
    """The pauses an assembly of a run from before that change was made with.

    They came from the settings the run started with, so audio finished then has
    them even where the project's settings had changed in between. A pause set
    by hand since is in the result. None for a later run.
    """
    if not started_before_chapter_pauses(run_snapshot):
        return None
    audio = run_snapshot.get("audio")
    return resolve_run_boundaries(
        session, revision_id, run_snapshot, audio if isinstance(audio, Mapping) else {}
    )


def resolve_run_boundaries(
    session,
    revision_id: str,
    run_snapshot: Mapping[str, Any],
    audio: Mapping[str, Any],
    *,
    segments: Iterable[m.GenerationSegment] | None = None,
    run_id: str | None = None,
) -> dict[str, dict[str, Any]]:
    """A run's ``speech_boundaries`` with every pause length from ``audio``.

    A run keeps from its start only the facts of each boundary: the boundary a
    block ends on, the text hash that guards it and, when they were resolved, the
    voices at its ends. Assembly, the export freshness check and the playlist with
    a run resolve the lengths from those facts, the block's own data and the
    current settings through the rules the run-start freeze uses, so a pause
    setting change reaches the re-assembly of an existing run and no take changes.

    A block the run did not freeze is read from its own markup with the run's
    frozen characters. In a run limited to selected blocks, markup that does not
    resolve leaves such a block markup-free (the run never read it). In a legacy run,
    which froze no boundaries, only a speaker absent from the run's characters does;
    any other markup error is raised, as the freeze would. Missing voices are
    rendered from the run's frozen cast only while the voice-change minimum is on.
    ``segments`` restricts the result to those rows; otherwise every non-removed
    block of the revision is read in one query. With ``run_id``, rendered voices are
    kept in process (``_cached_block_voices``), so the next check of that run does
    not render them again.
    """
    frozen_entries = run_snapshot.get("speech_boundaries")
    legacy_run = not isinstance(frozen_entries, Mapping)
    if legacy_run:
        frozen_entries = {}
    if _audiobook_record(session, revision_id) is None:
        return deepcopy(dict(frozen_entries))
    blocks = (
        [BoundaryBlock.from_row(row) for row in segments]
        if segments is not None
        else _revision_blocks(session, revision_id)
    )
    performance = run_snapshot.get("performance_snapshot")
    if not isinstance(performance, Mapping):
        performance = {}
    characters = performance.get("character_dictionary")
    # The parser expects a catalogue list; an empty list keeps the current cast out.
    characters = list(characters) if isinstance(characters, list) else []
    annotations = performance.get("annotations")
    if not isinstance(annotations, Mapping):
        annotations = {}
    review_ids: set[str] = set(performance.get("review_segment_ids") or ())
    voice_gap = _setting_ms(audio, "voice_change_silence_ms")
    before_marker = _before_marker_ids(session, revision_id, blocks, audio)
    render_snapshot = dict(run_snapshot)
    caches = _RenderCaches()
    earlier_run = started_before_chapter_pauses(run_snapshot)
    result: dict[str, dict[str, Any]] = {}
    voices: dict[str, list[str]] = {}
    for block in blocks:
        frozen = frozen_entries.get(block.id)
        known_voices = None
        if isinstance(frozen, Mapping):
            if earlier_run and block.pause_kind is None:
                # Up to 0.21.2, speech optimisation during a run took the pause
                # kind off the block. The run still has the length it stood for.
                block = replace(
                    block, stored_ms=int(frozen.get("silence_after_ms") or 0)
                )
            boundary = frozen.get("boundary_after")
            text_hash = frozen.get("text_hash")
            known_voices = frozen.get("voices")
        else:
            boundary, text_hash = None, None
            xml = _block_markup(block, annotations)
            if xml:
                try:
                    boundary, text_hash = _markup_boundary(
                        block, xml, characters, caches.parsed_markup
                    )
                except ValueError as error:
                    # A limited run never read this block, so markup it cannot
                    # resolve (a removed speaker, a stale plan) leaves it markup-free.
                    # A legacy run read every block: only a speaker absent from its
                    # characters is tolerated, as the playlist always did.
                    if legacy_run and not _unresolved_speaker(error):
                        raise
                    boundary, text_hash = None, None
        entry = _boundary_entry(
            block, boundary, text_hash, before_marker=before_marker, audio=audio
        )
        if isinstance(known_voices, list) and len(known_voices) == 2:
            voices[block.id] = entry["voices"] = [str(value) for value in known_voices]
        elif voice_gap and block.node_kind != "subtitle_cue":
            rendered = _cached_block_voices(
                run_id, render_snapshot, block, review_ids, caches
            )
            # None: its voices cannot be rendered from the run (text changed since,
            # which assembly refuses on its own), so no voice-change minimum here.
            if rendered is not None:
                voices[block.id] = entry["voices"] = rendered
        result[block.id] = entry
    if voice_gap:
        _raise_voice_changes(result, blocks, voices, voice_gap)
    return result


def assembly_pause(segment, snapshot: dict) -> int:
    entry = (snapshot.get("speech_boundaries") or {}).get(segment.id)
    if entry is None:
        return max(0, int(segment.silence_after_ms or 0))
    if entry.get("text_hash") is not None and entry["text_hash"] != content_hash(
        segment.optimized_text or segment.text
    ):
        raise ValueError("Speech text changed after assembly boundaries were frozen.")
    return max(0, int(entry["silence_after_ms"]))
