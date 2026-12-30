"""Prepare, select and review speech plans without starting speech synthesis."""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import LargeBinary, case, func, literal, select
from sqlalchemy import cast as sql_cast

from pandrator.logic.speech_performance import copy_record

from ..cast import plan_blocks
from ..cast.speech_input_contracts import (
    PROJECT_SPEECH_BINDING_KEY,
    PROJECT_SPEECH_INPUT_KEY,
    MissingSpeechSelection,
)
from ..cast.speech_inputs import speech_input_adapter
from ..db import models as m
from ..settings.settings_policy import RevisionConflict, adapt_runtime_settings, stable_hash
from ..sounds.sound_project_revisions import activate_speech_revision
from ..sources.source_management import ACTIVE_JOB, DISPATCH_MODELS, assert_session_idle
from .generation_performance_snapshot import (
    freeze_generation_performance_snapshot,
    frozen_semantic_contexts,
    performance_runtime_settings,
    segment_performance_settings,
)
from .performance_plans import narrow_performance_snapshot, refuse_missing_speaker_plan
from .speech_plan_context import (
    SIGNATURE_FIELDS,
    plan_signature,
    signature_matches,
)
from .speech_plan_state import plan_is_reviewed

if TYPE_CHECKING:
    from ..cast.generation_rendering import ParsedMarkupMemo


def _wording_cannot_be_rewritten(
    snapshot: Mapping[str, Any], rows: Collection[m.GenerationSegment]
) -> bool:
    """Whether a model may not rewrite this plan's words while they are spoken.

    Speech markup points at exact words, and a cast was worked out from them. A run
    with a model set to rewrite them would stop instead.
    """

    text = adapt_runtime_settings("text", dict(snapshot.get("text") or {}))
    if not text.get("llm_tts_optimization"):
        return False
    cast_analysis = (snapshot.get("tts") or {}).get("casting_enabled") and str(
        text.get("llm_tts_annotation_mode") or "off"
    ) != "off"
    return bool(cast_analysis) or any(
        (row.speech_plan_json or {}).get("speech_xml") for row in rows
    )


