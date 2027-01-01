"""Settings defaults, validation, runtime normalization and snapshot primitives."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping
from copy import deepcopy
from difflib import get_close_matches
from typing import Any

from pandrator.logic.book_settings import BOOK_DEFAULTS
from pandrator.logic.dubbing.source_passage_settings import (
    SOURCE_PASSAGE_DEFAULTS as _SOURCE_PASSAGE_DEFAULTS,
)
from pandrator.logic.tts_provider_policy import DEFAULT_TTS_SERVICE_ID
from pandrator.logic.tts_retry import (
    DEFAULT_TTS_MAX_ATTEMPTS,
    DEFAULT_TTS_RETRY_TIMEOUT_SECONDS,
)

SETTING_SECTIONS = (
    "text",
    "stt",
    "subtitles",
    "source_passages",
    "correction",
    "translation",
    "tts",
    "audio",
    "rvc",
    "source_cleaning",
    "output",
)

BUILTIN_DEFAULTS: dict[str, dict[str, Any]] = {
    "text": {
        "max_sentence_length": 200,
        "audiobook_chunking": "model",
        "audiobook_sentence_packing": "auto",
        "audiobook_sentence_packing_threshold": 300,
        "audiobook_dialogue_flow": "auto",
        "enable_sentence_appending": True,
        "remove_diacritics": False,
        "remove_quotation_marks": False,
        "remove_footnotes": False,
        "filter_citations": True,
        "enable_nemo_normalization": True,
        "normalize_all_caps": True,
        "llm_tts_optimization": False,
        "llm_tts_document_optimization": False,
        "apply_reviewed_pronunciations": True,
        "llm_tts_batch_size": 3,
        "llm_tts_document_batch_size": 8,
        "tts_optimization_model": "",
        "llm_concurrent_calls": 1,
        "speech_optimization_mode": "guarded",
        "llm_tts_annotation_mode": "off",
        "llm_tts_annotation_only": False,
        "speech_plan_min_retention": 0.9,
        "speech_plan_save_proposals": True,
    },
    "stt": {
        "stt_engine": "auto",
        "stt_model_quantization": "f16",
        "stt_compute_backend": "auto",
        "stt_language": "auto",
        "stt_compute_device": 0,
        "whisper_prompt": "",
        "stt_threads": 0,
        "stt_chunk_seconds": 0,
        "stt_chunk_overlap_seconds": 3.0,
        "stt_hotwords": "",
        "stt_transcribe_style": "readability",
        "stt_lid_backend": "whisper",
        "stt_beam_size": 1,
        "parakeet_decoder": "tdt",
        "qwen_asr_model": "qwen3_asr_0_6b",
        "transcription_vocal_isolation": "off",
        "qwen_asr_chunk_seconds": 30,
        "qwen_asr_max_tokens": 512,
        "qwen_asr_chunk_mode": "auto",
        "qwen_asr_timeout_seconds": 3600,
        "qwen_asr_clamp_timestamps": False,
        "moss_max_chunk_seconds": 120,
        "moss_chunk_overlap_seconds": 0.0,
        "moss_vad_enabled": False,
        "moss_ctc_alignment_enabled": True,
        "moss_ctc_aligner_model": "auto",
        "moss_ctc_padding_seconds": 0.5,
        "crispasr_vad_enabled": True,
        "crispasr_vad_model": "silero",
        "crispasr_vad_threshold": 0.5,
        "crispasr_vad_min_speech_ms": 250,
        "crispasr_vad_min_silence_ms": 800,
        "crispasr_vad_speech_pad_ms": 30,
        "crispasr_vad_max_speech_seconds": 300,
        "caption_alignment_method": "ctc",
        "caption_alignment_ctc_model": "auto",
        "caption_alignment_padding_ms": 2000,
        "caption_alignment_batch_seconds": 30,
        "caption_alignment_min_confidence": 0.5,
        "caption_alignment_fallback_coverage": 0.9,
        "diarization_enabled": False,
    },
    "subtitles": {
        "language_defaults": True,
        "max_lines": 2,
        "max_chars_per_line": 60,
        "max_cps": 20.0,
        "min_duration_ms": 833,
        "max_duration_ms": 7000,
        "min_gap_ms": 80,
        "phrase_gap_ms": 900,
        "hard_gap_ms": 1500,
        "sentence_boundary_threshold": 0.25,
        "clamp_overlaps": False,
    },
    "source_passages": dict(_SOURCE_PASSAGE_DEFAULTS),
    "correction": {
        "enabled": False,
        "correction_style": "publishable",
        "model_name": "",
        "reasoning_effort": "",
        "instructions": "",
        "char_limit": 6000,
        "max_segments_per_batch": 40,
        "llm_concurrent_calls": 1,
        "timing_context_mode": "full",
        "substantial_gap_ms": 2000,
        "no_remove_subtitles": False,
        "context_before": 8,
        "context_after": 2,
        "request_timeout_seconds": 600,
        "web_research_enabled": False,
        "web_research_provider": "jina",
        "web_research_model_name": "",
        "web_research_mode": "global",
        "web_research_context_fraction": 0.8,
        "web_research_language": "",
        "web_research_max_searches": 3,
        "web_research_max_extractions": 2,
        "web_research_preferred_domains": "",
        "web_research_blocked_domains": "",
        "web_research_max_iterations": 8,
        "web_research_timeout_seconds": 90,
        "web_research_result_chars": 10000,
    },
    "translation": {
        "enabled": False,
        "backend": "llm",
        "source_language": "auto",
        "target_language": "en",
        "model_name": "",
        "reasoning_effort": "",
        "instructions": "",
        "glossary": "",
        "char_limit": 6000,
        "max_segments_per_batch": 40,
        "llm_concurrent_calls": 1,
        "timing_context_mode": "full",
        "substantial_gap_ms": 2000,
        "context_before": 8,
        "context_after": 2,
        "no_remove_subtitles": False,
        "context": True,
        "glossary_enabled": False,
        "request_timeout_seconds": 600,
        "web_research_enabled": False,
        "web_research_provider": "jina",
        "web_research_model_name": "",
        "web_research_mode": "global",
        "web_research_context_fraction": 0.8,
        "web_research_language": "",
        "web_research_max_searches": 3,
        "web_research_max_extractions": 2,
        "web_research_preferred_domains": "",
        "web_research_blocked_domains": "",
        "web_research_max_iterations": 8,
        "web_research_timeout_seconds": 90,
        "web_research_result_chars": 10000,
    },
    "tts": {
        "service": DEFAULT_TTS_SERVICE_ID,
        "model": "",
        "language": "en",
        "voice": "",
        "speed": 1.0,
        "max_attempts": DEFAULT_TTS_MAX_ATTEMPTS,
        "retry_timeout_seconds": DEFAULT_TTS_RETRY_TIMEOUT_SECONDS,
        "tts_batch_size": 10,
        "tts_concurrent_requests": 1,
        # XTTS: None leaves the value to the engine, and nothing is sent.
        "temperature": None,
        "length_penalty": None,
        "repetition_penalty": None,
        "top_k": None,
        "top_p": None,
        "do_sample": None,
        "num_beams": None,
        "enable_text_splitting": None,
        "stream_chunk_size": None,
        "gpt_cond_len": None,
        "gpt_cond_chunk_len": None,
        "max_ref_len": None,
        "sound_norm_refs": None,
        "overlap_wav_len": None,
        "voxcpm_cfg_value": 1.5,
        "voxcpm_inference_timesteps": 15,
        "voxcpm_normalize": False,
        "voxcpm_denoise": False,
        "voxcpm_retry_badcase": True,
        "voxcpm_retry_badcase_max_times": 3,
        "voxcpm_retry_badcase_ratio_threshold": 6.0,
        "voxcpm_min_len": 2,
        "voxcpm_max_len": 4096,
        "fishs2_temperature": 0.7,
        "fishs2_top_p": 0.7,
        "fishs2_max_new_tokens": None,
        "fishs2_top_k": None,
        "fishs2_min_tokens_before_end": None,
        "fishs2_n_threads": None,
        "fishs2_verbose": None,
        "silero_stress_mode": "auto",
        "silero_sample_rate": 48000,
        "voxtral_max_frames": 1024,
        "voxtral_euler_steps": 8,
        "voxtral_chunk": False,
        "voxtral_max_chunk_chars": 500,
        "voxtral_chunk_silence_ms": 0,
        "voxtral_strip_quotes": False,
        "voxtral_strip_diacritics": False,
        "voxtral_level_audio": False,
        "chatterbox_temperature": 0.8,
        "chatterbox_repetition_penalty": 1.2,
        "chatterbox_min_p": 0.05,
        "chatterbox_top_p": 0.95,
        "chatterbox_top_k": 1000,
        "chatterbox_exaggeration": 0.5,
        "chatterbox_cfg_weight": 0.5,
        "chatterbox_norm_loudness": True,
        "elevenlabs_voice_settings": {},
        "openai_audio_endpoint": "",
        "openai_audio_instructions": "",
        "generation_prompt": "",
        "performance_enabled": False,
        "casting_enabled": False,
        "voice_mode_version": 0,
        "speech_analysis_preferences": {},
        "performance_allow_vocalizations": False,
        "tts_context_mode": "off",
        "performance_context_before": 2,
        "performance_context_after": 1,
        "performance_context_max_chars": 4000,
        "speech_block_min_chars": 10,
        "speech_block_max_chars": 220,
        "speech_block_merge_threshold": 1500,
        "speech_block_continuation_threshold_ms": 3000,
        "speech_block_max_internal_gap_ms": 4000,
        "speech_block_early_repair_enabled": False,
        "speech_block_early_repair_min_shortfall_ms": 1000,
        "speech_block_early_repair_min_shortfall_percent": 20,
        "speech_block_early_repair_min_advance_ms": 1000,
        "speech_block_early_repair_min_child_span_ms": 1000,
        "speech_block_generation_mode": "passage",
        "speech_block_regroup_enabled": False,
        "speech_block_regroup_max_mismatch_ms": 500,
        "speech_block_regroup_max_mismatch_percent": 15,
        "speech_block_regroup_max_gap_ms": 300,
        "speech_block_regroup_max_passages": 3,
        "speech_block_regroup_max_boundary_shift_ms": 500,
    },
    "audio": {
        "audio_verification_mode": "off",
        "sentence_silence_ms": 250,
        "paragraph_silence_ms": 700,
        "clause_silence_ms": 83,
        "voice_change_silence_ms": 0,
        "in_segment_voice_change_silence_ms": 100,
        "chapter_silence_ms": 3000,
        "chapter_title_silence_ms": 1750,
        "trailing_breath_removal_enabled": False,
        "fade_enabled": False,
        "fade_in_ms": 0,
        "fade_out_ms": 0,
        "synchronization_delay_ms": 800,
        "synchronization_speed": 1.15,
        "synchronization_slowdown_enabled": True,
        "synchronization_sentence_gap_ms": 100,
        "synchronization_min_block_gap_ms": 100,
        "synchronization_trim_silence": True,
    },
    "rvc": {
        "enabled": False,
        "model": "",
        "pitch": 0,
        "filter_radius": 3,
        "index_rate": 0.3,
        "volume_envelope": 1.0,
        "protect": 0.3,
        "f0_method": "rmvpe",
    },
    "source_cleaning": {
        "agentic": False,
        "max_iterations": 53,
        "epub_table_mode": "headers",
        "epub_image_mode": "descriptions",
        "pdf_ocr_mode": "auto",
        "pdf_ocr_language": "auto",
        "pdf_ocr_dpi": 200,
        "pdf_remove_toc": True,
        "pdf_remove_repeated_marginals": True,
        "remove_footnotes": False,
        "filter_citations": True,
        "phase_max_iterations": {},
        "request_timeout_seconds": 600,
    },
    "output": {
        **BOOK_DEFAULTS,
        "format": "wav",
        "bitrate": "192k",
        "export_mode": "media",
        "audio_mode": "mixed",
        "audio_match_source_duration": True,
        "include_sounds": True,
        "video_tail_extension_policy": "ask",
        "subtitle_mode": "none",
        "subtitle_text_source": "current",
        "subtitle_selection": "auto",
        "subtitle_format": "srt",
        "video_transcode": False,
        "burn_video_encoder": "libx264",
        "burn_video_resolution": "source",
        "burn_video_quality": 18,
        "burn_video_speed": "balanced",
        "burn_audio_codec": "copy",
        "burn_audio_bitrate": "192k",
        "mix_source_gain_db": 0.0,
        "mix_voice_gain_db": 0.0,
        "mix_voice_lufs": -16.0,
        "mix_ducking": "strong",
        "mix_attack_ms": 25,
        "mix_release_ms": 350,
        "title": "",
        "artist": "",
        "album": "",
        "genre": "Audiobook",
        "language": "",
        "cover_artifact_id": "",
    },
}


# The web settings API deliberately uses concise, presentation-friendly names.
# Existing generation/transcription logic predates that API and consumes the Qt
# names below.  Keep the translation at the service boundary so persisted web
# records remain stable and every handler receives one canonical runtime shape.
RUNTIME_SETTING_ALIASES: dict[str, dict[str, str]] = {
    "tts": {"model": "xtts_model", "voice": "speaker"},
    "rvc": {"enabled": "enable_rvc", "model": "rvc_model"},
    "audio": {
        "sentence_silence_ms": "silence_between_sentences",
        "paragraph_silence_ms": "silence_for_paragraphs",
        "fade_enabled": "enable_fade",
        "fade_in_ms": "fade_in_duration",
        "fade_out_ms": "fade_out_duration",
    },
    "subtitles": {
        "language_defaults": "subtitle_language_defaults",
        "max_lines": "subtitle_max_lines",
        "max_chars_per_line": "subtitle_max_chars_per_line",
        "max_cps": "subtitle_max_cps",
        "min_duration_ms": "subtitle_min_duration_ms",
        "max_duration_ms": "subtitle_max_duration_ms",
        "min_gap_ms": "subtitle_min_gap_ms",
        "phrase_gap_ms": "subtitle_phrase_gap_ms",
        "hard_gap_ms": "subtitle_hard_gap_ms",
        "sentence_boundary_threshold": "subtitle_sentence_boundary_threshold",
    },
    "correction": {
        "enabled": "correction_enabled",
        "correction_style": "correction_style",
        "model_name": "correction_model",
        "instructions": "custom_correction_prompt",
        "char_limit": "llm_char",
        "max_segments_per_batch": "max_subtitles_per_call",
        "substantial_gap_ms": "timing_context_gap_ms",
    },
    "source_passages": {
        "min_chars": "source_passage_min_chars",
        "preferred_chars": "source_passage_preferred_chars",
        "sentence_lookahead_chars": "source_passage_sentence_lookahead_chars",
        "cue_join_gap_ms": "source_passage_cue_join_gap_ms",
        "diagnostic_span_ms": "source_passage_diagnostic_span_ms",
    },
    "translation": {
        "enabled": "translation_enabled",
        "backend": "translation_backend",
        "source_language": "original_language",
        "model_name": "translation_model",
        "instructions": "translate_prompt",
        "char_limit": "llm_char",
        "max_segments_per_batch": "max_subtitles_per_call",
        "substantial_gap_ms": "timing_context_gap_ms",
    },
}


def normalize_subtitle_selection(value: Any = "auto") -> str:
    """One of auto, source, translation and dual; older projects say both for dual."""
    selection = str(value).strip().lower() if isinstance(value, str) else ""
    selection = {"both": "dual"}.get(selection, selection)
    if selection not in {"auto", "source", "translation", "dual"}:
        raise ValueError("subtitle_selection must be auto, source, translation, or dual.")
    return selection


def normalize_subtitle_limit_override(
    values: dict[str, Any],
    *,
    runtime: bool = False,
) -> dict[str, Any]:
    """Explicit per-run limits beat inherited presets, unless auto is requested.

    Apply only to raw overrides, never to an already merged settings snapshot.
    Old clients do not know the new language-defaults switch.
    """
    result = dict(values)
    prefix = "subtitle_" if runtime else ""
    flag = prefix + "language_defaults"
    if flag not in result and any(
        result.get(prefix + key) not in (None, "") for key in ("max_chars_per_line", "max_cps")
    ):
        result[flag] = False
    return result


def selected_translation_backend(settings: Mapping[str, Any]) -> str:
    """What translates with these settings, as the plan names it and the step uses it.

    ``translation_backend``, the flat name, decides over ``backend``.
    """
    value = settings.get("translation_backend") or settings.get("backend") or "llm"
    return str(value).strip().lower()


def flat_speech_override(values: Mapping[str, Any]) -> dict[str, Any]:
    """Give a run's own model both of its names.

    Synthesis reads ``xtts_model``, which already holds the saved model, and
    ``adapt_runtime_settings`` would keep that one.
    """
    result = dict(values)
    if "model" in result:
        result["xtts_model"] = result["model"]
    elif "xtts_model" in result:
        result["model"] = result["xtts_model"]
    return result


def adapt_runtime_settings(
    section: str, values: dict[str, Any], _service_config_cache=None
) -> dict[str, Any]:
    """Adapt runtime aliases; a selected UI voice overrides a stale speaker."""
    result = deepcopy(values or {})
    for web_key, runtime_key in RUNTIME_SETTING_ALIASES.get(section, {}).items():
        if runtime_key not in result and web_key in result:
            result[runtime_key] = deepcopy(result[web_key])
    if section in {"correction", "translation"}:
        mode = str(result.get("timing_context_mode") or "").strip().lower()
        if mode and "timing_context_enabled" not in result:
            result["timing_context_enabled"] = mode != "none"
    if section == "tts":
        # The run label and UI use voice; legacy adapters consume speaker.
        # Repair old conflicting snapshots without mutating them. An empty
        # built-in voice must not erase a speaker-only legacy configuration.
        if str(result.get("voice") or "").strip():
            result["speaker"] = deepcopy(result["voice"])
        # Web settings persist stable service IDs (for example ``kokoro``), while
        # the legacy synthesis boundary still dispatches on canonical labels.
        # Adapt both current and already-frozen run snapshots at that boundary.
        from pandrator.logic import tts_handler

        selected_value = str(result.get("service") or result.get("tts_service") or "").strip()
        selected = (
            tts_handler.get_service_config(
                result,
                selected_value,
                _service_config_cache,
                _fields=frozenset({"id", "api_base"}),
            )
            if selected_value
            else None
        )
        canonical = tts_handler.get_first_class_service_name(selected_value)
        if canonical:
            result["service"] = canonical
            result["tts_service"] = canonical
            if selected:
                base_url = str(selected.get("api_base") or "").strip().rstrip("/")
                base_url_keys = {
                    "XTTS": "xtts_base_url",
                    "VoxCPM": "voxcpm_base_url",
                    "FishS2": "fishs2_base_url",
                    "Voxtral": "voxtral_base_url",
                    "Kokoro": "kokoro_base_url",
                    "Silero": "silero_base_url",
                    "Chatterbox": "chatterbox_base_url",
                    "Qwen3 TTS": "kobold_qwen_base_url",
                    "Magpie": "magpie_base_url",
                }
                if base_url and canonical in base_url_keys:
                    result.setdefault(base_url_keys[canonical], base_url)
        elif selected:
            # Custom services keep their stable catalogue ID in storage but
            # use the legacy OpenAI-compatible dispatch boundary at runtime.
            result["service"] = tts_handler.OPENAI_COMPAT_SERVICE
            result["tts_service"] = tts_handler.OPENAI_COMPAT_SERVICE
            result["openai_audio_endpoint"] = str(selected.get("id") or selected_value)
    return result


_STT_RUNTIME_SETTING_KEYS = frozenset(
    {
        # Compatibility names still read by the transcription runtime.
        "engine",
        "stt_backend",
        "whisper_language",
        "crispasr_model_quantization",
        "parakeet_quantization",
        "crispasr_cache_dir",
        "crispasr_executable",
        "qwen_asr_backend",
        "qwen_aligner_backend",
        "qwen_aligner_executable",
        "qwen_aligner_cache_dir",
        "qwen_aligner_model_path",
        "audio_cpp_backend",
        "stt_diarization_enabled",
        "diarization_method",
        "diarize",
        "stt_model",
        "stt_request_timeout_seconds",
        "cloud_stt_timeout_seconds",
        "stt_cloud_min_chunk_seconds",
        "stt_cloud_boundary_search_window_seconds",
        "stt_cloud_boundary_window_seconds",
        "stt_cloud_quiet_run_seconds",
        "stt_cloud_rms_window_ms",
        "stt_api_base",
        "stt_api_base_url",
        "stt_base_url",
        "cloud_stt_base_url",
    }
)


def _stt_catalogue_setting_keys() -> frozenset[str]:
    """Return the fields attached to built-in STT provider profiles."""

    from pandrator.logic.dubbing.stt_provider_profiles import (
        list_stt_provider_profiles,
    )

    return frozenset(
        key
        for profile in list_stt_provider_profiles()
        for key in (
            profile.get("settings", {}) if isinstance(profile.get("settings"), dict) else {}
        )
    )


# Session settings accept built-in defaults, provider-profile defaults, and
# compatibility fields that the STT runtime still consumes. Inline credentials
# and provider_configs belong to the separate services.stt catalogue.
STT_SETTING_KEYS = (
    frozenset(BUILTIN_DEFAULTS["stt"]) | _STT_RUNTIME_SETTING_KEYS | _stt_catalogue_setting_keys()
)


def normalize_stt_engine_aliases(
    value: dict[str, Any], *, reject_conflicts: bool = True
) -> dict[str, Any]:
    """Store legacy ``engine`` and ``stt_backend`` inputs as ``stt_engine``."""

    if not isinstance(value, dict):
        raise ValueError("stt settings must be an object.")

    normalized = dict(value)
    aliases = ("engine", "stt_engine", "stt_backend")
    supplied = [(key, normalized[key]) for key in aliases if key in normalized]
    comparable: set[str] = set()
    for key, engine in supplied:
        if engine is None or engine == "":
            continue
        if not isinstance(engine, str):
            if reject_conflicts:
                raise ValueError(f"{key} must be a string or null.")
            continue
        comparable.add(engine.strip().lower().replace("-", "_").replace(" ", "_"))
    if reject_conflicts and len(comparable) > 1:
        raise ValueError(
            "Conflicting STT engine settings: engine, stt_engine, and stt_backend "
            "must select the same engine."
        )

    selected_key = next(
        (
            key
            for key in ("stt_engine", "stt_backend", "engine")
            if key in normalized and normalized[key] not in (None, "")
        ),
        None,
    )
    if selected_key is None:
        selected_key = next(
            (key for key in ("stt_engine", "stt_backend", "engine") if key in normalized), None
        )
    if selected_key is not None:
        selected = normalized[selected_key]
        normalized["stt_engine"] = selected.strip() if isinstance(selected, str) else selected
    normalized.pop("engine", None)
    normalized.pop("stt_backend", None)
    return normalized


def split_legacy_stt_settings(
    value: dict[str, Any], *, reject_conflicts: bool = True
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Separate old flat STT snapshots without discarding unknown stored fields."""
    normalized = normalize_stt_engine_aliases(value, reject_conflicts=reject_conflicts)
    legacy_language = normalized.pop("original_language", None)
    if "stt_language" not in normalized and legacy_language is not None:
        normalized["stt_language"] = legacy_language
    elif legacy_language is not None and reject_conflicts:
        canonical = normalized["stt_language"]
        if not isinstance(canonical, str) or not isinstance(legacy_language, str):
            raise ValueError("stt_language and original_language must be language codes.")
        if canonical.strip().lower().replace("_", "-") != legacy_language.strip().lower().replace(
            "_", "-"
        ):
            raise ValueError(
                "Conflicting source languages: stt_language and original_language must agree."
            )
    subtitles = {
        key: normalized.pop(alias)
        for key, alias in RUNTIME_SETTING_ALIASES["subtitles"].items()
        if alias in normalized
    }
    if "language_defaults" not in subtitles and any(
        key in subtitles
        and subtitles[key] is not None
        and subtitles[key] != BUILTIN_DEFAULTS["subtitles"][key]
        for key in ("max_chars_per_line", "max_cps")
    ):
        subtitles["language_defaults"] = False
    return normalized, subtitles


