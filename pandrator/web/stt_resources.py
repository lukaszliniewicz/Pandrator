"""One resource convention for every ASR entry point."""

from typing import Any


def audio_cpp_resource_keys(*backends: str) -> list[str]:
    """Native tools and managed speech share one local execution resource.

    Automatic selection can use a GPU, so it must not bypass the GPU claim.
    The process guard additionally protects callers outside the job queue.
    """
    keys = ["service:tts:audio_cpp"]
    if not backends or any(str(value or "auto").strip().lower() != "cpu" for value in backends):
        keys.append("gpu:default")
    return keys


# Every setting ``stt_resource_keys`` reads, ``uses_qwen`` included. A run
# takes these only from the settings its job reserved from, never from a
# connection edited after admission.
RESOURCE_SETTING_KEYS = frozenset(
    {
        "stt_compute_backend",
        "compute_backend",
        "device",
        "stt_engine",
        "stt_backend",
        "qwen_asr_backend",
        "transcription_vocal_isolation",
        "audio_cpp_backend",
        "qwen_aligner_backend",
        "caption_alignment_ctc_model",
        "original_language",
        "source_language",
        "stt_language",
        "whisper_language",
    }
)


def stt_resource_keys(settings: dict[str, Any]) -> list[str]:
    keys = ["service:stt"]
    compute = (
        str(
            settings.get("stt_compute_backend")
            or settings.get("compute_backend")
            or settings.get("device")
            or "auto"
        )
        .strip()
        .lower()
    )
    from pandrator.logic.dubbing.cloud_stt import is_cloud_stt_engine
    from pandrator.logic.dubbing.qwen_alignment import uses_qwen
    from pandrator.logic.dubbing.stt_backends import normalize_stt_backend

    engine = normalize_stt_backend(settings.get("stt_engine") or settings.get("stt_backend"))
    cloud = is_cloud_stt_engine(engine)
    if compute != "cpu" and not cloud:
        keys.append("gpu:default")

    native_backends = []
    if not cloud and engine in {"auto", "qwen3"}:
        native_backends.append(
            settings.get("qwen_asr_backend") or settings.get("stt_compute_backend") or "auto"
        )
    if str(settings.get("transcription_vocal_isolation") or "off").lower() not in {
        "off",
        "none",
        "false",
        "disabled",
    }:
        native_backends.append(
            settings.get("audio_cpp_backend") or settings.get("stt_compute_backend") or "best"
        )
    if not cloud and uses_qwen(settings):
        native_backends.append(
            settings.get("qwen_aligner_backend") or settings.get("stt_compute_backend") or "auto"
        )
    if native_backends:
        keys.extend(audio_cpp_resource_keys(*native_backends))
    return list(dict.fromkeys(keys))
