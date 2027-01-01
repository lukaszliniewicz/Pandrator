"""Read-only cast impact and literal, whole-block scoped recast preparation.

Only active recordings and their executor lineage are read. Historical intent
comes from the executor snapshot, never from today's character ledger.
"""

from __future__ import annotations

from collections.abc import Callable, Hashable
from copy import deepcopy
from functools import partial
from typing import Any

from sqlalchemy import func, select

from pandrator.logic.speech_markup import parse_speech_markup

from ..access.contracts import AccessDenied, WorkspaceNotFound
from ..cast import plan_blocks
from ..cast.generation_cast_runtime import (
    _VOICE_IDENTITY_KEYS,
    _binding_key,
    apply_resolved_binding,
    cast_resolution_key,
    cast_snapshot_version,
    freeze_cast_snapshot,
    lookup_cast_resolution,
    resolve_binding,
    resolve_project_cast_binding,
    segment_cast_snapshot,
    segment_voice_binding,
    validate_retained_cast_resolution,
)
from ..cast.generation_control_schemas import VoiceBinding
from ..cast.generation_controls import get_generation_controls, resolve_cast_voice
from ..cast.generation_rendering import is_strict_single_voice
from ..cast.generation_speech_inputs import retained_generation_input
from ..cast.speech_input_contracts import (
    PROJECT_SPEECH_BINDING_KEY,
    PROJECT_SPEECH_INPUT_KEY,
    PROJECT_SPEECH_SELECTOR_KEY,
    PROJECT_SPEECH_SOURCE_KEY,
)
from ..db import models as m
from ..http.abandoned_requests import raise_if_abandoned
from ..jobs.job_reconciliation import GENERATION_JOB_TERMINAL_STATUS
from ..plans.generation_audio_identity import (
    IDENTITY_KEY,
    AudioIdentityContext,
    plan_audio_identities,
    same_voice_reference,
    source_cast_reference_hashes,
)
from ..plans.generation_performance_snapshot import performance_runtime_settings
from ..plans.pronunciation_marks import MARK_KEY as PRONUNCIATION_MARK_KEY
from ..plans.speech_plan_audio_reuse import take_words_match
from ..plans.speech_plan_workspace import freeze_speech_snapshot
from ..settings.settings_policy import RevisionConflict, stable_hash
from .generation_selection import _resolve_takes, collect_row_state
from .generation_start_preparation import snapshot_guard

_BASE_KEYS = ("voice", "speaker", *_VOICE_IDENTITY_KEYS)
_CATEGORIES = ("male", "female", "androgynous", "unspecified")
_ASSIGNMENT_ERRORS = (ValueError, AccessDenied, WorkspaceNotFound)


class _PassMemo:
    """Cast fingerprints one ``prepare_recast`` call already computed, by their inputs.

    Many segments share a few cast assignments, so each distinct one is worked
    out once. A memo lives for one call, made by one actor whose database reads
    come from one snapshot session.

    Unlike the per-check memos in ``generation_cast_runtime``, which never
    remember a failure, this one remembers a failure (``ValueError``,
    ``AccessDenied``, ``WorkspaceNotFound``) and raises it again for every
    segment that shares the assignment. Anything an assignment reads from
    outside the database, such as host credentials for a designed voice, is
    taken as fixed for the call too, so one assignment gets one answer
    throughout a preview.
    """

    def __init__(self) -> None:
        self._remembered: dict[Hashable, tuple[bool, Any]] = {}

    def __call__(self, key: Hashable, compute: Callable[[], str]) -> str:
        remembered = self._remembered.get(key)
        if remembered is None:
            try:
                value = compute()
            except _ASSIGNMENT_ERRORS as error:
                self._remembered[key] = (False, error)
                raise
            self._remembered[key] = (True, value)
            return value
        succeeded, value = remembered
        if not succeeded:
            raise value.with_traceback(None)
        return value


def collect_recast_job_guard(session, session_id: str, revision_id: str) -> list[list[str]]:
    """Light admission guard, including failed runs with a live worker job."""
    return [
        list(row)
        for row in session.execute(
            select(m.Job.id, m.Job.status, m.GenerationRun.id)
            .join(
                m.GenerationRun,
                (m.GenerationRun.job_id == m.Job.id)
                | (m.Job.payload_json["generation_run_id"].as_string() == m.GenerationRun.id),
            )
            .where(
                m.Job.session_id == session_id,
                m.Job.kind == "generation.run",
                m.Job.status.not_in(sorted(GENERATION_JOB_TERMINAL_STATUS)),
                m.GenerationRun.session_id == session_id,
                m.GenerationRun.plan_revision_id == revision_id,
            )
            .distinct()
            .order_by(m.Job.id, m.GenerationRun.id)
        )
    ]


def _load(session, model, ids):
    result = {}
    ids = sorted(set(ids))
    for offset in range(0, len(ids), 500):
        for row in session.scalars(select(model).where(model.id.in_(ids[offset : offset + 500]))):
            result[row.id] = row
    return result