def freeze_speech_snapshot(
    session,
    revision_id: str,
    snapshot: dict[str, Any],
    *,
    preserve_words: bool = False,
    guard_revision: bool = False,
    allow_without_speaker_plan: bool = False,
    segment_ids: Collection[str] | None = None,
    cast_segment_ids: Collection[str] | None = None,
    _missing_narrator_selection: MissingSpeechSelection | None = None,
    _missing_audible_selection: MissingSpeechSelection | None = None,
    _carried_cast_snapshot: dict[str, Any] | None = None,
    _parsed_markup: ParsedMarkupMemo | None = None,
    _known_boundaries: tuple[Mapping[str, Any], Mapping[str, Any]] | None = None,
    _plan_signature: str | None = None,
) -> None:
    """Freeze plan metadata and language bindings for all or selected segments.

    ``segment_ids=None`` validates every active segment; an explicit collection
    restricts the language-binding records to those requested for synthesis and
    makes them the only blocks whose boundaries may refuse the freeze.
    ``segment_ids`` also decides which blocks keep a cast entry and an adopted
    annotation: a run that renders some of the book freezes the cast for those
    blocks and stores their annotations, and both maps name them as their
    scope. That narrowing happens only when ``segment_ids`` is given, the run
    has no voice-change pause (its gap compares the voices of neighbours, and a
    kept block's voices come from its cast entry), and the requested blocks are
    fewer than the active ones. The pause map, the context units and the
    selection guards stay whole: assembly reads every block's pause and timing
    repair every block's context.
    ``cast_segment_ids`` restricts cast resolution while retaining whole-plan metadata.
    A segment in ``segment_ids`` (every segment when ``None``) that its adopted
    speaker plan no longer fits refuses the freeze, naming the block.
    With casting on, a revision that lost its lineage's speaker plan refuses the
    freeze unless it was acknowledged (``allow_without_speaker_plan`` for the
    request that acknowledges it).
    ``preserve_words`` freezes the wording for a run that repeats exact words
    from an existing run or settings source. ``guard_revision`` is for a start that
    names the revision: the run is refused if the plan is edited before it begins,
    and an unedited plan's wording stays open.
    ``_parsed_markup`` is shared with the cast freeze and the boundary freeze,
    so a block's markup is parsed once for both; without one each freeze keeps
    its own memo.
    ``_known_boundaries`` is an earlier run's key map and pause map, which lets
    the pause map take a boundary it already found for a block whose markup is
    unchanged; ``_plan_signature`` is the revision's signature read by the
    caller in this transaction, used for the snapshot's own signature and for
    the speaker plan's fit check instead of reading it again here.
    """
    parsed_markup = _parsed_markup if _parsed_markup is not None else {}
    revision = session.get(m.GenerationPlanRevision, revision_id)
    if revision is not None and (revision.operation_json or {}).get("draft"):
        raise RevisionConflict(
            "Adopt this resegmentation draft with a topology restore before generation."
        )
    if revision is not None and not allow_without_speaker_plan:
        # One refusal for every path that synthesises from this revision.
        refuse_missing_speaker_plan(session, revision_id, performance_runtime_settings(snapshot))
    tts = snapshot.get("tts") or {}
    from ..cast.generation_rendering import is_strict_single_voice
    from ..cast.project_tts_settings import bind_project_tts_reference

    root_eligible = (
        speech_input_adapter(tts)[0] == "audio_cpp"
        or PROJECT_SPEECH_INPUT_KEY in tts
        or PROJECT_SPEECH_BINDING_KEY in tts
    )
    plan = None
    # One binding per distinct input in this freeze. Within one freeze
    # ``bind_project_tts_reference`` is a function of the settings it is given
    # and of whether it may capture: it reads the project's saved reference and
    # checks access in the same session, and a missing selection is prepared
    # once per selector by the speech preparation and returned again
    # afterwards. An exception is not stored, and every caller gets its own
    # copy, so nothing it keeps can change a later binding.
    bound_roots: dict[tuple[str, bool], dict[str, Any]] = {}

    def bind_root(current, settings, allow_capture):
        nonlocal plan
        if plan is None and revision is not None:
            plan = current.get(m.GenerationPlan, revision.plan_id)
        if plan is None:
            raise ValueError("The speech plan is unavailable.")
        key = (stable_hash(settings), allow_capture)
        remembered = bound_roots.get(key)
        if remembered is not None:
            return copy_record(remembered)
        local = {"tts": settings}
        bind_project_tts_reference(
            current,
            plan.session_id,
            local,
            _missing_selection=_missing_audible_selection if allow_capture else None,
            _resolve_missing_managed=not allow_capture,
        )
        bound = local["tts"]
        bound_roots[key] = copy_record(bound)
        return bound

    defer_root = (
        root_eligible and _missing_audible_selection is not None and not is_strict_single_voice(tts)
    )
    if not defer_root and revision is not None and root_eligible:
        plan = session.get(m.GenerationPlan, revision.plan_id)
        if plan is None:
            raise ValueError("The speech plan is unavailable.")
        bind_project_tts_reference(
            session,
            plan.session_id,
            snapshot,
            _missing_selection=_missing_narrator_selection,
        )
    # The revision's active rows, read once: the requested ones keep their
    # ordinal order, and the whole list is the pause map's.
    active_rows = list(
        session.scalars(
            select(m.GenerationSegment)
            .where(
                m.GenerationSegment.plan_revision_id == revision_id,
                m.GenerationSegment.removed.is_(False),
            )
            .order_by(m.GenerationSegment.ordinal)
        )
    )
    if segment_ids is None:
        segments = active_rows
    else:
        wanted = set(segment_ids)
        segments = [row for row in active_rows if row.id in wanted]
    requested_ids = [row.id for row in segments]
    # A run of some blocks narrows the per-block freezes it stores. A voice
    # change pause keeps the whole freeze, and a start that names every block
    # is a start of every block.
    narrowed = (
        segment_ids is not None
        and not int((snapshot.get("audio") or {}).get("voice_change_silence_ms") or 0)
        and len(segments) < len(active_rows)
    )
    freeze_generation_performance_snapshot(
        session,
        revision_id,
        snapshot,
        cast_segment_ids=cast_segment_ids,
        _cast_freeze_segment_ids=requested_ids if narrowed else None,
        _missing_selection=_missing_audible_selection,
        _root_binding=bind_root if defer_root else None,
        _carried_snapshot=_carried_cast_snapshot,
        refuse_review=True,
        review_scope=segment_ids,
        _parsed_markup=parsed_markup,
        _plan_signature=_plan_signature,
    )
    if defer_root and not snapshot.get("generation_control_snapshot"):
        snapshot["tts"] = bind_root(session, tts, True)
    from .speech_boundaries import freeze_boundaries

    # The map covers the whole book so that assembly gives a kept block the
    # pause the run's settings give it, and pairs voice changes between real
    # neighbours. A block outside the run is frozen leniently, so its stale
    # markup or unresolved voices cannot refuse the start.
    freeze_boundaries(
        session,
        revision_id,
        snapshot,
        segments=active_rows,
        strict_ids=None if segment_ids is None else segment_ids,
        _parsed_markup=parsed_markup,
        store_keys=True,
        _known=_known_boundaries,
    )
    if narrowed:
        # Cut after the pause map, which reads every block's adopted markup.
        narrow_performance_snapshot(snapshot, requested_ids)
    frozen = revision is not None and (
        preserve_words
        or plan_is_reviewed(session, revision)
        or _wording_cannot_be_rewritten(snapshot, active_rows)
    )
    if revision is not None and (frozen or guard_revision):
        snapshot["speech_plan_signature"] = (
            _plan_signature if _plan_signature is not None else plan_signature(session, revision_id)
        )
    if frozen:
        snapshot["speech_plan_frozen"] = True
        snapshot["text"] = {
            **dict(snapshot.get("text") or {}),
            "llm_tts_optimization": False,
            "use_existing_speech_plans": True,
        }
    if revision is not None:
        effective_tts = performance_runtime_settings(snapshot)
        selected_override: Any = snapshot.get("selected_segment_override") or {}
        selected_tts_override_raw = (
            selected_override.get("tts") if isinstance(selected_override, dict) else None
        )
        selected_tts_override: dict[str, Any] = (
            cast(dict[str, Any], selected_tts_override_raw)
            if isinstance(selected_tts_override_raw, dict)
            else {}
        )
        alternate_language = str(
            selected_tts_override.get("language")
            or selected_tts_override.get("target_language")
            or ""
        ).strip()
        from pandrator.logic.tts_language_preflight import validate_tts_language

        records: dict[tuple[str, str, str, str], dict[str, Any]] = {}
        bindings: dict[str, dict[str, Any]] = {}
        service_config_cache: dict = {}
        # Every block's windows are built here once. Built per block, a start
        # of every block cost the square of the book.
        contexts = (
            frozen_semantic_contexts(snapshot)
            if str(effective_tts.get("tts_context_mode") or "off") != "off"
            else {}
        )
        for segment in segments:
            segment_text = segment.optimized_text or segment.text
            segment_settings = segment_performance_settings(
                effective_tts,
                snapshot,
                segment.id,
                segment_text,
                contexts=contexts,
                _service_config_cache=service_config_cache,
            )
            segment_language = str(segment.language or "").strip()
            if not alternate_language and segment_language.lower() not in {
                "",
                "auto",
                "und",
                "unknown",
            }:
                segment_settings.update(
                    language=segment_language,
                    target_language=segment_language,
                )
            validation = validate_tts_language(
                segment_settings,
                _service_config_cache=service_config_cache,
            )
            support = validation["language_support"]
            if isinstance(support, dict):
                provider_id = str(support.get("provider_id") or "")
                model_id = str(support.get("model_id") or "")
                language = str(validation["language"])
                operation = str(support.get("operation") or "tts")
                identity = (provider_id, model_id, language, operation)
                if identity not in records:
                    records[identity] = {
                        "provider_id": provider_id,
                        "model_id": model_id,
                        "language": language,
                        "operation": operation,
                        "decision": validation["decision"],
                        "native_language": validation["native_language"],
                        "language_support": support,
                    }
                record_key = stable_hash(list(identity))
                bindings[str(segment.id)] = {
                    "record_key": record_key,
                    "provider_id": provider_id,
                    "model_id": model_id,
                    "language": language,
                    "operation": operation,
                    "decision": validation["decision"],
                    "unresolved_model": False,
                }
            else:
                bindings[str(segment.id)] = {
                    "language": str(validation["language"]),
                    "operation": "tts",
                    "decision": "unverified",
                    "unresolved_model": True,
                }
        snapshot["tts_language_snapshot"] = {
            "schema_version": 1,
            "records": list(records.values()),
            "bindings": bindings,
        }


