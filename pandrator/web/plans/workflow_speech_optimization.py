"""Speech optimization and incremental persistence with explicit worker ports."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from pandrator.logic.cancellable_process import ProcessCancelled
from pandrator.logic.speaker_labels import strip_matching_speaker_label

from ..db.models import (
    Artifact,
    Document,
    DocumentRevision,
    Segment,
)
from ..jobs.workflow_generation_protocols import Progress
from ..jobs.workflow_text_protocols import (
    BeginAgenticOperationProtocol,
    RecordUsageProtocol,
    SaveSpeechPlanProposalsProtocol,
    StoreSrtDocumentProtocol,
)
from ..subtitles.subtitle_sources import labels_left_in_text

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
