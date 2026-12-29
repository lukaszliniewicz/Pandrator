"""Previewable, structure-preserving LLM optimization for spoken output."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextvars import copy_context
from dataclasses import dataclass, field
from threading import Event, Lock
from typing import Any

from pandrator.logic.dubbing.text_units import clean_text
from pandrator.logic.llm_handler import ChatCompletionResult, merge_failed_worker_usage

UnitCompletedCallback = Callable[[str, dict[str, Any]], None]


@dataclass(slots=True)
class OptimizationUsage:
    cost: float = 0.0
    response_count: int = 0
    usage: dict[str, int] = field(default_factory=dict)
    cost_sources: list[str] = field(default_factory=list)

    def add(self, result: ChatCompletionResult) -> None:
        raw_usage = result.usage if isinstance(result.usage, dict) else {}
        try:
            count = int(raw_usage.get("provider_response_count") or 0)
        except (TypeError, ValueError):
            count = 0
        self.response_count += count if count > 0 else 1
        self.cost += float(result.cost or 0.0)
        for key, value in raw_usage.items():
            if isinstance(value, (int, float)):
                self.usage[key] = self.usage.get(key, 0) + int(value)
        for source in str(result.cost_source or "").split(","):
            if source and source not in self.cost_sources:
                self.cost_sources.append(source)

    def merge(self, other: OptimizationUsage) -> None:
        self.response_count += other.response_count
        self.cost += other.cost
        for key, value in other.usage.items():
            self.usage[key] = self.usage.get(key, 0) + int(value)
        self.cost_sources.extend(other.cost_sources)


def own_words_message(count: int) -> str:
    """Plain wording for passages left in their own words by the model."""
    if count == 1:
        return (
            "1 passage keeps its own words: the model's answer for it "
            "could not be used"
        )
    return (
        f"{count} passages keep their own words: the model's answer for them "
        "could not be used"
    )


def replan_passages_message(count: int) -> str:
    """Plain wording for a pass that plans failed passages again."""
    return (
        f"Planning {count} passage{'s' if count != 1 else ''} again "
        "that the model could not plan before"
    )


def _run_batch_pool(
    batches: list[list[tuple[int, str]]],
    *,
    workers: int,
    completion_func: Callable[..., ChatCompletionResult] | None,
    process: Callable[[list[tuple[int, str]]], Any],
    on_result: Callable[[Any], None],
    thread_name_prefix: str,
) -> None:
    """Keep at most one batch per worker in flight and stop at the first error."""
    executor = ThreadPoolExecutor(
        max_workers=max(1, workers), thread_name_prefix=thread_name_prefix
    )
    pending: dict[Any, list[tuple[int, str]]] = {}
    batch_iterator = iter(batches)

    def submit_next() -> bool:
        try:
            batch = next(batch_iterator)
        except StopIteration:
            return False
        if completion_func is None:
            future = executor.submit(process, batch)
        else:
            future = executor.submit(copy_context().run, process, batch)
        pending[future] = batch
        return True

    try:
        for _ in range(min(max(1, workers), len(batches))):
            submit_next()
        while pending:
            done, _ = wait(tuple(pending), return_when=FIRST_COMPLETED)
            first_error: BaseException | None = None
            for future in done:
                pending.pop(future, None)
                try:
                    result = future.result()
                except BaseException as error:
                    if first_error is None:
                        first_error = error
                    continue
                try:
                    on_result(result)
                except BaseException as error:
                    if first_error is None:
                        first_error = error
            if first_error is not None:
                failed_workers: list[BaseException] = []
                for future in [item for item in pending if item.done()]:
                    pending.pop(future, None)
                    if future.cancelled():
                        continue
                    try:
                        on_result(future.result())
                    except BaseException as worker_error:
                        failed_workers.append(worker_error)
                merge_failed_worker_usage(first_error, failed_workers)
                raise first_error
            while len(pending) < max(1, workers):
                if not submit_next():
                    break
    except BaseException as error:
        for future in pending:
            future.cancel()
        executor.shutdown(wait=True, cancel_futures=True)
        failed_workers = []
        for future in list(pending):
            if future.done() and not future.cancelled():
                try:
                    on_result(future.result())
                except BaseException as worker_error:
                    failed_workers.append(worker_error)
        merge_failed_worker_usage(error, failed_workers)
        raise
    else:
        executor.shutdown(wait=True)


def optimization_unit_key(indexes: list[int], *, stage: int = 0) -> str:
    digest = hashlib.sha256(
        json.dumps(indexes, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:12]
    return f"tts-optimization:{indexes[0]}-{indexes[-1]}:{digest}:stage-{stage}"


def _restore_optimization_unit(
    indexes: list[int],
    *,
    stage: int,
    completed_units: Mapping[str, Mapping[str, Any]] | None,
) -> tuple[dict[int, str], OptimizationUsage] | None:
    if not completed_units:
        return None
    key = optimization_unit_key(indexes, stage=stage)
    raw = completed_units.get(key)
    if raw is None:
        return None
    if [int(value) for value in raw.get("original_indices", [])] != indexes:
        raise ValueError(
            f"Speech-optimization checkpoint {key} has mismatched indexes."
        )
    raw_items = raw.get("items")
    if not isinstance(raw_items, list):
        raise TypeError(f"Speech-optimization checkpoint {key} has no items.")
    restored: dict[int, str] = {}
    for item in raw_items:
        if not isinstance(item, Mapping):
            raise TypeError(
                f"Speech-optimization checkpoint {key} has an invalid item."
            )
        try:
            index = int(item["index"])
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError(
                f"Speech-optimization checkpoint {key} has an invalid index."
            ) from error
        text = clean_text(str(item.get("text") or ""))
        if index not in indexes or index in restored or not text:
            raise ValueError(f"Speech-optimization checkpoint {key} has invalid items.")
        restored[index] = text
    if set(restored) != set(indexes):
        raise ValueError(f"Speech-optimization checkpoint {key} is incomplete.")
    raw_usage = raw.get("usage")
    try:
        unit_usage = OptimizationUsage(
            cost=float(raw.get("cost") or 0.0),
            response_count=int(raw.get("response_count") or 0),
            usage=(
                {str(name): int(value or 0) for name, value in raw_usage.items()}
                if isinstance(raw_usage, Mapping)
                else {}
            ),
            cost_sources=[
                str(source)
                for source in raw.get("cost_sources", [])
                if str(source or "")
            ],
        )
    except (TypeError, ValueError) as error:
        raise ValueError(
            f"Speech-optimization checkpoint {key} has invalid metrics."
        ) from error
    return restored, unit_usage


def speech_optimization_mode(settings: Mapping[str, Any]) -> str:
    """The speech-planning mode; a stored legacy mode reads as guarded."""
    mode = str(settings.get("speech_optimization_mode") or "").strip().lower()
    return "flexible" if mode == "flexible" else "guarded"


def optimize_texts(
    texts: list[str],
    settings: dict[str, Any],
    llm_settings: Any,
    model_name: str,
    cancel_event: Event,
    progress: Callable[[float, str | None], None],
    *,
    on_batch: Callable[[list[tuple[int, str]]], None] | None = None,
    on_plan_batch: Callable[[list[tuple[int, str, dict[str, Any]]]], None]
    | None = None,
    known_pronunciation_resolver: Callable[[str, str], list[dict[str, Any]]]
    | None = None,
    languages: list[str] | None = None,
    voice_languages: list[str] | None = None,
    completed_units: Mapping[str, Mapping[str, Any]] | None = None,
    on_unit_completed: UnitCompletedCallback | None = None,
    completion_func: Callable[..., ChatCompletionResult] | None = None,
) -> tuple[list[str], OptimizationUsage]:
    """Optimize indexed text units in JSON batches while retaining order and count."""

    return _optimize_with_speech_plans(
        texts,
        settings,
        llm_settings,
        model_name,
        cancel_event,
        progress,
        mode=speech_optimization_mode(settings),
        on_batch=on_batch,
        on_plan_batch=on_plan_batch,
        known_pronunciation_resolver=known_pronunciation_resolver,
        languages=languages,
        voice_languages=voice_languages,
        completed_units=completed_units,
        on_unit_completed=on_unit_completed,
        completion_func=completion_func,
    )


def _optimize_with_speech_plans(
    texts: list[str],
    settings: dict[str, Any],
    llm_settings: Any,
    model_name: str,
    cancel_event: Event,
    progress: Callable[[float, str | None], None],
    *,
    mode: str,
    on_batch: Callable[[list[tuple[int, str]]], None] | None,
    on_plan_batch: Callable[[list[tuple[int, str, dict[str, Any]]]], None] | None,
    known_pronunciation_resolver: Callable[[str, str], list[dict[str, Any]]] | None,
    languages: list[str] | None,
    voice_languages: list[str] | None,
    completed_units: Mapping[str, Mapping[str, Any]] | None,
    on_unit_completed: UnitCompletedCallback | None,
    completion_func: Callable[..., ChatCompletionResult] | None = None,
) -> tuple[list[str], OptimizationUsage]:
    """Plan stable units in optional transport batches with per-unit validation."""
    from .speech_planning import (
        SPEECH_PROMPT_REVISION,
        plan_speech_text,
        plan_speech_text_batch,
    )

    workers = max(1, min(16, int(settings.get("llm_concurrent_calls") or 1)))
    batch_size = max(1, min(64, int(settings.get("llm_tts_batch_size") or 1)))
    default_language = str(
        settings.get("language")
        or settings.get("target_language")
        or settings.get("source_language")
        or "en"
    )
    default_voice_language = str(
        settings.get("voice_language") or settings.get("language") or default_language
    )
    output = list(texts)
    usage = OptimizationUsage()
    populated = [(index, text) for index, text in enumerate(texts) if text.strip()]
    if not populated:
        progress(1.0, "No non-empty text units require speech planning")
        return output, usage
    progress(
        0.0,
        f"Preparing speech plans for {len(populated)} text units",
    )
    try:
        structured_attempts = max(
            1,
            min(
                5,
                int(settings.get("speech_plan_structured_max_attempts") or 2),
            ),
        )
    except (TypeError, ValueError):
        structured_attempts = 2

    checkpoint_lock = Lock()

    def restore(index: int) -> tuple[int, str, dict[str, Any], OptimizationUsage] | None:
        unit_key = optimization_unit_key([index], stage=0)
        raw = completed_units.get(unit_key, {}) if completed_units else {}
        raw_plan = raw.get("plan") if isinstance(raw, Mapping) else None
        if not (
            isinstance(raw_plan, Mapping)
            and raw_plan.get("prompt_revision") == SPEECH_PROMPT_REVISION
            and raw_plan.get("status") != "safe_fallback"
        ):
            return None
        restored = _restore_optimization_unit(
            [index],
            stage=0,
            completed_units=completed_units,
        )
        if restored is None:
            return None
        restored_items, restored_usage = restored
        return (
            index,
            restored_items[index],
            dict(raw_plan),
            restored_usage,
        )

    def context(index: int, text: str) -> dict[str, Any]:
        language = (
            str(languages[index] or default_language)
            if languages and index < len(languages)
            else default_language
        )
        voice_language = (
            str(voice_languages[index] or default_voice_language)
            if voice_languages and index < len(voice_languages)
            else default_voice_language
        )
        known = (
            known_pronunciation_resolver(text, language)
            if known_pronunciation_resolver is not None
            else []
        )
        return {
            "text": text,
            "language": language,
            "voice_language": voice_language,
            "known_pronunciations": known,
        }

    def checkpoint(
        index: int,
        revised: str,
        plan: dict[str, Any],
        unit_usage: OptimizationUsage,
    ) -> None:
        if on_unit_completed is None:
            return
        payload = {
            "version": 1,
            "kind": "tts_optimization_plan",
            "stage": 0,
            "original_indices": [index],
            "items": [{"index": index, "text": revised}],
            "plan": plan,
            "cost": unit_usage.cost,
            "response_count": unit_usage.response_count,
            "usage": unit_usage.usage,
            "cost_sources": unit_usage.cost_sources,
        }
        with checkpoint_lock:
            on_unit_completed(optimization_unit_key([index], stage=0), payload)

    def process(batch: list[tuple[int, str]]):
        if cancel_event.is_set():
            return [
                (index, text, {}, OptimizationUsage()) for index, text in batch
            ], OptimizationUsage()
        completed_items: list[tuple[int, str, dict[str, Any], OptimizationUsage]] = []
        pending: list[tuple[int, str]] = []
        batch_usage = OptimizationUsage()
        for index, text in batch:
            restored = restore(index)
            if restored is None:
                pending.append((index, text))
            else:
                completed_items.append(restored)
                batch_usage.merge(restored[3])
        if not pending:
            return completed_items, batch_usage

        contexts = [context(index, text) for index, text in pending]
        if len(contexts) == 1:
            if completion_func is None:
                result = plan_speech_text(
                    contexts[0]["text"],
                    language=contexts[0]["language"],
                    voice_language=contexts[0]["voice_language"],
                    mode=mode,
                    model_name=model_name,
                    llm_settings=llm_settings,
                    known_pronunciations=contexts[0]["known_pronunciations"],
                    cancel_event=cancel_event,
                    min_retention=float(settings.get("speech_plan_min_retention") or 0.9),
                    max_attempts_per_mode=structured_attempts,
                )
            else:
                result = plan_speech_text(
                    contexts[0]["text"],
                    language=contexts[0]["language"],
                    voice_language=contexts[0]["voice_language"],
                    mode=mode,
                    model_name=model_name,
                    llm_settings=llm_settings,
                    known_pronunciations=contexts[0]["known_pronunciations"],
                    cancel_event=cancel_event,
                    min_retention=float(settings.get("speech_plan_min_retention") or 0.9),
                    max_attempts_per_mode=structured_attempts,
                    completion_func=completion_func,
                )
            results = [result]
            responses = result.responses
        else:
            if completion_func is None:
                planned = plan_speech_text_batch(
                    contexts,
                    mode=mode,
                    model_name=model_name,
                    llm_settings=llm_settings,
                    cancel_event=cancel_event,
                    min_retention=float(settings.get("speech_plan_min_retention") or 0.9),
                    max_attempts_per_mode=structured_attempts,
                )
            else:
                planned = plan_speech_text_batch(
                    contexts,
                    mode=mode,
                    model_name=model_name,
                    llm_settings=llm_settings,
                    cancel_event=cancel_event,
                    min_retention=float(settings.get("speech_plan_min_retention") or 0.9),
                    max_attempts_per_mode=structured_attempts,
                    completion_func=completion_func,
                )
            results = planned.results
            responses = planned.responses
        request_usage = OptimizationUsage()
        for response in responses:
            request_usage.add(response)
        batch_usage.merge(request_usage)
        for offset, ((index, _text), result) in enumerate(
            zip(pending, results, strict=True)
        ):
            # Shared batch usage is stored once so checkpoint restoration neither
            # loses nor multiplies provider cost/token accounting.
            checkpoint_usage = request_usage if offset == 0 else OptimizationUsage()
            checkpoint(index, result.text, result.plan, checkpoint_usage)
            completed_items.append((index, result.text, result.plan, checkpoint_usage))
        completed_items.sort(key=lambda item: item[0])
        return completed_items, batch_usage

    completed = 0
    batches = [
        populated[offset : offset + batch_size]
        for offset in range(0, len(populated), batch_size)
    ]

    def handle_plan_result(result) -> None:
        nonlocal completed
        revised_items, batch_usage = result
        public_items = [
            (index, revised) for index, revised, _plan, _usage in revised_items
        ]
        plan_items = [
            (index, revised, plan) for index, revised, plan, _usage in revised_items
        ]
        for index, revised in public_items:
            output[index] = revised
        usage.merge(batch_usage)
        if on_batch:
            on_batch(public_items)
        if on_plan_batch:
            on_plan_batch(plan_items)
        completed += len(revised_items)
        progress(
            completed / max(1, len(populated)),
            f"Planned speech for {completed} of {len(populated)} text units",
        )

    _run_batch_pool(
        batches,
        workers=workers,
        completion_func=completion_func,
        process=process,
        on_result=handle_plan_result,
        thread_name_prefix="speech-plan",
    )
    return output, usage