# A content edit is made on the plan's active revision. This is the refusal for
# one made on another revision, or from a view of one.
HISTORICAL_PLAN_MESSAGE = (
    "Select this historical speech plan before editing it; its saved content was not changed."
)
# A block the caller read is no longer what it would write: its counter moved,
# or the revision the caller views lists a successor in its place.
SEGMENT_CHANGED_MESSAGE = "The generation segment changed in another client."
SEGMENTS_CHANGED_MESSAGE = (
    "One or more generation segments changed in another client; no replacements were applied."
)


def segment_edit_fork_source(
    session, segments: dict[str, Any], updates: list[dict[str, Any]]
) -> tuple[m.GenerationPlan, m.GenerationPlanRevision] | None:
    """Decide whether editorial changes require a copy, without writing one."""
    with session.no_autoflush:
        editorial = set[str](SIGNATURE_FIELDS) - {"ordinal"}
        editorial.update({"speech_plan", "source_segment_ids", "speech_block_provenance"})
        edited = [
            segments[str(item["id"])] for item in updates if editorial.intersection(item["changes"])
        ]
        if not edited:
            return None
        revision_ids = {item.plan_revision_id for item in edited}
        revisions = {value: session.get(m.GenerationPlanRevision, value) for value in revision_ids}
        frozen = []
        for revision in revisions.values():
            if revision is None:
                continue
            approved = session.get(m.SpeechPlanReview, revision.id) is not None
            plan = session.get(m.GenerationPlan, revision.plan_id)
            if plan.active_revision_id != revision.id:
                raise RevisionConflict(HISTORICAL_PLAN_MESSAGE)
            latest = session.scalar(
                select(m.GenerationPlanRevision.id)
                .where(m.GenerationPlanRevision.plan_id == plan.id)
                .order_by(m.GenerationPlanRevision.revision_number.desc())
                .limit(1)
            )
            used = (
                session.scalar(
                    select(m.GenerationRun.id)
                    .where(m.GenerationRun.plan_revision_id == revision.id)
                    .limit(1)
                )
                is not None
            )
            if approved or used or latest != revision.id:
                frozen.append((plan, revision))
        if not frozen:
            return None
        if len({segment.plan_revision_id for segment in segments.values()}) != 1:
            raise ValueError("Edit one speech-plan revision at a time.")
        return frozen[0]


