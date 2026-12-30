"""Speech optimization and incremental persistence with explicit worker ports."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Collection, Iterator
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select, update

from pandrator.logic.cancellable_process import ProcessCancelled
from pandrator.logic.speaker_labels import strip_matching_speaker_label

from ..cast import plan_blocks
from ..db.block_content import BLOCK_END_PLAN_KEYS
from ..db.models import (
    Artifact,
    ArtifactEdge,
    Document,
    DocumentRevision,
    GenerationPlan,
    GenerationPlanRevision,
    GenerationRun,
    GenerationSegment,
    Segment,
    generation_revision_blocks_table,
)
from ..jobs.job_lease_fence import require_job_lease
from ..jobs.workflow_generation_protocols import Progress
from ..jobs.workflow_text_protocols import (
    BeginAgenticOperationProtocol,
    RecordUsageProtocol,
    SaveSpeechPlanProposalsProtocol,
    StoreSrtDocumentProtocol,
)
from ..subtitles.subtitle_sources import labels_left_in_text
from .speech_plan_context import signatures_around_writes

if TYPE_CHECKING:
    from datetime import datetime

    from ..artifacts.artifacts import ArtifactService
    from ..db.database import Database
    from ..ownership.provider_identity import LlmSettingsHydrator


@dataclass(frozen=True, slots=True)
class SpeechOptimizationContext:
    database: Database
    artifacts: ArtifactService
    _resolve_input: Callable[[str], tuple[Artifact, Path]]
    _session_dir: Callable[[str], Path]
    _store_srt_document: StoreSrtDocumentProtocol
    _with_database_llm_settings: LlmSettingsHydrator
    _begin_agentic_operation: BeginAgenticOperationProtocol
    _save_speech_plan_proposals: SaveSpeechPlanProposalsProtocol
    _optimization_text_hash: Callable[[str], str]
    _record_usage: RecordUsageProtocol
    _scaled_progress_callback: Callable[[Progress, float, float], Progress]
    new_id: Callable[[], str]
    utcnow: Callable[[], datetime]


def _block_end_keys(plan: Any) -> dict[str, Any]:
    """The keys of a speech plan that belong to the block's end: its pauses."""

    return {
        key: value
        for key, value in (plan if isinstance(plan, dict) else {}).items()
        if key in BLOCK_END_PLAN_KEYS
    }


@contextmanager
def _own_wording(session, block_ids: Collection[str], guarded: dict[str, bool]) -> Iterator[None]:
    """Move the guard of runs along with the words this pass writes itself.

    A run that names its plan revision stops when the revision changes. What the pass
    writes is no such change, so each guard that matched before the write matches
    after it, in the same transaction. One that had already stopped matching, because
    somebody edited the plan, is left as it is.

    ``guarded`` remembers for the pass which runs have a guard at all: the settings
    of a run are large, and whether they name a plan does not change.
    """

    listing = generation_revision_blocks_table
    guard = GenerationRun.settings_snapshot_json["speech_plan_signature"].as_string()
    runs = session.execute(
        select(GenerationRun.id, GenerationRun.plan_revision_id).where(
            GenerationRun.plan_revision_id.in_(
                select(listing.c.revision_id).where(listing.c.block_id.in_(block_ids))
            ),
            GenerationRun.status != "completed",
        )
    ).all()
    unread = [run_id for run_id, _revision_id in runs if run_id not in guarded]
    if unread:
        for run_id, signature in session.execute(
            select(GenerationRun.id, guard).where(GenerationRun.id.in_(unread))
        ):
            guarded[run_id] = signature is not None
    held: dict[str, list[str]] = {}
    for run_id, revision_id in runs:
        if guarded[run_id]:
            held.setdefault(revision_id, []).append(run_id)
    with signatures_around_writes(session, held, block_ids) as signatures:
        yield
    for revision_id, (before, after) in signatures.items():
        if after == before:
            continue
        # The one key is written in place; the snapshot is not loaded and stored.
        session.execute(
            update(GenerationRun)
            .where(GenerationRun.id.in_(held[revision_id]), guard == before)
            .values(
                settings_snapshot_json=func.json_set(
                    GenerationRun.settings_snapshot_json,
                    "$.speech_plan_signature",
                    after,
                )
            )
            .execution_options(synchronize_session=False)
        )


def _spans_signature(spans: Any) -> list[tuple[str, int]]:
    """Which reviewed pronunciations, in which revision, a wording was made with."""
    return sorted(
        (str(span.get("entry_id") or ""), int(span.get("entry_revision") or 0))
        for span in spans or []
    )


def _plan_with_current_block_end(plan: Any, current: Any) -> dict[str, Any]:
    """``plan`` with the block's end keys taken from ``current``, the plan the block holds now.

    A pass rewrites a block's plan without touching its pauses, and those can change while
    the pass runs, so the keys are read again from the stored block each time.
    """

    kept = {
        key: value
        for key, value in (plan if isinstance(plan, dict) else {}).items()
        if key not in BLOCK_END_PLAN_KEYS
    }
    return {**kept, **_block_end_keys(current)}


def optimize_tts(context: SpeechOptimizationContext, payload, progress, cancel_event):
    """Create a separate, previewable text revision optimized only for speech."""
    from ..generation.workflow_speech_execution import capture_speech_optimization

    operation = capture_speech_optimization(context, payload, cancel_event)
    if operation is None:
        return _optimize_tts(context, payload, progress, cancel_event)
    try:
        return _optimize_tts(
            context,
            payload,
            operation.progress(progress),
            operation.stop,
            operation=operation,
        )
    except Exception as error:
        operation.fail(error)
        raise
    finally:
        operation.cleanup()


