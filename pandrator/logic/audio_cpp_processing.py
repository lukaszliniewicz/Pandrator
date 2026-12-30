"""Native vocal isolation and voice-sample cleanup via audio.cpp.

Two narrow adapters, both preserving the source file byte-for-byte and never
shifting the timeline:

- :func:`isolate_vocals` runs ``--task sep`` with the BS-RoFormer,
  Mel-Band RoFormer, or four-stem HTDemucs GGUF selected by
  ``settings["transcription_vocal_isolation"]``.
- :func:`clean_voice_sample` runs ``--task s2s`` with the DeepFilterNet2
  weights through the ``builtin_audio_utils`` family
  (``--load-option utility=deepfilternet2``).

CLI shapes follow audio.cpp 0.9.0 ``docs/audio_tools.md``. The DFN2 route
(``--task s2s --family builtin_audio_utils --model <dir>
--load-option utility=deepfilternet2 --audio <48k.wav> --out <wav>``) was
additionally verified against a native 0.8.1 CPU run on synthetic audio
(48000 frames in, 48000 frames out, 48 kHz mono); acoustic quality is not
claimed by these tests.
Model outputs are validated, never silently accepted empty, and rejected when
their duration drifts from the model input (no trim/shift/repair is attempted).
Duration tolerance is a bounded absolute window only: 1024 samples at the
output rate, capped at 50 ms. There is no duration-relative allowance.

Progress callbacks everywhere in these two modules take
``progress(stage, done, total)`` with these stages:
``download`` (bytes), ``verify`` (bytes), ``reuse`` (bytes, Manager hardlink/copy),
``normalize`` (0..1), ``isolate``/``clean`` (0..1), ``install`` (0..1).
``ensure_model`` progress callbacks are forwarded through the processing calls.
"""

from __future__ import annotations

import logging
import math
import os
import re
import shutil
import subprocess
import threading
import time
import wave
from collections.abc import Callable, Sequence
from contextlib import nullcontext
from pathlib import Path

from pandrator.runtime.work_folders import WorkFolder

from . import audio_cpp_assets as assets
from . import audio_cpp_cli
from .audio_cpp_execution import native_audio_cpp_guard
from .cancellable_process import ProcessCancelled, run_cancellable
from .media_input_policy import LOCAL_MEDIA_INPUT_OPTIONS

logger = logging.getLogger(__name__)

ProgressCallback = Callable[[str, int, int], None]

SUPPORTED_ISOLATION_MODES = ("off", "bs_roformer", "mel_band_roformer", "htdemucs")
ISOLATION_MODEL = {
    "bs_roformer": "bs_roformer",
    "mel_band_roformer": "mel_band_roformer",
    "htdemucs": "htdemucs_q8_0",
}
SEPARATION_INPUT_HZ = 44100
DFN2_INPUT_HZ = 48000
_DEFAULT_TIMEOUT_SECONDS = 3600.0
_BACKENDS = {"cpu", "best", "cuda", "vulkan", "hip", "metal"}


class AudioProcessingError(RuntimeError):
    """A vocal processing step cannot safely produce output."""


def check_cancelled(event: threading.Event | None) -> None:
    if event is not None and event.is_set():
        raise ProcessCancelled("Audio processing was canceled.")


def isolation_mode(settings: dict) -> str:
    mode = (
        str(settings.get("transcription_vocal_isolation") or "off")
        .strip()
        .lower()
        .replace("-", "_")
        .replace(" ", "_")
    )
    if mode in {"none", "false", "disabled"}:
        return "off"
    if mode in {"demucs", "htdemucs_q8_0"}:
        mode = "htdemucs"
    if mode not in SUPPORTED_ISOLATION_MODES:
        raise AudioProcessingError(
            "Unknown transcription_vocal_isolation "
            f"{mode!r}; expected one of {', '.join(SUPPORTED_ISOLATION_MODES)}."
        )
    return mode


def _backend(settings: dict) -> str:
    backend = (
        str(settings.get("audio_cpp_backend") or settings.get("stt_compute_backend") or "best")
        .strip()
        .lower()
    )
    if backend == "auto":
        backend = "best"
    if backend not in _BACKENDS:
        raise AudioProcessingError(f"Unsupported audio.cpp backend: {backend}")
    return backend


