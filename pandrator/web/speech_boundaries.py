"""Freeze the effective audiobook pause alongside the accepted speech structure."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Collection, Iterable, Mapping
from copy import deepcopy
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select

from pandrator.logic.speech_markup import ParsedSpeechMarkup
from pandrator.logic.speech_performance import content_hash

from . import models as m
from .generation_cast_runtime import remapped_markup
from .generation_controls import get_generation_controls
from .settings_policy import stable_hash

if TYPE_CHECKING:
    from .generation_rendering import ParsedMarkupMemo

logger = logging.getLogger(__name__)


# Raise when remapped_markup or effective_speech_boundary would give another
# boundary for the same markup, block, text and characters.
BOUNDARY_RULES_VERSION = 1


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


def boundary_pause(boundary: str | None, stored_ms: int, audio: dict) -> int:
    if boundary == "continuation":
        return 0
    if boundary == "dialogue_turn":
        return max(0, int(audio.get("sentence_silence_ms", 250)))
    if boundary in {"paragraph", "scene", "chapter"}:
        return max(0, int(audio.get("paragraph_silence_ms", 700)))
    return max(0, int(stored_ms or 0))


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
    """Freeze every given block's pause into ``snapshot["speech_boundaries"]``.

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
    revision = session.get(m.GenerationPlanRevision, revision_id)
    plan = session.get(m.GenerationPlan, revision.plan_id) if revision else None
    record = session.get(m.SessionRecord, plan.session_id) if plan else None
    if record is None or record.workflow_kind != "audiobook":
        return
    frozen = snapshot.get("performance_snapshot") or {}
    characters = (
        frozen["character_dictionary"]
        if "character_dictionary" in frozen
        else get_generation_controls(session, record.id)["characters"]
    )
    annotations = frozen.get("annotations") or {}
    review_ids = set(frozen.get("review_segment_ids") or ())
    # A review block has no frozen entry, so its own markup is read; like the
    # cast freeze, read it with the current characters, loaded once if needed.
    current_characters: list[dict] | None = None
    result = {}
    voices = {}
    # One catalogue for this freeze; cast spans would otherwise each rebuild it.
    service_config_cache: dict = {}
    # Built on the first row that needs voices, once for the whole freeze.
    contexts: dict[str, dict[str, str]] = {}
    contexts_built = False
    memo = _parsed_markup if _parsed_markup is not None else {}
    validated_controls: dict[str, tuple[object, Any]] = {}
    voice_gap = int((snapshot.get("audio") or {}).get("voice_change_silence_ms") or 0)
    strict_wanted = None if strict_ids is None else set(strict_ids)
    # The key map covers the rows this freeze parsed or reused, and an earlier
    # run's maps are only read when a caller hands them over.
    known_keys, known_boundaries = _known if _known is not None else ({}, {})
    keys: dict[str, str] = {}
    characters_key = stable_hash(characters)
    current_characters_key = ""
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
    for row in rows:
        strict = strict_wanted is None or row.id in strict_wanted
        text = row.optimized_text or row.text
        entry = annotations.get(row.id) or {}
        xml = (entry.get("annotation") or {}).get("_speech_xml") or (
            row.speech_plan_json or {}
        ).get("speech_xml")
        boundary = None
        if xml:
            markup_characters = characters
            markup_key = characters_key
            if row.id in review_ids:
                if current_characters is None:
                    current_characters = list(
                        get_generation_controls(session, record.id)["characters"]
                    )
                    current_characters_key = stable_hash(current_characters)
                markup_characters = current_characters
                markup_key = current_characters_key
            key = boundary_key(xml, row.id, text, markup_key)
            earlier = None
            if (
                _known is not None
                and not strict
                and not voice_gap
                and known_keys.get(row.id) == key
            ):
                earlier = known_boundaries.get(row.id)
            if isinstance(earlier, Mapping):
                # The boundary this run would parse is the earlier run's: the
                # pause below is still this run's own.
                boundary = earlier.get("boundary_after")
                keys[row.id] = key
            else:
                try:
                    parsed = remapped_markup(
                        xml, row.id, text, markup_characters, _parsed_markup=memo,
                    )
                except ValueError:
                    if strict:
                        raise
                    # Its own markup cannot be read: frozen as if it had none, so
                    # its pause kind or stored pause decides, never a refusal.
                    boundary = None
                else:
                    boundary = effective_speech_boundary(parsed)
                    keys[row.id] = key
        speech_plan = row.speech_plan_json or {}
        explicit = speech_plan.get("silence_override_ms")
        pause = boundary_pause(boundary, row.silence_after_ms, snapshot.get("audio") or {})
        if boundary is None and speech_plan.get("pause_kind") in {
            "clause",
            "sentence",
            "paragraph",
        }:
            key = f"{speech_plan['pause_kind']}_silence_ms"
            pause = max(0, int((snapshot.get("audio") or {}).get(key, row.silence_after_ms)))
        if explicit is not None:
            pause = max(0, int(explicit))
        if voice_gap and row.node_kind != "subtitle_cue":
            from .generation_cast_runtime import segment_render_parts
            from .generation_performance_snapshot import (
                frozen_semantic_contexts,
                performance_runtime_settings,
                segment_performance_settings,
            )

            settings = performance_runtime_settings(snapshot)
            if row.voice:
                settings["voice"] = settings["speaker"] = row.voice
            if row.language:
                settings["language"] = row.language
            if row.id in review_ids:
                # Its speaker plan entry no longer fits and is not frozen; only
                # its voices matter here, and those come from the cast freeze.
                settings["performance_enabled"] = False
            try:
                if (
                    not contexts_built
                    and str(settings.get("tts_context_mode") or "off") != "off"
                ):
                    # Every row would otherwise rebuild every block's windows.
                    contexts = frozen_semantic_contexts(snapshot)
                    contexts_built = True
                settings = segment_performance_settings(
                    settings, snapshot, row.id, text,
                    contexts=contexts,
                    _service_config_cache=service_config_cache,
                )
                parts = segment_render_parts(
                    settings, snapshot, row.id, text,
                    _service_config_cache=service_config_cache,
                    # The snapshot is shared by every row and only read here,
                    # as in the identity pass.
                    _read_only_controls=True,
                    _validated_controls=validated_controls,
                    _parsed_markup=memo,
                )
            except ValueError:
                if strict:
                    raise
                # No voices entry, so no voice-change gap is judged on either
                # side of this block.
                pass
            else:
                voices[row.id] = (parts[0]["voice_key"], parts[-1]["voice_key"])
        result[row.id] = {
            "text_hash": content_hash(text) if xml else None,
            "boundary_after": boundary,
            "silence_after_ms": pause,
        }
    for left, right in zip(rows, rows[1:], strict=False):
        if (left.speech_plan_json or {}).get("silence_override_ms") is not None:
            continue
        if left.id in voices and right.id in voices and voices[left.id][1] != voices[right.id][0]:
            result[left.id]["silence_after_ms"] = max(
                result[left.id]["silence_after_ms"], voice_gap
            )
    snapshot["speech_boundaries"] = result
    if store_keys:
        snapshot["speech_boundary_keys"] = keys
    else:
        snapshot.pop("speech_boundary_keys", None)