def validate_stt_replacement(value: dict[str, Any], existing: dict[str, Any]) -> None:
    """Keep unchanged legacy data while rejecting newly introduced unknown keys."""
    validate_stt_settings(
        {
            key: item
            for key, item in value.items()
            if key in STT_SETTING_KEYS or key not in existing or existing[key] != item
        }
    )


SECRET_KEYS = {
    "secret",
    "password",
    "api_key",
    "token",
    "access_token",
    "refresh_token",
    "credential",
    "credentials",
}


def legacy_xtts_vocabulary(values: dict[str, Any]) -> dict[str, Any]:
    """XTTS values as settings held them up to 0.22.2, for hashes stored then.

    A value nobody set was the built-in number with its send switch off; now it
    is ``None`` and there is no switch. The numbers are XTTS's own defaults, so
    one set since to the same number hashes like none: it sounds the same.
    """
    from pandrator.logic.tts_handler import XTTS_OVERRIDE_SPECS

    result = dict(values)
    for _sent, name, send_flag, _coercer, built_in in XTTS_OVERRIDE_SPECS:
        if name not in result:
            continue
        if result[name] is None or result[name] == "":
            result[name] = built_in
        result.setdefault(send_flag, False)
    return result


def without_cleared_switches(below: Mapping[str, Any], above: Mapping[str, Any]) -> dict[str, Any]:
    """``below`` without the send switches of the XTTS values ``above`` clears.

    A switch saved up to 0.22.2 would otherwise send the built-in number for a
    value that was emptied. A layer that names the switch itself decides.
    """
    from pandrator.logic.tts_handler import XTTS_OVERRIDE_SPECS

    result = dict(below)
    for _sent, name, send_flag, _coercer, _built_in in XTTS_OVERRIDE_SPECS:
        if name in above and above[name] in (None, "") and send_flag not in above:
            result.pop(send_flag, None)
    return result


