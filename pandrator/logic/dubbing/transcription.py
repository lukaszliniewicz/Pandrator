"""CrispASR transcription helpers for Pandrator dubbing and voice references."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pandrator.logic.dubbing.cloud_stt as cloud_stt

from ..cancellable_process import ProcessCancelled, run_cancellable
from ..job_failures import without_ffmpeg_banner
from ..media_input_policy import LOCAL_MEDIA_INPUT_OPTIONS
from ..source_media import is_audio_source
from .crispasr import CrispASRTranscriptionResult, _BeforeIoOptions, transcribe
from .srt_utils import renumber_subtitles
from .subtitle_finalization import compose_from_transcript_json

logger = logging.getLogger(__name__)


def _vocal_isolation_choice(settings: dict) -> str:
    try:
        from .qwen_asr import normalize_vocal_isolation
    except ImportError:
        raw = str(settings.get("transcription_vocal_isolation") or "off").strip().lower()
        return "off" if raw in {"", "off", "none", "disabled"} else raw
    return normalize_vocal_isolation(settings.get("transcription_vocal_isolation"))


def _wav_frame_count(path: str | os.PathLike[str]) -> int | None:
    try:
        import wave as _wave

        with _wave.open(str(path), "rb") as source:
            return int(source.getnframes())
    except Exception:
        return None


def _forward_isolation_progress(
    progress: Callable[[float, str | None], None] | None,
) -> Callable[[str, int, int], None] | None:
    """Adapt the shared 3-arg ``progress(stage, done, total)`` to 0..1."""

    if progress is None:
        return None
    # Sub-ranges inside the caller's isolation window.
    ranges = {
        "download": (0.0, 0.4),
        "verify": (0.4, 0.5),
        "reuse": (0.4, 0.5),
        "normalize": (0.5, 0.6),
        "isolate": (0.6, 0.9),
        "install": (0.9, 0.95),
        "clean": (0.6, 0.9),
    }

    def forward(stage: str, done: int, total: int) -> None:
        low, high = ranges.get(str(stage), (0.0, 1.0))
        try:
            fraction = max(0.0, min(1.0, float(done) / max(1, int(total))))
        except (TypeError, ValueError):
            fraction = 1.0
        progress(low + (high - low) * fraction, f"Isolating vocals: {stage}")

    return forward


def apply_vocal_isolation(
    audio_path: str | os.PathLike[str],
    session_dir: str | os.PathLike[str],
    source_name: str,
    settings: dict,
    *,
    cancel_event: threading.Event | None = None,
    progress: Callable[[float, str | None], None] | None = None,
    ffmpeg_executable: str = "ffmpeg",
    run_func: Callable[..., Any] = subprocess.run,
) -> tuple[str, dict | None]:
    """Optionally isolate vocals for transcription only.

    Returns ``(transcribe_path, provenance)``. The original normalized WAV
    is always retained for playback/export; only the returned 16 kHz mono
    derivative is fed to STT/alignment. Duration is verified within the
    shared ``min(50 ms, 1024 samples)`` tolerance. An explicitly selected
    method never silently skips: missing helpers or failures raise.
    """

    from .qwen_asr import QwenASRError

    choice = _vocal_isolation_choice(settings)
    if choice == "off":
        return str(audio_path), None
    if cancel_event is not None and cancel_event.is_set():
        raise ProcessCancelled("Transcription was canceled.")
    try:
        from ..audio_cpp_processing import isolate_vocals
    except ImportError as error:
        raise QwenASRError(
            "transcription_vocal_isolation="
            f"{choice} was explicitly selected, but the shared native helper "
            "(pandrator.logic.audio_cpp_processing.isolate_vocals) is not "
            "installed yet. Refusing to silently transcribe the unprocessed mix."
        ) from error
    session_path = Path(session_dir)
    session_path.mkdir(parents=True, exist_ok=True)
    raw_output = session_path / f"{source_name}_vocals_raw.wav"
    destination = session_path / f"{source_name}_vocals.wav"

    try:
        provenance = isolate_vocals(
            str(audio_path),
            str(raw_output),
            dict(settings),
            cancel_event=cancel_event,
            progress=_forward_isolation_progress(
                (lambda v, d=None: progress(0.18 + 0.04 * v, d))
                if progress is not None
                else None
            ),
            run_func=run_func,
        )
    except ProcessCancelled:
        raise
    except QwenASRError:
        raise
    except Exception as error:
        raise QwenASRError(
            f"Vocal isolation ({choice}) failed: {error}. The unprocessed mix "
            "was not substituted."
        ) from error
    if not isinstance(provenance, dict) or provenance.get("status") != "isolated":
        raise QwenASRError(
            f"Vocal isolation ({choice}) did not report isolated status "
            f"({provenance}); refusing to silently transcribe the unprocessed mix."
        )
    if not raw_output.is_file():
        raise QwenASRError(
            f"Vocal isolation ({choice}) produced no output; refusing to "
            "silently transcribe the unprocessed mix."
        )
    # The separator runs at 44.1 kHz stereo; normalize the derivative back
    # to the 16 kHz mono transcription contract (same shape as extract_audio).
    command = [
        ffmpeg_executable,
        *LOCAL_MEDIA_INPUT_OPTIONS,
        "-i",
        str(raw_output),
        "-vn",
        "-acodec",
        "pcm_s16le",
        "-ar",
        "16000",
        "-ac",
        "1",
        "-y",
        str(destination),
    ]
    try:
        if cancel_event is not None and run_func is subprocess.run:
            run_cancellable(
                command, cancel_event=cancel_event, check=True, capture_output=True
            )
        else:
            run_func(command, check=True, capture_output=True)
    except subprocess.CalledProcessError as error:
        raise QwenASRError(
            "FFmpeg failed to normalize the isolated vocals: "
            f"{without_ffmpeg_banner(safe_decode(error.stderr))}"
        ) from error
    if progress is not None:
        progress(0.22, "Vocals isolated for transcription")
    raw_output.unlink(missing_ok=True)
    expected = _wav_frame_count(audio_path)
    actual = _wav_frame_count(destination)
    if expected is not None and actual is not None:
        tolerance = min(round(16000 * 0.05), 1024)
        if abs(expected - actual) > tolerance:
            raise QwenASRError(
                f"Vocal isolation ({choice}) shifted the audio timeline "
                f"({expected} vs {actual} frames, tolerance {tolerance}); "
                "original retained, derivative rejected."
            )
    record = {"method": choice, "derivative": str(destination)}
    record.update(provenance)
    return str(destination), record


class ExternalToolError(RuntimeError):
    pass


def safe_decode(output: bytes | str | None) -> str:
    if output is None:
        return ""
    return (
        output if isinstance(output, str) else output.decode("utf-8", errors="replace")
    )


def extract_audio(
    source_path: str | os.PathLike[str],
    session_dir: str | os.PathLike[str],
    source_name: str,
    *,
    ffmpeg_executable: str = "ffmpeg",
    run_func: Callable[..., Any] = subprocess.run,
    cancel_event: threading.Event | None = None,
) -> str:
    audio_path = Path(session_dir) / f"{source_name}.wav"
    try:
        if audio_path.resolve() == Path(source_path).resolve():
            audio_path = Path(session_dir) / f"{source_name}_transcription.wav"
    except OSError:
        pass
    command = [
        ffmpeg_executable,
        *LOCAL_MEDIA_INPUT_OPTIONS,
        "-i",
        str(source_path),
        "-vn",
        "-acodec",
        "pcm_s16le",
        "-ar",
        "16000",
        "-ac",
        "1",
        "-af",
        "aresample,loudnorm",
        "-y",
        str(audio_path),
    ]
    try:
        if cancel_event is not None and run_func is subprocess.run:
            result = run_cancellable(
                command,
                cancel_event=cancel_event,
                check=True,
                capture_output=True,
            )
        else:
            result = run_func(command, check=True, capture_output=True)
    except subprocess.CalledProcessError as error:
        raise ExternalToolError(
            f"FFmpeg failed to extract audio: {without_ffmpeg_banner(safe_decode(error.stderr))}"
        ) from error
    if getattr(result, "stderr", None):
        logger.debug(
            "FFmpeg transcription normalization: %s", safe_decode(result.stderr)
        )
    return str(audio_path)


# FFmpeg starts reading this long before an excerpt, so that the decoder and the
# loudness filter have settled when the excerpt begins.
_EXCERPT_LEAD_MS = 10_000


def extract_audio_excerpt(
    source_path: str | os.PathLike[str],
    session_dir: str | os.PathLike[str],
    output_name: str,
    start_ms: int,
    end_ms: int,
    *,
    ffmpeg_executable: str = "ffmpeg",
    run_func: Callable[..., Any] = subprocess.run,
    cancel_event: threading.Event | None = None,
    timeout: float | None = None,
) -> str:
    """Extract one bounded, normalized WAV excerpt without invoking a shell.

    With ``timeout`` FFmpeg is stopped after that many seconds and
    ``subprocess.TimeoutExpired`` propagates, so a caller with a time budget
    can tell a stalled extraction from a failed one.
    """

    try:
        start = int(start_ms)
        end = int(end_ms)
    except (TypeError, ValueError) as error:
        raise ValueError("Excerpt times must be integers in milliseconds.") from error
    if start < 0 or end <= start:
        raise ValueError("Excerpt start must be before its end and non-negative.")
    duration = end - start
    if duration > 60_000:
        raise ValueError("Excerpt duration must not exceed 60 seconds.")

    name = str(output_name or "").strip()
    if not name or Path(name).name != name or name in {".", ".."}:
        raise ValueError("Excerpt output name must be a simple file name.")
    output_directory = Path(session_dir)
    output_directory.mkdir(parents=True, exist_ok=True)
    output_path = output_directory / (
        name if name.lower().endswith(".wav") else f"{name}.wav"
    )
    def seconds(value: int) -> str:
        return f"{value / 1000:.3f}".rstrip("0").rstrip(".")

    # Seeking before the input skips to the excerpt. Without it FFmpeg reads,
    # decodes and filters everything before the excerpt as well.
    lead = min(start, _EXCERPT_LEAD_MS)
    command = [
        ffmpeg_executable,
        "-ss",
        seconds(start - lead),
        *LOCAL_MEDIA_INPUT_OPTIONS,
        "-i",
        str(source_path),
        "-ss",
        seconds(lead),
        "-t",
        seconds(duration),
        "-vn",
        "-acodec",
        "pcm_s16le",
        "-ar",
        "16000",
        "-ac",
        "1",
        "-af",
        "aresample,loudnorm",
        "-y",
        str(output_path),
    ]
    try:
        if cancel_event is not None and run_func is subprocess.run:
            result = run_cancellable(
                command,
                cancel_event=cancel_event,
                check=True,
                capture_output=True,
                timeout=timeout,
            )
        elif timeout is not None:
            result = run_func(command, check=True, capture_output=True, timeout=timeout)
        else:
            result = run_func(command, check=True, capture_output=True)
    except subprocess.CalledProcessError as error:
        raise ExternalToolError(
            f"FFmpeg failed to extract audio excerpt: {without_ffmpeg_banner(safe_decode(error.stderr))}"
        ) from error
    except OSError as error:
        raise ExternalToolError(f"FFmpeg could not be started: {error}") from error
    if getattr(result, "stderr", None):
        logger.debug("FFmpeg audio excerpt: %s", safe_decode(result.stderr))
    return str(output_path)


def _record_isolation_provenance(
    words_path: str, provenance: dict, original_audio: str
) -> None:
    """Attach vocal-isolation provenance to the word-timestamp JSON.

    Best-effort metadata only: a write failure is logged, never a silent
    preprocessing skip (isolation itself already ran or raised above).
    """

    import json as _json

    try:
        path = Path(words_path)
        payload = _json.loads(path.read_text(encoding="utf-8"))
    except Exception as error:
        logger.warning("Could not record vocal-isolation provenance: %s", error)
        return
    entry = {
        "transcription_vocal_isolation": provenance.get("method"),
        "vocal_isolation_model": provenance.get("model"),
        "vocal_isolation_status": provenance.get("status"),
        "original_audio_retained": str(original_audio),
    }
    for key in (
        "model_id", "family", "cli_family", "revision", "sha256", "size_bytes",
        "method", "status", "backend", "compute_backend", "requested_backend", "threads",
    ):
        if key in provenance:
            entry[key] = provenance[key]
    try:
        if isinstance(payload, dict) and isinstance(
            payload.get("metadata"), dict
        ):
            payload["metadata"]["vocal_isolation"] = entry
        elif isinstance(payload, dict):
            payload["pandrator_vocal_isolation"] = entry
        else:
            return
        path.write_text(
            _json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except Exception as error:
        logger.warning("Could not record vocal-isolation provenance: %s", error)


def _milliseconds(value: Any) -> int | None:
    try:
        return max(0, int(round(float(value))))
    except (TypeError, ValueError, OverflowError):
        return None


def _audio_duration_ms(path: str | os.PathLike[str]) -> int | None:
    """Read a WAV's duration, or None when the file is not readable as one."""

    try:
        import wave as _wave

        with _wave.open(str(path), "rb") as source:
            return int(source.getnframes() * 1000 / source.getframerate())
    except Exception:
        return None