def _timeout_seconds(settings: dict, *, duration_seconds: float = 0.0) -> float:
    try:
        timeout = float(settings.get("audio_cpp_timeout_seconds") or 0)
    except (TypeError, ValueError) as error:
        raise AudioProcessingError(
            "audio_cpp_timeout_seconds must be a number of seconds."
        ) from error
    if not math.isfinite(timeout):
        raise AudioProcessingError("audio_cpp_timeout_seconds must be a finite number of seconds.")
    if timeout <= 0:
        # RoFormer already windows internally but can run slower than real time
        # on older GPUs. Budget six times the recording plus startup, retaining
        # the one-hour floor and finite 24-hour ceiling. Explicit limits win.
        return min(max(_DEFAULT_TIMEOUT_SECONDS, duration_seconds * 6 + 120), 24 * 3600.0)
    return min(timeout, 24 * 3600.0)


def generation_seconds(sound_seconds: float, backend: str) -> float:
    """How long making a sound may take. A song on the processor takes hours."""
    per_second = 60 if backend == "cpu" else 20
    return min(max(_DEFAULT_TIMEOUT_SECONDS, sound_seconds * per_second), 24 * 3600.0)


def _int_setting(settings: dict, key: str, default: int, minimum: int) -> int:
    try:
        return max(minimum, int(settings.get(key) or default))
    except (TypeError, ValueError) as error:
        raise AudioProcessingError(f"{key} must be an integer.") from error


def _wav_info(path: Path) -> dict:
    try:
        with wave.open(str(path), "rb") as wav:
            params = wav.getparams()
            frames = wav.getnframes()
            if params.comptype == "NONE" and frames > 0:
                # The header-declared frame count is untrusted: prove the last
                # frame is actually readable without loading the whole file.
                try:
                    wav.setpos(frames - 1)
                    tail = wav.readframes(1)
                except (OSError, wave.Error, EOFError) as error:
                    raise AudioProcessingError(f"Truncated WAV data in file: {path}") from error
                if len(tail) < params.sampwidth * params.nchannels:
                    raise AudioProcessingError(f"Truncated WAV data in file: {path}")
    except AudioProcessingError:
        raise
    except (OSError, wave.Error) as error:
        raise AudioProcessingError(f"Not a readable WAV file: {path}") from error
    if params.comptype != "NONE" or frames <= 0:
        raise AudioProcessingError(f"Unsupported or empty WAV file: {path}")
    duration = frames / float(params.framerate or 1)
    if not 0 < duration < 24 * 3600:
        raise AudioProcessingError(f"WAV duration out of bounds: {path}")
    return {
        "channels": params.nchannels,
        "sampwidth": params.sampwidth,
        "rate": params.framerate,
        "frames": frames,
        "duration_s": duration,
    }


def _require_ffmpeg() -> str:
    found = shutil.which("ffmpeg")
    if not found:
        raise AudioProcessingError(
            "Audio normalization requires ffmpeg, which was not found on PATH."
        )
    return found


def _looks_like_wav(path: Path) -> bool:
    try:
        with path.open("rb") as source:
            header = source.read(12)
    except OSError:
        return False
    return len(header) == 12 and header[:4] == b"RIFF" and header[8:12] == b"WAVE"


def _normalize_wav(
    source: Path,
    temporary: Path,
    *,
    rate: int,
    channels: int,
    settings: dict,
    cancel_event: threading.Event | None,
    run_func: Callable | None,
    label: str,
    progress: ProgressCallback | None = None,
) -> tuple[Path, dict]:
    """Return a (path, info) WAV at the required rate/layout, converting if needed."""
    try:
        info = _wav_info(source)
    except AudioProcessingError:
        # A corrupt file wearing a WAV header is rejected outright: handing
        # it to ffmpeg for salvage could silently shift the timeline.
        if _looks_like_wav(source):
            raise
        info = None
    if (
        info is not None
        and info["rate"] == rate
        and info["channels"] == channels
        and info["sampwidth"] == 2
    ):
        if progress is not None:
            progress("normalize", 1, 1)
        return source, info
    if progress is not None:
        progress("normalize", 0, 1)
    ffmpeg = _require_ffmpeg()
    target = temporary / f"{label}-{rate}hz.wav"
    command = [
        ffmpeg,
        "-y",
        *LOCAL_MEDIA_INPUT_OPTIONS,
        "-i",
        str(source),
        "-ac",
        str(channels),
        "-ar",
        str(rate),
        "-c:a",
        "pcm_s16le",
        str(target),
    ]
    _run_child(
        command,
        settings,
        cancel_event,
        run_func,
        purpose=f"{label} normalization",
    )
    if progress is not None:
        progress("normalize", 1, 1)
    return target, _wav_info(target)