def merge_over(snapshot: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """A run's override over settings that are already merged."""
    speech, above = snapshot.get("tts"), override.get("tts")
    if isinstance(speech, dict) and isinstance(above, dict):
        snapshot = {**snapshot, "tts": without_cleared_switches(speech, above)}
    return _merge(snapshot, override)


def without_stale_switches(value: Mapping[str, Any], stored: Mapping[str, Any]) -> dict[str, Any]:
    """A layer about to be saved, without the old switches of values it changes.

    Pages send a whole layer back, switches included. One that arrives as it was
    stored says nothing about the new value; one that changed is meant.
    """
    from pandrator.logic.tts_handler import XTTS_OVERRIDE_SPECS

    result = dict(value)
    unset = object()
    for _sent, name, send_flag, _coercer, _built_in in XTTS_OVERRIDE_SPECS:
        if value.get(name, unset) != stored.get(name, unset) and value.get(
            send_flag, unset
        ) == stored.get(send_flag, unset):
            result.pop(send_flag, None)
    return result


def _merge(*values: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for value in values:
        for key, item in (value or {}).items():
            if isinstance(item, dict) and isinstance(result.get(key), dict):
                result[key] = _merge(result[key], item)
            else:
                result[key] = deepcopy(item)
    return result


def _secret_free(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: _secret_free(item)
            for key, item in value.items()
            if not (
                key.lower() in SECRET_KEYS
                or key.lower().endswith(
                    (
                        "_secret",
                        "_password",
                        "_api_key",
                        "_access_token",
                        "_refresh_token",
                        "_credential",
                        "_credentials",
                    )
                )
            )
        }
    if isinstance(value, list):
        return [_secret_free(item) for item in value]
    return value


def stable_hash(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")
    ).hexdigest()


class RevisionConflict(ValueError):
    pass


def validate_stt_settings(value: dict[str, Any]) -> None:
    """Reject unknown fields and invalid explicit Qwen3 selections on save.

    Only keys present in the submitted override are checked; absent keys
    keep inheriting defaults. Present-but-invalid enum values fail here so
    migration can never silently swap the model or skip preprocessing.
    """
    if not isinstance(value, dict):
        raise ValueError("stt settings must be an object.")
    unknown = sorted(set(value) - STT_SETTING_KEYS, key=str)
    if unknown:
        descriptions = []
        for key in unknown:
            rendered = str(key)
            match = (
                get_close_matches(rendered, sorted(STT_SETTING_KEYS), n=1, cutoff=0.72)
                if isinstance(key, str)
                else []
            )
            descriptions.append(f"{rendered} (did you mean {match[0]}?)" if match else rendered)
        message = (
            "Unknown STT settings key(s): "
            + ", ".join(descriptions)
            + ". Engine selection accepts engine, stt_engine, or stt_backend."
        )
        if any("api_key" in str(key).lower() for key in unknown):
            message += " Configure credentials under services.stt, not session settings."
        raise ValueError(message)

    from pandrator.logic.dubbing.qwen_asr import (
        QWEN3_ASR_MODELS,
        QWEN3_CHUNK_MODES,
        VOCAL_ISOLATION_CHOICES,
    )

    method = value.get("diarization_method")
    if method is not None and method not in ("sortformer", "foxnose"):
        raise ValueError("diarization_method must be one of sortformer, foxnose.")
    model = value.get("qwen_asr_model")
    if model is not None and model not in QWEN3_ASR_MODELS:
        raise ValueError(f"qwen_asr_model must be one of {', '.join(QWEN3_ASR_MODELS)}.")
    isolation = value.get("transcription_vocal_isolation")
    if isolation is not None and isolation not in VOCAL_ISOLATION_CHOICES:
        raise ValueError(
            f"transcription_vocal_isolation must be one of {', '.join(VOCAL_ISOLATION_CHOICES)}."
        )
    chunk_mode = value.get("qwen_asr_chunk_mode")
    if chunk_mode is not None and chunk_mode not in QWEN3_CHUNK_MODES:
        raise ValueError(f"qwen_asr_chunk_mode must be one of {', '.join(QWEN3_CHUNK_MODES)}.")
    chunk_seconds = value.get("qwen_asr_chunk_seconds")
    if chunk_seconds is not None:
        if (
            isinstance(chunk_seconds, bool)
            or not isinstance(chunk_seconds, (int, float))
            or not (chunk_seconds == 0 or 10 <= chunk_seconds <= 120)
        ):
            raise ValueError("qwen_asr_chunk_seconds must be 0 or 10-120.")
    max_tokens = value.get("qwen_asr_max_tokens")
    if max_tokens is not None:
        if (
            isinstance(max_tokens, bool)
            or not isinstance(max_tokens, int)
            or not 32 <= max_tokens <= 4096
        ):
            raise ValueError("qwen_asr_max_tokens must be an integer 32-4096.")
    timeout_seconds = value.get("qwen_asr_timeout_seconds")
    if timeout_seconds is not None:
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, (int, float))
            or not 60 <= timeout_seconds <= 14400
        ):
            raise ValueError("qwen_asr_timeout_seconds must be 60-14400.")
    clamp = value.get("qwen_asr_clamp_timestamps")
    if clamp is not None and not isinstance(clamp, bool):
        raise ValueError("qwen_asr_clamp_timestamps must be a boolean.")