def boundaries_cover_revision(session, revision_id: str, boundaries: dict) -> bool:
    """Whether every active block of the revision has a frozen entry."""
    active = set(
        session.scalars(
            select(m.GenerationSegment.id).where(
                m.GenerationSegment.plan_revision_id == revision_id,
                m.GenerationSegment.removed.is_(False),
            )
        )
    )
    return active.issubset(boundaries)


def refreeze_snapshot(snapshot: dict) -> dict:
    """A run snapshot copy for re-freezing without the current cast.

    The run's own ``character_dictionary`` is kept, or an empty catalogue is
    supplied, exactly as the selected-run block list does: a re-freeze must
    never read a cast that has changed since the run was made.
    """
    clean = deepcopy(snapshot)
    clean.pop("speech_boundaries", None)
    performance = clean.get("performance_snapshot")
    performance = dict(performance) if isinstance(performance, Mapping) else {}
    if not isinstance(performance.get("character_dictionary"), list):
        performance["character_dictionary"] = []
    clean["performance_snapshot"] = performance
    return clean


def run_speech_boundaries(session, run: m.GenerationRun) -> dict:
    """The pauses an assembly of ``run`` puts, block by block.

    A run started before every block's pause was kept (0.15.0 and 0.15.1)
    stored a map that leaves out the blocks it kept. That map is repaired here,
    where it is read, and is never written back: the run's snapshot is frozen.
    """
    stored = run.settings_snapshot_json or {}
    if "speech_boundaries" not in stored:
        # Long-standing behaviour for a run frozen before boundary maps: read
        # every block strictly, as that start did.
        legacy = deepcopy(dict(stored))
        freeze_boundaries(session, run.plan_revision_id, legacy)
        return deepcopy(legacy.get("speech_boundaries") or {})
    boundaries = stored.get("speech_boundaries") or {}
    if boundaries_cover_revision(session, run.plan_revision_id, boundaries):
        return deepcopy(boundaries)
    repaired = refreeze_snapshot(dict(stored))
    try:
        # Every row lenient: a block whose markup or voices no longer resolve
        # falls back to its pause kind or stored pause, as assembly did before.
        freeze_boundaries(
            session, run.plan_revision_id, repaired, strict_ids=(),
        )
    except ValueError:
        logger.warning(
            "Generation run %s keeps a partial pause map that cannot be "
            "re-frozen; its stored pauses are used.",
            run.id,
        )
        return deepcopy(boundaries)
    return deepcopy(repaired.get("speech_boundaries") or {})


def assembly_pause(segment, snapshot: dict) -> int:
    entry = (snapshot.get("speech_boundaries") or {}).get(segment.id)
    if entry is None:
        return max(0, int(segment.silence_after_ms or 0))
    if entry.get("text_hash") is not None and entry["text_hash"] != content_hash(
        segment.optimized_text or segment.text
    ):
        raise ValueError("Speech text changed after assembly boundaries were frozen.")
    return max(0, int(entry["silence_after_ms"]))
