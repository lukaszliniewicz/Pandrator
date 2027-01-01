"""CrispASR command construction, execution, and word-timing metadata."""

from __future__ import annotations

import json
import logging
import math
import os
import platform
import re
import shutil
import subprocess
import tempfile
import threading
import unicodedata
import wave
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, TypedDict
from urllib.error import URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

import pandrator.logic.dubbing.qwen_alignment as qwen_alignment
import pandrator.logic.dubbing.speaker_turns as speaker_turns
from pandrator.runtime.work_folders import WorkFolder

from ..cancellable_process import ProcessCancelled, run_cancellable
from ..model_acquisition import ModelAcquisitionDenied, require_model_acquisition
from .engine_messages import (
    RECOGNITION_TEXT,
    Bar,
    Report,
    engine_log,
    error_reason,
    failure_reason,
    recognition_listener,
    redacted,
)
from .languages import normalize_language_code
from .recording_pieces import PieceRule, Span, detected_speech, plan_pieces, write_pieces
from .stt_languages import (
    PARAKEET_V3_LANGUAGE_CODES,
    alias_stt_language,
    validate_stt_language,
)
from .text_units import infer_cjk_language, join_fragments
from .word_letters import parts_of_words, spoken_words


class _BeforeIoOptions(TypedDict, total=False):
    before_io: Callable[[], None]


# Adapter identity recorded by book timing's alignment identity; kept at
# 0.8.36 so stored alignments stay valid. The runtime the Manager installs is
# 0.8.40, and the language detector needs at least 0.8.40.
CRISPASR_VERSION = "0.8.36"
CRISPASR_EXECUTABLE_ENV = "CRISPASR_EXECUTABLE"
CRISPASR_CACHE_DIR_ENV = "CRISPASR_CACHE_DIR"

logger = logging.getLogger(__name__)

STT_ENGINE_WHISPER = "whisper"
STT_ENGINE_PARAKEET = "parakeet"
STT_ENGINE_MOSS = "moss"
STT_ENGINE_QWEN3 = "qwen3"

COMPUTE_BACKENDS = ("auto", "cpu", "cuda", "vulkan", "metal")


@dataclass(frozen=True)
class CrispASRModel:
    engine: str
    label: str
    repository: str
    filenames: dict[str, str]
    word_timing: str
    default_quantization: str = "f16"

    def filename_for(self, quantization: str | None) -> str:
        normalized = normalize_model_quantization(quantization, self.engine)
        return self.filenames[normalized]

    @property
    def hf_spec(self) -> str:
        return f"{self.repository}:{self.filename_for(self.default_quantization)}"

    @property
    def filename(self) -> str:
        return self.filename_for(self.default_quantization)


@dataclass(frozen=True)
class CrispASRArtifact:
    filename: str
    url: str


MODELS = {
    STT_ENGINE_WHISPER: CrispASRModel(
        engine=STT_ENGINE_WHISPER,
        label="Whisper large-v3 (F16)",
        repository="ggerganov/whisper.cpp",
        filenames={
            "f16": "ggml-large-v3.bin",
            "q5_0": "ggml-large-v3-q5_0.bin",
        },
        word_timing="dtw",
    ),
    STT_ENGINE_PARAKEET: CrispASRModel(
        engine=STT_ENGINE_PARAKEET,
        label="Parakeet TDT 0.6B v3 (F16)",
        repository="cstr/parakeet-tdt-0.6b-v3-GGUF",
        filenames={
            "f16": "parakeet-tdt-0.6b-v3.gguf",
            "q8_0": "parakeet-tdt-0.6b-v3-q8_0.gguf",
            "q5_0": "parakeet-tdt-0.6b-v3-q5_0.gguf",
            "q4_k": "parakeet-tdt-0.6b-v3-q4_k.gguf",
        },
        word_timing="native",
    ),
    STT_ENGINE_MOSS: CrispASRModel(
        engine=STT_ENGINE_MOSS,
        label="MOSS Transcribe-Diarize 0.9B (Q8_0)",
        repository="cstr/MOSS-Transcribe-Diarize-GGUF",
        filenames={
            "f16": "moss-transcribe-diarize-0.9b-f16.gguf",
            "q8_0": "moss-transcribe-diarize-0.9b-q8_0.gguf",
            "q4_k": "moss-transcribe-diarize-0.9b-q4_k.gguf",
        },
        word_timing="ctc",
        default_quantization="q8_0",
    ),
    STT_ENGINE_QWEN3: CrispASRModel(
        engine=STT_ENGINE_QWEN3,
        label="Qwen3 ASR (Q8_0)",
        repository="cstr/qwen3-asr-0.6b-GGUF",
        filenames={"q8_0": "qwen3-asr-0.6b-q8_0.gguf"},
        word_timing="forced_aligner",
        default_quantization="q8_0",
    ),
}

VAD_ARTIFACTS = {
    "silero": CrispASRArtifact(
        filename="ggml-silero-v6.2.0.bin",
        url=("https://huggingface.co/ggml-org/whisper-vad/resolve/main/ggml-silero-v6.2.0.bin"),
    ),
    "firered": CrispASRArtifact(
        filename="firered-vad.gguf",
        url=("https://huggingface.co/cstr/firered-vad-GGUF/resolve/main/firered-vad.gguf"),
    ),
    "marblenet": CrispASRArtifact(
        filename="marblenet-vad.gguf",
        url=("https://huggingface.co/cstr/marblenet-vad-GGUF/resolve/main/marblenet-vad.gguf"),
    ),
    "whisper-vad": CrispASRArtifact(
        filename="whisper-vad-asmr-q4_k.gguf",
        url=(
            "https://huggingface.co/cstr/whisper-vad-encdec-asmr-GGUF/resolve/main/"
            "whisper-vad-asmr-q4_k.gguf"
        ),
    ),
}

DEFAULT_CTC_ALIGNER_ARTIFACT = CrispASRArtifact(
    filename="canary-ctc-aligner-q4_k.gguf",
    url=(
        "https://huggingface.co/cstr/canary-ctc-aligner-GGUF/resolve/main/"
        "canary-ctc-aligner-q4_k.gguf"
    ),
)
DEFAULT_LID_ARTIFACT = CrispASRArtifact(
    filename="ggml-tiny.bin",
    url="https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-tiny.bin",
)

#: How the speakers are told apart. NVIDIA's Nemotron 3 Diarization (107 MB) hears the whole
#: recording at once and knows up to eight people; foxnose (24 MB) groups short passages by
#: voice, has no limit and misses more changes. Both are fetched into CrispASR's cache folder.
NEMOTRON_DIARIZATION = "sortformer"
FOXNOSE_DIARIZATION = "foxnose"
#: The limit its authors use; within it the number of speakers is estimated.
FOXNOSE_MAX_SPEAKERS = 20
NEMOTRON_DIARIZATION_ARTIFACT = CrispASRArtifact(
    filename="Nemotron-3-Diarization.q8_0.gguf",
    url="",
)
FOXNOSE_EMBEDDER_ARTIFACT = CrispASRArtifact(
    filename="wespeaker-resnet34-lm.gguf",
    url="",
)

#: VAD selections Pandrator recognises by name, and the keyword CrispASR's
#: ``--vad-model`` expects. The runtime reads that option as a path, so a
#: bare filename alias would be opened as a file and fail. Readiness promises a
#: named model will be found by keyword, so command construction canonicalises
#: the alias first.
VAD_MODEL_ALIASES = {
    "": "silero",
    "auto": "silero",
    "default": "silero",
    "ggml-silero-v6.2.0.bin": "silero",
    "firered-vad": "firered",
    "firered-vad.gguf": "firered",
    "marblenet-vad": "marblenet",
    "marblenet-vad.gguf": "marblenet",
    "whisper-vad-asmr-q4_k.gguf": "whisper-vad",
}


def canonical_vad_model_selection(value: str) -> str:
    """Return the CrispASR keyword for a recognised VAD alias.

    Only a recognised alias is rewritten. Any other value is the user's own
    model path and is returned lowered, as it always reached the command line.
    """

    normalized = str(value or "").strip().lower()
    return VAD_MODEL_ALIASES.get(normalized, normalized)


MODEL_QUANTIZATION_ALIASES = {
    "": "f16",
    "none": "f16",
    "fp16": "f16",
    "float16": "f16",
    "full": "f16",
    "int8": "q8_0",
    "q8": "q8_0",
    "q5": "q5_0",
    "q4": "q4_k",
    "q4_k_m": "q4_k",
}


def _run_tool(
    command: list[str],
    *,
    run_func: Callable[..., Any],
    cancel_event: threading.Event | None,
    before_io: Callable[[], None] | None = None,
    on_stderr: Callable[[str], None] | None = None,
) -> Any:
    if before_io is not None:
        before_io()
    _require_native_acquisition_if_needed(command)
    if before_io is not None:
        before_io()
    if run_func is subprocess.run and (cancel_event is not None or on_stderr is not None):
        listening: dict[str, Any] = {} if on_stderr is None else {"on_stderr": on_stderr}
        return run_cancellable(
            command,
            cancel_event=cancel_event,
            check=True,
            capture_output=True,
            **listening,
        )
    return run_func(command, check=True, capture_output=True)


def _local_model_file(path: str | None) -> bool:
    """Return whether an argv path names an existing, non-empty regular file."""

    if path is None or not path.strip():
        return False
    try:
        candidate = Path(path)
        return candidate.is_file() and candidate.stat().st_size > 0
    except OSError:
        return False