def validate_tts_retry_settings(value: dict[str, Any]) -> None:
    for key, maximum in (("max_attempts", 20), ("retry_timeout_seconds", 3600)):
        if key in value and (type(value[key]) is not int or not 1 <= value[key] <= maximum):
            raise ValueError(f"{key} must be an integer from 1 to {maximum}.")


# Suffix, minimum and maximum of the early-finish repair thresholds. Defaults
# come from BUILTIN_DEFAULTS, so a stored value, a clamped request and a
# documented default cannot drift apart.
EARLY_REPAIR_THRESHOLD_BOUNDS: tuple[tuple[str, int, int], ...] = (
    ("min_shortfall_ms", 100, 60000),
    ("min_shortfall_percent", 1, 95),
    ("min_advance_ms", 100, 60000),
    ("min_child_span_ms", 250, 60000),
)


def repair_thresholds(settings: Any, *, clamp: bool = True) -> dict[str, int]:
    """Return the four early-finish repair thresholds from one settings mapping.

    ``clamp`` keeps an out-of-range or non-integer stored value inside the
    accepted bounds instead of failing, so an explicit repair request can use
    whatever the session resolves today.  Stored settings still go through
    :func:`validate_voiceover_repair_settings`, which refuses such values on
    write.
    """

    source = settings if isinstance(settings, dict) else {}
    defaults = BUILTIN_DEFAULTS["tts"]
    resolved: dict[str, int] = {}
    for suffix, minimum, maximum in EARLY_REPAIR_THRESHOLD_BOUNDS:
        key = f"speech_block_early_repair_{suffix}"
        default = int(defaults[key])
        value = source.get(key, default)
        if isinstance(value, bool) or not isinstance(value, int):
            value = default
        resolved[suffix] = max(minimum, min(maximum, value)) if clamp else value
    return resolved