def prepare_segment_edit_targets(
    service, session, segments: dict[str, Any], updates: list[dict[str, Any]]
) -> dict[str, Any]:
    """Copy reviewed/historical prepared plans before editorial content changes."""
    source = segment_edit_fork_source(session, segments, updates)
    if source is None:
        return segments
    plan, revision = source
    from .generation_edit_audio import inherit_edit_copy_audio

    inherit_edit_copy_audio(session, revision.id)
    result = service.revise_topology_in_session(
        session,
        plan.session_id,
        revision.id,
        {
            "action": "restore",
            "target_revision_id": revision.id,
            "reason": "edit_copy",
        },
    )
    target_revision_id = result["plan_revision_id"]
    return {
        old: plan_blocks.block_in_revision(session, target_revision_id, result["lineage"][old][0])
        for old in segments
    }


def selected_text(services, session_id: str) -> dict[str, Any] | None:
    resolved = services.workflows.generation_input(session_id)
    return dict(resolved) if resolved else None


def planning_settings(
    services, session_id: str, *, final_optimization: bool = False
) -> dict[str, Any]:
    from ..jobs.workflow_inputs import workflow_transformations

    resolved, _ = services.workspace_settings.resolve(session_id)
    settings = {}
    for section in ("text", "subtitles", "tts", "audio", "rvc", "output"):
        settings.update(adapt_runtime_settings(section, dict(resolved.get(section) or {})))
    with services.database.snapshot_session() as session:
        transformations = workflow_transformations(
            session, session_id, session.get(m.OutcomePlan, session_id), services.database
        )
    for key in ("llm_tts_optimization", "llm_tts_document_optimization"):
        settings[key] = bool(transformations.get(key))
    # Preparation is deterministic. Optional LLM speech rewriting must have
    # produced the selected text revision BEFORE this review boundary.
    settings["llm_tts_optimization"] = bool(
        final_optimization and settings.get("llm_tts_optimization")
    )
    settings["_prepared_for_review"] = True
    return settings


