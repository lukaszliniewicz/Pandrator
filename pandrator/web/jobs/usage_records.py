"""What language models and speech services have used, and what it has cost."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select

from ..db.database import Database
from ..db.models import UsageEvent
from ..settings.settings_policy import selected_translation_backend


class UsageRecords:
    """The usage of a project's stages."""

    def __init__(self, database: Database):
        self.database = database

    def record(
        self,
        session_id: str,
        stage: str,
        settings: dict[str, Any],
        result,
        *,
        job_id: str | None = None,
        artifact_id: str | None = None,
        generation_run_id: str | None = None,
        agent_run_id: str | None = None,
        request_key: str | None = None,
        running_total: bool = False,
    ) -> None:
        """Enter what a stage has used.

        What an agent run enters again under the same ``request_key`` is another
        paid attempt and adds up, unless it is the ``running_total`` so far.
        """
        sources = tuple(getattr(result, "cost_sources", ()) or ())
        single_source = str(getattr(result, "cost_source", "") or "")
        if single_source and single_source not in sources:
            sources = (*sources, single_source)
        raw_cost = getattr(result, "cost", None)
        cost = (
            float(raw_cost)
            if raw_cost is not None and (sources or float(raw_cost) != 0.0)
            else None
        )
        raw_usage = getattr(result, "usage", {})
        usage = raw_usage if isinstance(raw_usage, dict) else {}
        response_count = int(getattr(result, "response_count", 0) or 0)
        if not response_count:
            try:
                response_count = int(usage.get("provider_response_count") or 0)
            except (TypeError, ValueError):
                response_count = 0
        if cost is None and not response_count and not usage:
            return
        model = str(
            settings.get(f"{stage}_model")
            or settings.get("model_name")
            or settings.get("llm_default_model")
            or settings.get("default_model")
            or "default"
        )
        if stage == "translation" and selected_translation_backend(settings) == "deepl":
            model = "deepl"
        provider = model.split("/", 1)[0] if "/" in model else "default"
        commercial = _llm_usage_is_commercial(settings, model, cost is not None)
        from ..ownership.usage_identity import bind_usage_ownership

        with self.database.immediate_session() as session:
            candidate = UsageEvent(
                session_id=session_id,
                stage=stage,
                job_id=job_id or None,
                artifact_id=artifact_id or None,
                generation_run_id=generation_run_id or None,
                agent_run_id=agent_run_id or None,
                request_key=request_key or None,
                provider_key=provider,
                model_id=model,
            )
            owner = bind_usage_ownership(session, candidate)
            event = None
            if agent_run_id and request_key:
                event = session.scalar(
                    select(UsageEvent).where(
                        UsageEvent.agent_run_id == agent_run_id,
                        UsageEvent.request_key == request_key,
                    )
                )
            if event is None:
                event = candidate
                session.add(event)
                event.raw_usage_json = {
                    "response_count": 0,
                    "commercial": commercial,
                    "estimated": False,
                }
            else:
                if bind_usage_ownership(session, event) != owner:
                    raise ValueError("The usage replay belongs to another owner.")
                for field in ("session_id", "generation_run_id", "agent_run_id"):
                    previous, submitted = getattr(event, field), getattr(candidate, field)
                    if previous is not None and submitted is not None and previous != submitted:
                        raise ValueError("The usage replay references another execution root.")
                if running_total:
                    event.input_tokens = event.cached_input_tokens = event.output_tokens = 0
                    event.cost_usd = event.cost_source = None
                    event.raw_usage_json = {}
                else:
                    event.raw_usage_json = dict(event.raw_usage_json or {})
            event.job_id = job_id or event.job_id
            event.artifact_id = artifact_id or event.artifact_id
            bind_usage_ownership(session, event)
            event.provider_key = provider
            event.model_id = model
            event.input_tokens = int(event.input_tokens or 0) + int(usage.get("prompt_tokens") or 0)
            event.cached_input_tokens = int(event.cached_input_tokens or 0) + int(
                usage.get("cached_prompt_tokens") or 0
            )
            event.output_tokens = int(event.output_tokens or 0) + int(
                usage.get("completion_tokens") or 0
            )
            if cost is not None:
                event.cost_usd = float(event.cost_usd or 0.0) + cost
            cost_sources = [item for item in str(event.cost_source or "").split(",") if item]
            event.cost_source = ",".join(dict.fromkeys([*cost_sources, *sources])) or None
            raw_usage = event.raw_usage_json
            raw_usage["response_count"] = int(raw_usage.get("response_count") or 0) + response_count
            raw_usage["commercial"] = commercial
            raw_usage["estimated"] = False
            for key, value in usage.items():
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    previous = raw_usage.get(key)
                    if isinstance(value, float) or isinstance(previous, float):
                        raw_usage[key] = float(previous or 0.0) + float(value)
                    else:
                        raw_usage[key] = int(previous or 0) + int(value)
                else:
                    raw_usage[key] = value
            event.raw_usage_json = raw_usage