def validate_voiceover_repair_settings(value: dict[str, Any]) -> None:
    if "voice_mode_version" in value and (
        type(value["voice_mode_version"]) is not int or value["voice_mode_version"] not in (0, 1)
    ):
        raise ValueError("voice_mode_version must be 0 or 1.")
    if "speech_analysis_preferences" in value:
        preferences = value["speech_analysis_preferences"]
        if not isinstance(preferences, dict) or set(preferences) - {
            "speakers",
            "delivery",
            "combined",
        }:
            raise ValueError("Invalid speech analysis preferences.")
        from ..plans.performance_schemas import PerformancePlanCreateRequest

        for purpose, config in preferences.items():
            if not isinstance(config, dict):
                raise ValueError("Each analysis preference must be an object.")
            PerformancePlanCreateRequest.model_validate(
                {
                    **config,
                    "expected_plan_revision_id": "preferences",
                    "annotation_format": "xml",
                    "purpose": purpose,
                }
            )
    for suffix, minimum, maximum in EARLY_REPAIR_THRESHOLD_BOUNDS:
        key = f"speech_block_early_repair_{suffix}"
        if key not in value:
            continue
        number = value[key]
        if (
            isinstance(number, bool)
            or not isinstance(number, int)
            or not minimum <= number <= maximum
        ):
            raise ValueError(f"{key} must be an integer from {minimum} to {maximum}.")
    # Passage-first planning (default) plus the optional second-pass regroup
    # share this TTS-section validator. Bounds live next to the pure
    # selection logic in pandrator.logic.dubbing.passage_regroup so stored
    # values and runtime normalization cannot drift apart.
    from pandrator.logic.dubbing.passage_regroup import validate_regroup_settings

    validate_regroup_settings(value)


