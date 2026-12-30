"""Immutable performance and semantic-context bindings for generation runs."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from ..cast.speech_input_contracts import MissingSpeechSelection, RootSpeechBinding
from ..db import models as m
from .speech_plan_context import (
    context_sizes,
    semantic_context_units,
    semantic_context_window,
)

if TYPE_CHECKING:
    from ..cast.generation_rendering import ParsedMarkupMemo


def performance_runtime_settings(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Use run-local alternate settings with the same precedence as synthesis."""
    settings = {**dict(snapshot.get("audio") or {}), **dict(snapshot.get("tts") or {})}
    override = snapshot.get("selected_segment_override") or {}
    from ..cast.generation_cast_runtime import filter_segment_tts_override

    settings.update(
        filter_segment_tts_override(
            snapshot.get("tts"), override.get("tts") if isinstance(override, dict) else None
        )
    )
    return settings


def performance_enabled(snapshot: Mapping[str, Any]) -> bool:
    """Whether an adopted performance plan directs this speech, and so settles its words."""
    return bool(performance_runtime_settings(dict(snapshot)).get("performance_enabled"))


def frozen_semantic_contexts(snapshot: dict[str, Any]) -> dict[str, dict[str, str]]:
    raw = snapshot.get("semantic_context_snapshot") or {}
    if not raw:
        return {}
    if raw.get("schema_version") != 1:
        raise ValueError("Unsupported semantic context snapshot. Start a new generation run.")
    targets = raw.get("targets")
    return semantic_context_window(
        raw.get("units") or [],
        dict(raw.get("settings") or {}),
        target_ids=None if targets is None else {str(value) for value in targets},
    )


def refuse_review_segments(
    session, snapshot: dict[str, Any], scope: Collection[str] | None
) -> None:
    """Refuse when ``scope`` includes a segment its speaker plan no longer fits.

    ``scope=None`` means every segment, so any segment needing review refuses.
    """
    review = (snapshot.get("performance_snapshot") or {}).get("review_segment_ids") or []
    if not review:
        return
    if scope is not None:
        wanted = set(scope)
        review = [segment_id for segment_id in review if segment_id in wanted]
        if not review:
            return
    # A block's number is its place in the revision this snapshot is for.
    numbered = select(m.GenerationSegment.id, m.GenerationSegment.ordinal).where(
        m.GenerationSegment.id.in_(review)
    )
    revision_id = snapshot.get("speech_plan_revision_id")
    if revision_id:
        numbered = numbered.where(m.GenerationSegment.plan_revision_id == revision_id)
    ordinals = dict(session.execute(numbered).all())
    named = sorted((ordinals.get(segment_id, 0), segment_id) for segment_id in review)
    # Blocks are numbered from 1, as the speaker plan panel lists them.
    listed = ", ".join(f"block {ordinal + 1} ({segment_id})" for ordinal, segment_id in named[:5])
    more = f" and {len(named) - 5} more" if len(named) > 5 else ""
    if len(named) == 1:
        changed, them = "1 block changed", "this block"
        fit = "fits its"
    else:
        changed, them = f"{len(named)} blocks changed", "these blocks"
        fit = "fit their"
    # Recast, workflow checks and voiceover regroup or repair share this
    # refusal but cannot leave a block out, so the advice names a run.
    raise ValueError(
        f"{changed} after the speaker plan was adopted and no longer {fit} "
        f"speaker markup: {listed}{more}. Review a new speaker plan; until then, "
        f"only a generation run that leaves {them} out can start."
    )