def record_transcription(
    database: Database, session_id: str, job_id: str, result: Any, usage: Any
) -> str | None:
    """Enter what a cloud service has transcribed, at the price it publishes.

    It is entered as soon as the service has answered: it costs the same if
    something goes wrong afterwards. Returns nothing for a model on this computer.
    """
    if not isinstance(usage, dict) or not usage.get("billable_audio_seconds"):
        return None
    from ..ownership.usage_identity import bind_usage_ownership

    engine = str(result.engine)
    event = UsageEvent(
        session_id=session_id,
        job_id=job_id or None,
        stage="transcription",
        provider_key=engine,
        model_id=str((getattr(result, "routing", None) or {}).get("model") or engine),
        cost_usd=usage.get("estimated_cost_usd"),
        cost_source=usage.get("cost_source") or None,
        raw_usage_json={**usage, "commercial": True, "estimated": True, "response_count": 1},
    )
    with database.immediate_session() as session:
        bind_usage_ownership(session, event)
        session.add(event)
        session.flush()
        return event.id


def _llm_usage_is_commercial(settings: dict[str, Any], model: str, has_price: bool) -> bool:
    if has_price:
        return True
    if selected_translation_backend(settings) == "deepl":
        return True
    provider = model.split("/", 1)[0].lower() if "/" in model else ""
    if provider in {"ollama", "lm_studio", "local", "custom_local"}:
        return False
    for record in settings.get("llm_provider_configs", []):
        if not isinstance(record, dict):
            continue
        models = {str(item) for item in record.get("models", [])}
        if model not in models and str(record.get("default_model") or "") != model:
            continue
        api_base = str(record.get("api_base") or "").lower()
        if any(host in api_base for host in ("127.0.0.1", "localhost", "0.0.0.0")):
            return False
        return str(record.get("kind") or "commercial").lower() != "local"
    return bool(provider and provider not in {"ollama", "local"})


def tts_usage_event(
    session_id: str,
    settings: dict[str, Any],
    text: str,
    duration_ms: int,
    *,
    job_id: str | None = None,
    artifact_id: str | None = None,
    generation_run_id: str | None = None,
) -> UsageEvent | None:
    from pandrator.logic.tts_handler import estimate_tts_usage

    usage = estimate_tts_usage(text, duration_ms, settings)
    if usage is None:
        return None
    return UsageEvent(
        session_id=session_id or None,
        job_id=job_id or None,
        artifact_id=artifact_id or None,
        generation_run_id=generation_run_id or None,
        stage="tts_generation",
        provider_key=str(usage["provider"]),
        model_id=str(usage["model"]),
        input_tokens=int(usage.get("input_tokens") or 0),
        output_tokens=int(usage.get("output_audio_tokens") or 0),
        cost_usd=usage.get("cost_usd"),
        cost_source=str(usage.get("cost_source") or "") or None,
        raw_usage_json=usage,
    )
