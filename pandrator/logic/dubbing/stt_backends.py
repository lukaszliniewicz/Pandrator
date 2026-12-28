"""CrispASR model choices, languages, and runtime availability."""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from ...constants import LANGUAGE_DISPLAY_NAMES
from .crispasr import (
    MODELS,
    STT_ENGINE_MOSS,
    STT_ENGINE_PARAKEET,
    STT_ENGINE_WHISPER,
    candidate_executables,
    normalize_engine,
    resolve_executable,
)
from .languages import normalize_language_code
from .stt_languages import (
    PARAKEET_V3_LANGUAGE_CODES,
    QWEN3_ASR_LANGUAGE_CODES,
    WHISPER_LARGE_V3_LANGUAGE_CODES,
    normalize_stt_language,
)
from .stt_provider_profiles import (
    CLOUD_STT_ENGINE_IDS,
    get_stt_provider_profile,
    list_stt_provider_profiles,
)

# Compatibility names retained for one migration cycle.
STT_BACKEND_WHISPERX = STT_ENGINE_WHISPER
STT_BACKEND_PARAKEET_ONNX = STT_ENGINE_PARAKEET

# Qwen3 uses CrispASR with language and timing policy owned by qwen_asr.py.
STT_ENGINE_QWEN3 = "qwen3"
STT_ENGINE_AUTO = "auto"
STT_ENGINE_QWEN3_ALIASES = frozenset(
    {"qwen3", "qwen", "qwen3_asr", "qwen3-asr", "qwen_3", "qwen_3_asr"}
)

STT_BACKEND_LABELS = {engine: model.label for engine, model in MODELS.items()}
STT_BACKEND_LABELS[STT_ENGINE_QWEN3] = "Qwen3 ASR (CrispASR)"
STT_BACKEND_LABELS.update(
    {
        profile["id"]: str(profile.get("label") or profile.get("name") or profile["id"])
        for profile in list_stt_provider_profiles()
    }
)

def normalize_stt_backend(raw_value: str | None) -> str:
    normalized = (
        str(raw_value or "").strip().lower().replace("-", "_").replace(" ", "_")
    )
    if normalized in {"auto", "automatic", "parakeet_preferred"}:
        return STT_ENGINE_AUTO
    if normalized in CLOUD_STT_ENGINE_IDS:
        return normalized
    if normalized in STT_ENGINE_QWEN3_ALIASES:
        return STT_ENGINE_QWEN3
    return normalize_engine(raw_value)


@dataclass(frozen=True)
class STTLanguageOption:
    name: str
    code: str


@dataclass(frozen=True)
class STTBackendStatus:
    backend: str
    label: str
    installed: bool
    reason: str
    remote: bool = False
    word_timing: str = ""
    diarization: bool = False
    installation_status: str = "local"


@dataclass(frozen=True)
class CrispASRRuntimeStatus:
    installed: bool
    executable: str
    version: str
    compute_backends: tuple[str, ...]
    reason: str