def copied_evidence_context(session, session_id, takes):
    """Owner and arrival-revision segments for copied takes' provenance reads.

    Copied audio's provenance names the revision its block arrived in, which
    later revisions may still list; read the block there.
    """
    owner = session.execute(
        select(m.Project.workspace_id, m.Project.id, m.SessionRecord.id)
        .join(m.SessionRecord, m.SessionRecord.project_id == m.Project.id)
        .where(m.SessionRecord.id == session_id)
    ).one_or_none()
    arrived: dict[str, list[str]] = {}
    for block_id, revision_id in plan_blocks.first_revisions(
        session, {take.generation_segment_id for take in takes}
    ).items():
        arrived.setdefault(revision_id, []).append(block_id)
    segments = {}
    for revision_id, identifiers in arrived.items():
        for offset in range(0, len(identifiers), 500):
            for segment in session.scalars(
                select(m.GenerationSegment)
                .join(
                    m.GenerationPlanRevision,
                    m.GenerationPlanRevision.id == m.GenerationSegment.plan_revision_id,
                )
                .join(m.GenerationPlan, m.GenerationPlan.id == m.GenerationPlanRevision.plan_id)
                .where(
                    m.GenerationSegment.id.in_(identifiers[offset : offset + 500]),
                    m.GenerationSegment.plan_revision_id == revision_id,
                    m.GenerationPlan.session_id == session_id,
                )
            ):
                segments[segment.id] = segment
    return owner, segments


def _recorded_snapshots(session, session_id, recorded):
    """Find the actual executor, including copied-take ancestry, in bounded batches."""
    takes = _load(session, m.AudioTake, [take["id"] for take in recorded.values()])
    frontier = list(takes.values())
    while frontier:
        parents = [take.parent_take_id for take in frontier if take.parent_take_id not in takes]
        frontier = list(_load(session, m.AudioTake, [value for value in parents if value]).values())
        takes.update({take.id: take for take in frontier})
    artifacts = _load(
        session, m.Artifact, [take.artifact_id for take in takes.values() if take.artifact_id]
    )
    executor_ids = {}
    for take in takes.values():
        artifact = artifacts.get(take.artifact_id)
        metadata = (artifact.metadata_json or {}) if artifact else {}
        executor_ids[take.id] = metadata.get("generation_task_run_id") or take.generation_run_id
    runs = _load(session, m.GenerationRun, [value for value in executor_ids.values() if value])
    frontier = list(runs.values())
    while frontier:
        parents = [
            run.source_generation_run_id
            for run in frontier
            if run.source_generation_run_id not in runs
        ]
        frontier = list(
            _load(session, m.GenerationRun, [value for value in parents if value]).values()
        )
        runs.update({run.id: run for run in frontier})
    copied_candidates = [
        take
        for take in takes.values()
        if take.generation_run_id is None
        and take.artifact_id in artifacts
        and isinstance(artifacts[take.artifact_id].metadata_json, dict)
        and "copied_speech_provenance" in artifacts[take.artifact_id].metadata_json
    ]
    copied_segments = {}
    copied_wrappers = {}
    owner = None
    if copied_candidates:
        owner, copied_segments = copied_evidence_context(session, session_id, copied_candidates)
    result = {}
    for segment_id, selected in recorded.items():
        take = takes.get(selected["id"])
        seen = set()
        while take and take.id not in seen:
            seen.add(take.id)
            run = runs.get(executor_ids.get(take.id))
            seen_runs = set()
            while run and run.id not in seen_runs and run.session_id == session_id:
                seen_runs.add(run.id)
                snapshot = run.settings_snapshot_json or {}
                frozen = snapshot.get("generation_control_snapshot") or {}
                entries = frozen.get("segments") or {}
                entry_id = segment_id if segment_id in entries else take.generation_segment_id
                entry = entries.get(entry_id)
                if entry and cast_snapshot_version(frozen) in {1, 2}:
                    artifact = artifacts.get(take.artifact_id)
                    identity = (
                        (artifact.metadata_json or {}).get(IDENTITY_KEY) if artifact else None
                    )
                    result[segment_id] = (snapshot, entry, run.id, entry_id, identity)
                    break
                run = runs.get(run.source_generation_run_id)
            if segment_id in result:
                break
            artifact = artifacts.get(take.artifact_id)
            if (
                take.generation_run_id is None
                and artifact is not None
                and isinstance(artifact.metadata_json, dict)
                and "copied_speech_provenance" in artifact.metadata_json
            ):
                copied = _copied_recording(
                    take,
                    artifact,
                    owner,
                    copied_segments.get(take.generation_segment_id),
                    copied_wrappers,
                )
                if copied is not None:
                    result[segment_id] = copied
                    break
            take = takes.get(take.parent_take_id)
    return result