def speech_plan_status(services, session_id: str, *, summary: bool = False) -> dict[str, Any]:
    source = selected_text(services, session_id)
    from ..repair.repair_batches import grouped_revision_history

    history = grouped_revision_history(
        services.database,
        session_id,
        limit=100,
        include_audio_reuse=not summary,
        include_undo_eligibility=not summary,
    )
    # An all-rejected batch is an operation, not an additional selectable plan.
    # Explicitly selected internal checkpoints remain in the grouped result.
    seen: set[str] = set()
    selectable = []
    for item in history["items"]:
        batch = item.get("repair_batch")
        if batch and not batch["applied_count"] and item["id"] == batch["base_revision_id"]:
            continue
        if item["id"] not in seen:
            selectable.append(item)
            seen.add(item["id"])
    history["items"] = selectable
    resolved, _ = services.workspace_settings.resolve(session_id, ["tts"])
    settings = adapt_runtime_settings("tts", dict(resolved.get("tts") or {}))
    with services.database.session() as session:
        record = session.get(m.SessionRecord, session_id)
        if record is None:
            raise KeyError(session_id)
        reviews = {
            row.revision_id: row
            for row in session.scalars(
                select(m.SpeechPlanReview).where(
                    m.SpeechPlanReview.revision_id.in_([r["id"] for r in history["items"]])
                )
            )
        }
        active = (
            session.get(m.GenerationPlanRevision, history["active_revision_id"])
            if history["active_revision_id"]
            else None
        )
        signature = plan_signature(session, active.id) if active else None
        source_artifact = session.get(m.Artifact, source["artifact_id"]) if source else None
        item_ids = [row["id"] for row in history["items"]]
        settings_by_revision = (
            {
                revision_id: settings_json or {}
                for revision_id, settings_json in session.execute(
                    select(
                        m.GenerationPlanRevision.id,
                        m.GenerationPlanRevision.settings_json,
                    ).where(m.GenerationPlanRevision.id.in_(item_ids))
                )
            }
            if item_ids
            else {}
        )
        from .speech_plan_source import (
            TIMING_ONLY_WARNING,
            plan_source_compatibility,
            signature_reader,
        )

        # Reading the source's signatures costs a passage build, so it happens
        # only when a revision's exact identity does not already decide.
        current_signatures = signature_reader(session, source_artifact)
        compatibility = plan_source_compatibility(
            active.settings_json if active else {}, source_artifact, current_signatures
        )
        selected_matches = bool(active and source_artifact and compatibility != "incompatible")
        items = []
        for item in history["items"]:
            review = reviews.get(item["id"])
            reviewed = bool(
                review
                and (
                    item["id"] != history["active_revision_id"]
                    or signature_matches(session, item["id"], review.content_hash, live=signature)
                )
            )
            item_compatibility = plan_source_compatibility(
                settings_by_revision.get(item["id"], {}),
                source_artifact,
                current_signatures,
            )
            items.append(
                {
                    **item,
                    "reviewed": reviewed,
                    "reviewed_at": review.reviewed_at.isoformat()
                    if reviewed and review is not None
                    else None,
                    "compatible": bool(source_artifact and item_compatibility != "incompatible"),
                    "source_compatibility": item_compatibility,
                }
            )
        blocked = None
        try:
            assert_session_idle(session, session_id)
        except RevisionConflict as error:
            blocked = str(error)
        generation_blocked = None
        try:
            # Synthesis consumes a frozen plan. An external edit of upstream
            # text does not mutate that plan and must not disable a new run.
            assert_session_idle(session, session_id, include_editing_dispatches=False)
        except RevisionConflict as error:
            generation_blocked = str(error)
        blocks = m.generation_blocks_table
        revision_blocks = m.generation_revision_blocks_table
        block_text = func.coalesce(func.nullif(blocks.c.optimized_text, ""), blocks.c.text)
        # SQLite's length() stops at a NUL character, so a text holding one is
        # measured in Python, as every block was before.
        has_nul = func.instr(sql_cast(block_text, LargeBinary), literal(b"\x00")) > 0
        block_rows = revision_blocks.join(blocks, revision_blocks.c.block_id == blocks.c.id)
        active_block = (
            revision_blocks.c.revision_id == (active.id if active else ""),
            revision_blocks.c.removed.is_(False),
        )
        longest_without_nul, texts_with_nul = session.execute(
            select(
                func.max(case((has_nul, None), else_=func.length(block_text))),
                func.count().filter(has_nul),
            )
            .select_from(block_rows)
            .where(*active_block)
        ).one()
        longest = int(longest_without_nul or 0)
        if texts_with_nul:
            # Not one read snapshot with the count: an edit in between can
            # leave this empty.
            longest = max(
                longest,
                max(
                    (
                        len(text or "")
                        for text in session.scalars(
                            select(block_text).select_from(block_rows).where(*active_block, has_nul)
                        )
                    ),
                    default=0,
                ),
            )
        limit = (
            int(settings.get("speech_block_max_chars") or 220)
            if record.workflow_kind == "voiceover"
            else 0
        )
        warning = None
        blocking = False
        if active and compatibility == "incompatible":
            warning = "This plan was prepared from a different text version. Select matching text or prepare a new plan."
            blocking = True
        elif limit and longest > limit:
            ordinal = session.scalar(
                select(revision_blocks.c.ordinal)
                .select_from(block_rows)
                .where(*active_block, func.length(block_text) == longest)
                .order_by(revision_blocks.c.ordinal)
                .limit(1)
            )
            which = "A passage" if ordinal is None else f"Passage {ordinal + 1}"
            # Speaking it works; numbers written out make a passage longer than its text.
            warning = (
                f"{which} has {longest} characters, more than the {limit} set for this "
                "project. It can be spoken as it is, or split on the Audio page."
            )
        elif active and compatibility == "timing_only":
            warning = TIMING_ONLY_WARNING
        return {
            **history,
            "items": items,
            "session_id": session_id,
            "session_revision": record.revision,
            "current_input": source,
            "selected_revision_id": history["active_revision_id"],
            "latest_revision_id": items[0]["id"] if items else None,
            "content_signature": signature,
            "source_compatibility": compatibility,
            "can_prepare": bool(source_artifact and source_artifact.kind in {"srt", "json"}),
            # A timing-only change keeps its audio; only its fit is stale.
            "can_generate": bool(selected_matches and not generation_blocked and not blocking),
            "generation_blocked_reason": generation_blocked,
            "blocked_reason": blocked,
            "warning": warning,
        }