def freeze_generation_performance_snapshot(
    session,
    revision_id: str,
    snapshot: dict[str, Any],
    _service_config_cache=None,
    *,
    _settings_copy=None,
    cast_segment_ids: Collection[str] | None = None,
    _voice_reference_index: dict[str, list[dict[str, Any]]] | None = None,
    _missing_selection: MissingSpeechSelection | None = None,
    _root_binding: RootSpeechBinding | None = None,
    _carried_snapshot: dict[str, Any] | None = None,
    _freeze_segment_ids: Collection[str] | None = None,
    _cast_freeze_segment_ids: Collection[str] | None = None,
    _parsed_markup: ParsedMarkupMemo | None = None,
    _plan_signature: str | None = None,
    refuse_review: bool = False,
    review_scope: Collection[str] | None = None,
) -> bool:
    """Bind a new run to current adoption and immutable semantic source text.

    Resume/retry consumes the existing run snapshot rather than reselecting it.
    The text is stored once, not repeated for every context window in a book.

    ``cast_segment_ids`` names the segments whose cast voices must resolve; the
    cast is still frozen for every segment. ``_freeze_segment_ids`` limits the
    cast, performance and semantic context freezes to those segments and names
    them in the scope each per-block map carries: a listing page's readers take
    one row at a time, and each freeze is then restricted to what the page can
    read (a boundary pause also reads a row's successor, which the page's
    boundary snapshot asks for separately). ``_cast_freeze_segment_ids`` limits
    the cast freeze alone, and is what a start that renders some blocks passes:
    its pause map reads every block's adopted markup from the performance
    snapshot and timing repair reads every block's context, so those two stay
    whole and the stored performance snapshot is narrowed afterwards by
    ``narrow_performance_snapshot``. The two cannot be combined: one narrows
    every per-block freeze, and the other keeps two of them whole even when it
    cuts the cast.
    ``_parsed_markup`` is passed to the cast freeze (see
    ``build_render_parts``). ``_plan_signature`` is the revision's signature
    read by the caller in this transaction; the speaker plan's fit check uses
    it instead of reading it again, and reads its own when it is absent.

    ``refuse_review`` refuses, before the cast freeze, when a segment that
    needs a new speaker plan review is in ``review_scope`` (``None`` meaning
    every segment). ``freeze_speech_snapshot`` always sets it, so a run start,
    a recast, workflow preflight and voiceover regroup or repair all refuse;
    the audio identity pass freezes without it.
    """
    if _service_config_cache is None:
        _service_config_cache = {}
    if _freeze_segment_ids is not None and _cast_freeze_segment_ids is not None:
        raise ValueError("A freeze cannot narrow the cast alone and every per-block map at once.")
    settings = performance_runtime_settings(snapshot)
    mode = str(settings.get("tts_context_mode") or "off")
    if mode not in {"off", "before", "both"}:
        raise ValueError("tts_context_mode must be off, before, or both.")
    snapshot.pop("performance_snapshot", None)
    snapshot.pop("semantic_context_snapshot", None)
    snapshot.pop("generation_control_snapshot", None)
    scope = None if _freeze_segment_ids is None else list(_freeze_segment_ids)
    if settings.get("performance_enabled"):
        from .performance_plans import freeze_performance_snapshot

        freeze_performance_snapshot(
            session,
            revision_id,
            snapshot,
            block_ids=scope,
            base_signature=_plan_signature,
        )
    elif settings.get("casting_enabled"):
        from ..db.models import PerformancePlan
        from .performance_plans import freeze_performance_snapshot

        if session.scalar(
            select(PerformancePlan.id).where(
                PerformancePlan.plan_revision_id == revision_id,
                PerformancePlan.status == "adopted",
            )
        ):
            freeze_performance_snapshot(
                session,
                revision_id,
                snapshot,
                block_ids=scope,
                base_signature=_plan_signature,
            )
    if refuse_review:
        refuse_review_segments(session, snapshot, review_scope)
    has_block_voice = (
        session.scalar(
            select(m.GenerationSegment.id)
            .where(
                m.GenerationSegment.plan_revision_id == revision_id,
                m.GenerationSegment.removed.is_(False),
                (
                    m.GenerationSegment.voice_id.is_not(None)
                    | m.GenerationSegment.voice.is_not(None)
                ),
            )
            .limit(1)
        )
        is not None
    )
    from ..cast.project_segment_speech import (
        SegmentSpeechReferenceIndex,
        has_selected_voice_override,
        uses_segment_speech_references,
    )

    segment_references = None
    if uses_segment_speech_references(settings):
        session_id = session.scalar(
            select(m.GenerationPlan.session_id)
            .join(m.GenerationPlanRevision, m.GenerationPlanRevision.plan_id == m.GenerationPlan.id)
            .where(m.GenerationPlanRevision.id == revision_id)
        )
        if session_id is None:
            raise ValueError("The speech plan is unavailable.")
        segment_references = SegmentSpeechReferenceIndex(session).for_revision(
            session_id, revision_id
        )
        has_block_voice = has_block_voice or bool(segment_references)
    if (
        settings.get("performance_enabled")
        or settings.get("casting_enabled")
        or has_block_voice
        or has_selected_voice_override(snapshot)
        or _carried_snapshot is not None
    ):
        from ..cast.generation_cast_runtime import freeze_cast_snapshot

        freeze_cast_snapshot(
            session,
            revision_id,
            snapshot,
            settings,
            _service_config_cache,
            _settings_copy=_settings_copy,
            validate_segment_ids=cast_segment_ids,
            _voice_reference_index=_voice_reference_index,
            _segment_references=segment_references,
            _missing_selection=_missing_selection,
            _root_binding=_root_binding,
            _carried_snapshot=_carried_snapshot,
            _freeze_segment_ids=(
                _freeze_segment_ids if _freeze_segment_ids is not None else _cast_freeze_segment_ids
            ),
            _parsed_markup=_parsed_markup,
        )
    if mode != "off":
        context_settings = {
            key: settings[key]
            for key in (
                "tts_context_mode",
                "performance_context_before",
                "performance_context_after",
                "performance_context_max_chars",
            )
            if key in settings
        }
        semantic_context_window([], context_settings)
        if scope is None:
            units = semantic_context_units(session, revision_id)
        else:
            before, after = context_sizes(context_settings)
            units = semantic_context_units(
                session, revision_id, around=scope, before=before, after=after
            )
        snapshot["semantic_context_snapshot"] = {
            "schema_version": 1,
            "plan_revision_id": revision_id,
            "settings": context_settings,
            "units": units,
            # A scoped snapshot names its targets, so a neighbour it holds only
            # as context gets no window of its own.
            **({"targets": sorted(scope)} if scope is not None else {}),
        }
    return (
        bool(settings.get("performance_enabled") or settings.get("casting_enabled"))
        or mode != "off"
    )