def copied_recording_entry(take, artifact, owner, segment, wrappers):
    """Validate one copied take's provenance entry against its plan revision.

    Shared by recast impact and audiobook assembly, which both need the same
    owned, finite evidence: no secret, no unowned artifact, no forged text.
    Returns ``(snapshot, entry)`` or None when the evidence does not stand.
    """
    if (
        artifact is None
        or take.generation_run_id is not None
        or artifact.kind != "audio"
        or artifact.role != "generation_take"
        or artifact.state != "current"
    ):
        return None
    from ..cast.recorded_speech_contracts import (
        PROVENANCE_KEY,
        validate_recorded_snapshot,
        validate_speech_provenance,
    )

    metadata = artifact.metadata_json
    if not isinstance(metadata, dict) or PROVENANCE_KEY not in metadata:
        return None
    if owner is None or (artifact.workspace_id, artifact.project_id, artifact.session_id) != tuple(
        owner
    ):
        return None
    try:
        if artifact.id not in wrappers:
            try:
                provenance = metadata[PROVENANCE_KEY]
                if type(provenance) is dict and provenance.get("version") == 2:
                    wrappers[artifact.id] = validate_speech_provenance(
                        provenance, allow_saved_selections=True
                    )
                else:
                    wrappers[artifact.id] = validate_speech_provenance(provenance)
            except (ValueError, TypeError, KeyError):
                wrappers[artifact.id] = None
        wrapper = wrappers[artifact.id]
        if wrapper is None:
            return None
        identifier = take.generation_segment_id
        snapshot = wrapper["segments"].get(identifier)
        if segment is None:
            return None
        snapshot = validate_recorded_snapshot(
            snapshot,
            segment_id=identifier,
            revision_id=segment.plan_revision_id,
            text=segment.optimized_text or segment.text,
            allow_saved_selections=wrapper["version"] == 2,
        )
        frozen = snapshot["generation_control_snapshot"]
        if frozen is None:
            return None
        return snapshot, frozen["segments"][identifier]
    except (ValueError, TypeError, KeyError):
        return None


def _copied_recording(take, artifact, owner, segment, wrappers):
    """Use owned finite jobless evidence only; it never replaces an actual executor."""
    copied = copied_recording_entry(take, artifact, owner, segment, wrappers)
    if copied is None:
        return None
    snapshot, entry = copied
    identifier = take.generation_segment_id
    token = "copied-speech:" + stable_hash([artifact.id, identifier])
    identity = (
        artifact.metadata_json.get(IDENTITY_KEY)
        if isinstance(artifact.metadata_json, dict)
        else None
    )
    return (snapshot, entry, token, identifier, identity)


def _selectors(controls, segments):
    result = {"narrator": "Narrator"}
    result.update(
        {
            f"character:{item['id']}": item.get("display_name") or item["id"]
            for item in controls["characters"]
        }
    )
    result.update(
        {f"category:{category}": category.capitalize() + " dialogue" for category in _CATEGORIES}
    )
    sources = set((controls.get("cast") or {}).get("source_speakers") or {})
    sources.update(segment.speaker for segment in segments if segment.speaker)
    result.update({f"source:{label}": label for label in sorted(sources)})
    return result


def _scopes(segment, entry, controls, validated=None):
    """Return literal speaker scopes and selectors whose effective cast reaches them.

    ``validated`` is ``resolve_cast_voice``'s memo for ``controls``, which the
    caller does not change while it holds the memo.
    """
    text = segment.optimized_text or segment.text
    xml = entry.get("speech_xml")
    if xml:
        spans = parse_speech_markup(
            xml,
            expected_segment_id=segment.id,
            expected_text=text,
            characters=controls["characters"],
        ).spans
    else:
        spans = [None]
    result = []
    for span in spans:
        if span is not None and not any(character.isalnum() for character in span.text):
            continue
        narrator = bool(span and span.narrator)
        speaker = span.speaker_id if span and not narrator else None
        source = (
            segment.speaker
            if not narrator and (not xml or span and span.dialogue and not speaker)
            else None
        )
        dialogue = bool(span.dialogue if span and not narrator else source)
        raw_category = span.voice_category if span and not narrator else "unspecified"
        category = raw_category
        if speaker and category == "unspecified":
            category = next(
                (
                    item.get("voice_category") or category
                    for item in controls["characters"]
                    if item["id"] == speaker
                ),
                category,
            )
        scope = (
            f"character:{speaker}"
            if speaker
            else f"source:{source}"
            if source
            else f"category:{category}"
            if dialogue
            else "narrator"
        )
        resolution = resolve_cast_voice(
            controls,
            speaker_id=speaker,
            source_speaker=source,
            dialogue=dialogue,
            voice_category=category,
            span_voice=span.voice if span else None,
            _validated=validated,
        )
        keys = {scope}
        if resolution["source"] == "category":
            keys.add(f"category:{category}")
        elif dialogue and resolution["source"] in {"narrator", "inherited"}:
            keys.add(f"category:{category}")
        if resolution["source"] in {"narrator", "inherited"}:
            keys.add("narrator")
        if resolution["source"] == "source_speaker" and source:
            keys.add(f"source:{source}")
        overridden = bool(entry.get("voice_binding") or resolution["source"] == "span")
        result.append(
            {
                "scope": scope,
                "keys": keys,
                "speaker": speaker,
                "source": source,
                "dialogue": dialogue,
                "category": raw_category,
                "binding": resolution["binding"],
                "slot_key": resolution["slot_key"],
                "overridden": overridden,
            }
        )
    return result


