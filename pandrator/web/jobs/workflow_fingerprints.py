"""Semantic workflow settings fingerprints shared by readers and execution."""

from __future__ import annotations

from typing import Any

from pandrator.logic.dubbing.settings import normalize_correction_style
from pandrator.logic.dubbing.srt_utils import timing_context_mode_from_settings

from ..settings.settings_policy import BUILTIN_DEFAULTS, RUNTIME_SETTING_ALIASES

# The hardware and the time limits do not change what a stage makes.
_WITHOUT_EFFECT = frozenset(
    {
        "stt_compute_backend",
        "stt_compute_device",
        "stt_threads",
        "qwen_asr_timeout_seconds",
        "request_timeout_seconds",
    }
)
# Options of one recogniser say nothing about a transcript of another.
_RECOGNISER_OPTIONS = {
    "moss_": "moss",
    "parakeet_": "parakeet",
    "qwen_asr_": "qwen3",
    "whisper_": "whisper",
}


def _transcription_fingerprint(settings: dict[str, Any]) -> dict[str, Any]:
    engine = str(settings.get("stt_engine") or "auto").strip().lower()
    compared: dict[str, Any] = {}
    for section in ("stt", "subtitles"):
        aliases = RUNTIME_SETTING_ALIASES.get(section, {})
        for key, default in BUILTIN_DEFAULTS[section].items():
            recogniser = next(
                (name for prefix, name in _RECOGNISER_OPTIONS.items() if key.startswith(prefix)),
                engine,
            )
            if key not in _WITHOUT_EFFECT and engine in {"auto", recogniser}:
                compared[key] = settings.get(aliases.get(key, key), settings.get(key, default))
    compared["stt_language"] = settings.get("original_language") or compared["stt_language"]
    if compared["language_defaults"]:
        # The language decides these two.
        del compared["max_chars_per_line"], compared["max_cps"]
    return compared


def _cleaning_fingerprint(settings: dict[str, Any]) -> dict[str, Any]:
    by_model = {"max_iterations", "phase_max_iterations"}
    compared = {
        key: settings.get(key, default)
        for key, default in BUILTIN_DEFAULTS["source_cleaning"].items()
        if key not in _WITHOUT_EFFECT and (settings.get("agentic") or key not in by_model)
    }
    if settings.get("agentic"):
        compared["model_name"] = settings.get("model_name") or ""
        from pandrator.logic.source_cleaning import PHASE_ORDER, current_phase_names

        phases = settings.get("phase_names")
        compared["phase_names"] = current_phase_names(
            phases if isinstance(phases, list) and phases else PHASE_ORDER
        )
    return compared


def _stage_settings_fingerprint(stage_key: str, settings: dict[str, Any]) -> dict[str, Any]:
    """Semantic identity of a stage's settings, independent of submission shape.

    Only values that can change the produced artifact are included.  Raw hashes
    of whole settings dictionaries were unstable: the same configuration could
    arrive flat from a stage dialog or section-shaped from resolved settings,
    and hydrated dictionaries carry volatile provider data (keys, costs).  Both
    caused prerequisite stages such as translation to rerun spuriously.

    A transcription and a cleaned text record the settings they were made with.
    Both sides are read here with today's defaults, so a setting that an update
    of Pandrator added or removed is no difference.
    """

    if stage_key == "transcribe":
        return _transcription_fingerprint(settings)
    if stage_key == "clean_source":
        return _cleaning_fingerprint(settings)

    def _text(*keys: str) -> str:
        for key in keys:
            value = settings.get(key)
            if value is not None and str(value).strip():
                return str(value).strip()
        return ""

    def _model(*keys: str) -> str:
        value = _text(*keys)
        return "" if value.lower() == "default" else value

    def _positive_int(key: str, default: int = 1) -> int:
        try:
            return max(1, int(settings.get(key) or default))
        except (TypeError, ValueError):
            return default

    def _nonnegative_int(*keys: str, default: int) -> int:
        value: Any = None
        for key in keys:
            if settings.get(key) not in {None, ""}:
                value = settings[key]
                break
        try:
            return max(0, int(default if value is None or value == "" else value))
        except (TypeError, ValueError):
            return default

    def _processing_shape() -> dict[str, Any]:
        shape: dict[str, Any] = {}
        char_limit = _nonnegative_int("char_limit", "llm_char", default=6000)
        segment_limit = _nonnegative_int(
            "max_segments_per_batch",
            "max_subtitles_per_call",
            default=40,
        )
        if char_limit != 6000:
            shape["char_limit"] = char_limit
        if segment_limit != 40:
            shape["max_segments_per_batch"] = segment_limit
        if bool(settings.get("no_remove_subtitles", False)):
            shape["no_remove_subtitles"] = True
        if settings.get("context") is False:
            shape["context"] = False
        context_before = _nonnegative_int("context_before", default=8)
        context_after = _nonnegative_int("context_after", default=2)
        if context_before != 8:
            shape["context_before"] = context_before
        if context_after != 2:
            shape["context_after"] = context_after
        mode = timing_context_mode_from_settings(settings)
        if mode != "full":
            shape["timing_context_mode"] = mode
        elif (
            gap := _nonnegative_int(
                "substantial_gap_ms",
                "timing_context_gap_ms",
                default=2000,
            )
        ) != 2000:
            shape["substantial_gap_ms"] = gap
        return shape

    if stage_key == "translate":
        backend = _text("translation_backend", "backend").lower() or "llm"
        model = _model("translation_model", "translate_model", "model_name")
        if not model and backend == "llm":
            model = _text("llm_default_model")
        result: dict[str, Any] = {
            "backend": backend,
            "target_language": _text("target_language").lower(),
            "model": model,
            "instructions": _text("translate_prompt", "instructions"),
        }
        reasoning_effort = _text("reasoning_effort")
        if backend == "llm" and reasoning_effort:
            result["reasoning_effort"] = reasoning_effort
        concurrent_calls = _positive_int("llm_concurrent_calls")
        if backend == "llm" and concurrent_calls > 1:
            result["llm_concurrent_calls"] = concurrent_calls
        result.update(_processing_shape())
        if bool(settings.get("glossary_enabled", False)) and settings.get("glossary"):
            result["glossary"] = settings["glossary"]
        research = _research_fingerprint(settings)
        return {**result, **({"web_research": research} if research else {})}
    if stage_key == "correct":
        model = _model("correction_model", "correct_model", "model_name") or _text(
            "llm_default_model"
        )
        result = {
            "model": model,
            "instructions": _text("custom_correction_prompt", "instructions"),
            "correction_style": normalize_correction_style(settings.get("correction_style")),
        }
        reasoning_effort = _text("reasoning_effort")
        if reasoning_effort:
            result["reasoning_effort"] = reasoning_effort
        concurrent_calls = _positive_int("llm_concurrent_calls")
        if concurrent_calls > 1:
            result["llm_concurrent_calls"] = concurrent_calls
        result.update(_processing_shape())
        research = _research_fingerprint(settings)
        return {**result, **({"web_research": research} if research else {})}
    return {}