def _optimize_tts(
    context: SpeechOptimizationContext, payload, progress, cancel_event, *, operation=None
):
    """Create a separate, previewable text revision optimized only for speech."""
    from dataclasses import replace
    from types import SimpleNamespace

    from pandrator.logic.dubbing.srt_utils import compose_srt, parse_srt

    from ..providers.tts_optimization import (
        OptimizationUsage,
        optimize_texts,
        speech_optimization_mode,
    )
    from ..voices.pronunciations import (
        PronunciationLibrary,
        ReviewedPronunciationCache,
        normalize_backend,
    )
    from .speech_structure_analysis import annotate_speech_units

    session_id = str(payload.get("session_id") or "")
    if operation is None:
        source_artifact, source_path = context._resolve_input(
            str(payload.get("source_artifact_id") or "")
        )
    else:
        source_artifact, source_path = operation.load_source()
    requested_settings = dict(payload.get("settings") or {})
    requested_settings_hash = hashlib.sha256(
        json.dumps(
            requested_settings,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")
    ).hexdigest()
    if operation is not None:
        operation.prove()
    settings = context._with_database_llm_settings(
        requested_settings, "tts_optimization", session_id=session_id
    )
    if operation is not None:
        operation.prove()
    settings["llm_tts_batch_size"] = max(
        1,
        int(settings.get("llm_tts_document_batch_size") or settings.get("llm_tts_batch_size") or 8),
    )
    llm_settings = SimpleNamespace(
        llm_tts_document_batch_size=settings.get("llm_tts_document_batch_size", 8),
        provider_configs=settings["llm_provider_configs"],
        default_model=settings["llm_default_model"],
        request_timeout_seconds=settings["request_timeout_seconds"],
    )
    model_name = str(settings.get("tts_optimization_model") or settings["llm_default_model"])
    if operation is None:
        run_store, agent_run, persist_checkpoint = context._begin_agentic_operation(
            payload=payload,
            kind="tts_optimization",
            source_artifact=source_artifact,
            requested_settings=requested_settings,
            instructions=str(payload.get("instructions") or settings.get("instructions") or ""),
            usage_settings=settings,
        )
    else:
        run_store, agent_run, persist_checkpoint = operation.begin(
            requested_settings,
            str(payload.get("instructions") or settings.get("instructions") or ""),
            settings,
        )
    speech_mode = speech_optimization_mode(settings)
    annotation_mode = (
        str(settings.get("llm_tts_annotation_mode") or settings.get("annotation_mode") or "off")
        .strip()
        .lower()
    )
    if annotation_mode not in {"off", "dialogue", "speakers"}:
        raise ValueError("llm_tts_annotation_mode must be off, dialogue, or speakers")
    annotation_only = bool(
        settings.get(
            "llm_tts_annotation_only",
            settings.get("annotation_only", False),
        )
    )
    default_language = str(
        settings.get("language")
        or settings.get("target_language")
        or settings.get("source_language")
        or (source_artifact.metadata_json or {}).get("language")
        or "en"
    )
    voice_language = str(
        settings.get("voice_language") or settings.get("language") or default_language
    )
    backend = normalize_backend(
        settings.get("service") or settings.get("tts_service") or settings.get("backend") or "*"
    )
    pronunciation_library = PronunciationLibrary(context.database)
    apply_reviewed = settings.get("apply_reviewed_pronunciations", True) is not False
    speech_plans: list[dict[str, Any]] = []
    metadata_markup = (source_artifact.metadata_json or {}).get("speech_markup")
    source_markup: dict[str, str] = {
        str(key): value
        for key, value in (metadata_markup.items() if isinstance(metadata_markup, dict) else [])
        if isinstance(value, str)
    }

    def optimize_units(
        source_texts: list[str],
        languages: list[str],
    ):
        nonlocal speech_plans
        speech_plans = [{} for _ in source_texts]
        if operation is not None:
            operation.prepare_units(languages)
        known_by_key: dict[tuple[str, str], list[dict[str, Any]]] = {}
        if apply_reviewed:
            if operation is None:
                with context.database.session() as session:
                    cache = ReviewedPronunciationCache(session, session_id=session_id)
                    known_by_key = {
                        (text, languages[index]): cache.resolve(
                            text, language=languages[index], backend=backend
                        )
                        for index, text in enumerate(source_texts)
                    }
            else:
                known_by_key = {
                    (text, languages[index]): operation.reviewed(
                        pronunciation_library,
                        text,
                        languages[index],
                        backend,
                    )
                    for index, text in enumerate(source_texts)
                }

        def resolve_known(text: str, language: str) -> list[dict[str, Any]]:
            return deepcopy(known_by_key.get((text, language), []))

        def keep_plans(items: list[tuple[int, str, dict[str, Any]]]) -> None:
            for index, _revised, plan in items:
                if operation is not None:
                    plan.setdefault("proposals", [])
                elif bool(settings.get("speech_plan_save_proposals", True)):
                    plan["proposals"] = context._save_speech_plan_proposals(
                        library=pronunciation_library,
                        session_id=session_id,
                        plan=plan,
                        backend=backend,
                        model_name=model_name,
                        default_language=languages[index],
                    )
                else:
                    plan["proposals"] = []
                speech_plans[index] = plan

        try:
            if annotation_only:
                optimized = list(source_texts)
                usage = OptimizationUsage()
            else:
                try:
                    optimized, usage = optimize_texts(
                        source_texts,
                        settings,
                        llm_settings,
                        model_name,
                        cancel_event,
                        context._scaled_progress_callback(progress, 0.05, 0.9),
                        on_plan_batch=keep_plans,
                        known_pronunciation_resolver=resolve_known,
                        languages=languages,
                        voice_languages=[voice_language for _ in source_texts],
                        completed_units=agent_run.completed_units,
                        on_unit_completed=lambda key, output: persist_checkpoint(
                            key,
                            output,
                            phase="tts_optimization",
                            usage_stage="tts_optimization",
                            usage_settings=settings,
                        ),
                        **(
                            {"completion_func": operation.completion()}
                            if operation is not None
                            else {}
                        ),
                    )
                except Exception as error:
                    partial = getattr(error, "result", None)
                    if partial is not None and operation is None:
                        context._record_usage(
                            session_id,
                            "tts_optimization",
                            settings,
                            partial,
                            job_id=str(payload.get("_job_id") or "") or None,
                            agent_run_id=agent_run.id,
                        )
                    raise
            if operation is not None:
                operation.prove()
            if annotation_mode != "off" or source_markup:

                def record_annotation_usage(result) -> None:
                    response_usage = OptimizationUsage()
                    response_usage.add(result)
                    usage.merge(response_usage)
                    if operation is None:
                        context._record_usage(
                            session_id,
                            "tts_optimization",
                            settings,
                            response_usage,
                            job_id=str(payload.get("_job_id") or "") or None,
                            agent_run_id=agent_run.id,
                            request_key=f"annotation-{context.new_id()}",
                        )

                markup = annotate_speech_units(
                    context.database,
                    session_id,
                    optimized,
                    mode=annotation_mode,
                    llm_settings=llm_settings,
                    model_name=model_name,
                    cancel_event=cancel_event,
                    source_markup=source_markup,
                    on_usage=record_annotation_usage,
                    **(
                        {
                            "completion_func": operation.completion(),
                            "before_data_access": operation.prove,
                        }
                        if operation is not None
                        else {}
                    ),
                )
                if operation is not None:
                    operation.prove()
                for index, xml in enumerate(markup):
                    if xml:
                        speech_plans[index]["speech_xml"] = xml
            return optimized, usage
        except Exception as error:
            if operation is None:
                run_store.fail(
                    agent_run.id,
                    error,
                    interrupted=cancel_event.is_set(),
                )
            raise

    segments = None
    source_cues = None
    suffix = source_path.suffix.lower()
    progress(0.02, "Preparing speech optimization preview")
    if suffix == ".srt":
        segments = parse_srt(
            source_path.read_text(encoding="utf-8-sig")
            if operation is None
            else operation.read_text(source_path, encoding="utf-8-sig"),
            infer_speakers=labels_left_in_text(source_artifact),
        )
        revision_id = str((source_artifact.metadata_json or {}).get("revision_id") or "")
        if revision_id:
            with context.database.session() as session:
                # Only the speakers and times, and only of this project's own text.
                source_segments = list(
                    session.execute(
                        select(Segment.speaker, Segment.start_ms, Segment.end_ms)
                        .join(DocumentRevision, DocumentRevision.id == Segment.revision_id)
                        .join(Document, Document.id == DocumentRevision.document_id)
                        .where(
                            Segment.revision_id == revision_id,
                            Document.session_id == session_id,
                        )
                        .order_by(Segment.ordinal)
                    ).all()
                )
            if source_segments:
                from ..dispatch.speech_optimization_dispatch import _speakers_by_time

                speakers = _speakers_by_time(segments, source_segments)
                segments = [
                    replace(
                        segment,
                        text=strip_matching_speaker_label(segment.text, speaker),
                    )
                    for segment, speaker in zip(segments, speakers, strict=True)
                ]
        source_cues = segments
        source_texts = [segment.text for segment in segments]
        optimized, usage = optimize_units(
            source_texts,
            [default_language for _ in source_texts],
        )
        if cancel_event.is_set():
            return {}
        segments = [
            replace(segment, text=text) for segment, text in zip(segments, optimized, strict=True)
        ]
        destination = (
            context._session_dir(session_id) if operation is None else operation.session_dir()
        ) / f"tts-optimized-{context.new_id()}.srt"
        if operation is None:
            destination.write_text(compose_srt(segments), encoding="utf-8")
        else:
            destination = operation.write_text(destination, compose_srt(segments), encoding="utf-8")
        kind = "srt"
    elif suffix == ".json":
        rows = json.loads(
            source_path.read_text(encoding="utf-8")
            if operation is None
            else operation.read_text(source_path, encoding="utf-8")
        )
        if not isinstance(rows, list):
            raise ValueError(
                "Speech optimization JSON input must contain a list of generation units."
            )
        rows: list[dict[str, Any]] = [
            row if isinstance(row, dict) else {"text": str(row)} for row in rows
        ]
        source_texts = [
            str(
                row.get("source_text")
                or row.get("text")
                or row.get("processed_sentence")
                or row.get("original_sentence")
                or ""
            )
            if isinstance(row, dict)
            else str(row)
            for row in rows
        ]
        languages = [
            str(row.get("language") or default_language)
            if isinstance(row, dict)
            else default_language
            for row in rows
        ]
        for index, row in enumerate(rows, start=1):
            if not isinstance(row, dict):
                continue
            nested_plan = row.get("speech_plan")
            row_markup = row.get("speech_xml") or (
                nested_plan.get("speech_xml") if isinstance(nested_plan, dict) else None
            )
            if isinstance(row_markup, str):
                source_markup[str(index)] = row_markup
        optimized, usage = optimize_units(source_texts, languages)
        if cancel_event.is_set():
            return {}
        for index, (row, text) in enumerate(zip(rows, optimized, strict=True)):
            if isinstance(row, dict):
                row["source_text"] = str(
                    row.get("source_text")
                    or row.get("text")
                    or row.get("processed_sentence")
                    or row.get("original_sentence")
                    or ""
                )
                row["tts_optimized_sentence"] = text
                if speech_plans[index]:
                    existing_plan = row.get("speech_plan")
                    merged_plan = {
                        **(existing_plan if isinstance(existing_plan, dict) else {}),
                        **speech_plans[index],
                    }
                    row["speech_plan"] = merged_plan
                    if merged_plan.get("speech_xml"):
                        row["speech_xml"] = merged_plan["speech_xml"]
        destination = (
            context._session_dir(session_id) if operation is None else operation.session_dir()
        ) / f"tts-optimized-{context.new_id()}.json"
        if operation is None:
            destination.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
        else:
            destination = operation.write_text(
                destination, json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        kind = "json"
    else:
        source_texts = [
            source_path.read_text(encoding="utf-8-sig")
            if operation is None
            else operation.read_text(source_path, encoding="utf-8-sig")
        ]
        optimized, usage = optimize_units(source_texts, [default_language])
        if cancel_event.is_set():
            return {}
        destination = (
            context._session_dir(session_id) if operation is None else operation.session_dir()
        ) / f"tts-optimized-{context.new_id()}.txt"
        if operation is None:
            destination.write_text(optimized[0], encoding="utf-8")
        else:
            destination = operation.write_text(destination, optimized[0], encoding="utf-8")
        kind = "text"
    progress(0.92, "Speech optimization complete; preparing preview artifact")
    speech_plan_artifact_id = ""
    if any(speech_plans):
        plan_path = (
            context._session_dir(session_id) if operation is None else operation.session_dir()
        ) / f"speech-plans-{context.new_id()}.json"
        if operation is None:
            plan_path.write_text(
                json.dumps(
                    [
                        {
                            "index": index,
                            "source_text": source_text,
                            "speech_plan": plan,
                        }
                        for index, (source_text, plan) in enumerate(
                            zip(source_texts, speech_plans, strict=True)
                        )
                    ],
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
        else:
            plan_path = operation.write_text(
                plan_path,
                json.dumps(
                    [
                        {
                            "index": index,
                            "source_text": source_text,
                            "speech_plan": plan,
                        }
                        for index, (source_text, plan) in enumerate(
                            zip(source_texts, speech_plans, strict=True)
                        )
                    ],
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
        if operation is None:
            plan_artifact = context.artifacts.register(
                plan_path,
                kind="json",
                role="speech_plan",
                session_id=session_id,
                parent_ids=[source_artifact.id],
                settings=settings,
                metadata={
                    "source_artifact_id": source_artifact.id,
                    "model": model_name,
                    "mode": speech_mode,
                    "plan_count": len(speech_plans),
                    "speech_markup": {
                        str(index + 1): str(plan["speech_xml"])
                        for index, plan in enumerate(speech_plans)
                        if isinstance(plan, dict) and isinstance(plan.get("speech_xml"), str)
                    },
                },
            )
            speech_plan_artifact_id = plan_artifact.id
        else:
            operation.plan = (
                plan_path,
                {
                    "source_artifact_id": source_artifact.id,
                    "model": model_name,
                    "mode": speech_mode,
                    "plan_count": len(speech_plans),
                    "speech_markup": {
                        str(index + 1): str(plan["speech_xml"])
                        for index, plan in enumerate(speech_plans)
                        if isinstance(plan, dict) and isinstance(plan.get("speech_xml"), str)
                    },
                },
            )
    publication_parent_ids = [
        source_artifact.id,
        *([speech_plan_artifact_id] if speech_plan_artifact_id else []),
    ]
    if operation is not None:
        progress(0.97, "Registering speech optimization artifacts")
        artifact = operation.publish(
            destination,
            kind=kind,
            settings=settings,
            segments=segments if suffix == ".srt" else None,
            source_cues=source_cues if suffix == ".srt" else None,
            metadata={
                "source_artifact_id": source_artifact.id,
                "model": model_name,
                "mode": "whole_document",
                "speech_optimization_mode": speech_mode,
                "speech_plan_artifact_id": speech_plan_artifact_id or None,
                "speech_plan_count": len([plan for plan in speech_plans if plan]),
                "speech_markup": {
                    str(index + 1): str(plan["speech_xml"])
                    for index, plan in enumerate(speech_plans)
                    if isinstance(plan, dict) and isinstance(plan.get("speech_xml"), str)
                },
                "batch_size": settings["llm_tts_batch_size"],
                "requested_settings_hash": requested_settings_hash,
                "agent_run_id": agent_run.id,
            },
        )
    else:
        try:
            progress(0.97, "Registering speech optimization artifacts")
            if suffix == ".srt" and cancel_event.is_set():
                raise ProcessCancelled("Speech optimization was canceled.")
            artifact = context.artifacts.register(
                destination,
                kind=kind,
                role="tts_optimization_candidate" if suffix == ".srt" else "tts_optimized",
                session_id=session_id,
                parent_ids=publication_parent_ids,
                settings=settings,
                metadata={
                    "source_artifact_id": source_artifact.id,
                    "model": model_name,
                    "mode": "whole_document",
                    "speech_optimization_mode": speech_mode,
                    "speech_plan_artifact_id": speech_plan_artifact_id or None,
                    "speech_plan_count": len([plan for plan in speech_plans if plan]),
                    "speech_markup": {
                        str(index + 1): str(plan["speech_xml"])
                        for index, plan in enumerate(speech_plans)
                        if isinstance(plan, dict) and isinstance(plan.get("speech_xml"), str)
                    },
                    "batch_size": settings["llm_tts_batch_size"],
                    "requested_settings_hash": requested_settings_hash,
                    "agent_run_id": agent_run.id,
                },
            )
            if suffix == ".srt":
                if cancel_event.is_set():
                    raise ProcessCancelled("Speech optimization was canceled.")
                context._store_srt_document(
                    session_id,
                    artifact,
                    "tts_optimization",
                    language=str((source_artifact.metadata_json or {}).get("language") or "")
                    or None,
                    parent_artifact=source_artifact,
                )
                if cancel_event.is_set():
                    raise ProcessCancelled("Speech optimization was canceled.")
                registration = context.artifacts.prepare_registration(
                    destination, settings=settings
                )
                with context.database.session() as session:
                    if cancel_event.is_set():
                        raise ProcessCancelled("Speech optimization was canceled.")
                    artifact = context.artifacts.register_in_session(
                        session,
                        destination,
                        kind=kind,
                        role="tts_optimized",
                        session_id=session_id,
                        parent_ids=publication_parent_ids,
                        settings=settings,
                        _prepared=registration,
                    )
                    if cancel_event.is_set():
                        raise ProcessCancelled("Speech optimization was canceled.")
        except Exception as error:
            run_store.fail(agent_run.id, error, interrupted=cancel_event.is_set())
            raise
        run_store.finish(agent_run.id, artifact_id=artifact.id)
    fallback_count = sum(
        1
        for plan in speech_plans
        if isinstance(plan, dict) and plan.get("status") == "safe_fallback"
    )
    if fallback_count:
        from ..providers.tts_optimization import own_words_message

        progress(
            1.0,
            f"Speech optimization preview ready ({own_words_message(fallback_count)})",
        )
    else:
        progress(1.0, "Speech optimization preview ready")
    input_tokens = int(usage.usage.get("prompt_tokens") or 0)
    output_tokens = int(usage.usage.get("completion_tokens") or 0)
    return {
        "artifact_id": artifact.id,
        "path": artifact.relative_path,
        "cost": usage.cost,
        "agent_run_id": agent_run.id,
        "resumed": agent_run.resumed,
        "usage": {
            "input_tokens": input_tokens,
            "cached_input_tokens": int(usage.usage.get("cached_prompt_tokens") or 0),
            "output_tokens": output_tokens,
            "total_tokens": input_tokens + output_tokens,
            "response_count": usage.response_count,
        },
    }


def save_speech_plan_proposals(
    *,
    library,
    session_id: str,
    plan: dict[str, Any],
    backend: str,
    model_name: str,
    default_language: str,
) -> list[dict[str, Any]]:
    """Persist model pronunciations as review-only entries, never active ones."""
    candidates = {
        str(item.get("id") or ""): item
        for item in list(plan.get("candidates") or [])
        if isinstance(item, dict)
    }
    proposed_items: list[tuple[str, str, str, str]] = []
    for decision in list(plan.get("decisions") or []):
        if (
            isinstance(decision, dict)
            and decision.get("action") == "pronounce"
            and str(decision.get("spoken") or "").strip()
        ):
            candidate = candidates.get(str(decision.get("span_id") or ""))
            if candidate:
                proposed_items.append(
                    (
                        str(candidate.get("text") or ""),
                        str(decision.get("spoken") or ""),
                        str(decision.get("confidence") or "medium"),
                        str(candidate.get("id") or ""),
                    )
                )
    for discovery in list(plan.get("discoveries") or []):
        if (
            isinstance(discovery, dict)
            and discovery.get("action") == "pronounce"
            and str(discovery.get("spoken") or "").strip()
        ):
            proposed_items.append(
                (
                    str(discovery.get("source_text") or ""),
                    str(discovery.get("spoken") or ""),
                    str(discovery.get("confidence") or "medium"),
                    "discovery",
                )
            )

    proposals: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for source_form, phonetic, confidence, span_id in proposed_items:
        key = (source_form.casefold().strip(), phonetic)
        if not source_form.strip() or key in seen:
            continue
        seen.add(key)
        try:
            proposal = library.propose(
                session_id=session_id,
                source_form=source_form,
                phonetic=phonetic,
                language=str(plan.get("language") or default_language),
                backend=backend,
                metadata={
                    "case_id": plan.get("case_id"),
                    "model": model_name,
                    "confidence": confidence,
                    "span_id": span_id,
                },
            )
        except (KeyError, ValueError) as error:
            proposals.append(
                {
                    "source_form": source_form,
                    "phonetic": phonetic,
                    "status": "not_saved",
                    "error": str(error),
                }
            )
        else:
            proposals.append(
                {
                    "id": proposal["id"],
                    "source_form": proposal["source_form"],
                    "phonetic": proposal["phonetic"],
                    "status": proposal["status"],
                    "revision": proposal["revision"],
                }
            )
    return proposals


def optimize_generation_texts(
    context: SpeechOptimizationContext,
    session_id: str,
    segment_ids: list[str],
    texts: list[str],
    settings: dict[str, Any],
    cancel_event,
    progress,
    *,
    job_id: str | None = None,
    generation_run_id: str | None = None,
    source_artifact_id: str | None = None,
    pronunciation_settings: dict[str, Any] | None = None,
    pronunciation_language: str | None = None,
    pronunciation_voice_language: str | None = None,
) -> tuple[list[str], str]:
    """Resolve reviewed or newly batched inline optimization for generation."""
    from ..voices.pronunciations import (
        PronunciationLibrary,
        ReviewedPronunciationCache,
        apply_reviewed_pronunciations,
        normalize_backend,
        pronunciation_backend,
    )

    # This pass writes run output to the blocks of the run it belongs to. Its
    # block IDs are the run's, so it reads them there rather than through the
    # listing a bare ID would resolve to, which may be another revision's.
    run_revision_id: str | None = None
    if generation_run_id is not None:
        with context.database.session() as session:
            run_revision_id = session.scalar(
                select(GenerationRun.plan_revision_id).where(GenerationRun.id == generation_run_id)
            )

    def load_block(session, segment_id: str):
        if run_revision_id is None:
            return plan_blocks.block_by_id(session, segment_id)
        return plan_blocks.block_in_revision(session, run_revision_id, segment_id)

    if bool(settings.get("llm_tts_optimization")):
        from ..db.models import PerformancePlan

        if bool(settings.get("llm_tts_document_optimization")):
            raise ValueError(
                "Document-level speech optimization is already selected. Prepare and review a speech plan before generation instead of rewriting it again."
            )
        with context.database.session() as session:
            active = session.scalar(
                select(GenerationPlan).where(GenerationPlan.session_id == session_id)
            )
            revision_ids = (
                {active.active_revision_id} if active and active.active_revision_id else set()
            )
            if run_revision_id is not None:
                revision_ids.add(run_revision_id)
            elif segment_ids:
                first = plan_blocks.block_by_id(session, segment_ids[0])
                if first is not None:
                    revision_ids.add(first.plan_revision_id)
            artifact_ids = {source_artifact_id} if source_artifact_id else set()
            for revision_id in revision_ids:
                revision = session.get(GenerationPlanRevision, revision_id)
                if revision is None:
                    continue
                revision_settings = dict(revision.settings_json or {})
                if revision_settings.get("llm_tts_document_optimization"):
                    raise ValueError(
                        "This speech plan used document-level optimization. Prepare and review a new speech plan before generation."
                    )
                if revision_settings.get("_source_artifact_id"):
                    artifact_ids.add(str(revision_settings["_source_artifact_id"]))
                if session.scalar(
                    select(PerformancePlan.id)
                    .where(
                        PerformancePlan.plan_revision_id == revision_id,
                        PerformancePlan.status == "adopted",
                    )
                    .limit(1)
                ):
                    raise ValueError(
                        "An adopted speech direction belongs to this plan. Prepare and review a speech plan before generation instead of rewriting its wording."
                    )
                if any(
                    isinstance(value, dict) and bool(value.get("speech_xml"))
                    for value in session.scalars(
                        select(GenerationSegment.speech_plan_json).where(
                            GenerationSegment.plan_revision_id == revision_id
                        )
                    )
                ):
                    raise ValueError(
                        "Speech XML belongs to this plan. Prepare and review a speech plan before generation instead of rewriting its wording."
                    )
            if artifact_ids:
                artifact_ids.update(
                    session.scalars(
                        select(ArtifactEdge.parent_artifact_id).where(
                            ArtifactEdge.child_artifact_id.in_(artifact_ids)
                        )
                    )
                )
            for artifact_id in artifact_ids:
                source = session.get(Artifact, artifact_id)
                if source is not None and (
                    source.role == "tts_optimized"
                    or bool((source.metadata_json or {}).get("speech_markup"))
                ):
                    raise ValueError(
                        "The source already has document-level optimization or speech XML. Prepare and review a speech plan before generation instead of rewriting it again."
                    )

    if settings.get("llm_tts_annotation_mode", "off") != "off":
        raise ValueError(
            "Dialogue and character analysis creates a reviewable document revision. Run speech optimization before generation."
        )
    apply_reviewed = settings.get("apply_reviewed_pronunciations", True) is not False
    # Targeted regeneration may synthesize with a selected alternate TTS
    # runtime while retaining the immutable source-run settings.  Keep
    # pronunciation lookup on an explicit, secret-free context so the
    # alternate provider/language can scope reviewed entries without
    # changing the persisted run snapshot.
    pronunciation_context = (
        pronunciation_settings if pronunciation_settings is not None else settings
    )
    pronunciation_language_override = str(pronunciation_language or "").strip()
    pronunciation_voice_language_override = str(pronunciation_voice_language or "").strip()
    reviewed_backend = pronunciation_backend(pronunciation_context)
    if not bool(settings.get("llm_tts_optimization")):
        pronunciation_library = PronunciationLibrary(context.database)
        default_language = str(
            settings.get("language")
            or settings.get("target_language")
            or settings.get("source_language")
            or "en"
        )
        entries_by_position: dict[int, list[dict[str, Any]]] = {}
        if apply_reviewed:
            with context.database.session() as session:
                cache = ReviewedPronunciationCache(session, session_id=session_id)
                for position, (segment_id, text) in enumerate(zip(segment_ids, texts, strict=True)):
                    segment = load_block(session, segment_id)
                    language = (
                        pronunciation_language_override
                        or str((segment.language if segment is not None else None) or "").strip()
                        or default_language
                    )
                    entries_by_position[position] = cache.resolve(
                        text,
                        language=language,
                        backend=reviewed_backend,
                    )
        output = list(texts)
        manual_override_positions: set[int] = set()
        model_name = ""
        reuse_saved = bool(settings.get("use_existing_speech_plans"))
        with context.database.session() as session:
            for position, (segment_id, text) in enumerate(zip(segment_ids, texts, strict=True)):
                segment = load_block(session, segment_id)
                if (
                    segment is None
                    or not segment.optimized_text
                    or segment.optimization_source_hash != context._optimization_text_hash(text)
                    or segment.optimization_status not in {"optimized", "reviewed"}
                ):
                    continue
                speech_plan = dict(segment.speech_plan_json or {})
                is_manual_override = speech_plan.get("status") == "manual_override"
                if not is_manual_override and not reuse_saved:
                    continue
                output[position] = segment.optimized_text
                if is_manual_override:
                    manual_override_positions.add(position)
                else:
                    model_name = model_name or str(segment.optimization_model or "")
        if apply_reviewed:
            output = [
                revised
                if position in manual_override_positions
                else apply_reviewed_pronunciations(
                    revised,
                    entries_by_position.get(position, []),
                )
                for position, revised in enumerate(output)
            ]
        return output, model_name

    from copy import deepcopy
    from types import SimpleNamespace

    from ..providers.tts_optimization import optimize_texts, speech_optimization_mode

    resolved = context._with_database_llm_settings(
        dict(settings), "tts_optimization", session_id=session_id
    )
    llm_settings = SimpleNamespace(
        provider_configs=resolved["llm_provider_configs"],
        default_model=resolved["llm_default_model"],
        request_timeout_seconds=resolved["request_timeout_seconds"],
    )
    model_name = str(resolved.get("tts_optimization_model") or resolved["llm_default_model"])
    stored_mode = str(resolved.get("speech_optimization_mode") or "").strip().lower()
    legacy_rewrites = stored_mode in {"", "legacy"}
    speech_mode = speech_optimization_mode(resolved)
    from pandrator.logic.dubbing.text_units import clean_text

    from .speech_planning import SPEECH_PROMPT_REVISION, reviewed_spans

    default_language = str(
        resolved.get("language")
        or resolved.get("target_language")
        or resolved.get("source_language")
        or "en"
    )
    voice_language = str(
        resolved.get("voice_language") or resolved.get("language") or default_language
    )
    if pronunciation_voice_language_override:
        voice_language = pronunciation_voice_language_override
    elif pronunciation_language_override:
        voice_language = pronunciation_language_override
    backend = normalize_backend(
        resolved.get("service") or resolved.get("tts_service") or resolved.get("backend") or "*"
    )
    if pronunciation_settings is not None:
        backend = reviewed_backend

    pronunciation_library = PronunciationLibrary(context.database)
    output = list(texts)
    pending_texts: list[str] = []
    pending_positions: list[int] = []
    pending_languages: list[str] = []
    pending_voice_languages: list[str] = []
    segment_state: dict[str, dict[str, Any]] = {}
    known_by_position: dict[int, list[dict[str, Any]]] = {}
    replanned_fallbacks = 0
    with context.database.session() as session:
        cache = ReviewedPronunciationCache(session, session_id=session_id)
        for segment_id in segment_ids:
            segment = load_block(session, segment_id)
            if segment is not None:
                segment_state[segment_id] = {
                    "optimized_text": segment.optimized_text,
                    "optimization_source_hash": segment.optimization_source_hash,
                    "optimization_status": segment.optimization_status,
                    "optimization_model": segment.optimization_model,
                    "optimization_reviewed": segment.optimization_reviewed,
                    "speech_plan": deepcopy(segment.speech_plan_json or {}),
                    "language": str(segment.language or default_language),
                }
        for position, (segment_id, text) in enumerate(zip(segment_ids, texts, strict=True)):
            state = segment_state.get(segment_id, {})
            language = pronunciation_language_override or str(
                state.get("language") or default_language
            )
            known = (
                cache.resolve(
                    text,
                    language=language,
                    backend=backend,
                )
                if apply_reviewed
                else []
            )
            known_by_position[position] = known
            source_hash = context._optimization_text_hash(text)
            plan_source_hash = context._optimization_text_hash(clean_text(text))
            plan = dict(state.get("speech_plan") or {})
            current_known_signature = _spans_signature(reviewed_spans(text, known))
            planned_known_signature = _spans_signature(plan.get("known_pronunciations"))
            persisted_language = str(plan.get("language") or "").strip()
            persisted_voice_language = str(plan.get("voice_language") or "").strip()
            plan_context_matches = True
            if (
                pronunciation_language_override
                or pronunciation_voice_language_override
                or persisted_language
                or persisted_voice_language
            ):
                # An explicitly selected alternate language changes the speech
                # planning contract. Legacy plans without these fields must
                # not silently cross that boundary. When persisted fields are
                # present, ordinary reuse also requires them to match.
                plan_context_matches = bool(
                    persisted_language
                    and persisted_voice_language
                    and persisted_language.casefold() == language.casefold()
                    and persisted_voice_language.casefold() == voice_language.casefold()
                )
            compiled_with_pronunciations = False
            reusable = bool(
                state
                and state.get("optimized_text")
                and state.get("optimization_source_hash") == source_hash
                and state.get("optimization_status") in {"optimized", "reviewed"}
            )
            if reusable and state.get("optimization_status") != "reviewed":
                legacy_rewritten = bool(
                    legacy_rewrites
                    and not _plan_with_current_block_end(plan, {})
                    and state.get("optimization_model") == model_name
                )
                compiled_with_pronunciations = not legacy_rewritten
                reusable = legacy_rewritten or bool(
                    plan
                    and plan.get("status") != "safe_fallback"
                    and plan.get("source_hash") == plan_source_hash
                    and plan.get("mode_requested") == speech_mode
                    and plan.get("model") == model_name
                    and plan.get("prompt_revision") == SPEECH_PROMPT_REVISION
                    and planned_known_signature == current_known_signature
                    and plan_context_matches
                )
            if reusable:
                revised = str(state["optimized_text"])
                if apply_reviewed and legacy_rewrites and not compiled_with_pronunciations:
                    revised = apply_reviewed_pronunciations(
                        revised,
                        known_by_position.get(position, []),
                    )
                output[position] = revised
                continue
            if plan.get("status") == "safe_fallback" and state.get("optimization_status") in {
                "optimized",
                "reviewed",
            }:
                replanned_fallbacks += 1
            pending_positions.append(position)
            pending_texts.append(text)
            pending_languages.append(language)
            pending_voice_languages.append(voice_language)

    known_by_key = {
        (pending_texts[local_index], pending_languages[local_index]): known_by_position[position]
        for local_index, position in enumerate(pending_positions)
    }
    if cancel_event.is_set():
        return output, model_name

    guarded_runs: dict[str, bool] = {}

    # Read and written in one write transaction, so a pause set meanwhile is kept.
    with context.database.immediate_session() as session:
        require_job_lease(session)
        # The wording this pass writes is run output, like a take: it belongs to
        # the block, and every revision that lists the block sees it. Edits by
        # people and tools go through block_successors.own_block instead.
        blocks = [load_block(session, segment_ids[position]) for position in pending_positions]
        with _own_wording(
            session, [block.id for block in blocks if block is not None], guarded_runs
        ):
            for segment in blocks:
                if segment is not None:
                    segment.optimization_status = "running"
                    segment.optimization_reviewed = False
                    segment.optimization_model = model_name
                    segment.speech_plan_json = _block_end_keys(segment.speech_plan_json)
                    segment.updated_at = context.utcnow()

    if not pending_texts:
        return output, model_name
    if replanned_fallbacks:
        from ..providers.tts_optimization import replan_passages_message

        progress(0.0, replan_passages_message(replanned_fallbacks))

    def resolve_pending_pronunciations(
        _text: str,
        _language: str,
    ) -> list[dict[str, Any]]:
        # Structured optimization calls this from worker threads. Resolution
        # was performed before dispatch so workers never share ORM sessions.
        return deepcopy(known_by_key.get((_text, _language), []))

    def persist_plan_batch(
        items: list[tuple[int, str, dict[str, Any]]],
    ) -> None:
        nonlocal planned_fallbacks
        if cancel_event.is_set():
            return
        planned: list[tuple[int, str, dict[str, Any]]] = []
        for local_index, revised, plan in items:
            position = pending_positions[local_index]
            if plan.get("status") == "safe_fallback":
                planned_fallbacks += 1
            plan["language"] = pending_languages[local_index]
            plan["voice_language"] = pending_voice_languages[local_index]
            proposals: list[dict[str, Any]] = []
            if bool(resolved.get("speech_plan_save_proposals", True)):
                proposals = context._save_speech_plan_proposals(
                    library=pronunciation_library,
                    session_id=session_id,
                    plan=plan,
                    backend=backend,
                    model_name=model_name,
                    default_language=pending_languages[local_index],
                )
            plan["proposals"] = proposals
            planned.append((position, revised, plan))
        # One write for the batch: a guard is moved once for all of it.
        with context.database.immediate_session() as session:
            require_job_lease(session)
            blocks = [
                (load_block(session, segment_ids[position]), position, revised, plan)
                for position, revised, plan in planned
            ]
            with _own_wording(
                session, [item[0].id for item in blocks if item[0] is not None], guarded_runs
            ):
                for segment, position, revised, plan in blocks:
                    if segment is None:
                        continue
                    segment.optimized_text = revised
                    segment.speech_plan_json = _plan_with_current_block_end(
                        plan, segment.speech_plan_json
                    )
                    segment.optimization_status = "optimized"
                    segment.optimization_source_hash = context._optimization_text_hash(
                        texts[position]
                    )
                    segment.optimization_reviewed = False
                    segment.optimization_model = model_name
                    segment.updated_at = context.utcnow()

    recorded_unit_usage = False
    planned_fallbacks = 0

    def record_unit_usage(_key: str, unit: dict[str, Any]) -> None:
        nonlocal recorded_unit_usage
        context._record_usage(
            session_id,
            "tts_optimization",
            resolved,
            SimpleNamespace(
                cost=float(unit.get("cost") or 0.0),
                response_count=int(unit.get("response_count") or 0),
                usage=dict(unit.get("usage") or {}),
                cost_sources=tuple(unit.get("cost_sources") or ()),
            ),
            job_id=job_id,
            generation_run_id=generation_run_id,
        )
        recorded_unit_usage = True

    def settle_unfinished() -> None:
        with context.database.immediate_session() as session:
            require_job_lease(session)
            blocks = [load_block(session, segment_ids[position]) for position in pending_positions]
            unfinished = [
                block
                for block in blocks
                if block is not None and block.optimization_status == "running"
            ]
            with _own_wording(session, [block.id for block in unfinished], guarded_runs):
                for segment in unfinished:
                    previous = segment_state[segment.id]
                    segment.speech_plan_json = _plan_with_current_block_end(
                        deepcopy(previous["speech_plan"]), segment.speech_plan_json
                    )
                    if cancel_event.is_set():
                        segment.optimization_status = previous["optimization_status"]
                        segment.optimization_model = previous["optimization_model"]
                        segment.optimization_reviewed = previous["optimization_reviewed"]
                    else:
                        segment.optimization_status = "failed"
                    segment.updated_at = context.utcnow()

    try:
        optimized, usage = optimize_texts(
            pending_texts,
            resolved,
            llm_settings,
            model_name,
            cancel_event,
            progress,
            on_plan_batch=persist_plan_batch,
            known_pronunciation_resolver=resolve_pending_pronunciations,
            languages=pending_languages,
            voice_languages=pending_voice_languages,
            on_unit_completed=record_unit_usage,
        )
    except Exception as error:
        partial = getattr(error, "result", None)
        if partial is not None:
            context._record_usage(
                session_id,
                "tts_optimization",
                resolved,
                partial,
                job_id=job_id,
                generation_run_id=generation_run_id,
            )
        settle_unfinished()
        raise
    if cancel_event.is_set():
        settle_unfinished()
        return output, model_name
    for local_index, revised in enumerate(optimized):
        position = pending_positions[local_index]
        output[position] = revised
    if not recorded_unit_usage:
        context._record_usage(
            session_id,
            "tts_optimization",
            resolved,
            usage,
            job_id=job_id,
            generation_run_id=generation_run_id,
        )
    if planned_fallbacks:
        from ..providers.tts_optimization import own_words_message

        progress(1.0, own_words_message(planned_fallbacks))
    return output, model_name