def _effective(
    session,
    context,
    binding,
    base,
    *,
    frozen=None,
    slot_key=None,
    session_id=None,
    as_live=False,
):
    """Fingerprint one effective voice; ``as_live`` words a run's own copy as the
    library voice it was captured from, or gives "" when it has no such record."""
    resolved = None
    if binding:
        version = cast_snapshot_version(frozen) if frozen is not None else 2
        resolved = lookup_cast_resolution(frozen, binding, slot_key) if frozen is not None else None
        if resolved is None:
            if frozen is not None and version == 2:
                raise ValueError("The recorded cast assignment is absent from its run snapshot.")
            if frozen is None and session_id is not None:
                resolved = resolve_project_cast_binding(
                    session,
                    session_id,
                    binding,
                    base,
                    slot_key,
                    context._service_config_cache,
                    _proofs=context._retained_proofs,
                    _registry=context._registry,
                )
            if resolved is None:
                resolved = resolve_binding(
                    session,
                    binding,
                    base,
                    context._service_config_cache,
                    context._registry,
                    workspace_id=context.workspace_id,
                )
        if PROJECT_SPEECH_INPUT_KEY in resolved or PROJECT_SPEECH_BINDING_KEY in resolved:
            if session_id is None:
                raise ValueError("The recorded cast reference has no project owner.")
            resolved = validate_retained_cast_resolution(
                session,
                session_id,
                binding,
                base,
                resolved,
                context._service_config_cache,
                _proofs=context._retained_proofs,
                _registry=context._registry,
            )
        key = cast_resolution_key(binding, slot_key, schema_version=version)
        settings = apply_resolved_binding(
            binding,
            base,
            {key: resolved},
            slot_key=slot_key,
            schema_version=version,
            _service_config_cache=context._service_config_cache,
        )
    else:
        settings = base
    voice = str(settings.get("voice") or settings.get("speaker") or "")
    retained = retained_generation_input(settings)
    if as_live:
        captured_from = source_cast_reference_hashes(settings)
        if captured_from is None:
            return ""
        references = captured_from
    elif retained is not None:
        references = [retained.pin["content_hash"]] if retained.pin else []
    elif resolved is not None and "_recast_reference_fingerprint" in resolved:
        references = resolved["_recast_reference_fingerprint"]
    else:
        # The inventory is request-lazy; legacy recast must explicitly load it.
        context._ensure_voice_references()
        refs = list(context.voices.get(voice.strip().casefold().removesuffix(".wav"), []))
        managed = settings.get("_cast_voice_id")
        if managed:
            refs.extend(context.voices.get(str(managed).casefold(), []))
        references = sorted({stable_hash(ref) for ref in refs})
    # Provider/model/delivery changes are deliberately excluded from cast impact.
    return stable_hash(
        {
            "voice": voice,
            "provider_voice": settings.get("elevenlabs_voice_id"),
            "description": (binding or {}).get("voice_description"),
            "inline_reference": [
                settings.get(key)
                for key in (
                    "audio_cpp_voice_ref",
                    "audio_cpp_voice_ref_hash",
                    "audio_cpp_reference_text",
                )
            ],
            "references": references,
        }
    )


def _assignment_for_scope(controls, scope, validated=None):
    return resolve_cast_voice(
        controls,
        speaker_id=scope["speaker"],
        source_speaker=scope["source"],
        dialogue=scope["dialogue"],
        voice_category=scope["category"],
        _validated=validated,
    )


def _base_binding(base):
    if base.get("_cast_voice_id"):
        return {"voice_id": base["_cast_voice_id"]}
    voice = base.get("voice") or base.get("speaker")
    if not voice:
        raise ValueError(
            "The recorded fallback voice cannot be represented safely for this speaker."
        )
    return {"voice": voice}


def _patch_scope(controls, scope, binding):
    cast = controls.setdefault("cast", {})
    key = scope["scope"]
    if key == "narrator":
        cast["narrator"] = deepcopy(binding)
    else:
        prefix, identifier = key.split(":", 1)
        field = {"character": "characters", "category": "categories", "source": "source_speakers"}[
            prefix
        ]
        cast.setdefault(field, {})[identifier] = deepcopy(binding)


def _retained_fallback_resolution(base, binding):
    """Represent an owned recorded narrator as an explicit scoped fallback."""
    retained = retained_generation_input(base)
    if retained is None:
        return None
    return {
        **VoiceBinding.model_validate(binding).model_dump(mode="json"),
        "voice": retained.binding["voice"],
        PROJECT_SPEECH_INPUT_KEY: retained.pin,
        PROJECT_SPEECH_BINDING_KEY: retained.binding,
        PROJECT_SPEECH_SELECTOR_KEY: _binding_key(binding),
        "_recast_reference_fingerprint": [retained.pin["content_hash"]] if retained.pin else [],
    }