def preparation_guard(session, session_id: str) -> str:
    choices = [
        tuple(row)
        for row in session.execute(
            select(
                m.SessionStageSelection.stage_key,
                m.SessionStageSelection.artifact_id,
                m.SessionStageSelection.revision,
            ).where(m.SessionStageSelection.session_id == session_id)
        )
    ]
    sources = [
        tuple(row)
        for row in session.execute(
            select(
                m.SessionSource.source_asset_id,
                m.SessionSource.role,
                m.SessionSource.is_current,
                m.SessionSource.revision,
            ).where(m.SessionSource.session_id == session_id)
        )
    ]
    settings = [
        tuple(row)
        for row in session.execute(
            select(m.SessionSetting.section, m.SessionSetting.revision).where(
                m.SessionSetting.session_id == session_id
            )
        )
    ]
    artifacts = [
        tuple(row)
        for row in session.execute(
            select(
                m.Artifact.id,
                m.Artifact.state,
                m.Artifact.content_hash,
                m.Artifact.updated_at,
            ).where(m.Artifact.session_id == session_id)
        )
    ]
    return stable_hash(
        [
            sorted(choices, key=str),
            sorted(sources, key=str),
            sorted(settings, key=str),
            sorted(artifacts, key=str),
        ]
    )


def prepare_speech_plan_data(
    services,
    session_id: str,
    source_artifact_id: str,
    *,
    frozen_settings: dict[str, Any] | None = None,
    expected_guard: str | None = None,
) -> dict[str, Any]:
    """Resolve settings and compute blocks before taking the database write lock."""
    from ..artifacts.artifacts import sha256_file

    settings = (
        dict(frozen_settings)
        if frozen_settings is not None
        else planning_settings(services, session_id)
    )
    with services.database.session() as session:
        guard = preparation_guard(session, session_id)
    if expected_guard is not None and guard != expected_guard:
        raise RevisionConflict(
            "The selected text or settings changed before preparation. Refresh and try again."
        )
    current = selected_text(services, session_id)
    if not current or current["artifact_id"] != source_artifact_id:
        raise RevisionConflict(
            "The selected text changed. Review its version before preparing a plan."
        )
    source, path = services.workflow_handlers.files.resolve_input(source_artifact_id)
    if source.session_id != session_id:
        raise ValueError("The planning input must belong to this session.")
    if path.stat().st_size > 64 * 1024 * 1024:
        raise ValueError("This planning input exceeds the 64 MiB safety limit.")
    if expected_guard is not None:
        if sha256_file(path) != source.content_hash:
            raise RevisionConflict(
                "The selected text file changed after it was registered. Import it again."
            )
    settings["_source_content_hash"] = source.content_hash
    language = services.workflow_handlers._generation_language(session_id, source, settings)
    settings.update(language=language, target_language=language)
    revision_id = (source.metadata_json or {}).get("revision_id")
    if path.suffix.lower() == ".srt":
        records, revision_id, _ = services.workflow_handlers._subtitle_generation_records(
            source, path, settings, language
        )
    elif path.suffix.lower() == ".json":
        records = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(records, list) or any(not isinstance(row, dict) for row in records):
            raise ValueError("Prepared speech text must contain an array of speech units.")
    else:
        raise ValueError(
            "Prepare the document text first, or register the SRT/VTT as timed subtitles."
        )
    if not records or len(records) > 100_000:
        raise ValueError("A speech plan must contain between 1 and 100,000 speech units.")
    if expected_guard is not None:
        if sha256_file(path) != source.content_hash:
            raise RevisionConflict(
                "The selected text file changed during preparation. Import it again."
            )
        with services.database.session() as session:
            if preparation_guard(session, session_id) != expected_guard:
                raise RevisionConflict(
                    "The selected text or settings changed during preparation. Refresh and try again."
                )
    return {
        "guard": guard,
        "records": records,
        "settings": settings,
        "source_artifact_id": source.id,
        "source_revision_id": revision_id,
    }