def validate_subtitle_text_source(value: object) -> str:
    if not isinstance(value, str) or value not in (
        "current",
        "generation_run",
        "selected_artifact",
    ):
        raise ValueError(
            "subtitle_text_source must be current, generation_run, or selected_artifact."
        )
    return value


# The ranges that the mix itself works in, and that the settings page shows.
MIX_LEVEL_RANGES: dict[str, tuple[float, float]] = {
    "mix_source_gain_db": (-60, 12),
    "mix_voice_gain_db": (-30, 12),
    "mix_voice_lufs": (-30, -8),
    "mix_attack_ms": (1, 2000),
    "mix_release_ms": (10, 5000),
}


# What names one book. As a default it would name every later one.
SINGLE_WORK_OUTPUT_KEYS = ("title", "album", "cover_artifact_id")


def output_builtin_defaults(workflow_kind: str | None) -> dict[str, Any]:
    """An audiobook is made with chapters unless a format has been chosen."""

    if workflow_kind == "audiobook":
        return {**BUILTIN_DEFAULTS["output"], "format": "m4b"}
    return BUILTIN_DEFAULTS["output"]


def without_empty_format(value: dict[str, Any]) -> dict[str, Any]:
    """An empty format is no choice: the one of the kind of project holds."""
    if "format" in value and not value["format"]:
        return {key: item for key, item in value.items() if key != "format"}
    return value