def _kept_with_other_words(session, segments: list[Any], artifact_ids: dict[str, str]) -> int:
    """How many of these blocks' recordings were made from other words than they have now.

    ``generation_summary`` counts the same in SQL. An old recording that kept no
    record of its words counts only where an edit marked its block as changed.
    """

    held = [segment for segment in segments if segment.id in artifact_ids]
    if not held:
        return 0
    field = m.Artifact.metadata_json
    wanted: tuple[str, ...] = ("synthesized_text", "source_text", "llm_model")
    metadata: dict[str, dict[str, Any]] = {}
    ids = sorted({artifact_ids[segment.id] for segment in held})
    for offset in range(0, len(ids), 500):
        for row in session.execute(
            select(
                m.Artifact.id,
                *(func.json_extract(field, f"$.{name}") for name in wanted),
                func.json_type(field, f"$.{PRONUNCIATION_MARK_KEY}"),
            ).where(m.Artifact.id.in_(ids[offset : offset + 500]))
        ):
            values: dict[str, Any] = dict(zip(wanted, row[1:-1], strict=True))
            # Only whether there is a mark counts here, not what it names.
            values[PRONUNCIATION_MARK_KEY] = [] if row[-1] == "array" else None
            metadata[row[0]] = values
    count = 0
    for segment in held:
        same = take_words_match(metadata.get(artifact_ids[segment.id]), segment)
        count += int(same is False or (same is None and segment.status == "stale"))
    return count


