"""Side-effect-free runtime capability probes for setup and feature gating."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath, PureWindowsPath
from time import monotonic
from typing import Any

import psutil

from pandrator.logic.dubbing.crispasr import (
    MODELS,
    normalize_engine,
    normalize_model_quantization,
)
from pandrator.logic.dubbing.stt_backends import probe_crispasr_runtime, qwen_runtime_problem
from pandrator.logic.dubbing.stt_languages import (
    STT_ENGINE_LANGUAGE_ALIASES,
    supported_stt_languages,
)
from pandrator.logic.graphics_card import probe_gpu
from pandrator.logic.language_capabilities import support_record
from pandrator.logic.source_media import (
    AUDIO_SOURCE_EXTENSIONS,
    VIDEO_SOURCE_EXTENSIONS,
)
from pandrator.runtime import DataPaths

logger = logging.getLogger(__name__)


def _memory_bytes() -> int | None:
    try:
        return int(psutil.virtual_memory().total)
    except (OSError, psutil.Error):
        return None


def _exists(paths: DataPaths, *candidates: str) -> bool:
    roots = (paths.root, paths.root / "Pandrator", paths.root.parent)
    return any((root / candidate).exists() for root in roots for candidate in candidates)


BURN_VIDEO_ENCODER_PROFILES = (
    {
        "id": "libx264",
        "label": "H.264 software (most compatible)",
        "hardware": False,
        "codec": "h264",
    },
    {
        "id": "libx265",
        "label": "H.265 software (smaller, limited browser support)",
        "hardware": False,
        "codec": "hevc",
    },
    {
        "id": "h264_vaapi",
        "label": "H.264 VA-API (AMD / Intel GPU)",
        "hardware": True,
        "codec": "h264",
        "vendors": {"AMD", "Intel"},
        "platform": "linux",
    },
    {
        "id": "hevc_vaapi",
        "label": "H.265 VA-API (AMD / Intel GPU)",
        "hardware": True,
        "codec": "hevc",
        "vendors": {"AMD", "Intel"},
        "platform": "linux",
    },
    {
        "id": "h264_amf",
        "label": "H.264 AMD AMF",
        "hardware": True,
        "codec": "h264",
        "vendors": {"AMD"},
        "platform": "windows",
    },
    {
        "id": "hevc_amf",
        "label": "H.265 AMD AMF",
        "hardware": True,
        "codec": "hevc",
        "vendors": {"AMD"},
        "platform": "windows",
    },
    {
        "id": "h264_nvenc",
        "label": "H.264 NVIDIA NVENC",
        "hardware": True,
        "codec": "h264",
        "vendors": {"NVIDIA"},
    },
    {
        "id": "hevc_nvenc",
        "label": "H.265 NVIDIA NVENC",
        "hardware": True,
        "codec": "hevc",
        "vendors": {"NVIDIA"},
    },
    {
        "id": "h264_qsv",
        "label": "H.264 Intel Quick Sync",
        "hardware": True,
        "codec": "h264",
        "vendors": {"Intel"},
    },
    {
        "id": "hevc_qsv",
        "label": "H.265 Intel Quick Sync",
        "hardware": True,
        "codec": "hevc",
        "vendors": {"Intel"},
    },
)


def ffmpeg_video_encoder_ids(executable: str | None) -> set[str]:
    if not executable:
        return set()
    try:
        result = subprocess.run(
            [executable, "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return set()
    return {
        match.group(1)
        for line in result.stdout.splitlines()
        if (match := re.match(r"^\s*V\S*\s+(\S+)", line))
    }


def probe_burn_video_encoders(executable: str | None, gpu: dict[str, Any]) -> list[dict[str, Any]]:
    """List potential encoders without opening a GPU or encoding test frames.

    Initializing VA-API for a capability refresh can reset unstable GPU drivers.
    Hardware entries reflect FFmpeg support and device presence, not a successful
    encode. Only an explicitly requested export should initialize an encoder.
    """
    supported = ffmpeg_video_encoder_ids(executable)
    vendors = {str(item.get("vendor") or "") for item in gpu.get("devices", [])}
    render_device = (
        next(iter(sorted(Path("/dev/dri").glob("renderD*"))), None)
        if sys.platform.startswith("linux")
        else None
    )
    profiles: list[dict[str, Any]] = []
    for source in BURN_VIDEO_ENCODER_PROFILES:
        if source["id"] not in supported:
            continue
        required_vendors = set(source.get("vendors") or set())
        if required_vendors and not (required_vendors & vendors):
            continue
        if source.get("platform") == "linux" and render_device is None:
            continue
        if source.get("platform") == "windows" and not sys.platform.startswith("win"):
            continue
        profiles.append(
            {key: value for key, value in source.items() if key not in {"vendors", "platform"}}
        )
    return profiles


def crispasr_install_preferences(paths: DataPaths) -> dict[str, Any]:
    """Read the model selected by the installer without overriding user settings."""

    config: dict[str, Any] = {}
    for candidate in (
        paths.root / "config.json",
        paths.root / "Pandrator" / "config.json",
        Path(__file__).resolve().parents[2] / "config.json",
    ):
        try:
            loaded = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError):
            continue
        if isinstance(loaded, dict) and (
            "crispasr_engine" in loaded or "crispasr_model_quantization" in loaded
        ):
            config = loaded
            break

    environment_engine = str(os.environ.get("CRISPASR_DEFAULT_ENGINE") or "").strip()
    environment_quantization = str(os.environ.get("CRISPASR_DEFAULT_QUANTIZATION") or "").strip()
    raw_engine = str(environment_engine or config.get("crispasr_engine") or "whisper-large-v3")
    engine = normalize_engine(raw_engine)
    quantization = normalize_model_quantization(
        environment_quantization or config.get("crispasr_model_quantization"),
        engine,
    )
    return {
        "configured": bool(config or environment_engine or environment_quantization),
        "engine": engine,
        "quantization": quantization,
    }


def _crispasr_model_cached(paths: DataPaths, engine: str, quantization: str) -> bool:
    filename = MODELS[engine].filename_for(quantization)
    cache_dir = Path(os.environ.get("CRISPASR_CACHE_DIR") or paths.root / "cache" / "crispasr")
    if not cache_dir.is_dir():
        return False
    return any(cache_dir.rglob(filename))


def probe_stable_capabilities(paths: DataPaths) -> dict[str, Any]:
    """Probe installation and hardware state that is stable across requests.

    This function can invoke subprocesses and inspect large cache trees. Callers
    serving interactive requests should use :class:`CapabilityService` instead.
    """
    ffmpeg = shutil.which("ffmpeg")
    gpu = probe_gpu()
    try:
        from pandrator.logic.ffmpeg_subtitles import resolve_ffmpeg_for_burned_subtitles

        burn_ffmpeg = resolve_ffmpeg_for_burned_subtitles() or ffmpeg
    except (ImportError, OSError):
        burn_ffmpeg = ffmpeg
    crispasr = probe_crispasr_runtime()
    preferences = crispasr_install_preferences(paths)
    installer_engine = str(preferences["engine"])
    default_engine = "auto"
    default_quantization = str(preferences["quantization"])
    from pandrator.logic.dubbing import crispasr_qwen_assets
    from pandrator.logic.dubbing.stt_language_detection import (
        DETECTOR_ASSET_KEY,
        DETECTOR_MAX_SAMPLE_MS,
        DETECTOR_MIN_RUNTIME_VERSION,
        DETECTOR_TIMEOUT_SECONDS,
    )
    from pandrator.logic.dubbing.stt_routing import LANGUAGE_DETECTION_CONFIDENCE_THRESHOLD

    runtime_version = re.match(r"v?(\d+)\.(\d+)\.(\d+)", crispasr.version)
    detector_available = bool(
        crispasr.installed
        and ffmpeg
        and runtime_version
        and tuple(map(int, runtime_version.groups())) >= DETECTOR_MIN_RUNTIME_VERSION
    )
    detector_asset = crispasr_qwen_assets.ASSETS[DETECTOR_ASSET_KEY]
    sources = {
        "whisper": ["https://github.com/openai/whisper/blob/main/whisper/tokenizer.py"],
        "parakeet": ["https://huggingface.co/nvidia/parakeet-tdt-0.6b-v3"],
        "moss": [],
        "qwen3": [
            "https://huggingface.co/Qwen/Qwen3-ASR-0.6B",
            "https://huggingface.co/Qwen/Qwen3-ASR-1.7B",
            "https://github.com/QwenLM/Qwen3-ASR",
        ],
    }
    model_capabilities: dict[str, Any] = {}
    for engine, model in MODELS.items():
        preferred_quantization = (
            default_quantization if engine == installer_engine else model.default_quantization
        )
        cached = _crispasr_model_cached(paths, engine, preferred_quantization)
        languages = supported_stt_languages(engine)
        model_capabilities[engine] = {
            "available": crispasr.installed,
            "installed": cached,
            "download_on_demand": crispasr.installed and not cached,
            "default": False,
            "installer_preferred": engine == installer_engine,
            "model": {
                "whisper": "large-v3",
                "parakeet": "tdt-0.6b-v3",
                "moss": "transcribe-diarize-0.9b",
            }.get(engine, engine),
            "precision": preferred_quantization,
            "word_timing": model.word_timing,
            "diarization": "native" if engine == "moss" else "optional-external",
            "supported_languages": (list(languages) if languages is not None else None),
            "language_detection": crispasr.installed
            if engine == "whisper"
            else detector_available
            if engine in {"parakeet", "qwen3"}
            else False,
            "language_support": support_record(
                provider_id="crispasr",
                model_id=model.filename_for(preferred_quantization),
                model_revision=f"legacy-model-enum:{model.filename_for(preferred_quantization)}",
                operation="asr",
                native_route=f"crispasr:{engine}",
                languages=languages,
                coverage="exact" if languages is not None else "unknown",
                source_urls=sources[engine],
                runtime_requirement="CrispASR runtime",
                note="Legacy model selection does not pin a model repository revision.",
            ),
        }
    from pandrator.logic.dubbing import qwen_alignment
    from pandrator.logic.dubbing import qwen_asr as qwen_recognizer

    try:
        from pandrator.logic import audio_cpp_assets

        audio_cpp_tools = audio_cpp_assets.availability()
    except Exception as error:
        audio_cpp_tools = {
            "runtime": {
                "minimum_version": "0.9.0",
                "observed_version": None,
                "version_verified": False,
                "executable": None,
                "available": False,
                "reason": f"audio.cpp asset helper unavailable: {error}",
            },
            "models": {},
        }
    qwen_caps = qwen_recognizer.capabilities()
    qwen_problem = qwen_runtime_problem(crispasr)
    # Recognizer entry: the frontend distinguishes recognizer coverage from
    # pipeline constraints with these keys (see qwen_asr.capabilities()).
    model_capabilities["qwen3"] = {
        "kind": "recognizer",
        "available": crispasr.installed and not qwen_problem,
        "installed": any(
            qwen_caps.get("cached_assets", {}).get(model_id, False)
            for model_id in qwen_recognizer.QWEN3_ASR_MODELS
        ),
        "download_on_demand": crispasr.installed and not qwen_problem,
        "compute_backends": list(crispasr.compute_backends),
        "runtime": "crispasr",
        "default": False,
        "installer_preferred": installer_engine == "qwen3",
        "models": list(qwen_recognizer.QWEN3_ASR_MODELS),
        "default_model": qwen_recognizer.DEFAULT_QWEN3_ASR_MODEL,
        "word_timing": qwen_caps.get("word_timing"),
        "diarization": "optional-external",
        "supported_languages": list(qwen_recognizer.QWEN3_ASR_LANGUAGE_CODES),
        "recognizer_languages": list(qwen_recognizer.QWEN3_ASR_LANGUAGE_CODES),
        "alignment_languages": list(qwen_recognizer.alignment_languages()),
        "timed_supported_languages": list(qwen_recognizer.timed_supported_languages()),
        "transcript_only_languages": list(qwen_recognizer.transcript_only_languages()),
        "requires_explicit_language_for_timestamps": False,
        "requires_resolved_language_for_timestamps": True,
        "timing_fallback": qwen_recognizer.TIMING_FALLBACK,
        "language_detection": detector_available,
        "reason": qwen_problem or str(qwen_caps.get("reason") or ""),
        "language_support": support_record(
            provider_id="crispasr",
            model_id=qwen_recognizer.DEFAULT_QWEN3_ASR_MODEL,
            model_revision=crispasr_qwen_assets.ASSETS[
                qwen_recognizer.DEFAULT_QWEN3_ASR_MODEL
            ].revision,
            operation="asr",
            native_route="crispasr:qwen3",
            languages=qwen_recognizer.QWEN3_ASR_LANGUAGE_CODES,
            coverage="exact",
            source_urls=sources["qwen3"],
            runtime_requirement="CrispASR >=0.8.36",
        ),
    }
    aligner_capabilities = {
        **qwen_alignment.capabilities(),
        "kind": "forced_aligner",
        "language_support": support_record(
            provider_id="audio_cpp",
            model_id=qwen_alignment.MODEL_ID,
            model_revision=qwen_alignment.MODEL_REVISION,
            operation="alignment",
            native_route="audio_cpp:qwen3_forced_aligner",
            languages=tuple(qwen_alignment.LANGUAGES),
            coverage="exact",
            source_urls=[
                "https://huggingface.co/Qwen/Qwen3-ForcedAligner-0.6B",
                qwen_alignment.MODEL_URL,
            ],
            runtime_requirement="audio.cpp forced-alignment runtime",
        ),
    }
    stt = {
        "crispasr": crispasr.installed,
        "version": crispasr.version,
        "executable": crispasr.executable,
        "compute_backends": list(crispasr.compute_backends),
        "default_engine": default_engine,
        "default_model_quantization": default_quantization,
        "installer_preferences": preferences,
        "models": model_capabilities,
        "policies": {
            "auto": {
                "id": "auto",
                "kind": "policy",
                "default": True,
                "available": any(value["available"] for value in model_capabilities.values()),
                "strategy": ["parakeet", "qwen3", "whisper"],
                "requires_supported_language": True,
                "qwen_requires_supported_timing": True,
                "explicit_engine_overrides": True,
                "recognition_failure_fallback": False,
                "unresolved_language_fallback": "whisper_when_usable",
            },
        },
        "language_detector": {
            "id": DETECTOR_ASSET_KEY,
            "available": detector_available,
            "runtime_requirement": "CrispASR >=0.8.40",
            "max_sample_ms": DETECTOR_MAX_SAMPLE_MS,
            "timeout_seconds": DETECTOR_TIMEOUT_SECONDS,
            "compute_backend": "cpu",
            "detector_only": True,
            "confidence_threshold": LANGUAGE_DETECTION_CONFIDENCE_THRESHOLD,
            "confidence_threshold_provisional": True,
            "model": dict(detector_asset.__dict__),
            "download_on_demand": detector_available,
        },
        "forced_aligners": [aligner_capabilities],
        "audio_cpp_tools": audio_cpp_tools,
    }
    services = {
        "xtts": _exists(paths, "xtts2_api/run.bat", "xtts2_api/pixi.toml"),
        "kokoro": _exists(paths, "Kokoro-FastAPI/api/src/main.py"),
        "rvc": _exists(paths, "rvc-python/run.bat", "rvc-python/pixi.toml"),
        "chatterbox": _exists(paths, "chatterbox/pixi.toml", "chatterbox-fastapi/pixi.toml"),
        # The Manager's engines, beside the data folder: one marker for each.
        **{
            marker.parent.name: True
            for marker in (paths.root.parent / "services").glob("*/current.json")
        },
    }
    return {
        "ffmpeg": {
            "available": bool(ffmpeg),
            "path": ffmpeg,
            "burn_path": burn_ffmpeg,
            "burn_video_encoders": probe_burn_video_encoders(burn_ffmpeg, gpu),
        },
        "gpu": gpu,
        "processor_threads": os.cpu_count(),
        "memory_bytes": _memory_bytes(),
        "pycroppdf": {"available": _exists(paths, "PyCropPDF/run.py"), "local_only": True},
        "recording": {"browser_required": True, "normalization_available": bool(ffmpeg)},
        "source_types": {
            "video": sorted(VIDEO_SOURCE_EXTENSIONS),
            "audio": sorted(AUDIO_SOURCE_EXTENSIONS),
        },
        "stt_language_aliases": STT_ENGINE_LANGUAGE_ALIASES,
        "stt": stt,
        "rvc": {"available": services["rvc"]},
        "services": services,
        "operations": {
            "record_voice": bool(ffmpeg),
            "transcribe_voice": crispasr.installed,
        },
    }


_HOST_PATH = re.compile(r"""(?<![\w.:/\\])(?:[A-Za-z]:[\\/]|\\\\|/)[^\s'"]+""")


def without_host_paths(value: Any) -> Any:
    """The same answer without the places of folders and programs on this computer."""
    if isinstance(value, dict):
        return {key: without_host_paths(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [without_host_paths(item) for item in value]
    if not isinstance(value, str) or value.startswith("/api/v1/"):
        return value  # an address of the program itself is no place on the computer
    if PurePosixPath(value).is_absolute() or PureWindowsPath(value).is_absolute():
        return None
    return _HOST_PATH.sub("…", value)


def contextualize_capabilities(
    stable: dict[str, Any], *, local_mode: bool, host_visible: bool = True
) -> dict[str, Any]:
    """Overlay request-specific policy without repeating stable probes."""
    payload = deepcopy(stable) if host_visible else without_host_paths(stable)
    payload["mode"] = "local" if local_mode else "remote"
    payload.setdefault("recording", {})["secure_context_required"] = not local_mode
    operations = payload.setdefault("operations", {})
    operations["reveal_folder"] = local_mode
    operations["pycroppdf_fallback"] = local_mode and bool(
        payload.get("pycroppdf", {}).get("available")
    )
    return payload


class CapabilityService:
    """Keep stable capability probes in memory and serve stale reads while refreshing."""

    DEFAULT_TTL_SECONDS = 300

    def __init__(
        self,
        paths: DataPaths,
        *,
        ttl_seconds: int | None = None,
    ):
        configured_ttl = (
            ttl_seconds
            if ttl_seconds is not None
            else os.environ.get("PANDRATOR_CAPABILITY_TTL_SECONDS", self.DEFAULT_TTL_SECONDS)
        )
        try:
            self.ttl_seconds = max(0, int(configured_ttl))
        except (TypeError, ValueError):
            self.ttl_seconds = self.DEFAULT_TTL_SECONDS
        self.paths = paths
        self._state_lock = threading.Lock()
        self._probe_lock = threading.Lock()
        self._snapshot: dict[str, Any] | None = None
        self._generated_at: float | None = None
        self._generated_iso: str | None = None
        self._refreshing = False
        self._refresh_thread: threading.Thread | None = None

    def _is_fresh(self, generated_at: float | None) -> bool:
        return generated_at is not None and monotonic() - generated_at < self.ttl_seconds

    def _probe_and_store(self, *, force: bool = False) -> tuple[dict[str, Any], str | None]:
        with self._probe_lock:
            if not force:
                with self._state_lock:
                    if self._snapshot is not None and self._is_fresh(self._generated_at):
                        return self._snapshot, self._generated_iso
            stable = probe_stable_capabilities(self.paths)
            generated_iso = datetime.now(UTC).isoformat()
            with self._state_lock:
                self._snapshot = stable
                self._generated_at = monotonic()
                self._generated_iso = generated_iso
            return stable, generated_iso

    def _background_refresh(self) -> None:
        try:
            self._probe_and_store()
        except Exception:
            logger.warning("Background capability refresh failed.", exc_info=True)
        finally:
            with self._state_lock:
                self._refreshing = False

    def _refresh_in_background(self) -> None:
        with self._state_lock:
            if self._refreshing:
                return
            self._refreshing = True
        thread = threading.Thread(
            target=self._background_refresh,
            name="pandrator-capabilities-refresh",
            daemon=True,
        )
        with self._state_lock:
            self._refresh_thread = thread
        try:
            thread.start()
        except RuntimeError:
            with self._state_lock:
                self._refreshing = False
            raise

    def get(
        self, *, local_mode: bool, force: bool = False, host_visible: bool = True
    ) -> dict[str, Any]:
        """The capabilities; only who may see the host learns paths or has it probed again."""
        if force and host_visible:
            snapshot, generated_at = self._probe_and_store(force=True)
            cache_hit = False
        else:
            with self._state_lock:
                snapshot = self._snapshot
                generated = self._generated_at
                generated_at = self._generated_iso
            if snapshot is not None and self._is_fresh(generated):
                cache_hit = True
            elif snapshot is not None:
                self._refresh_in_background()
                cache_hit = True
            else:
                snapshot, generated_at = self._probe_and_store()
                cache_hit = False
        assert snapshot is not None
        payload = contextualize_capabilities(
            snapshot, local_mode=local_mode, host_visible=host_visible
        )
        payload["_meta"] = {
            "cache_hit": cache_hit,
            "generated_at": generated_at,
            "ttl_seconds": self.ttl_seconds,
        }
        return payload