def prepare_speech_plan(
    services,
    session,
    session_id: str,
    *,
    expected_revision: int,
    expected_plan_revision_id: str | None,
    prepared: dict[str, Any],
    owning_job_id: str | None = None,
) -> dict[str, Any]:
    record = session.get(m.SessionRecord, session_id)
    if record is None:
        raise KeyError(session_id)
    if (
        record.revision != expected_revision
        or preparation_guard(session, session_id) != prepared["guard"]
    ):
        raise RevisionConflict(
            "The selected text or settings changed during preparation. Refresh and try again."
        )
    if owning_job_id is None:
        assert_session_idle(session, session_id)
    else:
        _assert_only_preparation_job_active(session, session_id, owning_job_id)
    plan = session.scalar(select(m.GenerationPlan).where(m.GenerationPlan.session_id == session_id))
    if (plan.active_revision_id if plan else None) != expected_plan_revision_id:
        raise RevisionConflict("The selected speech plan changed. Refresh before rebuilding it.")
    new_id, segment_ids = services.workflow_handlers._store_generation_plan(
        session_id,
        prepared["records"],
        settings=prepared["settings"],
        source_revision_id=prepared["source_revision_id"],
        source_artifact_id=prepared["source_artifact_id"],
        db_session=session,
        force_new=True,
    )
    audio_reuse = {
        "reused_audio_count": 0,
        "new_audio_needed_count": len(segment_ids),
        "revisions_checked": 0,
        "reused_from_older_revisions": 0,
        "reason_counts": ({"source_revision_unavailable": len(segment_ids)} if segment_ids else {}),
    }
    from .plan_revision_operations import not_carried_counts

    operation = session.scalar(
        select(m.GenerationPlanRevision.operation_json).where(m.GenerationPlanRevision.id == new_id)
    )
    not_carried = not_carried_counts(operation)
    if expected_plan_revision_id is not None:
        from .speech_plan_audio_reuse import inherit_rebuilt_plan_audio

        snapshot, _snapshot_hash = services.workspace_settings.resolve_in_session(
            session, session_id
        )
        audio_reuse = inherit_rebuilt_plan_audio(
            session,
            expected_plan_revision_id,
            new_id,
            snapshot,
        )
    return {
        "session_id": session_id,
        "selected_revision_id": new_id,
        "segment_count": len(segment_ids),
        "content_signature": plan_signature(session, new_id),
        "synthesis_started": False,
        "audio_reuse": audio_reuse,
        **({"not_carried": not_carried} if not_carried else {}),
    }