def prepare_recast(
    database,
    settings_service,
    session_id: str,
    *,
    selector_keys: list[str] | None = None,
    speech_plan_revision_id: str | None = None,
    force: bool = False,
    include_missing: bool = False,
) -> dict[str, Any]:
    """Compile current settings and scoped assignments without persisting anything."""
    with database.snapshot_session() as session:
        raw, resolved_hash = settings_service.resolve_in_session(session, session_id)
        raw = deepcopy(raw)
        snapshot = deepcopy(raw)
        controls = get_generation_controls(session, session_id)
        plan = session.scalar(
            select(m.GenerationPlan).where(m.GenerationPlan.session_id == session_id)
        )
        revision_id = speech_plan_revision_id or (plan.active_revision_id if plan else None)
        revision = session.get(m.GenerationPlanRevision, revision_id) if revision_id else None
        if (
            plan is None
            or revision is None
            or revision.plan_id != plan.id
            or plan.active_revision_id != revision_id
        ):
            raise RevisionConflict(
                "Select the current speech plan before recasting its recordings."
            )
        revision_id = revision.id
        row_state = collect_row_state(session, revision_id)
        active_job_guard = collect_recast_job_guard(session, session_id, revision_id)
        _, _, recorded = _resolve_takes(row_state)
        segments = list(
            session.scalars(
                select(m.GenerationSegment)
                .where(
                    m.GenerationSegment.plan_revision_id == revision_id,
                    m.GenerationSegment.removed.is_(False),
                )
                .order_by(m.GenerationSegment.ordinal)
            )
        )
        labels = _selectors(controls, segments)
        if selector_keys is not None and (
            not isinstance(selector_keys, list)
            or any(not isinstance(key, str) or key not in labels for key in selector_keys)
        ):
            raise ValueError(
                "A recast selector does not belong to this session's current speech plan."
            )
        selected = set(selector_keys or [])
        blocked = None
        current_settings = performance_runtime_settings(snapshot)
        if is_strict_single_voice(current_settings) or not current_settings.get("casting_enabled"):
            blocked = "Enable multiple voices before recasting individual speakers."
        if row_state["active_runs"] or active_job_guard:
            blocked = "Finish or cancel the active generation run before recasting."
        guard = snapshot_guard(session, session_id, revision_id)
        snapshot["speech_plan_revision_id"] = revision_id
        freeze_error = None
        if not blocked:
            try:
                freeze_speech_snapshot(
                    session, revision_id, snapshot, preserve_words=True, cast_segment_ids=[]
                )
                current_settings = performance_runtime_settings(snapshot)
            except ValueError as error:
                freeze_error = str(error)
                blocked = freeze_error
        frozen = snapshot.get("generation_control_snapshot") or {}
        entries = frozen.get("segments") or {}
        provenance = _recorded_snapshots(session, session_id, recorded)
        # Each recording belongs to the plan revision of the run that made it;
        # a segment ID in a later revision's listing is a different row.
        provenance_runs = _load(
            session, m.GenerationRun, [value[2] for value in provenance.values()]
        )
        by_revision: dict[str, list[str]] = {}
        for value in provenance.values():
            run = provenance_runs.get(value[2])
            # A recording copied with its project has no run here; its block is one
            # of those the plan lists now.
            recorded_revision_id = run.plan_revision_id if run is not None else revision_id
            by_revision.setdefault(recorded_revision_id, []).append(value[3])
        recorded_segments: dict[str, Any] = {}
        for recorded_revision_id, block_ids in by_revision.items():
            recorded_segments.update(
                plan_blocks.blocks_in_revision(session, recorded_revision_id, block_ids)
            )
        context = AudioIdentityContext(session, snapshot)
        counts = {
            key: {
                "key": key,
                "label": label,
                "affected_count": 0,
                "changed_count": 0,
                "missing_count": 0,
                "unverified_count": 0,
                "overridden_count": 0,
            }
            for key, label in labels.items()
        }
        rows = []
        evidence_hash = []
        historical_contexts = {}
        historical_snapshot_hashes = {}
        # Pass-local memos (never kept across requests): segments share a few
        # cast assignments, so each distinct fingerprint and each controls
        # object's character and cast validation is worked out once. The
        # current settings and context are the same for every segment, and a
        # recording's base settings follow from its executor's snapshot and
        # its ``_base_voice_settings``. Neither this loop nor the target pass
        # changes a controls object it holds a memo for, which
        # ``resolve_cast_voice``'s memo requires.
        new_fingerprints = _PassMemo()
        recorded_fingerprints = _PassMemo()
        current_validated: dict[str, tuple[object, Any]] = {}
        # By object identity; each entry holds its controls, so the id stays its own.
        recorded_validated: dict[int, tuple[Any, dict[str, tuple[object, Any]]]] = {}
        for segment in segments:
            # A preview only reads, so stop once its client has left (the Cast
            # panel and MCP both give up on a slow one and ask again).
            raise_if_abandoned()
            context._ensure_segment_workspace(segment)
            entry = entries.get(segment.id) or {
                "speech_xml": (segment.speech_plan_json or {}).get("speech_xml"),
                "voice_binding": segment_voice_binding(segment),
            }
            scopes = _scopes(segment, entry, controls, current_validated)
            baseline = provenance.get(segment.id)
            old_snapshot, old_entry, executor, recorded_segment_id, actual_identity = (
                baseline if baseline else ({}, {}, None, None, None)
            )
            old_frozen = old_snapshot.get("generation_control_snapshot") or {}
            old_segment_frozen = segment_cast_snapshot(
                old_frozen, recorded_segment_id or segment.id
            )
            old_controls = old_entry.get("controls", old_frozen.get("controls"))
            old_base = performance_runtime_settings(old_snapshot)
            old_base_voice = (old_controls or {}).get("_base_voice_settings") or {}
            for key, value in old_base_voice.items():
                if value is None:
                    old_base.pop(key, None)
                else:
                    old_base[key] = value
            old_validated = None
            if old_controls:
                held = recorded_validated.get(id(old_controls))
                if held is None:
                    held = recorded_validated[id(old_controls)] = (old_controls, {})
                old_validated = held[1]
            changed, unknown, affected, overrides = set(), set(), set(), set()
            missing = segment.id not in recorded
            reference_verified = True
            if baseline:
                if executor not in historical_contexts:
                    historical_contexts[executor] = AudioIdentityContext(session, old_snapshot)
                    historical_snapshot_hashes[executor] = stable_hash(old_snapshot)
                old_identity = actual_identity
                recorded_segment = recorded_segments.get(recorded_segment_id or segment.id)
                current_old_identity = (
                    historical_contexts[executor].for_segment(recorded_segment)
                    if recorded_segment
                    else {}
                )
                reference_verified = bool(
                    old_identity
                    and same_voice_reference(
                        old_identity, current_old_identity, ("voice_reference_hash",)
                    )
                )
            for scope in scopes:
                keys = scope["keys"] & labels.keys()
                if scope["overridden"]:
                    overrides.update(keys)
                    continue
                affected.update(keys)
                try:
                    new_fp = new_fingerprints(
                        (stable_hash(scope["binding"]), scope["slot_key"]),
                        partial(
                            _effective,
                            session,
                            context,
                            scope["binding"],
                            current_settings,
                            slot_key=scope["slot_key"],
                            session_id=session_id,
                        ),
                    )
                    if missing:
                        continue
                    if not old_controls:
                        unknown.update(keys)
                        continue
                    old_assignment = _assignment_for_scope(old_controls, scope, old_validated)
                    old_binding = old_assignment["binding"]
                    old_slot_key = old_assignment["slot_key"]
                    # The segment's own recorded resolution belongs in the key:
                    # a run may freeze a different one for each segment.
                    recorded_resolution = (
                        lookup_cast_resolution(old_segment_frozen, old_binding, old_slot_key)
                        if old_binding
                        else None
                    )
                    recorded_voice = (
                        executor,
                        stable_hash(old_binding),
                        old_slot_key,
                        stable_hash(recorded_resolution),
                        stable_hash(old_base_voice),
                    )
                    recorded_effective = partial(
                        _effective,
                        session,
                        context,
                        old_binding,
                        old_base,
                        frozen=old_segment_frozen,
                        slot_key=old_slot_key,
                        session_id=session_id,
                    )
                    old_fp = recorded_fingerprints(recorded_voice, recorded_effective)
                    # A run's own copy and the unsaved library voice it was made
                    # from are one voice, though their fingerprints differ.
                    same_voice = old_fp == new_fp or (
                        PROJECT_SPEECH_SOURCE_KEY in (recorded_resolution or old_base)
                        and new_fp
                        == recorded_fingerprints(
                            (*recorded_voice, "as-live"),
                            partial(recorded_effective, as_live=True),
                        )
                    )
                    if not same_voice:
                        changed.update(keys)
                    elif not reference_verified and (
                        (old_binding or {}).get("voice_id")
                        or any(
                            context.voices.get(str(old_base.get(key) or "").casefold(), [])
                            for key in ("voice", "speaker")
                        )
                    ):
                        unknown.update(keys)
                    evidence_hash.append(
                        [
                            segment.id,
                            scope["scope"],
                            old_fp,
                            new_fp,
                            reference_verified,
                            executor,
                            actual_identity,
                        ]
                    )
                except _ASSIGNMENT_ERRORS as error:
                    unknown.update(keys)
                    if "Unknown character ID" not in str(error):
                        scope["error"] = str(error)
                        for key in keys:
                            counts[key].setdefault("error", str(error))
            for key in affected:
                counts[key]["affected_count"] += 1
                counts[key]["missing_count"] += int(missing)
                counts[key]["changed_count"] += int(key in changed)
                counts[key]["unverified_count"] += int(key in unknown)
            for key in overrides:
                counts[key]["overridden_count"] += 1
            rows.append(
                (segment, scopes, affected, changed, unknown, missing, baseline, reference_verified)
            )
        if selector_keys is None:
            selected = {key for key, count in counts.items() if count["changed_count"]}
        for _, scopes, *_ in rows:
            for scope in scopes:
                if scope.get("error") and scope["keys"] & selected:
                    blocked = blocked or scope["error"]
        targets, scoped, preview_segments = [], {}, []
        shared = 0
        missing_count = 0
        for (
            segment,
            scopes,
            affected,
            changed,
            _unknown,
            missing,
            baseline,
            reference_verified,
        ) in rows:
            # This pass deep-copies controls per target (every missing segment
            # with include_missing), so it stops for a departed client too.
            raise_if_abandoned()
            chosen = affected & selected
            generate = bool(
                chosen
                and (
                    (missing and include_missing) or (not missing and (force or changed & selected))
                )
            )
            if not generate:
                continue
            targets.append(segment.id)
            missing_count += int(missing)
            active_scopes = [scope for scope in scopes if not scope["overridden"]]
            selected_scopes = [scope for scope in active_scopes if scope["keys"] & selected]
            shared += int(len(selected_scopes) < len(active_scopes))
            if missing:
                scoped_controls = deepcopy(controls)
            elif baseline:
                old_snapshot, old_entry, _, old_entry_id, _ = baseline
                old_frozen = old_snapshot["generation_control_snapshot"]
                old_segment_frozen = segment_cast_snapshot(old_frozen, old_entry_id)
                scoped_controls = deepcopy(old_entry.get("controls", old_frozen["controls"]))
                recorded_controls = deepcopy(scoped_controls)
                scoped_controls.pop("_retained_cast_resolutions", None)
                old_base = performance_runtime_settings(old_snapshot)
                for key, value in (scoped_controls.get("_base_voice_settings") or {}).items():
                    if value is None:
                        old_base.pop(key, None)
                    else:
                        old_base[key] = value
                scoped_controls["_base_voice_settings"] = {
                    key: deepcopy(old_base.get(key)) for key in _BASE_KEYS
                }
                # Explicitly pin each unselected identity's recorded effective
                # fallback, so a selected narrator/category cannot spill over.
                try:
                    preserved = []
                    for scope in active_scopes:
                        is_selected = bool(scope["keys"] & selected)
                        # The current controls stay unchanged, so their memo
                        # holds; each target's recorded copy is its own.
                        assignment = (
                            _assignment_for_scope(controls, scope, current_validated)
                            if is_selected
                            else _assignment_for_scope(recorded_controls, scope)
                        )
                        binding = assignment["binding"]
                        historical_binding = binding or (
                            {"voice_id": old_base["_cast_voice_id"]}
                            if old_base.get("_cast_voice_id")
                            else None
                        )
                        recorded_resolution = (
                            lookup_cast_resolution(
                                old_segment_frozen, historical_binding, assignment["slot_key"]
                            )
                            if not is_selected and historical_binding is not None
                            else None
                        ) or {}
                        retained_resolution = None
                        if not is_selected and (
                            PROJECT_SPEECH_INPUT_KEY in recorded_resolution
                            or PROJECT_SPEECH_BINDING_KEY in recorded_resolution
                        ):
                            assert historical_binding is not None
                            retained_resolution = validate_retained_cast_resolution(
                                session,
                                session_id,
                                historical_binding,
                                old_base,
                                recorded_resolution,
                                context._service_config_cache,
                            )
                        elif (
                            not is_selected
                            and binding is None
                            and retained_generation_input(old_base) is not None
                        ):
                            fallback = _base_binding(old_base)
                            retained_resolution = _retained_fallback_resolution(old_base, fallback)
                            assert retained_resolution is not None
                            retained_resolution = validate_retained_cast_resolution(
                                session,
                                session_id,
                                fallback,
                                old_base,
                                retained_resolution,
                                context._service_config_cache,
                            )
                        if (
                            not is_selected
                            and retained_resolution is None
                            and historical_binding is not None
                            and historical_binding.get("voice_id")
                        ):
                            recorded_references = recorded_resolution.get(
                                "_recast_reference_fingerprint"
                            )
                            preserved_reference = reference_verified
                            if recorded_references is not None:
                                context._ensure_voice_references()
                                current_resolution = resolve_binding(
                                    session,
                                    historical_binding,
                                    current_settings,
                                    context._service_config_cache,
                                    context._registry,
                                    workspace_id=context.workspace_id,
                                )
                                current_references = sorted(
                                    {
                                        stable_hash(reference)
                                        for name in (
                                            current_resolution.get("voice"),
                                            current_resolution.get("voice_id"),
                                        )
                                        if name
                                        for reference in context.voices.get(
                                            str(name).strip().casefold().removesuffix(".wav"), []
                                        )
                                    }
                                )
                                preserved_reference = recorded_references == current_references
                            if not preserved_reference:
                                raise ValueError(
                                    "An unselected speaker’s recorded reference changed. Include that speaker or restore its earlier reference before recasting this shared segment."
                                )
                        if scope["scope"] != "narrator":
                            binding = binding or _base_binding(
                                current_settings if is_selected else old_base
                            )
                        if not is_selected and binding is not None:
                            if retained_resolution is not None:
                                preserved.append((scope, retained_resolution))
                        _patch_scope(scoped_controls, scope, binding)
                    carried = {}
                    for scope, retained_resolution in preserved:
                        assignment = _assignment_for_scope(scoped_controls, scope)
                        binding = assignment["binding"]
                        if binding is None:
                            raise ValueError(
                                "The preserved speaker reference has no explicit cast assignment."
                            )
                        resolution = {
                            **deepcopy(retained_resolution),
                            PROJECT_SPEECH_SELECTOR_KEY: _binding_key(binding),
                        }
                        key = cast_resolution_key(binding, assignment["slot_key"], schema_version=2)
                        if key in carried and carried[key] != resolution:
                            raise ValueError(
                                "The preserved cast scope has conflicting recorded references."
                            )
                        carried[key] = resolution
                    if carried:
                        scoped_controls["_retained_cast_resolutions"] = carried
                    if any(
                        scope["scope"] == "narrator" and scope["keys"] & selected
                        for scope in active_scopes
                    ):
                        scoped_controls["_base_voice_settings"] = {
                            key: deepcopy(current_settings.get(key)) for key in _BASE_KEYS
                        }
                except _ASSIGNMENT_ERRORS as error:
                    blocked = blocked or str(error)
            elif len(selected_scopes) == len(active_scopes):
                scoped_controls = deepcopy(controls)
            else:
                blocked = (
                    blocked
                    or "This mixed recording has no verified executor cast snapshot. Select every speaker in the block to force a recast."
                )
                continue
            scoped[segment.id] = scoped_controls
            if len(preview_segments) < 50:
                preview_segments.append(
                    {
                        "id": segment.id,
                        "ordinal": segment.ordinal,
                        "speakers": sorted({scope["scope"] for scope in active_scopes}),
                        "reason": "missing_audio"
                        if missing
                        else "requested"
                        if force
                        else "voice_changed",
                    }
                )
        if targets and not blocked:
            try:
                freeze_cast_snapshot(
                    session,
                    revision_id,
                    snapshot,
                    current_settings,
                    controls_by_segment=scoped,
                    validate_segment_ids=targets,
                )
                snapshot["generation_audio_identities"] = plan_audio_identities(
                    session, revision_id, snapshot, segment_ids=targets
                )
                errors = [
                    identity.get("performance_error")
                    for identity in snapshot["generation_audio_identities"].values()
                    if identity.get("performance_error")
                ]
                if errors:
                    blocked = errors[0]
            except ValueError as error:
                blocked = str(error)
        blocked = blocked or (
            "No recordings need the selected voice changes." if not targets else None
        )
        target_ids = set(targets)
        preview = {
            "speech_plan_revision_id": revision_id,
            "controls_revision": controls["revision"],
            "selection_hash": stable_hash(
                {
                    "snapshot": snapshot,
                    "guard": guard,
                    "settings": raw,
                    "rows": row_state,
                    "active_jobs": active_job_guard,
                    "selected": sorted(selected),
                    "force": force,
                    "include_missing": include_missing,
                    "evidence": evidence_hash,
                    "provenance": historical_snapshot_hashes,
                    "targets": targets,
                }
            ),
            "settings_summary": {
                "service": str(
                    current_settings.get("service") or current_settings.get("tts_service") or ""
                ),
                "model": str(
                    current_settings.get("model") or current_settings.get("xtts_model") or ""
                ),
                "language": str(current_settings.get("language") or ""),
            },
            "selectors": list(counts.values()),
            "selected_keys": sorted(selected),
            "generate_count": len(targets),
            "keep_count": len(segments) - len(targets),
            "kept_with_other_words": _kept_with_other_words(
                session,
                [segment for segment in segments if segment.id not in target_ids],
                {key: value["artifact_id"] for key, value in recorded.items()},
            ),
            "missing_count": missing_count,
            "shared_segment_count": shared,
            "blocked_reason": blocked,
            "segments": preview_segments,
        }
        return {
            "preview": preview,
            "frozen_snapshot": snapshot,
            "baseline_take_ids": {key: value["id"] for key, value in recorded.items()},
            "target_segment_ids": targets,
            "snapshot_guard": guard,
            "row_state": row_state,
            "active_job_guard": active_job_guard,
            "resolved_settings_hash": resolved_hash,
            "selector_records": [{"key": key, "label": labels[key]} for key in sorted(selected)],
            "raw_settings_snapshot": raw,
        }