_ERROR_MARKERS = (
    "error",
    "failed",
    "missing",
    "invalid",
    "unknown",
    "not found",
    "unsupported",
    "fatal",
    "unable",
    "cannot",
    "no speech detected",
    "out of memory",
)
_SECRET_ASSIGNMENT = re.compile(
    r"(?i)\b(api[_-]?key|access[_-]?token|refresh[_-]?token|authorization|password|secret)"
    r"\s*[:=]\s*[^\s,;]+"
)
# A folder's name may contain spaces, but does not end with one: what follows a
# space and begins with a separator is the next path.
_PATH_TOKEN = re.compile(
    r"(?<![\w:/])(?:[A-Za-z]:)?[\\/]{1,2}"
    r"(?:(?:[^\\/'\"`<>|:\r\n]*[^\\/'\"`<>|:\s])?[\\/])*[^\s'\"`<>|)]*"
)


def _redact_native_text(value: object) -> str:
    text = str(value or "")
    text = re.sub(r"(?i)\bBearer\s+\S+", "Bearer [REDACTED]", text)
    text = _SECRET_ASSIGNMENT.sub(r"\1=[REDACTED]", text)

    def shorten_path(match: re.Match[str]) -> str:
        token = match.group(0)
        parts = [part for part in token.replace("\\", "/").split("/") if part]
        if len(parts) <= 1:
            return token
        return ".../" + "/".join(parts[-2:])

    return _PATH_TOKEN.sub(shorten_path, text)


def _native_error_text(error: BaseException) -> str:
    raw = getattr(error, "stderr", None)
    if raw is None:
        return ""
    value = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
    return _redact_native_text(value)


def native_error_tail(error: BaseException, *, max_chars: int = 500) -> str:
    """Return the last useful stderr lines, redacted and with short paths."""
    text = _native_error_text(error)
    if not text:
        return ""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    marked = [line for line in lines if any(marker in line.lower() for marker in _ERROR_MARKERS)]
    chosen = marked[-5:] if marked else lines[-5:]
    reason = "; ".join(chosen)
    if len(reason) > max_chars:
        reason = "..." + reason[-(max_chars - 3) :]
    return reason


def _run_child(
    command: Sequence[str | os.PathLike[str]],
    settings: dict,
    cancel_event: threading.Event | None,
    run_func: Callable | None,
    *,
    purpose: str,
) -> None:
    """Run one child process with cancellation and a finite watchdog timeout."""
    check_cancelled(cancel_event)
    timeout = _timeout_seconds(settings)
    executable_dir = Path(os.fspath(command[0])).parent
    if run_func is not None and run_func is not subprocess.run:
        # Test seam: answers synchronously instead of spawning a child, but
        # settings are still validated above and cancellation still honored.
        try:
            run_func(
                list(command),
                check=True,
                capture_output=True,
                cwd=str(executable_dir),
            )
        except ProcessCancelled:
            raise
        except (OSError, subprocess.CalledProcessError) as error:
            full = _native_error_text(error)
            if full:
                logger.error("audio.cpp %s failed: %s", purpose, full)
            reason = native_error_tail(error)
            detail = f"audio.cpp {purpose} failed"
            if reason:
                detail += f": {reason}"
            else:
                detail += f" ({type(error).__name__})."
            raise AudioProcessingError(detail) from error
        check_cancelled(cancel_event)
        return
    # The watchdog never touches the caller's event: cancellation and timeout
    # are observed into an independent internal event, and a timeout always
    # surfaces as an explicit error rather than a cancellation.
    done = threading.Event()
    fired = threading.Event()
    internal = threading.Event()

    def watch() -> None:
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if done.wait(min(remaining, 0.05)):
                return
            if cancel_event is not None and cancel_event.is_set():
                internal.set()
                return
        if not done.is_set():
            fired.set()
            internal.set()

    watchdog = threading.Thread(target=watch, daemon=True)
    watchdog.start()
    try:
        # FFmpeg normalization does not load a model. Native inference shares
        # the process lock and GPU-residency check with local TTS requests.
        with native_audio_cpp_guard(command, internal) if "--family" in command else nullcontext():
            run_cancellable(
                command,
                cancel_event=internal,
                check=True,
                capture_output=True,
                cwd=str(executable_dir),
            )
    except ProcessCancelled as error:
        if fired.is_set() and (cancel_event is None or not cancel_event.is_set()):
            raise AudioProcessingError(
                f"audio.cpp {purpose} timed out after {timeout:.0f} seconds."
            ) from error
        raise
    except (OSError, subprocess.CalledProcessError) as error:
        full = _native_error_text(error)
        if full:
            logger.error("audio.cpp %s failed: %s", purpose, full)
        reason = native_error_tail(error)
        detail = f"audio.cpp {purpose} failed"
        if reason:
            detail += f": {reason}"
        else:
            detail += f" ({type(error).__name__})."
        raise AudioProcessingError(detail) from error
    finally:
        done.set()
        watchdog.join(timeout=5)
    check_cancelled(cancel_event)