def without_single_work_details(value: dict[str, Any]) -> dict[str, Any]:
    return {key: item for key, item in value.items() if key not in SINGLE_WORK_OUTPUT_KEYS}


def validate_output_defaults(value: dict[str, Any]) -> None:
    named = [key for key in SINGLE_WORK_OUTPUT_KEYS if value.get(key)]
    if named:
        raise ValueError(
            "The title, album and cover belong to one project and cannot be defaults. "
            "Set them in the project's output settings."
        )


def clamp_mix_levels(value: dict[str, Any]) -> dict[str, Any]:
    """Read mix levels stored before they were checked as the mix reads them.

    It always worked with the bounded level, took a number written as text, and
    used its default for anything else. The sound is therefore the same.
    """
    result = dict(value)
    for key, (lowest, highest) in MIX_LEVEL_RANGES.items():
        stored = result.get(key)
        if stored is None:
            continue
        try:
            level = float(stored)
        except (OverflowError, TypeError, ValueError):
            level = math.nan
        if not math.isfinite(level):
            result[key] = BUILTIN_DEFAULTS["output"][key]
        elif not lowest <= level <= highest:
            result[key] = min(highest, max(lowest, level))
        elif isinstance(stored, (bool, str)):
            result[key] = int(level) if level.is_integer() else level
    return result


