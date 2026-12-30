"""Durable, all-or-nothing optimization of prepared speech units."""

from __future__ import annotations

from copy import deepcopy
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import select

from ..credentials.credentials import is_sensitive_field
from ..db import models as m
from ..jobs.agentic_runs import stable_payload_hash
from ..providers.provider_settings import build_llm_settings
from ..settings.settings_policy import RevisionConflict
from .finished_units import FinishedUnits
from .speech_plan_workspace import (
    preparation_guard,
    prepare_speech_plan,
    prepare_speech_plan_data,
    selected_text,
)

MARKED_TEXT_REFUSAL = (
    "This text carries speech markup, whose places would no longer match a changed wording. "
    "Optimise and review the text before it is annotated, then prepare the speech plan "
    "without final-unit optimisation."
)


def _job_settings(settings: dict[str, Any]) -> dict[str, Any]:
    """Persist the resolved controls, never credentials or provider configs."""
    return {key: deepcopy(value) for key, value in settings.items() if not is_sensitive_field(key)}


def resolve_speech_model(
    services, settings: dict[str, Any], *, session_id: str | None = None
) -> str:
    """Resolve a default before enqueue, without making an inference request."""
    if bool(settings.get("llm_tts_document_optimization")):
        raise ValueError(
            "Document and final-unit speech optimization cannot both run for one preparation. Review the document optimization first, then prepare the speech plan without final-unit optimization."
        )
    if str(settings.get("llm_tts_annotation_mode") or "off").strip().lower() != "off":
        raise ValueError(
            "Dialogue or speaker annotation must be completed and reviewed before final-unit speech optimization."
        )
    requested = str(
        settings.get("tts_optimization_model") or settings.get("llm_model") or ""
    ).strip()
    if requested == "default":
        requested = ""
    _llm_settings, model = build_llm_settings(
        services.database,
        services.paths,
        requested_model=requested,
        request_timeout_seconds=int(settings.get("request_timeout_seconds") or 600),
        session_id=session_id,
    )
    return model


def speech_preparation_resource_keys(services, session_id: str, model: str) -> list[str]:
    """What the job holds: its project, the language model and maybe the card.

    It runs beside voice generation, so a model served by this machine claims
    the card as local speech does.
    """
    llm_settings, _model = build_llm_settings(
        services.database,
        services.paths,
        requested_model=model,
        session_id=session_id,
    )
    keys = [f"session:{session_id}", "service:llm"]
    if _model_runs_here(llm_settings, model):
        keys.append("gpu:default")
    return keys


def _model_runs_here(llm_settings: Any, model: str) -> bool:
    """Whether the provider inference would call for this model is local."""
    from pandrator.logic import llm_handler

    details = llm_handler._resolve_model_request_details(model, llm_settings)
    host = urlsplit(str(details["request_overrides"].get("api_base") or "")).hostname
    if host:
        return host in {"localhost", "127.0.0.1", "::1", "0.0.0.0"}
    return details["provider_key"] == "ollama"


def _request_shape(settings: dict[str, Any], llm_settings: Any, model: str) -> list[Any]:
    """What shapes every request to the model, beside the unit itself."""
    from pandrator.logic import llm_handler

    from ..providers.tts_optimization import speech_optimization_mode
    from .speech_planning import SPEECH_PROMPT_REVISION

    details = llm_handler._resolve_model_request_details(model, llm_settings)
    return [
        SPEECH_PROMPT_REVISION,
        details["model"],
        details["request_overrides"].get("api_base"),
        llm_handler._request_reasoning_effort(details["model_record"], llm_settings),
        speech_optimization_mode(settings),
        settings.get("speech_plan_min_retention"),
    ]


def _book_what_ended_jobs_spent(
    handlers: Any, session_id: str, usage_settings: dict[str, Any], finished: FinishedUnits
) -> None:
    """A job that was ended from outside had no time to enter its costs."""
    spent = finished.spent_by_job()
    with handlers.database.snapshot_session() as session:
        booked = set(
            session.scalars(select(m.UsageEvent.job_id).where(m.UsageEvent.job_id.in_(spent)))
        )
    for job_id, usage in spent.items():
        if job_id not in booked:
            handlers.usage.record(
                session_id, "tts_optimization", usage_settings, usage, job_id=job_id
            )