def _validate_output_wav(path: Path, expected_duration: float, label: str) -> dict:
    """Refuse empty, unreadable, or timeline-shifted model output."""
    if not path.is_file():
        raise AudioProcessingError(f"audio.cpp {label} produced no output file.")
    try:
        if path.stat().st_size <= 0:
            raise AudioProcessingError(f"audio.cpp {label} produced an empty output; not accepted.")
    except OSError as error:
        raise AudioProcessingError(f"audio.cpp {label} output is unreadable: {error}") from error
    info = _wav_info(path)
    # Bounded absolute tolerance only: 1024 samples at the output rate,
    # capped at 50 ms. No duration-relative allowance (1% would be 36 s/hour).
    tolerance = min(0.050, 1024.0 / float(info["rate"] or 1))
    if abs(info["duration_s"] - expected_duration) > tolerance:
        raise AudioProcessingError(
            f"audio.cpp {label} output duration "
            f"({info['duration_s']:.3f}s) drifted from its input "
            f"({expected_duration:.3f}s); timeline shifts are not accepted."
        )
    return info


def _reject_same_path(origin: Path, target: Path, operation: str) -> None:
    try:
        same = origin.resolve() == target.resolve()
    except OSError as error:
        raise AudioProcessingError(f"Could not resolve {operation} paths: {error}") from error
    if same:
        raise AudioProcessingError(
            f"{operation} source and destination are the same file; "
            "the original must be preserved, so refusing to overwrite it."
        )


def _work_folder(target: Path, purpose: str) -> WorkFolder:
    """Beside the result: the system's temporary folder may lie in memory."""
    target.parent.mkdir(parents=True, exist_ok=True)
    return WorkFolder(purpose, target.parent)


def _require_space_for_stems(folder: Path, model_input: dict) -> None:
    """The separation writes up to four parts, each as large as its input."""
    size = model_input["frames"] * model_input["channels"] * model_input["sampwidth"]
    free = shutil.disk_usage(folder).free
    if free < 4 * size:
        raise AudioProcessingError(
            f"Not enough free space to separate the voice: {4 * size / 1e9:.1f} GB are needed "
            f"for a while, and {free / 1e9:.1f} GB are free."
        )