def probe_crispasr_runtime(
    *,
    environ: dict[str, str] | None = None,
    path_exists: Callable[[Path], bool] | None = None,
    run_func: Callable[..., Any] = subprocess.run,
) -> CrispASRRuntimeStatus:
    exists = path_exists or (lambda path: path.is_file())
    explicit = str(
        (os.environ if environ is None else environ).get("CRISPASR_EXECUTABLE") or ""
    ).strip()
    candidates = ([Path(explicit)] if explicit else []) + list(
        candidate_executables(environ)
    )
    executable = next((str(path) for path in candidates if exists(path)), "")
    if not executable:
        discovered = resolve_executable(environ=environ)
        if discovered != "crispasr":
            executable = discovered
    if not executable:
        return CrispASRRuntimeStatus(False, "", "", (), "CrispASR is not installed")
    try:
        result = run_func(
            [executable, "--version"],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        output = "\n".join(
            (
                str(getattr(result, "stdout", "") or ""),
                str(getattr(result, "stderr", "") or ""),
            )
        )
    except (OSError, subprocess.SubprocessError) as error:
        return CrispASRRuntimeStatus(
            False, executable, "", (), f"CrispASR probe failed: {error}"
        )
    version_match = re.search(
        r"^\s*version\s*:\s*(\S+)", output, re.MULTILINE | re.IGNORECASE
    )
    backend_match = re.search(
        r"^\s*ggml backends\s*:\s*(.+)$", output, re.MULTILINE | re.IGNORECASE
    )
    backends = (
        tuple(
            item.lower()
            for item in re.split(r"[\s,]+", backend_match.group(1).strip())
            if item
        )
        if backend_match
        else ()
    )
    return CrispASRRuntimeStatus(
        True,
        executable,
        version_match.group(1) if version_match else "unknown",
        backends,
        f"CrispASR {version_match.group(1) if version_match else 'runtime'} ({', '.join(backends) or 'backend unknown'})",
    )


def qwen_runtime_problem(runtime: CrispASRRuntimeStatus) -> str:
    """Require the strict auxiliary-stage contract used by Qwen transcription."""
    if not runtime.installed:
        return runtime.reason
    match = re.match(r"v?(\d+)\.(\d+)\.(\d+)", runtime.version)
    if match is None or tuple(map(int, match.groups())) < (0, 8, 36):
        return "Qwen3 requires CrispASR 0.8.36 or newer; update the local runtime."
    return ""


def detect_stt_backend_statuses(**kwargs) -> dict[str, STTBackendStatus]:
    runtime = probe_crispasr_runtime(**kwargs)
    statuses = {
        engine: STTBackendStatus(
            engine, STT_BACKEND_LABELS[engine], runtime.installed, runtime.reason
        )
        for engine in MODELS
    }
    try:
        import pandrator.logic.dubbing.qwen_asr as qwen_asr

        qwen_caps = qwen_asr.capabilities()
        runtime_problem = qwen_runtime_problem(runtime)
        statuses[STT_ENGINE_QWEN3] = STTBackendStatus(
            STT_ENGINE_QWEN3,
            STT_BACKEND_LABELS[STT_ENGINE_QWEN3],
            runtime.installed and not runtime_problem,
            runtime_problem or str(qwen_caps.get("reason") or "CrispASR ready"),
            word_timing=str(qwen_caps.get("word_timing") or ""),
        )
    except Exception as error:
        statuses[STT_ENGINE_QWEN3] = STTBackendStatus(
            STT_ENGINE_QWEN3,
            STT_BACKEND_LABELS[STT_ENGINE_QWEN3],
            False,
            f"Qwen3 ASR probe failed: {error}",
        )
    for profile in list_stt_provider_profiles():
        statuses[profile["id"]] = STTBackendStatus(
            profile["id"],
            str(profile.get("label") or profile.get("name") or profile["id"]),
            False,
            "Remote provider; local installation is not applicable",
            remote=True,
            word_timing=str(
                profile.get("word_timing") or profile.get("word_timestamps") or ""
            ),
            diarization=bool(
                profile.get("diarization", profile.get("supports_diarization", False))
            ),
            installation_status="not_applicable",
        )
    return statuses


def installed_stt_backends(**kwargs) -> tuple[str, ...]:
    return tuple(
        key
        for key, status in detect_stt_backend_statuses(**kwargs).items()
        if status.installed
    )


def is_stt_backend_installed(backend: str, **kwargs) -> bool:
    status = detect_stt_backend_statuses(**kwargs).get(normalize_stt_backend(backend))
    return bool(status and status.installed)


def select_available_stt_backend(preferred_backend: str, statuses=None) -> str:
    normalized = normalize_stt_backend(preferred_backend)
    if normalized in CLOUD_STT_ENGINE_IDS:
        return normalized
    active = statuses or detect_stt_backend_statuses()
    if active.get(normalized) and active[normalized].installed:
        return normalized
    return next(
        (
            engine
            for engine in MODELS
            if active.get(engine) and active[engine].installed
        ),
        normalized,
    )


def language_options_for_backend(backend: str) -> tuple[STTLanguageOption, ...]:
    normalized = normalize_stt_backend(backend)
    cloud_profile = get_stt_provider_profile(normalized)
    if cloud_profile is not None:
        options = [STTLanguageOption("Automatic", "auto")]
        options.extend(
            STTLanguageOption(
                cast(str, LANGUAGE_DISPLAY_NAMES.get(locale.split("-", 1)[0], locale)),
                locale,
            )
            for locale in cloud_profile["supported_locales"]
        )
        return tuple(options)
    if normalized == STT_ENGINE_PARAKEET:
        return tuple(
            STTLanguageOption(LANGUAGE_DISPLAY_NAMES.get(code, code.upper()), code)
            for code in PARAKEET_V3_LANGUAGE_CODES
        )
    if normalized == STT_ENGINE_MOSS:
        # Crisp's MOSS pipeline owns automatic language selection, so there is
        # no useful forced-language choice to expose here.
        return (STTLanguageOption("Automatic", "auto"),)
    if normalized == STT_ENGINE_QWEN3:
        from .qwen_asr import QWEN3_ASR_LANGUAGE_LABELS

        options = [STTLanguageOption("Automatic", "auto")]
        options.extend(
            STTLanguageOption(
                LANGUAGE_DISPLAY_NAMES.get(
                    code, QWEN3_ASR_LANGUAGE_LABELS.get(code, code.upper())
                ),
                code,
            )
            for code in QWEN3_ASR_LANGUAGE_CODES
        )
        return tuple(options)
    return tuple(
        STTLanguageOption(LANGUAGE_DISPLAY_NAMES.get(code, code.upper()), code)
        for code in WHISPER_LARGE_V3_LANGUAGE_CODES
    )


def normalize_stt_language_for_backend(
    backend: str, language: str
) -> STTLanguageOption:
    options = language_options_for_backend(backend)
    requested_name = str(language or "").strip().lower()
    if normalize_stt_backend(backend) in CLOUD_STT_ENGINE_IDS:
        requested_locale = requested_name.replace("_", "-")
        # Language names the STT table lacks (Javanese, Welsh) and its compact
        # region and legacy aliases (ptBR, iw) both name a base language.
        requested_codes = {
            normalize_language_code(requested_name, default="").split("-", 1)[0],
            normalize_stt_language(requested_name).split("-", 1)[0],
        } - {"", "auto"}
        for option in options:
            if option.code.lower() == requested_locale:
                return option
        return next(
            (
                option
                for option in options
                if option.code.lower().split("-", 1)[0] in requested_codes
                or option.name.lower() == requested_name
            ),
            options[0],
        )
    requested_code = normalize_stt_language(requested_name)
    return next(
        (
            option
            for option in options
            if option.code.lower() == requested_code
            or option.name.lower() == requested_name
        ),
        next(
            (option for option in options if option.code in {"auto", "en"}), options[0]
        ),
    )