def validate_mix_levels(value: dict[str, Any]) -> None:
    for key, (lowest, highest) in MIX_LEVEL_RANGES.items():
        level = value.get(key)
        if level is None:
            continue
        if isinstance(level, bool) or not isinstance(level, (int, float)):
            raise ValueError(f"{key} must be a number from {lowest:g} to {highest:g}.")
        if not lowest <= level <= highest:
            raise ValueError(f"{key} must be a number from {lowest:g} to {highest:g}.")


def validate_output_settings(value: dict[str, Any]) -> None:
    """Validate stored output overrides without touching unrelated keys."""
    validate_mix_levels(value)
    if "include_sounds" in value and type(value["include_sounds"]) is not bool:
        raise ValueError("include_sounds must be a boolean.")
    if value.get("video_tail_extension_policy", "ask") not in ("ask", "extend"):
        raise ValueError("video_tail_extension_policy must be ask or extend.")
    if "subtitle_text_source" in value:
        validate_subtitle_text_source(value["subtitle_text_source"])
    if "subtitle_selection" in value:
        normalize_subtitle_selection(value["subtitle_selection"])
    from pandrator.logic.book_settings import validate_book_settings

    validate_book_settings(value)


def validate_dialogue_flow_setting(value: dict[str, Any]) -> None:
    if "audiobook_dialogue_flow" in value and value["audiobook_dialogue_flow"] not in (
        "auto",
        "off",
    ):
        raise ValueError("audiobook_dialogue_flow must be auto or off.")


def validate_trailing_breath_setting(value: dict[str, Any]) -> None:
    key = "trailing_breath_removal_enabled"
    if key in value and type(value[key]) is not bool:
        raise ValueError(f"{key} must be a boolean. Set it to true or false.")


CHAPTER_PAUSE_KEYS = ("chapter_silence_ms", "chapter_title_silence_ms")
# Stored in the audio settings of a project created since the chapter pauses exist.
# The server writes and keeps it; no settings read returns it and no caller sets it.
CHAPTER_PAUSE_MARKER = "chapter_pause_version"


def audio_builtin_defaults(stored: Any) -> dict[str, Any]:
    """The built-in audio settings for a project with these stored audio settings.

    A project from before the chapter pauses has none until somebody sets them, so
    a finished book is not longer when it is assembled again.
    """
    defaults = deepcopy(BUILTIN_DEFAULTS["audio"])
    if not (isinstance(stored, dict) and stored.get(CHAPTER_PAUSE_MARKER)):
        defaults.update(dict.fromkeys(CHAPTER_PAUSE_KEYS, 0))
    return defaults


def without_chapter_pause_marker(value: Any) -> dict[str, Any]:
    """Audio settings as callers see them."""
    if not isinstance(value, dict):
        return {}
    return {key: item for key, item in value.items() if key != CHAPTER_PAUSE_MARKER}


def without_zero_chapter_pauses(audio: dict[str, Any]) -> dict[str, Any]:
    """Audio settings to compare with finished audio.

    0 adds no pause, so it reads the same as audio saved before the settings existed.
    """
    return {key: item for key, item in audio.items() if key not in CHAPTER_PAUSE_KEYS or item != 0}


def validate_audio_pause_settings(value: dict[str, Any]) -> None:
    """Validate supplied pause overrides without restricting unrelated audio settings."""
    if not isinstance(value, dict):
        raise ValueError("Audio defaults must be an object.")
    for key in (
        "sentence_silence_ms",
        "paragraph_silence_ms",
        "clause_silence_ms",
        "voice_change_silence_ms",
        "in_segment_voice_change_silence_ms",
        "chapter_silence_ms",
        "chapter_title_silence_ms",
    ):
        if key in value and (type(value[key]) is not int or not 0 <= value[key] <= 10000):
            raise ValueError(f"{key} must be an integer from 0 to 10000.")
    key = "synchronization_min_block_gap_ms"
    if key in value and (type(value[key]) is not int or not 0 <= value[key] <= 5000):
        raise ValueError(f"{key} must be an integer from 0 to 5000.")
    validate_trailing_breath_setting(value)
    key = "synchronization_trim_silence"
    if key in value and type(value[key]) is not bool:
        raise ValueError(f"{key} must be a boolean.")