def enqueue_speech_preparation(
    services,
    session,
    session_id: str,
    *,
    expected_revision: int,
    expected_plan_revision_id: str | None,
    source_artifact_id: str,
    settings: dict[str, Any],
    model: str,
    guard: str,
    selected_artifact_id: str,
    resource_keys: list[str],
) -> dict[str, Any]:
    """Reserve one worker job inside the route's idempotent write transaction."""
    from ..sources.source_management import assert_session_idle

    record = session.get(m.SessionRecord, session_id)
    if record is None:
        raise KeyError(session_id)
    if record.revision != expected_revision or preparation_guard(session, session_id) != guard:
        raise RevisionConflict("The selected text or settings changed. Refresh and try again.")
    if selected_artifact_id != source_artifact_id:
        raise RevisionConflict(
            "The selected text changed. Review its version before preparing a plan."
        )
    source = session.get(m.Artifact, source_artifact_id)
    if source is None or source.session_id != session_id:
        raise ValueError("The planning input must belong to this session.")
    if source.role == "tts_optimized":
        raise ValueError(
            "The selected text has already been optimized at document level. Review that text and prepare without final-unit optimization."
        )
    assert_session_idle(session, session_id)
    plan = session.scalar(select(m.GenerationPlan).where(m.GenerationPlan.session_id == session_id))
    if (plan.active_revision_id if plan else None) != expected_plan_revision_id:
        raise RevisionConflict("The selected speech plan changed. Refresh before rebuilding it.")
    if bool(settings.get("llm_tts_document_optimization")):
        raise ValueError(
            "Document and final-unit speech optimization cannot both run for one preparation. Review the document optimization first, then prepare the speech plan without final-unit optimization."
        )
    if str(settings.get("llm_tts_annotation_mode") or "off").strip().lower() != "off":
        raise ValueError(
            "Dialogue or speaker annotation must be completed and reviewed before final-unit speech optimization."
        )
    frozen = _job_settings(settings)
    frozen["tts_optimization_model"] = model
    job = services.jobs.enqueue_in_session(
        session,
        "speech.prepare",
        {
            "session_id": session_id,
            "source_artifact_id": source_artifact_id,
            "expected_revision": expected_revision,
            "expected_plan_revision_id": expected_plan_revision_id,
            "guard": guard,
            "settings": frozen,
            "model": model,
        },
        session_id=session_id,
        resource_keys=resource_keys,
    )
    job.payload_json = {**job.payload_json, "job_id": job.id}
    session.flush()
    return {"job_id": job.id, "status": "queued", "synthesis_started": False}