def segment_performance_settings(
    settings: dict[str, Any],
    snapshot: dict[str, Any],
    segment_id: str,
    text: str,
    *,
    contexts: dict[str, dict[str, str]],
    _service_config_cache=None,
) -> dict[str, Any]:
    """Supply request-only metadata without changing spoken or alignment text.

    ``contexts`` are the semantic context windows for every block the caller
    asks about, from one ``frozen_semantic_contexts`` call. They are required
    because a default that built them here rebuilt every block's windows per
    call, three times found in a loop (the job, the boundary freeze and the
    language pass).
    """
    from copy import deepcopy

    from ..cast.generation_cast_runtime import apply_segment_voice

    result = apply_segment_voice(
        settings,
        snapshot,
        segment_id,
        _service_config_cache=_service_config_cache,
    )
    result.pop("_performance", None)
    result.pop("_semantic_context", None)
    if bool(settings.get("performance_enabled")) and text.strip():
        # A blank block is silent to the plan judge and holds no snapshot entry.
        from .performance_plans import performance_for_segment

        annotation = performance_for_segment(snapshot, segment_id, text)
        if annotation is not None:
            result["_performance"] = deepcopy(annotation)
    if str(settings.get("tts_context_mode") or "off") != "off":
        frozen = snapshot.get("semantic_context_snapshot") or {}
        targets = frozen.get("targets")
        if targets is not None and segment_id not in {str(value) for value in targets}:
            raise RuntimeError(
                "The generation segment is outside the frozen scope of this "
                "semantic context snapshot."
            )
        lookup = contexts
        if segment_id in lookup:
            result["_semantic_context"] = dict(lookup[segment_id])
    return result