def isolate_vocals(
    source: Path | str,
    destination: Path | str,
    settings: dict,
    cancel_event: threading.Event | None = None,
    progress: ProgressCallback | None = None,
    run_func: Callable | None = None,
) -> dict:
    """Separate vocals with an allowlisted model; ``off`` skips without side effects."""
    mode = isolation_mode(settings)
    values = dict(settings)
    if mode == "off":
        return {
            "status": "skipped",
            "reason": "transcription_vocal_isolation is off",
            "model": None,
        }
    check_cancelled(cancel_event)
    origin = Path(source)
    target = Path(destination)
    if not origin.is_file():
        raise AudioProcessingError(f"Isolation source not found: {origin}")
    _reject_same_path(origin, target, "Vocal isolation")
    model_id = ISOLATION_MODEL[mode]
    model_spec = assets.model_info(model_id)
    model = assets.ensure_model(model_id, values, cancel_event=cancel_event, progress=progress)
    executable = assets.resolve_executable(values)
    with _work_folder(target, "isolate") as temporary:
        root = Path(temporary)
        normalized, model_input = _normalize_wav(
            origin,
            root,
            rate=SEPARATION_INPUT_HZ,
            channels=2,
            settings=values,
            cancel_event=cancel_event,
            run_func=run_func,
            label="isolation-input",
            progress=progress,
        )
        _require_space_for_stems(root, model_input)
        if progress is not None:
            progress("isolate", 0, 1)
        out_dir = root / "stems"
        out_dir.mkdir(exist_ok=True)
        backend = audio_cpp_cli.usable_backend(executable, _backend(values))
        command = [
            str(executable),
            "--task",
            "sep",
            "--family",
            model_spec["cli_family"],
            "--model",
            str(model),
            "--backend",
            backend,
            "--device",
            str(_int_setting(values, "audio_cpp_device", 0, 0)),
            "--threads",
            str(_int_setting(values, "audio_cpp_threads", 4, 1)),
            "--audio",
            str(normalized.resolve()),
            "--out-dir",
            str(out_dir),
        ]
        isolation_settings = {
            **values,
            "audio_cpp_timeout_seconds": _timeout_seconds(
                values, duration_seconds=model_input["duration_s"]
            ),
        }
        _run_child(command, isolation_settings, cancel_event, run_func, purpose="vocal isolation")
        check_cancelled(cancel_event)
        vocals = out_dir / "vocals.wav"
        output_info = _validate_output_wav(vocals, model_input["duration_s"], "vocal isolation")
        os.replace(vocals, target)
    if progress is not None:
        progress("isolate", 1, 1)
        progress("install", 1, 1)
    return {
        "status": "isolated",
        "model": model_id,
        "model_id": model_id,
        "asset_id": model_id,
        "family": model_spec["family"],
        "cli_family": model_spec["cli_family"],
        "revision": model_spec["revision"],
        "sha256": model_spec["sha256"],
        "size_bytes": model_spec["size_bytes"],
        "requested_backend": _backend(values),
        **({"backend": backend} if backend != "best" else {}),
        "threads": _int_setting(values, "audio_cpp_threads", 4, 1),
        "source_duration_s": model_input["duration_s"],
        "output_duration_s": output_info["duration_s"],
        "output_sample_rate_hz": output_info["rate"],
        "output_path": str(target),
    }


def clean_voice_sample(
    source: Path | str,
    destination: Path | str,
    settings: dict,
    cancel_event: threading.Event | None = None,
    progress: ProgressCallback | None = None,
    run_func: Callable | None = None,
) -> dict:
    """Denoise a voice sample with DeepFilterNet2 (48 kHz in and out)."""
    values = dict(settings)
    check_cancelled(cancel_event)
    origin = Path(source)
    target = Path(destination)
    if not origin.is_file():
        raise AudioProcessingError(f"Cleanup source not found: {origin}")
    _reject_same_path(origin, target, "Voice cleanup")
    model = assets.ensure_model(
        "deepfilternet2", values, cancel_event=cancel_event, progress=progress
    )
    model_dir = model.parent if model.suffix == ".safetensors" else model
    executable = assets.resolve_executable(values)
    with _work_folder(target, "clean-voice") as temporary:
        root = Path(temporary)
        normalized, model_input = _normalize_wav(
            origin,
            root,
            rate=DFN2_INPUT_HZ,
            channels=1,
            settings=values,
            cancel_event=cancel_event,
            run_func=run_func,
            label="cleanup-input",
            progress=progress,
        )
        if progress is not None:
            progress("clean", 0, 1)
        enhanced = root / "enhanced.wav"
        command = [
            str(executable),
            "--task",
            "s2s",
            "--family",
            "builtin_audio_utils",
            "--model",
            str(model_dir),
            "--load-option",
            "utility=deepfilternet2",
            "--backend",
            audio_cpp_cli.usable_backend(executable, _backend(values)),
            "--device",
            str(_int_setting(values, "audio_cpp_device", 0, 0)),
            "--threads",
            str(_int_setting(values, "audio_cpp_threads", 4, 1)),
            "--audio",
            str(normalized.resolve()),
            "--out",
            str(enhanced),
        ]
        _run_child(command, values, cancel_event, run_func, purpose="voice cleanup")
        check_cancelled(cancel_event)
        output_info = _validate_output_wav(enhanced, model_input["duration_s"], "voice cleanup")
        os.replace(enhanced, target)
    if progress is not None:
        progress("clean", 1, 1)
        progress("install", 1, 1)
    return {
        "status": "cleaned",
        "model": "deepfilternet2",
        "utility": "deepfilternet2",
        "source_duration_s": model_input["duration_s"],
        "output_duration_s": output_info["duration_s"],
        "output_sample_rate_hz": output_info["rate"],
        "output_path": str(target),
    }