def _transcript_speech_spans(payload: Any) -> list[tuple[int, int]]:
    """Read millisecond speech spans from a native or canonical transcript."""

    if not isinstance(payload, dict):
        return []
    spans: list[tuple[int, int]] = []
    native = payload.get("transcription")
    if isinstance(native, list):
        for item in native:
            if not isinstance(item, dict) or not str(item.get("text") or "").strip():
                continue
            offsets = item.get("offsets")
            if not isinstance(offsets, dict):
                offsets = {}
            start, end = _milliseconds(offsets.get("from")), _milliseconds(offsets.get("to"))
            if start is not None and end is not None and end > start:
                spans.append((start, end))
    if spans:
        return spans
    segments = payload.get("segments")
    if isinstance(segments, list):
        for item in segments:
            if not isinstance(item, dict) or not str(item.get("text") or "").strip():
                continue
            start, end = _milliseconds(item.get("start_ms")), _milliseconds(item.get("end_ms"))
            if start is not None and end is not None and end > start:
                spans.append((start, end))
    return spans


def _may_need_language_check(transcribe_path: str) -> bool:
    """Whether the recording is long enough for a language check, if known.

    Nothing is checked under two minutes, so a recording known to be shorter
    never fetches the detector; an unreadable duration keeps the check.
    """

    from .stt_language_detection import LANGUAGE_CHECK_MIN_DURATION_MS

    duration_ms = _audio_duration_ms(transcribe_path)
    return duration_ms is None or duration_ms >= LANGUAGE_CHECK_MIN_DURATION_MS