def dispatch_result_stage(dispatch_kind: str, output_role: str | None) -> str | None:
    """The workflow stage whose freshness a dispatch result can prove.

    A translation run proves ``translate`` and a correction run ``correct``,
    except a correction of a translation: it publishes a corrected translation,
    which stands for the ``translate`` stage in its own language.
    """

    kind = str(dispatch_kind or "")
    if kind == "translation":
        return "translate"
    if kind == "correction":
        return "translate" if output_role == "translation" else "correct"
    return None


def dispatch_settings_fingerprint(
    dispatch_kind: str,
    target_language: str | None,
    *,
    output_role: str | None = None,
) -> dict[str, Any]:
    """Settings identity of a passive dispatch run.

    A dispatch run takes its settings from its create arguments and has no
    model of its own, so the managed stage fingerprint would differ on every
    field that the run does not own.  The run's own immutable inputs are the
    dispatch kind and, for a result that is a translation, its language: the
    target of a translation run, or the language of a corrected translation
    (which also records its ``output_role``).
    """

    kind = str(dispatch_kind or "")
    fingerprint: dict[str, Any] = {"executor": "dispatch", "dispatch_kind": kind}
    if kind == "correction" and output_role == "translation":
        fingerprint["output_role"] = "translation"
    if dispatch_result_stage(kind, output_role) == "translate":
        fingerprint["target_language"] = str(target_language or "").strip().casefold()
    return fingerprint


def _research_limit(settings: dict[str, Any], key: str, default: int) -> int:
    value = settings.get(key)
    if value is None or value == "":
        value = default
    return max(0, int(value))


def _research_fingerprint(settings: dict[str, Any]) -> dict[str, Any]:
    if not bool(settings.get("web_research_enabled", False)):
        # Keep pre-feature artifact fingerprints reusable when research is off.
        return {}
    try:
        context_fraction = min(
            0.8,
            max(0.1, float(settings.get("web_research_context_fraction") or 0.8)),
        )
    except (TypeError, ValueError):
        context_fraction = 0.8
    return {
        "enabled": True,
        "provider": str(settings.get("web_research_provider") or "jina").strip().lower(),
        "model": str(settings.get("web_research_model_name") or "").strip(),
        "mode": str(settings.get("web_research_mode") or "global").strip().lower(),
        "context_fraction": context_fraction,
        "language": str(settings.get("web_research_language") or "").strip().lower(),
        "max_searches": _research_limit(settings, "web_research_max_searches", 3),
        "max_extractions": _research_limit(settings, "web_research_max_extractions", 2),
        "preferred_domains": str(settings.get("web_research_preferred_domains") or "").strip(),
        "blocked_domains": str(settings.get("web_research_blocked_domains") or "").strip(),
    }