def run_speech_preparation(
    handlers, payload: dict[str, Any], progress, cancel_event
) -> dict[str, Any]:
    """Compute outside the write lock, then atomically select a validated plan."""
    from ..providers.tts_optimization import (
        OptimizationUsage,
        optimize_texts,
        own_words_message,
        replan_passages_message,
    )
    from ..settings.workspace_settings import WorkspaceSettingsService
    from ..voices.pronunciations import ReviewedPronunciationCache, normalize_backend
    from ..workflow.workflows import WorkflowService

    services = SimpleNamespace(
        database=handlers.database,
        paths=handlers.paths,
        jobs=handlers.jobs,
        workflow_handlers=handlers,
        workflows=WorkflowService(handlers.database, handlers.jobs),
        workspace_settings=WorkspaceSettingsService(handlers.database),
    )
    session_id = str(payload["session_id"])
    job_id = str(payload["job_id"])
    settings = dict(payload["settings"])
    model = str(payload["model"])
    if (
        not model
        or settings.get("tts_optimization_model") != model
        or not settings.get("llm_tts_optimization")
    ):
        raise ValueError("The queued speech optimization configuration is invalid.")
    if cancel_event.is_set():
        return {}
    current = selected_text(services, session_id)
    if not current or current["artifact_id"] != payload["source_artifact_id"]:
        raise RevisionConflict("The selected text changed before speech preparation.")
    with handlers.database.session() as session:
        if preparation_guard(session, session_id) != payload["guard"]:
            raise RevisionConflict(
                "The selected text or settings changed before speech preparation."
            )
    prepared = prepare_speech_plan_data(
        services,
        session_id,
        str(payload["source_artifact_id"]),
        frozen_settings=settings,
        expected_guard=str(payload["guard"]),
    )
    records = prepared["records"]
    positions = [
        index
        for index, row in enumerate(records)
        if str(row.get("text") or row.get("original_sentence") or "").strip()
    ]
    if not positions:
        raise ValueError("No final speech units remain for optimization.")
    # Known before the first paid request, so said before it.
    if any(
        records[index].get("speech_xml")
        or (records[index].get("speech_plan") or {}).get("speech_xml")
        for index in positions
    ):
        raise ValueError(MARKED_TEXT_REFUSAL)
    texts = [
        str(
            records[index].get("tts_optimized_sentence")
            or records[index].get("text")
            or records[index].get("original_sentence")
            or ""
        ).strip()
        for index in positions
    ]
    languages = [
        str(records[index].get("language") or settings.get("language") or "en")
        for index in positions
    ]
    voice_languages = [
        str(
            records[index].get("voice_language")
            or settings.get("voice_language")
            or languages[local_index]
        )
        for local_index, index in enumerate(positions)
    ]
    apply_reviewed = settings.get("apply_reviewed_pronunciations", True) is not False
    backend = normalize_backend(
        settings.get("service") or settings.get("tts_service") or settings.get("backend") or "*"
    )
    known_by_key: dict[tuple[str, str], list[dict[str, Any]]] = {}
    if apply_reviewed:
        with handlers.database.session() as session:
            cache = ReviewedPronunciationCache(session, session_id=session_id)
            known_by_key = {
                (text, languages[index]): cache.resolve(
                    text, language=languages[index], backend=backend
                )
                for index, text in enumerate(texts)
            }

    def resolve_known(text: str, language: str) -> list[dict[str, Any]]:
        return deepcopy(known_by_key.get((text, language), []))

    llm_settings, resolved_model = build_llm_settings(
        handlers.database,
        handlers.paths,
        requested_model=model,
        request_timeout_seconds=int(settings.get("request_timeout_seconds") or 600),
        session_id=session_id,
    )
    if resolved_model != model:
        raise RevisionConflict("The queued speech optimization model is no longer available.")
    if _model_runs_here(llm_settings, model):
        with handlers.database.session() as session:
            claimed = session.get_one(m.Job, job_id).resource_keys_json or []
        if "gpu:default" not in claimed:
            raise RevisionConflict(
                "The language model changed while the job waited and now runs on this "
                "computer. Prepare the speech plan again."
            )
    shape = _request_shape(settings, llm_settings, model)
    request_keys = [
        stable_payload_hash([shape, text, language, voice, resolve_known(text, language)])
        for text, language, voice in zip(texts, languages, voice_languages, strict=True)
    ]
    finished = FinishedUnits(handlers.files.session_dir(session_id), job_id, request_keys)
    completed_units = finished.completed()
    plans: dict[int, dict[str, Any]] = {}
    captured_usage: dict[str, dict[str, Any]] = {}

    def save_plans(batch):
        for index, _text, plan in batch:
            if index in plans:
                raise ValueError("The optimizer returned a duplicate speech unit.")
            plans[index] = dict(plan)

    def capture_usage(key: str, value: dict[str, Any]) -> None:
        captured_usage[key] = dict(value)
        finished.add(value)

    prior_fallbacks = sum(
        1
        for index in positions
        if str((records[index].get("speech_plan") or {}).get("status") or "") == "safe_fallback"
    )
    if prior_fallbacks:
        progress(0.04, replan_passages_message(prior_fallbacks))
    progress(
        0.05,
        f"Going on after {len(completed_units)} of {len(texts)} speech units"
        if completed_units
        else "Optimizing final speech units",
    )
    usage_settings = {
        **settings,
        "tts_optimization_model": model,
        "llm_provider_configs": llm_settings.provider_configs,
    }
    _book_what_ended_jobs_spent(handlers, session_id, usage_settings, finished)
    try:
        try:
            optimized, usage = optimize_texts(
                texts,
                settings,
                llm_settings,
                model,
                cancel_event,
                lambda fraction, detail: progress(0.05 + 0.85 * fraction, detail),
                on_plan_batch=save_plans,
                known_pronunciation_resolver=resolve_known if apply_reviewed else None,
                languages=languages,
                voice_languages=voice_languages,
                completed_units=completed_units,
                on_unit_completed=capture_usage,
            )
        except Exception as error:
            partial = getattr(error, "result", None)
            if partial is not None:
                handlers.usage.record(
                    session_id,
                    "tts_optimization",
                    usage_settings,
                    partial,
                    job_id=job_id,
                )
            raise
        handlers.usage.record(session_id, "tts_optimization", usage_settings, usage, job_id=job_id)
        captured_usage.clear()
    finally:
        for key, raw in captured_usage.items():
            handlers.usage.record(
                session_id,
                "tts_optimization",
                usage_settings,
                OptimizationUsage(
                    cost=float(raw.get("cost") or 0),
                    response_count=int(raw.get("response_count") or 0),
                    usage=dict(raw.get("usage") or {}),
                    cost_sources=list(raw.get("cost_sources") or []),
                ),
                job_id=job_id,
                request_key=key,
            )
    if cancel_event.is_set():
        raise InterruptedError("Speech preparation was canceled.")
    if len(optimized) != len(positions):
        raise ValueError("The optimizer returned a different number of speech units.")
    updated = deepcopy(records)
    for local_index, (index, revised) in enumerate(zip(positions, optimized, strict=True)):
        if not isinstance(revised, str) or not revised.strip():
            raise ValueError(
                f"The optimizer returned an empty speech unit at position {index + 1}."
            )
        row = updated[index]
        source_markup = row.get("speech_xml") or (row.get("speech_plan") or {}).get("speech_xml")
        if source_markup and revised.strip() != texts[local_index]:
            raise ValueError(MARKED_TEXT_REFUSAL)
        row["tts_optimized_sentence"] = revised.strip()
        if local_index in plans:
            row["speech_plan"] = {
                **dict(row.get("speech_plan") or {}),
                **plans[local_index],
                "model": model,
            }
    prepared["records"] = updated
    prepared["settings"] = {
        **settings,
        "llm_tts_optimization": False,
        "_prepared_for_review": True,
        "_final_unit_optimization_model": model,
        "_final_unit_optimization_settings": {
            key: value
            for key, value in settings.items()
            if key.startswith(("llm_tts_", "speech_optimization_", "speech_plan_"))
            or key
            in {
                "tts_optimization_model",
                "llm_concurrent_calls",
                "apply_reviewed_pronunciations",
            }
        },
    }
    if cancel_event.is_set():
        raise InterruptedError("Speech preparation was canceled.")
    progress(0.95, "Saving optimized speech plan")
    with handlers.database.immediate_session() as session:
        if cancel_event.is_set():
            raise InterruptedError("Speech preparation was canceled.")
        result = prepare_speech_plan(
            services,
            session,
            session_id,
            expected_revision=int(payload["expected_revision"]),
            expected_plan_revision_id=payload.get("expected_plan_revision_id"),
            prepared=prepared,
            owning_job_id=job_id,
        )
    finished.forget()
    fallback_count = sum(
        1
        for plan in plans.values()
        if isinstance(plan, dict) and plan.get("status") == "safe_fallback"
    )
    if fallback_count:
        progress(
            1.0,
            f"Optimized speech plan ready for review ({own_words_message(fallback_count)})",
        )
    else:
        progress(1.0, "Optimized speech plan ready for review")
    return result