def _assert_only_preparation_job_active(session, session_id: str, owning_job_id: str) -> None:
    """Allow the committing worker itself while preserving all other idle fences."""
    owner = session.get(m.Job, owning_job_id)
    if (
        owner is None
        or owner.session_id != session_id
        or owner.kind != "speech.prepare"
        or owner.status != "running"
    ):
        raise RevisionConflict("The owning speech preparation job is no longer running.")
    if session.scalar(
        select(m.Job.id)
        .where(
            m.Job.session_id == session_id,
            m.Job.id != owning_job_id,
            m.Job.status.in_(ACTIVE_JOB),
        )
        .limit(1)
    ):
        raise RevisionConflict("Stop or cancel active session work before changing its sources.")
    if session.scalar(
        select(m.GenerationRun.id)
        .where(
            m.GenerationRun.session_id == session_id,
            m.GenerationRun.status.in_({"queued", "running", "pausing", "cancel_requested"}),
        )
        .limit(1)
    ):
        raise RevisionConflict("Stop or cancel audio generation before changing its sources.")
    for model in DISPATCH_MODELS:
        if session.scalar(
            select(model.id)
            .where(
                model.session_id == session_id,
                model.status.not_in(m.FINAL_DISPATCH_RUN_STATUSES),
            )
            .limit(1)
        ):
            raise RevisionConflict(
                "Finish or cancel the session's open editing dispatch before changing its sources."
            )


def select_speech_plan(
    session, session_id: str, *, revision_id: str, expected_plan_revision_id: str | None
) -> dict[str, Any]:
    assert_session_idle(session, session_id)
    plan = session.scalar(select(m.GenerationPlan).where(m.GenerationPlan.session_id == session_id))
    revision = session.get(m.GenerationPlanRevision, revision_id)
    if plan is None or revision is None or revision.plan_id != plan.id:
        raise KeyError(revision_id)
    if plan.active_revision_id != expected_plan_revision_id:
        raise RevisionConflict(
            "The selected plan changed. Refresh before selecting another revision."
        )
    if (revision.operation_json or {}).get("draft"):
        raise RevisionConflict(
            "Adopt this resegmentation draft with a topology restore so its source revision is checked."
        )
    activate_speech_revision(session, plan, revision.id)
    return {
        "session_id": session_id,
        "selected_revision_id": revision.id,
        "revision_number": revision.revision_number,
        "content_signature": plan_signature(session, revision.id),
        "created_revision": False,
    }


def review_speech_plan(
    session, session_id: str, *, revision_id: str, content_signature: str
) -> dict[str, Any]:
    plan = session.scalar(select(m.GenerationPlan).where(m.GenerationPlan.session_id == session_id))
    if plan is None or plan.active_revision_id != revision_id:
        raise RevisionConflict("Review applies only to the currently selected speech plan.")
    actual = plan_signature(session, revision_id)
    if actual != content_signature:
        raise RevisionConflict(
            "The speech plan changed while it was being reviewed. Inspect the new content first."
        )
    review = session.get(m.SpeechPlanReview, revision_id)
    if review is None:
        review = m.SpeechPlanReview(revision_id=revision_id, content_hash=actual)
        session.add(review)
    review.content_hash = actual
    review.reviewed_at = m.utcnow()
    session.flush()
    return {
        "session_id": session_id,
        "selected_revision_id": revision_id,
        "reviewed": True,
        "content_signature": actual,
        "reviewed_at": review.reviewed_at.isoformat(),
    }