def _last_option_value(command: list[str], *options: str) -> str | None:
    """Read the final value for an exact short/long argv option spelling."""

    value: str | None = None
    for index, argument in enumerate(command):
        for option in options:
            if argument == option:
                value = command[index + 1] if index + 1 < len(command) else None
                break
            if argument.startswith(f"{option}="):
                value = argument[len(option) + 1 :]
                break
    return value


def _has_option(command: list[str], *options: str) -> bool:
    return any(
        argument == option or argument.startswith(f"{option}=")
        for argument in command
        for option in options
    )


def _native_diarization_may_acquire(command: list[str]) -> bool:
    method = str(_last_option_value(command, "--diarize-method") or "").strip().lower()
    if method in {"pyannote", "sherpa", "ecapa"}:
        return True
    if method == FOXNOSE_DIARIZATION and not _local_model_file(
        _last_option_value(command, "--diarize-embedder")
    ):
        return True
    if method == NEMOTRON_DIARIZATION and not _local_model_file(
        _last_option_value(command, "--diarize-model")
    ):
        return True
    if _has_option(command, "--diarize-speakers"):
        return True

    embedder = _last_option_value(command, "--diarize-embedder")
    if embedder is not None and embedder.strip().lower() not in {"off", "none"}:
        if not _local_model_file(embedder):
            return True

    for option in (
        "--sherpa-segment-model",
        "--sherpa-embedding-model",
        "--titanet-model",
        "--spk-model",
    ):
        model_path = _last_option_value(command, option)
        if model_path is not None and not _local_model_file(model_path):
            return True

    return _has_option(command, "--enroll-speaker", "--speaker-db")


def _require_native_acquisition_if_needed(command: list[str]) -> None:
    """Guard native CrispASR cache/download paths at the process boundary."""

    if _has_option(command, "--vad-export-raw"):
        # Nothing but the speech detector is loaded.
        if not _local_model_file(_last_option_value(command, "--vad-model")):
            require_model_acquisition()
        return
    needs_acquisition = _has_option(command, "--hf-repo", "--auto-download")
    align_only = _has_option(command, "--align-only")
    lid_backend = str(_last_option_value(command, "--lid-backend") or "").strip().lower()
    lid_disabled = lid_backend in {"off", "none"}
    lid_model_path = _last_option_value(command, "--lid-model")
    local_lid_model = _local_model_file(lid_model_path)

    if _has_option(command, "--lid-on-transcript"):
        needs_acquisition = True

    if not align_only:
        backend = str(_last_option_value(command, "--backend") or "").strip().lower()
        model_path = _last_option_value(command, "-m", "--model")
        if backend not in {"whisper", "parakeet", "moss-diarize", "qwen3"}:
            needs_acquisition = True
        if not _local_model_file(model_path):
            needs_acquisition = True

        language = _last_option_value(command, "-l", "--language")
        detect_language = _has_option(command, "--detect-language")
        if detect_language and not (local_lid_model or lid_disabled):
            needs_acquisition = True
        if (language is None or language.strip().lower() in {"", "auto"}) and not (
            local_lid_model or lid_disabled
        ):
            needs_acquisition = True

        vad_model = _last_option_value(command, "--vad-model")
        if _has_option(command, "--vad") and not (
            (vad_model or "").strip().lower() == "webrtc" or _local_model_file(vad_model)
        ):
            needs_acquisition = True
        if (
            vad_model is not None
            and vad_model.strip().lower() != "webrtc"
            and not _local_model_file(vad_model)
        ):
            needs_acquisition = True
        cut_here = _has_option(command, "--chunk-seconds", "-ck", "--vad-import")
        if not cut_here and vad_model is None:
            needs_acquisition = True

        if _native_diarization_may_acquire(command):
            needs_acquisition = True

    aligner_model = _last_option_value(command, "-am", "--aligner-model")
    if _has_option(command, "--align-only") and not _local_model_file(aligner_model):
        needs_acquisition = True
    if aligner_model is not None and not _local_model_file(aligner_model):
        needs_acquisition = True

    if needs_acquisition:
        require_model_acquisition()


def normalize_model_quantization_alias(value: str | None) -> str:
    """Canonicalize a quantization spelling without applying an engine default."""

    normalized = str(value or "").strip().lower().replace("-", "_")
    return MODEL_QUANTIZATION_ALIASES.get(normalized, normalized)


def validate_model_quantization(value: str | None, engine: str | None = None) -> str:
    """Validate an explicitly selected quantization for one concrete engine."""

    normalized_engine = normalize_engine(engine)
    model = MODELS[normalized_engine]
    normalized = normalize_model_quantization_alias(value)
    if normalized not in model.filenames:
        choices = ", ".join(model.filenames)
        raise ValueError(
            f"Unsupported model quantization {value!r} for {normalized_engine}; "
            f"valid choices are: {choices}."
        )
    return normalized


def normalize_model_quantization(value: str | None, engine: str | None = None) -> str:
    normalized_engine = normalize_engine(engine)
    model = MODELS[normalized_engine]
    normalized = normalize_model_quantization_alias(value or model.default_quantization)
    return normalized if normalized in model.filenames else model.default_quantization


@dataclass(frozen=True)
class CrispASRTranscriptionResult:
    srt_path: str
    word_timestamps_path: str
    engine: str
    compute_backend: str
    resolved_language: str = ""
    routing: dict[str, Any] = field(default_factory=dict)
    # Subtitle-composition counts: cue ends trimmed to remove an overlap, and
    # cue ends left alone because trimming would create a micro-cue.
    overlaps_clamped: int = 0
    overlaps_unresolved: int = 0


class CrispASRError(RuntimeError):
    """Raised when CrispASR cannot complete a transcription."""


def normalize_engine(value: str | None) -> str:
    normalized = str(value or "").strip().lower().replace("-", "_").replace(" ", "_")
    if normalized in {
        "qwen3",
        "qwen",
        "qwen3_asr",
        "qwen_3",
        "qwen_3_asr",
    }:
        return STT_ENGINE_QWEN3
    if normalized in {
        "moss",
        "moss_diarize",
        "moss_transcribe_diarize",
        "moss_transcribe_diarize_0.9b",
        "moss_diarize_0.9b",
    }:
        return STT_ENGINE_MOSS
    if normalized in {
        "parakeet",
        "parakeet_onnx",
        "onnx_parakeet",
        "parakeet_tdt_0.6b_v3",
        "nemo_parakeet_tdt_0.6b_v3",
    }:
        return STT_ENGINE_PARAKEET
    return STT_ENGINE_WHISPER


def _setting(settings: Mapping[str, Any], name: str, default: Any) -> Any:
    value = settings.get(name)
    return default if value is None or value == "" else value


def _cache_dir(settings: dict[str, Any]) -> str:
    return str(
        settings.get("crispasr_cache_dir") or os.environ.get(CRISPASR_CACHE_DIR_ENV) or ""
    ).strip()


def _cached_artifact_path(settings: dict[str, Any], artifact: CrispASRArtifact) -> Path | None:
    """Return an already downloaded CrispASR companion without network I/O.

    CrispASR also finds its companions in its own default folder when
    Pandrator names another one, so a copy there counts as present.
    """

    def present(cache_dir: Path) -> Path | None:
        candidate = cache_dir / artifact.filename
        return candidate if candidate.is_file() and candidate.stat().st_size > 0 else None

    configured_cache = _cache_dir(settings)
    if configured_cache:
        cached = present(Path(configured_cache).expanduser())
        if cached is not None:
            return cached
    try:
        default_cache = Path.home() / ".cache" / "crispasr"
        return present(default_cache)
    except (OSError, RuntimeError):
        # No home folder, or one this user may not read.
        return None


def _model_download_url(model: CrispASRModel, filename: str) -> str:
    return f"https://huggingface.co/{model.repository}/resolve/main/{quote(filename)}"