def _prepare_language_detector(
    settings: dict[str, Any],
    *,
    crispasr_executable: str,
    run_func: Callable[..., Any],
    cancel_event: threading.Event | None,
    progress_callback: Callable[..., Any] | None,
) -> tuple[Any, str | None]:
    """Check the detector's runtime and fetch its model before recognition.

    A first run downloads 77 MB; doing that here, beside the other model
    downloads, keeps it from holding back a finished transcript. Returns
    the runtime and model, or None and the reason the check cannot run; a
    failure never fails the transcription.
    """

    from .stt_language_detection import prepare_detector

    def announce() -> None:
        if progress_callback is not None:
            progress_callback(0.21, "Downloading the language check model")

    try:
        return prepare_detector(
            settings, run_func=run_func, crispasr_executable=crispasr_executable,
            cancel_event=cancel_event, on_download=announce,
        ), None
    except ProcessCancelled:
        raise
    except Exception as error:
        reason = (str(error) or type(error).__name__)[:200]
        logger.info("Language check unavailable: %s", reason)
        return None, reason


def _language_check_metadata(
    payload: Any,
    *,
    transcribe_path: str,
    settings: dict[str, Any],
    ffmpeg_executable: str,
    crispasr_executable: str,
    run_func: Callable[..., Any],
    cancel_event: threading.Event | None,
    detector: Any,
    detector_unavailable: str | None,
) -> dict[str, Any]:
    """Detect the language across a finished transcript; never fails the run."""

    from .stt_language_detection import (
        detect_window_languages,
        select_language_check_windows,
        summarize_language_check,
    )

    try:
        spans = _transcript_speech_spans(payload)
        duration_ms = _audio_duration_ms(transcribe_path) or max(
            (end for _start, end in spans), default=0
        )
        windows = select_language_check_windows(spans, duration_ms)
        if not windows:
            return summarize_language_check([])
        if detector is None:
            return {
                "status": "unavailable",
                "reason": detector_unavailable or "language_detector_unavailable",
            }
        runtime, model = detector
        results = detect_window_languages(
            transcribe_path,
            windows,
            settings=settings,
            excerpt_func=extract_audio_excerpt,
            cancel_event=cancel_event,
            ffmpeg_executable=ffmpeg_executable,
            crispasr_executable=crispasr_executable,
            run_func=run_func,
            runtime_status=runtime,
            model=model,
        )
    except ProcessCancelled:
        raise
    except Exception as error:
        reason = (str(error) or type(error).__name__)[:200]
        logger.info("Language check unavailable: %s", reason)
        return {"status": "unavailable", "reason": reason}
    # Windows the time budget did not reach; recorded with any outcome.
    skipped = len(windows) - len(results)
    if skipped:
        logger.info(
            "Language check stopped after %d of %d windows", len(results), len(windows)
        )
    if not results:
        logger.info("Language check unavailable: its time budget ran out before any window")
        block: dict[str, Any] = {
            "status": "unavailable", "reason": "language_check_budget_exhausted",
        }
    elif all(item.language is None for item in results):
        logger.info("Language check unavailable: every window failed")
        block = {"status": "unavailable", "reason": "language_detection_failed"}
    else:
        block = summarize_language_check(results)
    if skipped:
        block["skipped_windows"] = skipped
    if block.get("message"):
        logger.warning("%s", block["message"])
    return block