def _check_cancelled(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise ProcessCancelled("Transcription was canceled.")


def _prefetch_windows_artifact(
    settings: dict[str, Any],
    artifact: CrispASRArtifact,
    *,
    opener: Callable[..., Any] = urlopen,
    cancel_event: threading.Event | None = None,
    progress_callback: Callable[[float, str | None], None] | None = None,
) -> Path | None:
    """Reuse a cached artifact everywhere; download atomically on Windows only."""
    cached = _cached_artifact_path(settings, artifact)
    if cached is not None:
        return cached

    _check_cancelled(cancel_event)
    if platform.system() != "Windows":
        return None

    require_model_acquisition()
    _check_cancelled(cancel_event)

    configured_cache = _cache_dir(settings)
    cache_dir = Path(configured_cache) if configured_cache else Path.home() / ".cache" / "crispasr"
    destination = cache_dir / artifact.filename
    if destination.is_file() and destination.stat().st_size > 0:
        return destination

    cache_dir.mkdir(parents=True, exist_ok=True)
    headers = {
        "Accept": "application/octet-stream",
        "User-Agent": f"Pandrator/{CRISPASR_VERSION}",
    }
    token = os.environ.get("HF_TOKEN") or os.environ.get("HUGGING_FACE_HUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"

    temporary_path: Path | None = None
    try:
        request = Request(artifact.url, headers=headers)
        with (
            opener(request, timeout=60) as response,
            tempfile.NamedTemporaryFile(
                mode="wb",
                prefix=f"{artifact.filename}.part-",
                dir=cache_dir,
                delete=False,
            ) as temporary,
        ):
            temporary_path = Path(temporary.name)
            content_length = str(response.headers.get("Content-Length") or "").strip()
            expected_size = int(content_length) if content_length.isdigit() else 0
            downloaded = 0
            while True:
                _check_cancelled(cancel_event)
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                temporary.write(chunk)
                downloaded += len(chunk)
                if progress_callback is not None:
                    fraction = min(1.0, downloaded / expected_size) if expected_size else 0.0
                    progress_callback(fraction, f"Downloading {artifact.filename}")
            _check_cancelled(cancel_event)
            if downloaded <= 0 or (expected_size and downloaded != expected_size):
                raise OSError(
                    f"Incomplete CrispASR model download for {artifact.filename}: "
                    f"received {downloaded} of {expected_size or 'unknown'} bytes."
                )
            temporary.flush()
            os.fsync(temporary.fileno())

        os.replace(temporary_path, destination)
        temporary_path = None
        logger.info("Cached CrispASR model at %s", destination)
        if progress_callback is not None:
            progress_callback(1.0, None)
        return destination
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def _prefetch_windows_model(
    settings: dict[str, Any],
    *,
    opener: Callable[..., Any] = urlopen,
    cancel_event: threading.Event | None = None,
    progress_callback: Callable[[float, str | None], None] | None = None,
) -> Path | None:
    """Cache the selected transcription model on Windows."""
    engine = normalize_engine(settings.get("stt_engine") or settings.get("stt_backend"))
    validate_stt_language(
        engine,
        alias_stt_language(
            settings.get("stt_language") or settings.get("whisper_language"), engine
        ),
    )
    model = MODELS[engine]
    quantization = normalize_model_quantization(
        settings.get("stt_model_quantization")
        or settings.get("crispasr_model_quantization")
        or settings.get("parakeet_quantization"),
        engine,
    )
    filename = model.filename_for(quantization)
    return _prefetch_windows_artifact(
        settings,
        CrispASRArtifact(filename=filename, url=_model_download_url(model, filename)),
        opener=opener,
        cancel_event=cancel_event,
        progress_callback=progress_callback,
    )


# The engines that do not cut a recording as they are asked, with the pause to cut at and the
# longest piece that gave the fewest wrong words. Whisper hears 30 seconds at a time: a piece
# that fits needs nothing of the one before. Longer pieces for Parakeet only take memory.
PIECE_RULES = {
    STT_ENGINE_WHISPER: PieceRule(pause_seconds=1.5, longest_seconds=28.0),
    STT_ENGINE_PARAKEET: PieceRule(pause_seconds=1.5, longest_seconds=120.0),
}
_DEFAULT_PAUSE_MS = 800
# Fine enough that a long piece can be cut at a short pause.
_DETECTED_PAUSE_MS = 300


def piece_rule(settings: dict[str, Any], engine: str) -> PieceRule | None:
    """How Pandrator cuts the recording, or None where the engine does it."""
    measured = PIECE_RULES.get(engine)
    if measured is None or not _vad_enabled(settings, engine):
        return None
    pause_ms = int(_setting(settings, "crispasr_vad_min_silence_ms", _DEFAULT_PAUSE_MS))
    limits = [
        float(_setting(settings, name, 0))
        for name in ("stt_chunk_seconds", "crispasr_vad_max_speech_seconds")
    ]
    return PieceRule(
        # Only a pause that somebody chose replaces the measured one.
        pause_seconds=measured.pause_seconds
        if pause_ms == _DEFAULT_PAUSE_MS
        else max(_DETECTED_PAUSE_MS, pause_ms) / 1000,
        longest_seconds=max(
            5.0, min([measured.longest_seconds, *(limit for limit in limits if limit > 0)])
        ),
    )


def _vad_enabled(settings: dict[str, Any], engine: str) -> bool:
    return (
        bool(_setting(settings, "moss_vad_enabled", False))
        if engine == STT_ENGINE_MOSS
        else bool(settings.get("crispasr_vad_enabled", True))
    )


def moss_ctc_alignment_enabled(settings: dict[str, Any]) -> bool:
    return bool(_setting(settings, "moss_ctc_alignment_enabled", True))


def _prefetch_windows_vad_model(
    settings: dict[str, Any],
    *,
    opener: Callable[..., Any] = urlopen,
    force: bool = False,
    cancel_event: threading.Event | None = None,
    progress_callback: Callable[[float, str | None], None] | None = None,
) -> Path | None:
    _check_cancelled(cancel_event)
    engine = normalize_engine(settings.get("stt_engine") or settings.get("stt_backend"))
    if not force and not _vad_enabled(settings, engine):
        return None

    configured = str(settings.get("crispasr_vad_model") or "silero").strip()
    artifact = VAD_ARTIFACTS.get(canonical_vad_model_selection(configured))
    if artifact is not None:
        return _prefetch_windows_artifact(
            settings,
            artifact,
            opener=opener,
            cancel_event=cancel_event,
            progress_callback=progress_callback,
        )

    candidate = Path(configured).expanduser()
    return candidate if candidate.is_file() else None


def _moss_needs_ctc_aligner(settings: dict[str, Any], engine: str) -> bool:
    """As far as the settings tell; the text can still ask for the aligner of Qwen."""
    return (
        engine == STT_ENGINE_MOSS
        and moss_ctc_alignment_enabled(settings)
        and not ctc_language_problem(settings, model_key="moss_ctc_aligner_model")
        and not qwen_alignment.uses_qwen(settings, model_key="moss_ctc_aligner_model")
    )


def _prefetch_windows_moss_aligner(
    settings: dict[str, Any],
    *,
    opener: Callable[..., Any] = urlopen,
    cancel_event: threading.Event | None = None,
    progress_callback: Callable[[float, str | None], None] | None = None,
) -> Path | None:
    _check_cancelled(cancel_event)
    engine = normalize_engine(settings.get("stt_engine") or settings.get("stt_backend"))
    if not _moss_needs_ctc_aligner(settings, engine):
        return None
    configured = str(_setting(settings, "moss_ctc_aligner_model", "auto")).strip() or "auto"
    if configured.lower() in {
        "auto",
        "canary-ctc-aligner",
        DEFAULT_CTC_ALIGNER_ARTIFACT.filename,
    }:
        cached = _cached_artifact_path(settings, DEFAULT_CTC_ALIGNER_ARTIFACT)
        if cached is not None:
            return cached
        return _prefetch_windows_artifact(
            settings,
            DEFAULT_CTC_ALIGNER_ARTIFACT,
            opener=opener,
            cancel_event=cancel_event,
            progress_callback=progress_callback,
        )

    candidate = Path(configured).expanduser()
    return candidate if candidate.is_file() else None


def _prefetch_windows_ctc_aligner(
    settings: dict[str, Any],
    *,
    opener: Callable[..., Any] = urlopen,
    cancel_event: threading.Event | None = None,
    progress_callback: Callable[[float, str | None], None] | None = None,
) -> Path | None:
    """Resolve cached caption CTC, downloading it on Windows when absent."""

    _check_cancelled(cancel_event)
    configured = str(_setting(settings, "caption_alignment_ctc_model", "auto")).strip() or "auto"
    if configured.lower() in {
        "auto",
        "canary-ctc-aligner",
        DEFAULT_CTC_ALIGNER_ARTIFACT.filename,
    }:
        cached = _cached_artifact_path(settings, DEFAULT_CTC_ALIGNER_ARTIFACT)
        if cached is not None:
            return cached
        return _prefetch_windows_artifact(
            settings,
            DEFAULT_CTC_ALIGNER_ARTIFACT,
            opener=opener,
            cancel_event=cancel_event,
            progress_callback=progress_callback,
        )
    candidate = Path(configured).expanduser()
    return candidate if candidate.is_file() else None


def _append_runtime_options(command: list[str], settings: dict[str, Any]) -> None:
    cache_dir = _cache_dir(settings)
    if cache_dir:
        command.extend(("--cache-dir", cache_dir))
    threads = int(_setting(settings, "stt_threads", 0))
    if threads > 0:
        command.extend(("--threads", str(threads)))
    compute_backend = normalize_compute_backend(settings.get("stt_compute_backend"))
    if compute_backend != "auto":
        command.extend(("--gpu-backend", compute_backend))
    device = settings.get("stt_compute_device")
    if device not in (None, "") and compute_backend not in {"auto", "cpu"}:
        command.extend(("--device", str(max(0, int(device)))))


def normalize_compute_backend(value: str | None) -> str:
    normalized = str(value or "auto").strip().lower()
    return normalized if normalized in COMPUTE_BACKENDS else "auto"


def candidate_executables(environ: dict[str, str] | None = None) -> tuple[Path, ...]:
    active = os.environ if environ is None else environ
    explicit = str(active.get(CRISPASR_EXECUTABLE_ENV) or "").strip()
    executable_name = "crispasr.exe" if os.name == "nt" else "crispasr"
    repo_root = Path(__file__).resolve().parents[3]
    install_root = repo_root.parent
    candidates = [Path(explicit)] if explicit else []
    for root in (repo_root, install_root):
        candidates.extend(
            (
                root / "CrispASR" / executable_name,
                root / "CrispASR" / "bin" / executable_name,
                root / "bin" / executable_name,
            )
        )
    return tuple(candidates)


def resolve_executable(explicit: str = "", environ: dict[str, str] | None = None) -> str:
    if str(explicit or "").strip():
        return str(Path(explicit).expanduser())
    for candidate in candidate_executables(environ):
        if candidate.is_file():
            return str(candidate)
    discovered = shutil.which("crispasr")
    return discovered or "crispasr"


def _moss_piece_seconds(settings: Mapping[str, Any]) -> float:
    asked = float(_setting(settings, "stt_chunk_seconds", 0))
    if asked > 0:
        return asked
    return max(30.0, min(120.0, float(_setting(settings, "moss_max_chunk_seconds", 120.0))))


def _is_one_moss_piece(audio_path: str | os.PathLike[str], settings: Mapping[str, Any]) -> bool:
    if _setting(settings, "moss_vad_enabled", False):
        return False  # The pauses cut it into pieces of their own.
    try:
        with wave.open(os.fspath(audio_path), "rb") as source:
            seconds = source.getnframes() / source.getframerate()
    except (OSError, EOFError, wave.Error, ZeroDivisionError):
        return False
    return seconds <= _moss_piece_seconds(settings)


def diarization_method(
    settings: Mapping[str, Any], audio_path: str | os.PathLike[str] | None = None
) -> str:
    """How this run tells the speakers apart; empty when it does not, or MOSS does it alone.

    MOSS numbers the speakers itself, but afresh in every piece of the recording, so its
    numbers only hold where one piece is all there is.
    """
    engine = normalize_engine(settings.get("stt_engine") or settings.get("stt_backend"))
    if engine == STT_ENGINE_MOSS:
        alone = audio_path is not None and _is_one_moss_piece(audio_path, settings)
        return "" if alone else NEMOTRON_DIARIZATION
    if not (settings.get("diarization_enabled") or settings.get("diarize")):
        return ""
    if str(settings.get("diarization_method") or "").strip().lower() == FOXNOSE_DIARIZATION:
        return FOXNOSE_DIARIZATION
    return NEMOTRON_DIARIZATION


def _diarization_of_this_run(settings: dict[str, Any], audio_path: str | os.PathLike[str]) -> str:
    """The method, or what is there instead when its model is missing and may not be fetched."""
    method = diarization_method(settings, audio_path)
    if method != NEMOTRON_DIARIZATION or _cached_artifact_path(
        settings, NEMOTRON_DIARIZATION_ARTIFACT
    ):
        return method
    try:
        require_model_acquisition()
    except ModelAcquisitionDenied:
        engine = normalize_engine(settings.get("stt_engine") or settings.get("stt_backend"))
        if engine == STT_ENGINE_MOSS:
            return ""
        if _cached_artifact_path(settings, FOXNOSE_EMBEDDER_ARTIFACT):
            return FOXNOSE_DIARIZATION
    return method


def build_command(
    audio_path: str | os.PathLike[str],
    output_base: str | os.PathLike[str],
    settings: dict[str, Any],
    *,
    executable: str = "",
    model_path: str | os.PathLike[str] | None = None,
    vad_model_path: str | os.PathLike[str] | None = None,
    aligner_model_path: str | os.PathLike[str] | None = None,
    require_word_timestamps: bool = True,
    pieces_path: str | os.PathLike[str] | None = None,
    diarize: bool = True,
) -> list[str]:
    engine = normalize_engine(settings.get("stt_engine") or settings.get("stt_backend"))
    requested_language = alias_stt_language(
        settings.get("stt_language") or settings.get("whisper_language"), engine
    )
    if engine == STT_ENGINE_QWEN3:
        language = validate_stt_language(engine, requested_language)
        if model_path is None:
            raise CrispASRError("Qwen3 requires a verified local GGUF model path.")
    else:
        language = validate_stt_language(engine, requested_language)
    model = MODELS[engine]
    quantization = normalize_model_quantization(
        settings.get("stt_model_quantization")
        or settings.get("crispasr_model_quantization")
        or settings.get("parakeet_quantization"),
        engine,
    )
    model_filename = model.filename_for(quantization)
    backend = "moss-diarize" if engine == STT_ENGINE_MOSS else engine

    command = [
        resolve_executable(executable),
        "--backend",
        backend,
        "--no-auto-aligner",
    ]
    if model_path is None:
        command.extend(
            (
                "--hf-repo",
                f"{model.repository}:{model_filename}",
                "-m",
                model_filename,
            )
        )
    else:
        # ``--hf-repo`` always asks CrispASR to fetch the model, even when an
        # identically named file is already present in ``--cache-dir``.  Point
        # it directly at Pandrator's completed atomic download instead.
        command.extend(("-m", str(model_path)))
    command.extend(
        (
            "-f",
            str(audio_path),
            "-of",
            str(output_base),
            "-osrt",
            "-ojf",
            "-pp",
            "--split-on-punct",
            "-l",
            language,
        )
    )
    _append_runtime_options(command, settings)
    if pieces_path is not None:
        command.extend(("--vad-import", str(pieces_path)))
    elif _vad_enabled(settings, engine):
        command.append("--vad")
        if vad_model_path is not None:
            command.extend(("--vad-model", str(vad_model_path)))
        else:
            vad_model = canonical_vad_model_selection(
                str(settings.get("crispasr_vad_model") or "silero")
            )
            if vad_model not in {"", "auto", "silero"}:
                command.extend(("--vad-model", vad_model))
        command.extend(
            (
                "--vad-threshold",
                str(max(0.0, min(1.0, float(_setting(settings, "crispasr_vad_threshold", 0.5))))),
                "--vad-min-speech-duration-ms",
                str(max(0, int(_setting(settings, "crispasr_vad_min_speech_ms", 250)))),
                "--vad-min-silence-duration-ms",
                str(max(0, int(_setting(settings, "crispasr_vad_min_silence_ms", 800)))),
                "--vad-max-speech-duration-s",
                str(max(1.0, float(_setting(settings, "crispasr_vad_max_speech_seconds", 300.0)))),
                "--vad-speech-pad-ms",
                str(max(0, int(_setting(settings, "crispasr_vad_speech_pad_ms", 30)))),
            )
        )
    chunk_seconds = float(_setting(settings, "stt_chunk_seconds", 0))
    if engine == STT_ENGINE_MOSS:
        # Crisp's MOSS decoder currently has a hard-coded 1,024-token output
        # ceiling.  A 120 s window remained safely below it in dense meeting
        # speech while still giving native diarization a long context.  With
        # VAD off, Crisp seeks the lowest-energy 100 ms in the final five
        # seconds rather than cutting blindly at this limit.
        chunk_seconds = _moss_piece_seconds(settings)
    if pieces_path is None:
        # With pieces of ours the option would only send Parakeet through windows of 30 seconds.
        command.extend(("--chunk-seconds", f"{chunk_seconds:g}"))
    # MOSS supplies native speaker turns but no token stream to Crisp's
    # cross-chunk overlap stitcher. Re-decoding overlap therefore duplicated
    # speech with conflicting speaker IDs. Keep MOSS overlap independently
    # configurable and off by default; other engines retain their established
    # overlap behavior.
    chunk_overlap = float(
        _setting(
            settings,
            "moss_chunk_overlap_seconds"
            if engine == STT_ENGINE_MOSS
            else "stt_chunk_overlap_seconds",
            0.0 if engine == STT_ENGINE_MOSS else 3.0,
        )
    )
    if pieces_path is None and chunk_seconds > 0 and chunk_overlap >= 0:
        command.extend(("--chunk-overlap", f"{chunk_overlap:g}"))
    hotwords = str(settings.get("stt_hotwords") or "").strip()
    if hotwords and engine not in {STT_ENGINE_WHISPER, STT_ENGINE_MOSS}:
        command.extend(("--hotwords", hotwords))
    hint_terms = ", ".join(
        term.strip() for term in hotwords.replace("\n", ",").split(",") if term.strip()
    )
    lid_backend = str(settings.get("stt_lid_backend") or "whisper").strip().lower()
    if lid_backend == "parakeet":
        # CrispASR 0.8.40 has no Parakeet LID backend; a stored legacy choice
        # behaves as Whisper without rewriting the saved setting.
        lid_backend = "whisper"
    if lid_backend not in {"", "auto", "whisper"}:
        command.extend(("--lid-backend", lid_backend))
    if language == "auto" and lid_backend in {"", "auto", "whisper"}:
        cached_lid_model = _cached_artifact_path(settings, DEFAULT_LID_ARTIFACT)
        if cached_lid_model is not None:
            command.extend(("--lid-model", str(cached_lid_model)))
    beam_size = max(1, int(_setting(settings, "stt_beam_size", 1)))
    if beam_size > 1:
        command.extend(("--beam-size", str(beam_size)))
    if engine == STT_ENGINE_PARAKEET:
        decoder = str(settings.get("parakeet_decoder") or "tdt").strip().lower()
        if decoder in {"ctc", "tdt", "maes"} and decoder != "tdt":
            command.extend(("--parakeet-decoder", decoder))
    method = _diarization_of_this_run(settings, audio_path) if diarize else ""
    if method:
        # Named by its file once it is there: nothing is fetched then, so somebody who
        # may not download models can still have the voices told apart.
        option, artifact = (
            ("--diarize-embedder", FOXNOSE_EMBEDDER_ARTIFACT)
            if method == FOXNOSE_DIARIZATION
            else ("--diarize-model", NEMOTRON_DIARIZATION_ARTIFACT)
        )
        command.extend(
            (
                "--diarize",
                "--diarize-method",
                method,
                option,
                str(_cached_artifact_path(settings, artifact) or "auto"),
            )
        )
        if method == FOXNOSE_DIARIZATION and diarization_method(settings, audio_path) == method:
            # Chosen for a large group. CrispASR looks for eight people at most unless told.
            command.extend(("--diarize-max-speakers", str(FOXNOSE_MAX_SPEAKERS)))

    if engine == STT_ENGINE_WHISPER:
        command.extend(("-dtw", "large.v3"))
        base_prompt = str(settings.get("whisper_prompt") or "").strip()
        prompt_parts = [part for part in (base_prompt, hint_terms) if part]
        if prompt_parts:
            command.extend(("--prompt", "; ".join(prompt_parts)))
    elif engine == STT_ENGINE_QWEN3:
        command.extend(
            ("--max-new-tokens", str(int(_setting(settings, "qwen_asr_max_tokens", 512))))
        )
        command.append("--strict-pipeline")
        if require_word_timestamps:
            if aligner_model_path is None:
                raise CrispASRError("Timed Qwen3 transcription requires an aligner selection.")
            command.extend(("-am", str(aligner_model_path)))
            if str(aligner_model_path) == "canary-ctc-aligner":
                command.append("--auto-download")
            command.append("--require-word-timestamps")
    return command


_SPEAKER_LABEL_RE = re.compile(r"^\(speaker\s+(?P<cluster>\d+|\?)\)\s*$", re.IGNORECASE)
_SPEAKER_PREFIX_RE = re.compile(
    r"^(?P<label>\(speaker\s+(?P<cluster>\d+|\?)\))[ \t]*", re.IGNORECASE
)


def normalize_speakers(payload: dict[str, Any]) -> None:
    """Renumber the speakers by first appearance and drop unknown labels.

    CrispASR numbers them from 0 and not always in the order in which people
    speak. ``(speaker ?)`` means no speaker was recognised. Both the
    segment and word speaker fields, and inline ``(speaker N)`` text prefixes,
    are normalised in place.
    """

    segments = payload.get("transcription")
    if not isinstance(segments, list):
        return
    ordinals: dict[str, str] = {}

    def start_ms(item: dict[str, Any]) -> int:
        offsets = item.get("offsets")
        if isinstance(offsets, dict):
            try:
                return int(offsets.get("from") or 0)
            except (TypeError, ValueError):
                return 0
        return 0

    def cluster_of(item: dict[str, Any], *, in_text: bool) -> str:
        match = _SPEAKER_LABEL_RE.fullmatch(str(item.get("speaker") or "").strip())
        if match is None and in_text:
            match = _SPEAKER_PREFIX_RE.match(str(item.get("text") or ""))
        cluster = match.group("cluster") if match is not None else "?"
        return "" if cluster == "?" else cluster

    # Numbered in the order the words are said. A passage that was not divided
    # carries the speaker of most of it, who may not be the one who begins.
    heard: list[tuple[int, str]] = []
    for segment in (item for item in segments if isinstance(item, dict)):
        words = segment.get("words")
        timed = [
            (start_ms(word), cluster_of(word, in_text=False))
            for word in (words if isinstance(words, list) else [])
            if isinstance(word, dict) and isinstance(word.get("offsets"), dict)
        ]
        spoken = [pair for pair in timed if pair[1]]
        heard += spoken or [(start_ms(segment), cluster_of(segment, in_text=True))]
    for _start, cluster in sorted(heard, key=lambda pair: pair[0]):
        if cluster and cluster not in ordinals:
            ordinals[cluster] = f"(speaker {len(ordinals) + 1})"

    def normalize(item: dict[str, Any], *, strip_text: bool) -> None:
        label = str(item.get("speaker") or "").strip()
        match = _SPEAKER_LABEL_RE.fullmatch(label)
        if strip_text:
            prefix = _SPEAKER_PREFIX_RE.match(str(item.get("text") or ""))
            if prefix is not None:
                item["text"] = str(item["text"])[prefix.end() :].lstrip(" \t")
                if match is None:
                    match = prefix
        if match is None:
            return
        cluster = match.group("cluster")
        if cluster == "?":
            item["speaker"] = ""
        else:
            if cluster not in ordinals:
                ordinals[cluster] = f"(speaker {len(ordinals) + 1})"
            item["speaker"] = ordinals[cluster]

    for segment in sorted((item for item in segments if isinstance(item, dict)), key=start_ms):
        normalize(segment, strip_text=True)
        words = segment.get("words")
        if not isinstance(words, list):
            continue
        for word in sorted((item for item in words if isinstance(item, dict)), key=start_ms):
            normalize(word, strip_text=False)


def _record_diarization(
    payload: dict[str, Any], method: str, program: str, *, reason: str = ""
) -> None:
    """Keep by which method and program the speakers were told apart, and why not by audio.cpp."""
    header = payload.setdefault("crispasr", {})
    if isinstance(header, dict) and method:
        header["diarization_method"] = method
    metadata = payload.setdefault("metadata", {})
    if isinstance(metadata, dict):
        kept = {
            "diarization_method": method,
            "diarization_program": program,
            "diarization_fallback_reason": reason,
        }
        metadata.update({key: value for key, value in kept.items() if value})


def normalize_speaker_srt(content: str) -> str:
    """Take inline speaker tags out of subtitle text."""

    lines = []
    for line in content.splitlines(keepends=True):
        stripped = line.lstrip(" \t")
        match = _SPEAKER_PREFIX_RE.match(stripped)
        if match is not None:
            line = line[: len(line) - len(stripped)] + stripped[match.end() :]
        lines.append(line)
    return "".join(lines)


def _validate_word_timestamps(
    path: Path,
    *,
    require_words: bool = True,
    require_words_per_segment: bool = False,
) -> None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise CrispASRError(f"CrispASR produced invalid JSON metadata: {path}") from error
    transcription = payload.get("transcription")
    if not isinstance(transcription, list):
        raise CrispASRError("CrispASR JSON did not contain a transcription array.")
    has_timed_words = False
    has_transcribed_text = False
    for index, segment in enumerate(transcription):
        if not isinstance(segment, dict):
            continue
        alignment = segment.get("pandrator_forced_alignment")
        # Such a passage keeps the time it has from its engine.
        unaligned = isinstance(alignment, dict) and alignment.get("status") == "rejected"
        segment_has_text = bool(str(segment.get("text") or "").strip()) and not unaligned
        has_transcribed_text = has_transcribed_text or segment_has_text
        words = segment.get("words")
        if words is not None and not isinstance(words, list):
            raise CrispASRError("CrispASR JSON contained malformed word timing data.")
        segment_has_timed_words = False
        for word in words or []:
            if not isinstance(word, dict):
                raise CrispASRError("CrispASR JSON contained a malformed word timing entry.")
            offsets = word.get("offsets")
            if (
                not isinstance(offsets, dict)
                or offsets.get("from") is None
                or offsets.get("to") is None
            ):
                raise CrispASRError("CrispASR JSON word timing entry had no offsets.")
            has_timed_words = True
            segment_has_timed_words = True
        if require_words_per_segment and segment_has_text and not segment_has_timed_words:
            raise CrispASRError(
                f"CrispASR segment {index + 1} contained text but no word timestamps."
            )
    if require_words and has_transcribed_text and not has_timed_words:
        raise CrispASRError("CrispASR transcribed text but did not return word timestamps.")


def _validate_qwen_json(
    path: Path, audio_path: str | os.PathLike[str], require_words: bool
) -> None:
    """Accept only native, finite, monotonic Qwen word times within the WAV."""

    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        segments = payload["transcription"]
        with wave.open(str(audio_path), "rb") as source:
            duration_ms = source.getnframes() * 1000.0 / source.getframerate()
    except (OSError, ValueError, KeyError, TypeError, wave.Error, json.JSONDecodeError) as error:
        raise CrispASRError("CrispASR Qwen output or source WAV is invalid.") from error
    if not isinstance(segments, list):
        raise CrispASRError("CrispASR Qwen JSON has no transcription array.")

    def lexical(value: str) -> str:
        return "".join(
            character
            for character in unicodedata.normalize("NFKC", value).casefold()
            if character.isalnum()
        )

    last_end = 0.0
    any_text = False
    for segment_index, segment in enumerate(segments, 1):
        if not isinstance(segment, dict):
            raise CrispASRError(f"CrispASR Qwen segment {segment_index} is malformed.")
        text = str(segment.get("text") or "").strip()
        any_text = any_text or bool(text)
        words = segment.get("words")
        if words is not None and not isinstance(words, list):
            raise CrispASRError(f"CrispASR Qwen segment {segment_index} has malformed words.")
        if require_words and text and not words:
            raise CrispASRError(
                f"CrispASR Qwen segment {segment_index} contained text but no word timestamps."
            )
        if (
            text
            and words
            and lexical(text)
            != lexical(
                "".join(
                    str(word.get("text") or word.get("word") or "")
                    for word in words
                    if isinstance(word, dict)
                )
            )
        ):
            raise CrispASRError(
                f"CrispASR Qwen segment {segment_index} word text does not cover the transcript."
            )
        for word_index, word in enumerate(words or [], 1):
            if (
                not isinstance(word, dict)
                or not str(word.get("text") or word.get("word") or "").strip()
            ):
                raise CrispASRError(
                    f"CrispASR Qwen word {word_index} in segment {segment_index} is malformed."
                )
            offsets = word.get("offsets")
            if not isinstance(offsets, dict):
                raise CrispASRError(f"CrispASR Qwen word {word_index} has no native offsets.")
            try:
                start = float(offsets["from"])
                end = float(offsets["to"])
            except (KeyError, TypeError, ValueError) as error:
                raise CrispASRError(
                    f"CrispASR Qwen word {word_index} has no native offsets."
                ) from error
            if (
                not math.isfinite(start)
                or not math.isfinite(end)
                or start < -1.0
                or end > duration_ms + 50.0
                or end < start
                or start < last_end - 50.0
            ):
                raise CrispASRError(
                    f"CrispASR Qwen word {word_index} has invalid or nonmonotonic native timing."
                )
            last_end = end
    if not any_text:
        raise CrispASRError("CrispASR Qwen returned an empty transcript.")


def build_moss_alignment_command(
    audio_path: str | os.PathLike[str],
    text_path: str | os.PathLike[str],
    output_path: str | os.PathLike[str],
    settings: dict[str, Any],
    *,
    executable: str = "",
    aligner_model_path: str | os.PathLike[str] | None = None,
) -> list[str]:
    """Build one padded-turn CTC alignment command for native MOSS output."""

    aligner = (
        str(aligner_model_path)
        if aligner_model_path is not None
        else str(_setting(settings, "moss_ctc_aligner_model", "auto")).strip() or "auto"
    )
    command = [
        resolve_executable(executable),
        "--align-only",
        "-am",
        aligner,
        "-f",
        str(audio_path),
        "--text-file",
        str(text_path),
        "--align-granularity",
        "word",
        "--align-format",
        "json",
        "--align-output",
        str(output_path),
    ]
    if aligner_model_path is None:
        command.append("--auto-download")
    _append_runtime_options(command, settings)
    return command


def ctc_language_problem(
    settings: dict[str, Any],
    text: str = "",
    *,
    model_key: str = "caption_alignment_ctc_model",
) -> str | None:
    """Reject known-incompatible default aligners without guessing custom coverage.

    Canary's 25-language Granary coverage matches Parakeet v3, not Whisper:
    https://huggingface.co/cstr/canary-ctc-aligner-GGUF
    The translation target is deliberately not used as the audio language.
    """
    import pandrator.logic.dubbing.qwen_alignment as qwen_alignment

    if qwen_alignment.uses_qwen(settings, text, model_key=model_key):
        return qwen_alignment.language_problem(settings, text)
    configured = str(_setting(settings, model_key, "auto") or "auto").strip()
    name = Path(configured).name.lower()
    if name not in {"auto", "canary-ctc-aligner"} and not name.startswith("canary-ctc-aligner-"):
        return None
    code = ""
    for key in ("original_language", "source_language", "stt_language", "whisper_language"):
        candidate = normalize_language_code(str(settings.get(key) or ""), default="")
        if candidate not in {"", "auto", "und", "unknown"}:
            code = candidate.split("-")[0]
            break
    code = code or infer_cjk_language(text)
    if code and code not in PARAKEET_V3_LANGUAGE_CODES:
        return (
            f"unsupported_ctc_language:{code}: The bundled Canary CTC aligner does not support "
            f"{code}. Original caption/native turn timings are retained; choose a supported "
            "ASR timing workflow or an explicitly compatible custom aligner."
        )
    return None


def build_ctc_alignment_command(
    audio_path: str | os.PathLike[str],
    text_path: str | os.PathLike[str],
    output_path: str | os.PathLike[str],
    settings: dict[str, Any],
    *,
    executable: str = "",
    aligner_model_path: str | os.PathLike[str] | None = None,
) -> list[str]:
    """Build one generic align-only CTC invocation.

    The command intentionally contains no transcription backend/model flags;
    CrispASR loads only the selected aligner for each bounded batch.
    """

    if aligner_model_path is not None:
        aligner = str(aligner_model_path)
    else:
        configured = (
            str(_setting(settings, "caption_alignment_ctc_model", "auto")).strip() or "auto"
        )
        if (
            configured.lower()
            not in {"auto", "canary-ctc-aligner", DEFAULT_CTC_ALIGNER_ARTIFACT.filename}
            and not Path(configured).is_file()
        ):
            raise CrispASRError(
                f"Unknown CTC aligner {configured!r}; use auto or an existing compatible model path. No fallback model was selected."
            )
        aligner = (
            configured
            if configured.lower()
            in {
                "auto",
                "canary-ctc-aligner",
                DEFAULT_CTC_ALIGNER_ARTIFACT.filename,
            }
            or Path(configured).is_file()
            else "auto"
        )
    command = [
        resolve_executable(executable),
        "--align-only",
        "-am",
        aligner,
        "-f",
        str(audio_path),
        "--text-file",
        str(text_path),
        "--align-granularity",
        "word",
        "--align-format",
        "json",
        "--align-output",
        str(output_path),
    ]
    if aligner_model_path is None:
        command.append("--auto-download")
    _append_runtime_options(command, settings)
    return command


def build_vad_export_command(
    audio_path: str | os.PathLike[str],
    output_path: str | os.PathLike[str],
    settings: dict[str, Any],
    *,
    executable: str = "",
    vad_model_path: str | os.PathLike[str] | None = None,
) -> list[str]:
    """Build a full-recording raw VAD export with no ASR model initialization."""

    command = [
        resolve_executable(executable),
        "--vad-export-raw",
        str(output_path),
        "-f",
        str(audio_path),
    ]
    _append_runtime_options(command, settings)
    command.append("--vad")
    if vad_model_path is not None:
        command.extend(("--vad-model", str(vad_model_path)))
    else:
        vad_model = canonical_vad_model_selection(
            str(settings.get("crispasr_vad_model") or "silero")
        )
        if vad_model not in {"", "auto", "silero"}:
            command.extend(("--vad-model", vad_model))
    command.extend(
        (
            "--vad-threshold",
            str(max(0.0, min(1.0, float(_setting(settings, "crispasr_vad_threshold", 0.5))))),
            "--vad-min-speech-duration-ms",
            str(max(0, int(_setting(settings, "crispasr_vad_min_speech_ms", 250)))),
            "--vad-min-silence-duration-ms",
            str(max(0, int(_setting(settings, "crispasr_vad_min_silence_ms", 800)))),
            "--vad-max-speech-duration-s",
            str(max(1.0, float(_setting(settings, "crispasr_vad_max_speech_seconds", 300.0)))),
            "--vad-speech-pad-ms",
            str(max(0, int(_setting(settings, "crispasr_vad_speech_pad_ms", 30)))),
        )
    )
    return command


def _written_export(output_path: str | os.PathLike[str]) -> Path:
    """The file of an export: some CrispASR builds append ``.json`` to the path they are given."""
    asked, appended = Path(output_path), Path(f"{output_path}.json")
    return appended if appended.is_file() and not asked.is_file() else asked


def run_vad_export(
    audio_path: str | os.PathLike[str],
    output_path: str | os.PathLike[str],
    settings: dict[str, Any],
    *,
    executable: str = "",
    run_func: Callable[..., Any] = subprocess.run,
    cancel_event: threading.Event | None = None,
    before_io: Callable[[], None] | None = None,
) -> Path:
    """Execute one standalone full-recording VAD export."""

    if cancel_event is not None and cancel_event.is_set():
        raise ProcessCancelled("VAD export was canceled.")
    # This standalone export is owned by caption alignment, so its model
    # prefetch follows crispasr_vad_enabled rather than the fallback STT
    # engine's MOSS-specific switch.
    if before_io is not None:
        before_io()
    prefetched = _prefetch_windows_vad_model(settings, force=True)
    command = build_vad_export_command(
        audio_path,
        output_path,
        settings,
        executable=executable,
        vad_model_path=prefetched,
    )
    if before_io is not None:
        before_io()
    try:
        _run_tool(command, run_func=run_func, cancel_event=cancel_event)
    except ProcessCancelled:
        raise
    except (FileNotFoundError, subprocess.CalledProcessError) as error:
        reason = failure_reason("CrispASR VAD export", error)
        raise CrispASRError(f"CrispASR VAD export failed: {reason}") from error
    if before_io is not None:
        before_io()
    generated = _written_export(output_path)
    if not generated.is_file():
        raise CrispASRError("CrispASR did not produce a VAD export.")
    if cancel_event is not None and cancel_event.is_set():
        raise ProcessCancelled("VAD export was canceled.")
    return generated


def detect_speech(
    audio_path: str | os.PathLike[str],
    settings: dict[str, Any],
    *,
    folder: Path,
    executable: str = "",
    run_func: Callable[..., Any] = subprocess.run,
    cancel_event: threading.Event | None = None,
    vad_model_path: str | os.PathLike[str] | None = None,
    before_io: Callable[[], None] | None = None,
) -> list[Span]:
    """The stretches of speech in a recording, with every short pause between them."""
    with tempfile.TemporaryDirectory(prefix="pandrator-speech-", dir=str(folder)) as temporary:
        exported = Path(temporary) / "speech.json"
        completed = _run_tool(
            build_vad_export_command(
                audio_path,
                exported,
                {**settings, "crispasr_vad_min_silence_ms": _DETECTED_PAUSE_MS},
                executable=executable,
                vad_model_path=vad_model_path,
            ),
            run_func=run_func,
            cancel_event=cancel_event,
            before_io=before_io,
        )
        log = getattr(completed, "stderr", b"") or b""
        text = log.decode("utf-8", "replace") if isinstance(log, bytes) else str(log)
        return detected_speech(text, _written_export(exported))


def run_ctc_alignment(
    audio_path: str | os.PathLike[str],
    text_path: str | os.PathLike[str],
    output_path: str | os.PathLike[str],
    settings: dict[str, Any],
    *,
    executable: str = "",
    run_func: Callable[..., Any] = subprocess.run,
    cancel_event: threading.Event | None = None,
    before_io: Callable[[], None] | None = None,
) -> Any:
    """Run one bounded align-only CTC batch and return its JSON payload."""

    hook_options: _BeforeIoOptions = {"before_io": before_io} if before_io is not None else {}
    if before_io is not None:
        before_io()
    if cancel_event is not None and cancel_event.is_set():
        raise ProcessCancelled("CTC alignment was canceled.")
    problem = ctc_language_problem(settings, Path(text_path).read_text(encoding="utf-8-sig"))
    if problem:
        raise CrispASRError(problem)
    import pandrator.logic.dubbing.qwen_alignment as qwen_alignment

    if before_io is not None:
        before_io()
    if qwen_alignment.uses_qwen(settings, Path(text_path).read_text(encoding="utf-8-sig")):
        try:
            return qwen_alignment.run_alignment(
                audio_path,
                text_path,
                output_path,
                settings,
                cancel_event=cancel_event,
                run_func=run_func,
                **hook_options,
            )
        except qwen_alignment.QwenAlignmentError as error:
            raise CrispASRError(str(error)) from error
    if before_io is not None:
        before_io()
    prefetched = _prefetch_windows_ctc_aligner(settings)
    if before_io is not None:
        before_io()
    command = build_ctc_alignment_command(
        audio_path,
        text_path,
        output_path,
        settings,
        executable=executable,
        aligner_model_path=prefetched,
    )
    try:
        _run_tool(command, run_func=run_func, cancel_event=cancel_event, **hook_options)
    except ProcessCancelled:
        raise
    except (FileNotFoundError, subprocess.CalledProcessError) as error:
        reason = failure_reason("CrispASR CTC alignment", error)
        raise CrispASRError(f"CrispASR CTC alignment failed: {reason}") from error
    produced = Path(output_path)
    if not produced.is_file():
        raise CrispASRError("CrispASR did not produce CTC alignment JSON.")
    if cancel_event is not None and cancel_event.is_set():
        raise ProcessCancelled("CTC alignment was canceled.")
    if before_io is not None:
        before_io()
    try:
        return json.loads(produced.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise CrispASRError("CrispASR CTC alignment output is invalid JSON.") from error


def _align_moss_segments(
    audio_path: str | os.PathLike[str],
    metadata_path: Path,
    settings: dict[str, Any],
    *,
    executable: str,
    run_func: Callable[..., Any],
    cancel_event: threading.Event | None = None,
    aligner_model_path: str | os.PathLike[str] | None = None,
    before_io: Callable[[], None] | None = None,
    report: Report | None = None,
) -> None:
    """Attach CTC words to each MOSS turn using a small acoustic margin.

    A turn that cannot be aligned keeps the times of MOSS and has no words.
    """

    hook_options: _BeforeIoOptions = {"before_io": before_io} if before_io is not None else {}
    if before_io is not None:
        before_io()
    try:
        payload = json.loads(metadata_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise CrispASRError(
            f"CrispASR produced invalid MOSS JSON metadata: {metadata_path}"
        ) from error
    segments = payload.get("transcription")
    if not isinstance(segments, list):
        raise CrispASRError("CrispASR MOSS JSON did not contain a transcription array.")

    moss_text = join_fragments(item.get("text", "") for item in segments if isinstance(item, dict))
    if qwen_alignment.uses_qwen(settings, moss_text, model_key="moss_ctc_aligner_model"):
        qwen_alignment.align_moss_turns(
            audio_path,
            payload,
            settings,
            cancel_event=cancel_event,
            run_func=run_func,
            **hook_options,
        )
        if before_io is not None:
            before_io()
        metadata_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return

    padding = max(0.0, min(2.0, float(_setting(settings, "moss_ctc_padding_seconds", 0.5))))
    if before_io is not None:
        before_io()
    try:
        source = wave.open(str(audio_path), "rb")
    except (OSError, wave.Error) as error:
        raise CrispASRError(
            "MOSS CTC alignment requires the normalized 16 kHz PCM WAV input."
        ) from error
    with source:
        params = source.getparams()
        if (
            params.nchannels != 1
            or params.sampwidth != 2
            or params.framerate != 16000
            or params.comptype != "NONE"
        ):
            raise CrispASRError("MOSS CTC alignment requires mono 16-bit 16 kHz PCM WAV audio.")
        audio_frames = source.readframes(params.nframes)

    frame_size = params.nchannels * params.sampwidth
    if before_io is not None:
        before_io()
    accepted = 0
    reasons: list[str] = []

    def keep_native_time(segment: dict[str, Any], reason: str) -> None:
        segment.pop("words", None)
        segment["pandrator_forced_alignment"] = {
            "status": "rejected",
            "reason": reason,
            "timing_source": "native_turn",
        }
        reasons.append(reason)

    with WorkFolder("alignment", metadata_path.parent) as temp_dir:
        temp_root = Path(temp_dir)
        for index, segment in enumerate(segments):
            if cancel_event is not None and cancel_event.is_set():
                raise ProcessCancelled("MOSS alignment was canceled.")
            if report is not None:
                report(index / len(segments), f"Aligning passage {index + 1} of {len(segments)}")
            if not isinstance(segment, dict):
                raise CrispASRError(f"MOSS segment {index + 1} was malformed.")
            text = str(segment.get("text") or "").strip()
            offsets = segment.get("offsets")
            if not text:
                continue
            if not isinstance(offsets, dict):
                raise CrispASRError(f"MOSS segment {index + 1} had text but no native timestamps.")
            try:
                native_start_ms = max(0, int(round(float(offsets["from"]))))
                native_end_ms = max(native_start_ms + 1, int(round(float(offsets["to"]))))
            except (KeyError, TypeError, ValueError) as error:
                raise CrispASRError(
                    f"MOSS segment {index + 1} has invalid native timestamps."
                ) from error

            start_frame = max(0, int((native_start_ms / 1000.0 - padding) * params.framerate))
            end_frame = min(
                params.nframes, int((native_end_ms / 1000.0 + padding) * params.framerate)
            )
            if end_frame <= start_frame:
                keep_native_time(segment, "The passage lies outside the recording.")
                continue
            actual_start_ms = round(start_frame * 1000.0 / params.framerate)
            actual_end_ms = round(end_frame * 1000.0 / params.framerate)

            stem = f"segment-{index + 1:05d}"
            clip_path = temp_root / f"{stem}.wav"
            text_path = temp_root / f"{stem}.txt"
            aligned_path = temp_root / f"{stem}.json"
            if before_io is not None:
                before_io()
            with wave.open(str(clip_path), "wb") as clip:
                clip.setparams(params)
                clip.writeframes(audio_frames[start_frame * frame_size : end_frame * frame_size])
            if before_io is not None:
                before_io()
            text_path.write_text(text, encoding="utf-8")
            command = build_moss_alignment_command(
                clip_path,
                text_path,
                aligned_path,
                settings,
                executable=executable,
                aligner_model_path=aligner_model_path,
            )
            if before_io is not None:
                before_io()
            try:
                _run_tool(
                    command,
                    run_func=run_func,
                    cancel_event=cancel_event,
                    **hook_options,
                )
            except (FileNotFoundError, subprocess.CalledProcessError) as error:
                # Every passage can fail for the same reason: one whole log is enough.
                level = logging.DEBUG if reasons else logging.WARNING
                what = f"The alignment of MOSS passage {index + 1}"
                keep_native_time(segment, failure_reason(what, error, level=level))
                continue
            if before_io is not None:
                before_io()
            segment_id = str(segment.get("id") or f"moss-{index + 1}")
            try:
                words = _aligned_turn_words(aligned_path, text, actual_start_ms, actual_end_ms)
            except _TurnNotAlignedError as error:
                keep_native_time(segment, str(error))
                continue
            speaker = str(segment.get("speaker") or "").strip()
            segment["id"] = segment_id
            segment["words"] = [
                {**word, "speaker": speaker, "moss_segment_id": segment_id} for word in words
            ]
            accepted += 1

    outcome: dict[str, Any] = {
        "engine": "crispasr",
        "model": Path(str(aligner_model_path or "auto")).name,
        "accepted_turns": accepted,
        "failed_turns": len(reasons),
    }
    if reasons:
        outcome.update(reason=reasons[-1], timing_source="native_turn")
        logger.warning(
            "%d of %d MOSS passages keep the times of MOSS: %s",
            len(reasons),
            accepted + len(reasons),
            reasons[-1],
        )
    payload["pandrator_ctc_alignment"] = outcome
    if before_io is not None:
        before_io()
    metadata_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


class _TurnNotAlignedError(Exception):
    """The aligner has no usable times for one passage of MOSS."""


def _aligned_turn_words(
    path: Path, passage: str, start_ms: int, end_ms: int
) -> list[dict[str, Any]]:
    """The words of one passage with their times in the recording."""
    try:
        aligned = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise _TurnNotAlignedError("The aligner wrote no valid JSON.") from error
    if not isinstance(aligned, list) or not aligned:
        raise _TurnNotAlignedError("The aligner gave no words.")
    words = []
    for raw in aligned:
        try:
            text = str(raw.get("word") or raw.get("text") or "").strip()
            start = start_ms + round(float(raw["start"]) * 1000.0)
            end = start_ms + round(float(raw["end"]) * 1000.0)
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError) as error:
            raise _TurnNotAlignedError("The aligner gave a word without valid times.") from error
        if not text:
            raise _TurnNotAlignedError("The aligner gave a word without text.")
        start = max(start_ms, min(end_ms - 1, start))
        end = max(start + 1, min(end_ms, end))
        words.append({"text": text, "offsets": {"from": start, "to": end}})
    if infer_cjk_language(passage):
        return words
    # The aligner cuts "clean-looking" and "1,000" in two; the passage knows them as one.
    spoken = spoken_words(passage)
    spans = parts_of_words(spoken, [word["text"] for word in words])
    whole = [
        {
            "text": text,
            "offsets": {
                "from": words[span[0]]["offsets"]["from"],
                "to": words[span[1] - 1]["offsets"]["to"],
            },
        }
        for text, span in zip(spoken, spans, strict=True)
        if span is not None
    ]
    return whole if len(whole) == len(spoken) else words


def transcribe(
    audio_path: str | os.PathLike[str],
    *,
    session_dir: str | os.PathLike[str],
    output_name: str,
    settings: dict[str, Any],
    executable: str = "",
    run_func: Callable[..., Any] = subprocess.run,
    cancel_event: threading.Event | None = None,
    model_path: str | os.PathLike[str] | None = None,
    aligner_model_path: str | os.PathLike[str] | None = None,
    require_word_timestamps: bool = True,
    before_io: Callable[[], None] | None = None,
    progress_callback: Callable[[float, str | None], None] | None = None,
    speaker_run_func: Callable[..., Any] | None = None,
) -> CrispASRTranscriptionResult:
    hook_options: _BeforeIoOptions = {"before_io": before_io} if before_io is not None else {}
    _check_cancelled(cancel_event)
    engine = normalize_engine(settings.get("stt_engine") or settings.get("stt_backend"))
    if engine != STT_ENGINE_QWEN3:
        validate_stt_language(
            engine,
            alias_stt_language(
                settings.get("stt_language") or settings.get("whisper_language"), engine
            ),
        )
    session_path = Path(session_dir)
    if before_io is not None:
        before_io()
    session_path.mkdir(parents=True, exist_ok=True)
    temporary_base = session_path / f"{output_name}_crispasr"
    prefetched_model: Path | None = None
    prefetched_vad_model: Path | None = None
    prefetched_aligner: Path | None = None
    prefetch_options: dict[str, Any] = {}
    if cancel_event is not None:
        prefetch_options["cancel_event"] = cancel_event

    bar = Bar(progress_callback) if progress_callback is not None else None

    def downloading(end: float) -> dict[str, Any]:
        # A download that is not needed takes nothing of the bar.
        return (
            prefetch_options
            if bar is None
            else {
                **prefetch_options,
                "progress_callback": bar.step(end),
            }
        )

    if before_io is not None:
        before_io()
    if model_path is not None:
        prefetched_model = Path(model_path)
    elif engine != STT_ENGINE_QWEN3:
        try:
            prefetched_model = _prefetch_windows_model(settings, **downloading(0.27))
        except (OSError, URLError, ValueError) as error:
            # Keep the native downloader as a fallback for proxies and managed
            # networks where Python and WinHTTP may have different access.
            logger.warning("Could not prefetch the CrispASR model: %s", error)
    if before_io is not None:
        before_io()
    try:
        prefetched_vad_model = _prefetch_windows_vad_model(settings, **downloading(0.28))
    except (OSError, URLError, ValueError) as error:
        logger.warning("Could not prefetch the CrispASR VAD model: %s", error)
    if before_io is not None:
        before_io()
    if engine != STT_ENGINE_QWEN3:
        try:
            prefetched_aligner = _prefetch_windows_moss_aligner(settings, **downloading(0.33))
        except (OSError, URLError, ValueError) as error:
            logger.warning("Could not prefetch the CrispASR CTC aligner: %s", error)
    if (
        prefetched_aligner is None
        and _moss_needs_ctc_aligner(settings, engine)
        and qwen_alignment.source_language(settings)
    ):
        # Ask now: a refusal after the recognition would throw its result away. Without a
        # chosen language the text decides which aligner is needed.
        require_model_acquisition()
    if before_io is not None:
        before_io()
    turns: list[speaker_turns.Turn] | None = None
    without_turns = ""
    if diarization_method(settings, audio_path) == NEMOTRON_DIARIZATION:
        try:
            turns = speaker_turns.hear(
                audio_path,
                settings,
                cancel_event=cancel_event,
                run_func=speaker_run_func or run_func,
                report=bar.step(0.35) if bar is not None else None,
                **hook_options,
            )
        except speaker_turns.SpeakerTurnsError as error:
            without_turns = str(error)
            logger.info("CrispASR tells the speakers apart instead of audio.cpp: %s", error)
    if before_io is not None:
        before_io()
    rule = piece_rule(settings, engine)
    pieces_path: Path | None = None
    if rule is not None:
        try:
            speech = detect_speech(
                audio_path,
                settings,
                folder=session_path,
                executable=executable,
                run_func=run_func,
                cancel_event=cancel_event,
                vad_model_path=prefetched_vad_model,
                **hook_options,
            )
        except (OSError, subprocess.CalledProcessError) as error:
            # The engine reports what is missing in its own words below.
            logger.warning("Could not look for the pauses of the recording: %s", error)
            speech = []
        if speech:
            pieces = plan_pieces(speech, rule, Path(audio_path))
            pieces_path = Path(f"{temporary_base}_pieces.json")
            write_pieces(pieces_path, pieces, rule)
            logger.info(
                "Transcribing %d pieces, the longest %.0f s",
                len(pieces),
                max(end - start for start, end in pieces),
            )
    command = build_command(
        audio_path,
        temporary_base,
        settings,
        executable=executable,
        model_path=prefetched_model,
        vad_model_path=prefetched_vad_model,
        aligner_model_path=aligner_model_path,
        require_word_timestamps=require_word_timestamps,
        pieces_path=pieces_path,
        **({"diarize": False} if turns is not None else {}),
    )
    align_moss_words = engine == STT_ENGINE_MOSS and moss_ctc_alignment_enabled(settings)
    listening: dict[str, Any] = {}
    if bar is not None:
        bar.say(RECOGNITION_TEXT)
        listening["on_stderr"] = recognition_listener(bar.step(0.8 if align_moss_words else 1.0))
    try:
        completed = _run_tool(
            command,
            run_func=run_func,
            cancel_event=cancel_event,
            **hook_options,
            **listening,
        )
    except (FileNotFoundError, subprocess.CalledProcessError) as error:
        reason = failure_reason("CrispASR transcription", error)
        raise CrispASRError(f"CrispASR transcription failed: {reason}") from error
    finally:
        if pieces_path is not None:
            pieces_path.unlink(missing_ok=True)

    # CrispASR appends output extensions to ``-of``.  ``Path.with_suffix()``
    # cannot model that contract because source stems may legitimately contain
    # dots (for example, ``meeting.v2_crispasr``), which it treats as a suffix.
    if before_io is not None:
        before_io()
    srt_generated = Path(f"{temporary_base}.srt")
    json_generated = Path(f"{temporary_base}.json")
    if not srt_generated.is_file() or not json_generated.is_file():
        log = engine_log(completed)
        spoken = f"{log}\n{engine_log(completed, 'stdout')}".lower()
        if engine == STT_ENGINE_QWEN3 and "no speech detected" in spoken:
            raise CrispASRError("Qwen3 ASR detected no speech in this audio.")
        reason = error_reason(log)
        logger.error("CrispASR wrote no result. %s", redacted(log))
        raise CrispASRError(
            f"CrispASR did not produce both SRT and full JSON output. {reason}".strip()
        )
    # As the command says: a model that has arrived since would change the answer.
    method = command[command.index("--diarize-method") + 1] if "--diarize" in command else ""
    if method or without_turns:
        if before_io is not None:
            before_io()
        payload = json.loads(json_generated.read_text(encoding="utf-8"))
        if isinstance(payload, dict):
            if method:
                normalize_speakers(payload)
            _record_diarization(payload, method, "crispasr" if method else "", reason=without_turns)
            json_generated.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
            )
    if method:
        srt_generated.write_text(
            normalize_speaker_srt(srt_generated.read_text(encoding="utf-8-sig")),
            encoding="utf-8",
        )
    qwen_moss = False
    if before_io is not None:
        before_io()
    if align_moss_words:
        moss_payload = json.loads(json_generated.read_text(encoding="utf-8"))
        moss_text = join_fragments(
            segment.get("text", "")
            for segment in moss_payload.get("transcription", [])
            if isinstance(segment, dict)
        )
        qwen_moss = qwen_alignment.uses_qwen(
            settings, moss_text, model_key="moss_ctc_aligner_model"
        )
        problem = ctc_language_problem(settings, moss_text, model_key="moss_ctc_aligner_model")
        if problem:
            align_moss_words = False
            logger.warning(problem)
            moss_payload["pandrator_ctc_alignment"] = {
                "status": "skipped",
                "reason": problem,
                "timing_source": "native_turn",
            }
            if before_io is not None:
                before_io()
            json_generated.write_text(
                json.dumps(moss_payload, ensure_ascii=False, indent=2), encoding="utf-8"
            )
    if before_io is not None:
        before_io()
    if align_moss_words:
        _align_moss_segments(
            audio_path,
            json_generated,
            settings,
            executable=executable,
            run_func=run_func,
            cancel_event=cancel_event,
            aligner_model_path=prefetched_aligner,
            report=bar.step(1.0) if bar is not None else None,
            **hook_options,
        )
    if before_io is not None:
        before_io()
    if turns is not None:
        # After the alignment of MOSS, which gives its passages their words.
        payload = json.loads(json_generated.read_text(encoding="utf-8"))
        if isinstance(payload, dict):
            divided = speaker_turns.give_speakers(payload, turns)
            normalize_speakers(payload)
            _record_diarization(payload, NEMOTRON_DIARIZATION, speaker_turns.PROGRAM)
            json_generated.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            srt_generated.write_text(
                speaker_turns.as_srt(payload)
                if divided
                else normalize_speaker_srt(srt_generated.read_text(encoding="utf-8-sig")),
                encoding="utf-8",
            )
        if before_io is not None:
            before_io()
    if engine == STT_ENGINE_QWEN3:
        _validate_qwen_json(json_generated, audio_path, require_word_timestamps)
    else:
        _validate_word_timestamps(
            json_generated,
            require_words=engine != STT_ENGINE_MOSS or (align_moss_words and not qwen_moss),
            require_words_per_segment=align_moss_words and not qwen_moss,
        )

    srt_path = session_path / f"{output_name}.srt"
    words_path = session_path / f"{output_name}_words.json"
    if before_io is not None:
        before_io()
    srt_generated.replace(srt_path)
    if before_io is not None:
        before_io()
    json_generated.replace(words_path)
    return CrispASRTranscriptionResult(
        srt_path=str(srt_path),
        word_timestamps_path=str(words_path),
        engine=engine,
        compute_backend=normalize_compute_backend(settings.get("stt_compute_backend")),
    )