def transcribe_source_file_with_metadata(
    session_dir: str | os.PathLike[str],
    source_file: str | os.PathLike[str],
    settings: dict[str, Any],
    *,
    ffmpeg_executable: str = "ffmpeg",
    crispasr_executable: str = "",
    run_func: Callable[..., Any] = subprocess.run,
    progress_callback: Callable[[float, str | None], None] | None = None,
    cancel_event: threading.Event | None = None,
    cloud_request_func: Callable[..., Any] | None = None,
    cloud_session: Any | None = None,
    source_is_normalized: bool = False,
    require_word_timestamps: bool = True,
    runtime_statuses: dict[str, Any] | None = None,
    language_detector: Callable[..., Any] | None = None,
    before_io: Callable[[], None] | None = None,
    **_legacy_kwargs,
) -> CrispASRTranscriptionResult:
    from .stt_backends import detect_stt_backend_statuses, normalize_stt_backend
    from .stt_language_detection import detect_source_language
    from .stt_languages import normalize_stt_language
    from .stt_routing import resolve_stt_route

    hook_options: _BeforeIoOptions = {"before_io": before_io} if before_io is not None else {}
    if before_io is not None:
        before_io()
    configured_engine = normalize_stt_backend(
        settings.get("stt_engine") or settings.get("stt_backend") or ""
    )
    requested_language = normalize_stt_language(
        settings.get("stt_language") or settings.get("whisper_language")
    )
    if cancel_event is not None and cancel_event.is_set():
        raise ProcessCancelled("Transcription was canceled.")
    if configured_engine == "qwen3":
        import pandrator.logic.dubbing.qwen_asr as qwen_asr

        requested_language = qwen_asr.normalize_qwen_asr_language(
            settings.get("stt_language") or settings.get("whisper_language")
        )
        qwen_asr.validate_transcription_settings(
            settings,
            require_word_timestamps=(
                require_word_timestamps and requested_language != "auto"
            ),
        )

    session_path = Path(session_dir)
    if before_io is not None:
        before_io()
    session_path.mkdir(parents=True, exist_ok=True)
    source_path = Path(source_file)
    source_name = source_path.stem
    if progress_callback is not None:
        progress_callback(0.0, "Normalizing source audio")
    if before_io is not None:
        before_io()
    if source_is_normalized:
        if source_path.suffix.lower() != ".wav" or not source_path.is_file():
            raise ValueError("A pre-normalized transcription source must be a WAV file.")
        audio_path = str(source_path)
    else:
        audio_path = extract_audio(
            source_path,
            session_path,
            source_name,
            ffmpeg_executable=ffmpeg_executable,
            run_func=run_func,
            cancel_event=cancel_event,
        )
    if progress_callback is not None:
        progress_callback(0.18, "Source audio normalized")
    if is_audio_source(str(source_path)):
        logger.info("Normalized audio source for transcription: %s", audio_path)
    # Optional vocal isolation runs on a derivative only; the normalized
    # original above is retained for playback/export.
    if before_io is not None:
        before_io()
    transcribe_path, isolation_provenance = apply_vocal_isolation(
        audio_path,
        session_path,
        source_name,
        settings,
        cancel_event=cancel_event,
        progress=progress_callback,
        ffmpeg_executable=ffmpeg_executable,
        run_func=run_func,
    )
    if before_io is not None:
        before_io()
    language = requested_language
    language_source = "native" if language == "auto" else "declared"
    confidence = None
    detection_reason = ""
    if language == "auto" and configured_engine in {"auto", "parakeet", "qwen3"}:
        if before_io is not None:
            before_io()
        try:
            detected = (language_detector or detect_source_language)(
                transcribe_path, settings=settings, cancel_event=cancel_event,
                excerpt_func=extract_audio_excerpt,
                ffmpeg_executable=ffmpeg_executable,
                crispasr_executable=crispasr_executable, run_func=run_func,
            )
            language, confidence = detected.language, detected.confidence
            language_source = "detected"
        except ProcessCancelled:
            raise
        except Exception as error:
            detection_reason = f"language_detection_failed:{type(error).__name__}:{error}"[:600]
            language_source = "unresolved"
    if cancel_event is not None and cancel_event.is_set():
        raise ProcessCancelled("Transcription was canceled.")
    active_statuses = runtime_statuses
    if configured_engine == "auto" and active_statuses is None:
        if before_io is not None:
            before_io()
        active_statuses = detect_stt_backend_statuses(run_func=run_func)
    route = resolve_stt_route(
        settings, resolved_language=language, language_source=language_source,
        confidence=confidence, detection_reason=detection_reason,
        require_word_timestamps=require_word_timestamps,
        runtime_statuses=active_statuses,
    )
    configured_engine = route.engine
    resolved_settings = {
        **settings, "stt_engine": route.engine,
        "stt_language": route.resolved_language,
        "whisper_language": route.resolved_language,
    }
    if cloud_stt.is_cloud_stt_engine(configured_engine):
        # Cloud providers accept locale tags such as en-US; their adapter
        # continues receiving the original tag rather than a local base code.
        resolved_settings = dict(settings)
    if configured_engine == "qwen3":
        import pandrator.logic.dubbing.qwen_asr as qwen_asr

        qwen_asr.validate_transcription_settings(
            resolved_settings, require_word_timestamps=require_word_timestamps
        )
    # Local recognition gets a language check afterwards (see below); its
    # model is fetched now so the check never downloads after recognition.
    check_language = not cloud_stt.is_cloud_stt_engine(configured_engine) and (
        requested_language == "auto" or configured_engine == "parakeet"
    )
    detector: Any = None
    detector_unavailable: str | None = None
    if check_language and _may_need_language_check(transcribe_path):
        if before_io is not None:
            before_io()
        detector, detector_unavailable = _prepare_language_detector(
            settings, crispasr_executable=crispasr_executable, run_func=run_func,
            cancel_event=cancel_event, progress_callback=progress_callback,
        )
    if progress_callback is not None:
        progress_callback(0.22, "Running speech recognition")
    if cancel_event is not None and cancel_event.is_set():
        raise ProcessCancelled("Transcription was canceled.")
    # A request/session alias keeps compatibility with callers that already
    # inject a transport function while making the cloud boundary explicit.
    cloud_request_func = cloud_request_func or _legacy_kwargs.pop("request_func", None)
    cloud_session = cloud_session or _legacy_kwargs.pop("session", None)
    if before_io is not None:
        before_io()
    if cloud_stt.is_cloud_stt_engine(configured_engine):
        result = cloud_stt.transcribe(
            transcribe_path,
            session_dir=session_path,
            output_name=source_name,
            settings=resolved_settings,
            request_func=cloud_request_func,
            session=cloud_session,
            **hook_options,
        )
    elif configured_engine == "qwen3":
        import pandrator.logic.dubbing.qwen_asr as qwen_asr

        # qwen_asr.transcribe owns STT/alignment only; isolation already ran
        # above, so pass it off to avoid double-processing.
        qwen_options = {
            **resolved_settings,
            "transcription_vocal_isolation": "off",
        }
        result = qwen_asr.transcribe(
            transcribe_path,
            session_dir=session_path,
            output_name=source_name,
            settings=qwen_options,
            require_word_timestamps=require_word_timestamps,
            run_func=run_func,
            cancel_event=cancel_event,
            progress_callback=(
                (lambda v, d=None: progress_callback(0.22 + 0.60 * v, d))
                if progress_callback is not None
                else None
            ),
            **hook_options,
        )
    else:
        result = transcribe(
            transcribe_path,
            session_dir=session_path,
            output_name=source_name,
            settings=resolved_settings,
            executable=crispasr_executable,
            run_func=run_func,
            cancel_event=cancel_event,
            require_word_timestamps=require_word_timestamps,
            **hook_options,
        )
    # Freeze the route before language-aware subtitle composition. Native
    # Whisper can report its language when preflight detection was unnecessary.
    routing = route.as_dict()
    words_path = Path(result.word_timestamps_path)
    if before_io is not None:
        before_io()
    payload = json.loads(words_path.read_text(encoding="utf-8"))
    effective_language = route.resolved_language
    if effective_language == "auto":
        header = payload.get("crispasr") or {}
        effective_language = normalize_stt_language(
            result.resolved_language or payload.get("language")
            or header.get("language_detected") or header.get("language")
        )
        routing["resolved_language"] = effective_language
        if effective_language != "auto":
            routing["language_source"] = "native"
    language_check = None
    if check_language and not (cancel_event is not None and cancel_event.is_set()):
        if before_io is not None:
            before_io()
        language_check = _language_check_metadata(
            payload,
            transcribe_path=transcribe_path,
            settings=settings,
            ffmpeg_executable=ffmpeg_executable,
            crispasr_executable=crispasr_executable,
            run_func=run_func,
            cancel_event=cancel_event,
            detector=detector,
            detector_unavailable=detector_unavailable,
        )
    if not isinstance(payload.get("metadata"), dict):
        payload["metadata"] = {}
    payload["metadata"]["stt_routing"] = routing
    if language_check is not None:
        # Stored beside routing; the returned metadata carries it inside.
        payload["metadata"]["language_check"] = language_check
        routing = {**routing, "language_check": language_check}
    payload["language"] = effective_language
    if isinstance(payload.get("crispasr"), dict):
        payload["crispasr"]["language"] = effective_language
        if "language_detected" in payload["crispasr"]:
            payload["crispasr"]["language_detected"] = effective_language
    if before_io is not None:
        before_io()
    words_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    resolved_settings = {**resolved_settings, "stt_language": effective_language}
    if isolation_provenance is not None:
        if before_io is not None:
            before_io()
        _record_isolation_provenance(
            result.word_timestamps_path, isolation_provenance, audio_path
        )
    if cancel_event is not None and cancel_event.is_set():
        raise ProcessCancelled("Transcription was canceled.")
    overlaps_clamped = 0
    overlaps_unresolved = 0
    if require_word_timestamps:
        if progress_callback is not None:
            progress_callback(0.82, "Speech recognition complete; composing subtitles")
        if before_io is not None:
            before_io()
        composition_report: dict[str, int] = {}
        Path(result.srt_path).write_text(
            compose_from_transcript_json(
                result.word_timestamps_path,
                resolved_settings,
                report=composition_report,
            ),
            encoding="utf-8",
        )
        overlaps_clamped = composition_report.get("overlaps_clamped", 0)
        overlaps_unresolved = composition_report.get("overlaps_unresolved", 0)
        if before_io is not None:
            before_io()
        result_srt_path = postprocess_transcribed_srt(result.srt_path)
        if progress_callback is not None:
            progress_callback(1.0, "Subtitle timing and word metadata ready")
    else:
        # Recognition-only output can carry native segment timing, but it does
        # not promise word alignment. Preserve any recognizer SRT unchanged and
        # leave its publication decision to the caller.
        result_srt_path = result.srt_path
        if progress_callback is not None:
            progress_callback(1.0, "Transcript and routing metadata ready")
    return CrispASRTranscriptionResult(
        srt_path=result_srt_path,
        word_timestamps_path=result.word_timestamps_path,
        engine=result.engine,
        compute_backend=result.compute_backend,
        resolved_language=effective_language,
        routing=routing,
        overlaps_clamped=overlaps_clamped,
        overlaps_unresolved=overlaps_unresolved,
    )


def transcribe_source_file(*args, **kwargs) -> str:
    return transcribe_source_file_with_metadata(*args, **kwargs).srt_path


def postprocess_transcribed_srt(
    srt_path: str | os.PathLike[str], *, merge_threshold: int = 250
) -> str:
    """Normalize cue numbering without applying TTS-oriented merge heuristics.

    ``merge_threshold`` remains accepted for compatibility with callers from the
    Qt application. CrispASR word timings are composed directly into final
    reading-oriented cues, so merging them afterwards could violate line and
    reading-speed limits.
    """
    path = Path(srt_path)
    content = path.read_text(encoding="utf-8-sig")
    renumbered = renumber_subtitles(content)
    if renumbered == content:
        return str(path)
    output_path = path.with_name(f"{path.stem}_normalized{path.suffix}")
    output_path.write_text(renumbered, encoding="utf-8")
    return str(output_path)


def transcribe_video_file(session_dir, video_file, settings, **kwargs) -> str:
    return transcribe_source_file(session_dir, video_file, settings, **kwargs)
